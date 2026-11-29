#!/usr/bin/env python3
"""Paper Trader: FAKE MONEY ONLY. Sole writer of state.json.
No wallet, no keys, no exchange, no real orders. Live account-reserve prices when the feed is up, else GeckoTerminal;
if they can't be fetched the cycle (or that position) is skipped, never guessed.

Rules: strategy_lib.py ("flow-survivor"), parameters from strategy.json when the tuner has
adopted evidence-based values, otherwise research defaults. Cost model on EVERY buy/sell:
slippage_pct = max(1, 100*trade_usd/liquidity_usd), official pump.fun/PumpSwap fee (1.25%/side
below 420 SOL mcap or if unknown, stepwise down toward 1.00% at 4420 SOL mcap and lower at
higher caps; always 1.25% on the bonding curve), 0.002 SOL network. Fills wait FILL_DELAY_S
(default 2 s) and land at the first later trade/snapshot with actual pool volume; they never
use the decision-instant price. Open positions are valued at estimated sell proceeds;
pnl_pct = value_sol/cost_sol - 1 (net of exit costs).
"""
import os, sys, time, json, traceback
from concurrent.futures import ThreadPoolExecutor
from common import (BASE, iso, now_utc, parse_iso, read_json, atomic_write_json,
                    sol_usd, price_sol_of, pairs_by_addresses)
import strategy_lib as SL
import chart, social
import fill_delay as FD

SERIES = os.path.join(BASE, "data", "series.json")
OHLCV_CACHE = os.path.join(BASE, "logs", "ohlcv_cache.json")
_gt_budget = [1]   # GeckoTerminal OHLCV calls per trader run (fallback only; shared ~24 req/min budget)
soc_budget = [1]   # social network checks per trader run (cached 30 min per token)



MAX_COIN_AGE_MIN = 60  # hard rule (owner, 29 Nov 2026): never enter a coin older than 1 hour


def too_old(pair, now=None):
    """True if the pool's age is unknown or over MAX_COIN_AGE_MIN minutes."""
    now = now or time.time()
    pc = (pair or {}).get("pairCreatedAt")
    if not pc:
        return True
    return (now - pc / 1000) / 60 > MAX_COIN_AGE_MIN

def EXIT_PLAN(P):
    return (f"price SL {P['stop_move']:.0f}% | sell {P['tp1_frac']:.0%} at +{P['tp1_move']:.0f}% | "
            f"trail {P['trail']:.0%} after +{P['trail_activate_move']:.0f}% | time stop {P['time_stop_min']}m "
            f"if within ±{P['time_band']:.0f}% | exit if liquidity < $5k or drains 40%")


_series = None


def chart_for(mint, pair_address):
    """Chart features from recorder's 1-min series; GeckoTerminal public OHLCV as fallback."""
    global _series
    if _series is None:
        _series = read_json(SERIES, {}) or {}
    pts = _series.get(mint) or []
    if len(pts) >= 25:
        return chart.features([x[1] for x in pts], [x[2] for x in pts])
    if _gt_budget[0] <= 0:
        return None
    _gt_budget[0] -= 1
    try:  # GeckoTerminal 1-min OHLCV (shared budget, priority 2, cached 90 s)
        import gt
        bars = sorted(gt.ohlcv_minute(pair_address, limit=60, prio=2, who="trader"))
    except Exception:
        return None
    return chart.features([b[4] for b in bars], [b[5] for b in bars]) if bars else None

STATE = os.path.join(BASE, "state.json")
CANDS = os.path.join(BASE, "candidates.json")
LOGF = os.path.join(BASE, "logs", "trader.log")
FLOOR = 0.15
GOAL = 50
MILESTONES = [1, 2, 5, 10, 20, 50]
CAND_MAX_AGE_S = 10 * 60


def flog(msg):
    with open(LOGF, "a") as f:
        f.write(f"{iso()} {msg}\n")


def new_state():
    return {"updated_at": iso(), "start_balance": 0.5, "goal": GOAL, "cash": 0.5, "equity": 0.5,
            "open_positions": [], "closed_trades": [], "equity_curve": [], "log": [],
            "milestones_reached": []}


def pid_of(name):
    try:
        pid = int(open(os.path.join(BASE, "logs", name)).read().strip())
        os.kill(pid, 0)
        return pid
    except Exception:
        return None



def _fee_pair(pair, solusd):
    return dict(pair=pair) if pair else {}


def log_trader_fill(row, pair=None, solusd=None, pend=None, pos=None, fill_ts=None, fill_source=None, now=None):
    FD.log_fill(row, pair=pair, solusd=solusd, pend=pend, pos=pos,
                fill_ts=fill_ts, fill_source=fill_source, now=now)


def _stop_level(entry_px, sl_move):
    if not entry_px or sl_move is None:
        return None
    # sl_move is a percent, typically negative (e.g. -25)
    return entry_px * (1 + float(sl_move) / 100.0)


def _launch_times(mint, pend=None):
    pend = pend or {}
    created = pend.get("created_at")
    signal = pend.get("signal_time")
    try:
        launches = read_json(os.path.join(BASE, "data", "feed_launches.json"), {}) or {}
        ev = launches.get(mint) or {}
        if ev.get("created_ts") and not created:
            created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev["created_ts"]))
        if ev.get("receipt_ts") and not signal:
            signal = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ev["receipt_ts"]))
    except Exception:
        pass
    return created, signal


def resolve_trader_pending(st, live, solusd, now, t, L):
    still = []
    for pend in st.get("pending_fills") or []:
        pair = pend.get("pair_address") or pend.get("pair")
        pair_obj = live.get(pair) or {}
        ps = price_sol_of(pair_obj, solusd) if pair_obj else None
        liq = (pair_obj.get("liquidity") or {}).get("usd") or 0
        action, *rest = FD.resolve(pend, now, pair_obj, ps, pair_obj.get("fetched_at"))
        if action == "wait":
            still.append(pend); continue
        if action == "skip":
            reason = rest[0]
            if pend.get("side") == "buy":
                st["cash"] = round(st["cash"] + (pend.get("reserved") or 0), 6)
                L(f"SKIP BUY [{pend.get('strategy')}] {pend.get('symbol')}: {reason}")
                FD.log_fill({"side": "buy", "sleeve": pend.get("strategy"), "mint": pend.get("mint"),
                             "symbol": pend.get("symbol"), "pair": pair, "liq_usd": liq,
                             "price_age_s": FD.price_age_s(pair_obj, now),
                             "decision_price_age_s": pend.get("decision_price_age_s"),
                             "fill_delay_s": now - pend["decision_t"], "fill_source": "none",
                             "skipped": True, "reason": reason},
                            pair=pair_obj, solusd=solusd, pend=pend)
            else:
                pend["delayed"] = True
                still.append(pend)
            continue
        fill_px, fill_ts, delay_s, source, delayed = rest
        if pend["side"] == "buy":
            size = pend["reserved"]
            qty, sp = SL.buy_fill(size, fill_px, solusd, liq, pair=pair_obj or None)
            val, _ = SL.sell_value(qty, fill_px, solusd, liq, pair=pair_obj or None)
            fee = SL.fee_for(pair_obj, solusd)
            info = SL.fee_info(pair=pair_obj, solusd=solusd)
            info["fee_rate"] = fee
            pos = dict(pend.get("pos_template") or {})
            pos.update({"opened_at": t, "cost_sol": round(size, 6), "value_sol": round(val, 6),
                        "pnl_pct": round((val / size - 1) * 100, 2) if size else 0, "qty": qty,
                        "entry_price_sol": fill_px, "entry_slippage_pct": round(sp, 2),
                        "entry_liquidity_usd": liq, "peak_value_sol": round(val, 6),
                        "peak_pnl_pct": round((val / size - 1) * 100, 2) if size else 0,
                        "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                        "price_age_s": FD.price_age_s(pair_obj, now),
                        "decision_price_age_s": pend.get("decision_price_age_s"), "fee": fee})
            created, signal = _launch_times(pos.get("mint"), pend)
            pos["created_at"] = created or pend.get("created_at")
            pos["signal_time"] = signal or pend.get("signal_time") or pend.get("queued_at")
            pos["decision_time"] = pend.get("decision_t")
            pos["fill_time"] = fill_ts
            pos["entry_price"] = fill_px
            sl_move = None
            if pos.get("strategy") in SL.SLEEVES:
                sl_move = SL.SLEEVES[pos["strategy"]].get("sl_move")
            elif pos.get("sl_move") is not None:
                sl_move = pos.get("sl_move")
            else:
                try:
                    sl_move = SL.load_params()[0].get("stop_move")
                except Exception:
                    sl_move = None
            pos["stop_level"] = pend.get("stop_level") or _stop_level(fill_px, sl_move)
            pos["feed_era"] = FD.feed_era(fill_ts)
            pos["data_source"] = FD.data_source_of(source)
            pos.update(info)
            pos["feeds_up"] = FD.feeds_up_now()
            pos["feeds_up_entry"] = pos["feeds_up"]
            try:
                import feeds as _feeds
                det = pos.get("decision_time") or pend.get("decision_t")
                sig = pend.get("signal_time") or pos.get("signal_time")
                # prefer first detection if we have a unix
                ev = (read_json(os.path.join(BASE, "data", "feed_launches.json"), {}) or {}).get(pos.get("mint") or "") or {}
                det_ts = ev.get("receipt_ts") or ev.get("detected")
                if det_ts and fill_ts:
                    _feeds.record_latency("detect_to_fill", float(fill_ts) - float(det_ts),
                                          source=source, mint=pos.get("mint"))
            except Exception:
                pass
            st["open_positions"].append(pos)
            L(f"BUY [{pos.get('strategy')}] {pos.get('symbol')}: landed after {delay_s:.1f}s at {fill_px:.10g} SOL, "
              f"liq ${liq:,.0f}, slippage {sp:.2f}% + {fee*100:.2f}% fee + 0.002 SOL. price_age={pos['price_age_s']}s")
            FD.log_fill({"side": "buy", "sleeve": pos.get("strategy"), "mint": pos.get("mint"),
                         "symbol": pos.get("symbol"), "pair": pair, "liq_usd": liq, "price_sol": fill_px,
                         "price_age_s": pos["price_age_s"], "decision_price_age_s": pend.get("decision_price_age_s"),
                         "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                         "fee": fee, "size_sol": size, "market_cap_sol": pos.get("market_cap_sol"),
                         "fee_rate": pos.get("fee_rate"), "pool_type": pos.get("pool_type")},
                        pair=pair_obj, solusd=solusd, pend=pend, pos=pos, fill_ts=fill_ts)
        else:
            pos = next((x for x in st["open_positions"] if x.get("mint") == pend.get("mint")
                        and x.get("pair_address") == pair and not x.get("_closed")), None)
            if not pos:
                continue
            frac = pend.get("frac") or 1.0
            fee = SL.fee_for(pair_obj, solusd)
            if frac < 1 and not pend.get("fail"):
                sell_qty = pos["qty"] * frac
                proceeds, sp2 = SL.sell_value(sell_qty, fill_px, solusd, liq, pair=pair_obj or None)
                cost_part = pos["cost_sol"] * frac
                st["cash"] = round(st["cash"] + proceeds, 6)
                tr = {
                    "symbol": pos["symbol"], "mint": pos["mint"], "opened_at": pos["opened_at"], "closed_at": t,
                    "cost_sol": round(cost_part, 6), "proceeds_sol": round(proceeds, 6),
                    "pnl_sol": round(proceeds - cost_part, 6),
                    "pnl_pct": round((proceeds / cost_part - 1) * 100, 2) if cost_part else 0,
                    "reason": pend.get("why"), "partial": True, "strategy": pos["strategy"],
                    "exit_price_sol": fill_px, "exit_slippage_pct": round(sp2, 2),
                    "fill_delay_s": round(delay_s, 2), "price_age_s": FD.price_age_s(pair_obj, now),
                    "liq_usd": liq, "sell_result": "partial", "sell_reason": pend.get("why"),
                    "delayed": delayed, "fee": fee, "entry_price": pos.get("entry_price_sol") or pos.get("entry_price"),
                    "exit_price": fill_px, "stop_level": pos.get("stop_level"),
                    "signal_time": pos.get("signal_time"), "created_at": pos.get("created_at"),
                    "decision_time": pend.get("decision_t"), "fill_time": fill_ts,
                    "exit_reason": pend.get("why"), "fees": fee, "fill_source": source}
                FD.stamp(tr, pend=pend, pos=pos, fill_ts=fill_ts, fill_source=source, now=now, pair=pair_obj, solusd=solusd)
                st["closed_trades"].append(tr)
                pos["qty"] -= sell_qty
                pos["cost_sol"] = round(pos["cost_sol"] - cost_part, 6)
                pos["peak_value_sol"] = round(pos.get("peak_value_sol", 0) * (1 - frac), 6)
                pos["tp1_done"] = True
                val, _ = SL.sell_value(pos["qty"], fill_px, solusd, liq, pair=pair_obj or None)
                pos["value_sol"] = round(val, 6)
                L(f"PARTIAL SELL [{pos['strategy']}] {pos['symbol']}: {pend.get('why')}. Proceeds {proceeds:.4f} SOL "
                  f"vs cost {cost_part:.4f} after {delay_s:.1f}s. sell=partial. Rest rides.")
                FD.log_fill({"side": "sell", "sleeve": pos["strategy"], "mint": pos["mint"], "symbol": pos["symbol"],
                             "pair": pair, "liq_usd": liq, "price_sol": fill_px,
                             "price_age_s": FD.price_age_s(pair_obj, now),
                             "decision_price_age_s": pend.get("decision_price_age_s"),
                             "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                             "fee": fee, "sell_result": "partial", "sell_reason": pend.get("why")},
                            pair=pair_obj, solusd=solusd, pend=pend, pos=pos, fill_ts=fill_ts)
            else:
                result = "failed" if pend.get("fail") else "full"
                proceeds, sp = SL.sell_value(pos["qty"], fill_px, solusd, liq, pair=pair_obj or None)
                if pend.get("fail") and (liq <= 0 or proceeds <= 0):
                    proceeds, result = 0.0, "failed"
                st["cash"] = round(st["cash"] + proceeds, 6)
                pnl = proceeds - pos["cost_sol"]
                tr = {
                    "symbol": pos["symbol"], "mint": pos["mint"], "opened_at": pos["opened_at"],
                    "closed_at": t, "cost_sol": pos["cost_sol"], "proceeds_sol": round(proceeds, 6),
                    "pnl_sol": round(pnl, 6), "pnl_pct": round((proceeds / pos["cost_sol"] - 1) * 100, 2) if pos["cost_sol"] else 0,
                    "reason": pend.get("why"), "strategy": pos["strategy"], "exit_price_sol": fill_px,
                    "exit_slippage_pct": round(sp, 2), "fill_delay_s": round(delay_s, 2),
                    "price_age_s": FD.price_age_s(pair_obj, now), "liq_usd": liq,
                    "sell_result": result, "sell_reason": pend.get("why") or ("liquidity pulled" if result == "failed" else None),
                    "delayed": delayed, "fee": fee, "entry_price": pos.get("entry_price_sol") or pos.get("entry_price"),
                    "exit_price": fill_px, "stop_level": pos.get("stop_level"),
                    "signal_time": pos.get("signal_time"), "created_at": pos.get("created_at"),
                    "decision_time": pend.get("decision_t"), "fill_time": fill_ts,
                    "exit_reason": pend.get("why"), "fees": fee, "fill_source": source}
                FD.stamp(tr, pend=pend, pos=pos, fill_ts=fill_ts, fill_source=source, now=now, pair=pair_obj, solusd=solusd)
                st["closed_trades"].append(tr)
                st["open_positions"] = [x for x in st["open_positions"] if x is not pos]
                L(f"SELL [{pos['strategy']}] {pos['symbol']}: {pend.get('why')}. Proceeds {proceeds:.4f} SOL vs cost {pos['cost_sol']:.4f} "
                  f"(P&L {pnl:+.4f} SOL) after {delay_s:.1f}s, sell={result}, liq ${liq:,.0f}, price_age={FD.price_age_s(pair_obj, now)}s, "
                  f"{fee*100:.2f}% fee + 0.002 SOL.")
                FD.log_fill({"side": "sell", "sleeve": pos["strategy"], "mint": pos["mint"], "symbol": pos["symbol"],
                             "pair": pair, "liq_usd": liq, "price_sol": fill_px,
                             "price_age_s": FD.price_age_s(pair_obj, now),
                             "decision_price_age_s": pend.get("decision_price_age_s"),
                             "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                             "fee": fee, "sell_result": result, "sell_reason": pend.get("why")},
                            pair=pair_obj, solusd=solusd, pend=pend, pos=pos, fill_ts=fill_ts)
    st["pending_fills"] = still


def main():
    P, meta = SL.load_params()
    st = read_json(STATE)
    msgs = []
    t = iso()

    def L(m):
        msgs.append({"t": t, "msg": m})
        flog(m)

    if st is None:
        st = new_state()
        L("First run: created paper portfolio with 0.5 SOL cash, goal 50 SOL. Paper trading only.")
    st.setdefault("milestones_reached", [])
    prev_strat = (st.get("strategy") or {}).get("summary")
    st["strategy"] = {
        "name": meta["name"], "source": meta["source"], "tuned_at": meta["tuned_at"],
        "summary": (f"size {P['size_pct']:.0%} eq, max {P['max_open']} open | entry: 5m vol pace >= {P['accel_min']}x, "
                    f"buys >= {P['buy_ratio_min']:.0%}, 5m {P['chg_5m_min']:+.0f}..{P['chg_5m_max']:+.0f}% | "
                    f"+ chart (VWAP, breakout/higher lows, volume) + social checks | "
                    f"exit on price: SL {P['stop_move']:.0f}%, sell {P['tp1_frac']:.0%} at +{P['tp1_move']:.0f}%, "
                    f"trail {P['trail']:.0%} after +{P['trail_activate_move']:.0f}%, time {P['time_stop_min']}m"),
        "params": P,
    }
    if prev_strat != st["strategy"]["summary"]:
        L(f"Strategy active: {meta['name']} ({meta['source']}): {st['strategy']['summary']}.")

    cands = read_json(CANDS, [])
    snip = read_json(os.path.join(BASE, "sniper_signals.json"), {}) or {}
    now = now_utc()
    for p_ in st["open_positions"]:
        p_.setdefault("strategy", "main")
    for c_ in st["closed_trades"]:
        c_.setdefault("strategy", "main")
        c_.setdefault("feed_era", "poll")
        c_.setdefault("data_source", c_.get("fill_source") or "geckoterminal")
    snip_sigs = [x for x in snip.get("signals") or []
                 if (now - parse_iso(x["signal_at"])).total_seconds() <= SL.SLEEVES["sniper"]["signal_ttl_s"]]
    cool = {p["mint"] for p in st["open_positions"]} | {
        c["mint"] for c in st["closed_trades"]
        if (now - parse_iso(c["closed_at"])).total_seconds() < P["cooldown_min"] * 60}
    # GeckoTerminal (shared ~24 req/min budget): open positions first (priority 0, refreshed when
    # older than 20 s), then entry candidates (priority 1, reuse pools other bots fetched < 45 s ago)
    import gt
    pos_need = list(dict.fromkeys([p["pair_address"] for p in st["open_positions"]] + gt.all_open_pools()))
    ent_need = [x["pair_address"] for x in snip_sigs if x["mint"] not in cool][:5] + \
               [c["pair_address"] for c in cands if c["mint"] not in cool][:25]
    live = {}
    if pos_need:
        try:
            live.update(pairs_by_addresses(pos_need, max_age=25, prio=0, max_calls=2))
        except Exception as e:
            flog(f"position price fetch skipped: {e}")
    if ent_need:
        try:
            live.update(pairs_by_addresses(ent_need, max_age=45, prio=1, max_calls=1))
        except Exception as e:
            flog(f"candidate price fetch skipped: {e}")
    try:
        solusd = sol_usd()
    except Exception as e:
        L(f"Skipped cycle: live SOL/USD price unavailable from GeckoTerminal ({str(e)[:80]}).")
        return finish(st, msgs, save_curve=False)

    now_ts = time.time()
    st.setdefault("pending_fills", [])
    # prefer a fresh account-reserve price for pending fills and marks
    for row in list(st.get("open_positions") or []) + list(st.get("pending_fills") or []):
        fp = FD.latest_feed_price(row.get("mint"), row.get("pair_address") or row.get("pair"), max_age_s=20)
        if not fp:
            continue
        addr = row.get("pair_address") or row.get("pair")
        if not addr:
            continue
        pair_obj = live.get(addr) or {"pairAddress": addr, "liquidity": {}}
        pair_obj["fetched_at"] = fp["ts"]
        pair_obj["_feed_source"] = fp["source"]
        if fp.get("liq_sol"):
            pair_obj.setdefault("liquidity", {})
            pair_obj["liquidity"]["usd"] = fp["liq_sol"] * solusd
        # stash a synthetic price so price_sol_of can still work if we also set base/quote later;
        # resolve() prefers the trade tape anyway.
        live[addr] = pair_obj
    resolve_trader_pending(st, live, solusd, now_ts, t, L)

    # ---- manage open positions
    still_open = []
    for pos in st["open_positions"]:
        pair = live.get(pos["pair_address"])
        fp = FD.latest_feed_price(pos.get("mint"), pos.get("pair_address"), max_age_s=20)
        ps = (fp["price_sol"] if fp else None) or (price_sol_of(pair, solusd) if pair else None)
        if not ps:
            L(f"Hold {pos['symbol']}: live price unavailable this cycle, no action.")
            still_open.append(pos); continue
        liq = (pair.get("liquidity") or {}).get("usd") or 0 if pair else 0
        if fp and fp.get("liq_sol"):
            liq = fp["liq_sol"] * solusd
        pos["mark_source"] = (fp or {}).get("source") or "geckoterminal"
        val, sp = SL.sell_value(pos["qty"], ps, solusd, liq, pair=pair)
        pos["value_sol"] = round(val, 6)
        pos["pnl_pct"] = round((val / pos["cost_sol"] - 1) * 100, 2)
        pos["last_price_sol"] = ps
        pos["last_liquidity_usd"] = liq
        pos.setdefault("entry_liquidity_usd", pos.get("last_liquidity_usd"))
        if val > pos.get("peak_value_sol", 0):
            pos["peak_value_sol"] = round(val, 6)
            pos["peak_pnl_pct"] = pos["pnl_pct"]
        if pos["strategy"] == "main":
          pos["exit_plan"] = EXIT_PLAN(P)
        held_min = (now - parse_iso(pos["opened_at"])).total_seconds() / 60
        move = (ps / pos["entry_price_sol"] - 1) * 100
        pos["move_pct"] = round(move, 2)
        pos["peak_move_pct"] = round(max(pos.get("peak_move_pct", move), move), 2)
        if pos["strategy"] in SL.SLEEVES:
            d = SL.sleeve_exit(pos, move, liq, held_min, pos["strategy"])
        else:
            d = SL.exit_decision(pos, move, liq, held_min, P)
        pending_here = any(x.get("mint") == pos.get("mint") and x.get("side") == "sell"
                           and (x.get("pair_address") or x.get("pair")) == pos.get("pair_address")
                           for x in st.get("pending_fills") or [])
        if pending_here:
            still_open.append(pos); continue
        if d and d[0] in ("partial", "close"):
            tx = ((pair.get("txns") or {}).get("m5") or {})
            if ((tx.get("buys", 0) + tx.get("sells", 0)) == 0 and d[0] == "close"
                    and not FD.latest_feed_price(pos.get("mint"), pos.get("pair_address"), max_age_s=15, allow_jupiter=False)):
                FD.log_fill({"side": "sell", "sleeve": pos["strategy"], "mint": pos["mint"], "symbol": pos["symbol"],
                             "pair": pos.get("pair_address"), "liq_usd": liq, "price_age_s": FD.price_age_s(pair, now_ts),
                             "decision_price_age_s": FD.price_age_s(pair, now_ts), "fill_delay_s": 0, "fill_source": "none",
                             "sell_result": "failed", "sell_reason": "no trades in window (deferred)", "deferred": True},
                            pair=pair, solusd=solusd, pos=pos)
                pos["note"] = "exit due but no trades in the pool for 5 min"
                still_open.append(pos); continue
            fail = liq <= 0 or (pos.get("entry_liquidity_usd") and liq < 0.05 * pos["entry_liquidity_usd"])
            st.setdefault("pending_fills", []).append(FD.new_pending(
                "sell", pos["pair_address"], now_ts, mint=pos["mint"], symbol=pos["symbol"],
                pair_address=pos["pair_address"], why=(d[2] if d[0] == "partial" else d[1]),
                frac=(d[1] if d[0] == "partial" else 1.0), fail=fail, strategy=pos["strategy"],
                decision_price_age_s=FD.price_age_s(pair, now_ts)))
            still_open.append(pos)
        else:
            still_open.append(pos)
    st["open_positions"] = still_open
    held = ", ".join(f"{p['symbol']} {p['pnl_pct']:+.1f}%" for p in still_open)
    equity = st["cash"] + sum(p["value_sol"] for p in still_open)

    # ---- entries
    note = None
    if st.get("goal_reached") or equity >= GOAL:
        if not st.get("goal_reached"):
            st["goal_reached"] = t
            L(f"GOAL REACHED: equity {equity:.4f} SOL >= 50 SOL. No new positions; managing open ones only.")
        note = "goal of 50 SOL reached; not opening new positions"
    elif equity < FLOOR:
        if not st.get("below_floor"):
            L(f"Equity {equity:.4f} SOL fell below the 0.15 SOL floor: no new positions will be opened.")
        st["below_floor"] = True
        note = "equity below 0.15 SOL floor"
    else:
        if st.get("below_floor"):
            L(f"Equity {equity:.4f} SOL back above 0.15 SOL: entries allowed again.")
        st["below_floor"] = False
    try:
        cand_age = time.time() - os.path.getmtime(CANDS)
    except OSError:
        cand_age = None
    if note is None:
        if cand_age is None:
            note = "no candidates.json yet"
        elif cand_age > CAND_MAX_AGE_S:
            note = f"candidates.json is stale ({cand_age/60:.0f} min old)"
        elif sum(1 for x in st["open_positions"] if x["strategy"] == "main") >= P["max_open"]:
            note = f"already {P['max_open']} main positions open (max {P['max_open']})"
    if note is None:
        signals, rejects = [], []
        for c in cands:
            if c["mint"] in cool:
                continue
            pair = live.get(c["pair_address"])
            ps = price_sol_of(pair, solusd) if pair else None
            if not pair or not ps:
                continue
            s = SL.snap_fields(pair)
            if s["liq"] < P["liquidity_min_usd"]:
                rejects.append(f"{c['symbol']}: live liquidity ${s['liq']:,.0f} below ${P['liquidity_min_usd']:,}"); continue
            ok, why, rank = SL.entry_signal(s, P)
            if not ok:
                rejects.append(f"{c['symbol']}: {why}"); continue
            f = chart_for(c["mint"], c["pair_address"])
            if P["require_chart"] and not (f and f["trend_ok"]):
                rejects.append(f"{c['symbol']}: chart: {chart.why_not(f)}"); continue
            soc = social.analyze(c["mint"], pair, soc_budget) if P["require_social"] else None
            if P["require_social"] and (soc is None or not soc["ok"]):
                rejects.append(f"{c['symbol']}: social: " + ("deferred" if soc is None else "; ".join(soc["reasons"]))); continue
            why = why + "; " + chart.describe(f) + ("; social: " + soc["summary"] if soc else "")
            signals.append((rank, c, pair, ps, s, why, f, soc["summary"] if soc else None))
        signals.sort(key=lambda x: -x[0])
        opened = 0
        for rank, c, pair, ps, s, why, ch_f, soc_s in signals:
            if sum(1 for x in st["open_positions"] if x["strategy"] == "main") >= P["max_open"]:
                break
            if too_old(pair):
                L(f"Skip {c['symbol']}: pair/mint older than {MAX_COIN_AGE_MIN} min or age unknown (hard rule).")
                continue
            size = min(P["size_pct"] * equity, P["max_token_pct"] * equity, st["cash"])
            if size < P["min_position_sol"]:
                L(f"Skip {c['symbol']}: position would be {size:.4f} SOL (< {P['min_position_sol']} SOL minimum; fixed costs too large).")
                break
            st["cash"] = round(st["cash"] - size, 6)
            tmpl = {"symbol": c["symbol"], "mint": c["mint"], "strategy": "main",
                    "exit_plan": EXIT_PLAN(P), "chart": ch_f, "social": soc_s,
                    "pair_address": c["pair_address"], "entry_signal": why, "tp1_done": False,
                    "move_pct": 0.0, "peak_move_pct": 0.0}
            st.setdefault("pending_fills", []).append(FD.new_pending(
                "buy", c["pair_address"], now_ts, mint=c["mint"], symbol=c["symbol"],
                pair_address=c["pair_address"], reserved=size, strategy="main",
                pos_template=tmpl, decision_price_age_s=FD.price_age_s(pair, now_ts)))
            cool.add(c["mint"])
            opened += 1
            equity = st["cash"] + sum(p["value_sol"] for p in st["open_positions"])
            L(f"QUEUE BUY [main] {c['symbol']}: {why}. {size:.4f} SOL reserved; fill after {FD.FILL_DELAY_S:.0f}s landing delay. "
              f"liq ${s['liq']:,.0f}, decision price_age={FD.price_age_s(pair, now_ts)}s.")
        if not opened:
            if not cands:
                note = "shortlist is empty (no token passed universe + safety filters)"
            elif not signals:
                note = f"no entry signal among {len(cands)} shortlisted tokens (e.g. " + "; ".join(rejects[:3]) + ")"
            else:
                note = "signals present but no slot/cash"
    run_sleeves(st, L, t, now, solusd, live, cands, snip_sigs, cool)
    equity = st["cash"] + sum(p["value_sol"] for p in st["open_positions"])
    st["equity"] = round(equity, 6)
    if note:
        L(f"No new entry: {note}. Holding {len(st['open_positions'])} position(s){': ' + held if held else ''}. "
          f"Equity {equity:.4f} SOL, cash {st['cash']:.4f} SOL.")
    for m in MILESTONES:
        if equity >= m and m not in st["milestones_reached"]:
            st["milestones_reached"].append(m)
            L(f"MILESTONE: equity passed {m} SOL for the first time ({equity:.4f} SOL).")
    return finish(st, msgs, save_curve=True)


def sleeve_stats(st, now):
    """Per-strategy stats from closed trades (partials included as their own records)."""
    import math
    out = {}
    day = now.strftime("%Y-%m-%d")
    for name in ("main", "sniper", "scalper"):
        tr = [c for c in st["closed_trades"] if c.get("strategy", "main") == name]
        r = [c["pnl_pct"] / 100 for c in tr]
        n = len(r)
        mean = sum(r) / n if n else None
        sd = math.sqrt(sum((x - mean) ** 2 for x in r) / (n - 1)) if n > 1 else None
        out[name] = {"trades": n, "wins": sum(1 for x in r if x > 0),
                     "win_rate": round(sum(1 for x in r if x > 0) / n, 3) if n else None,
                     "pnl_sol": round(sum(c["pnl_sol"] for c in tr), 6),
                     "expectancy_pct": round(100 * mean, 2) if n else None,
                     "lcb_pct": round(100 * (mean - sd / math.sqrt(n)), 2) if sd else None,
                     "today_pnl_sol": round(sum(c["pnl_sol"] for c in tr if c["closed_at"].startswith(day)), 6),
                     "open": sum(1 for p in st["open_positions"] if p.get("strategy", "main") == name)}
    return out


def run_sleeves(st, L, t, now, solusd, live, cands, snip_sigs, cool):
    """Sniper + scalper sleeves: together at most 20% of equity (cost basis of open sleeve positions).
    Per user instruction they NEVER pause: losses and negative expectancy only produce warnings.
    If 20% of equity is below the minimum viable size, one minimum-size (0.035 SOL) sleeve position
    is still allowed so the sleeves keep trading."""
    equity = st["cash"] + sum(p["value_sol"] for p in st["open_positions"])
    cap = SL.SLEEVE_CAP_PCT * equity
    stats = sleeve_stats(st, now)
    st["sleeves"] = stats
    warn = st.setdefault("sleeve_warnings", {})
    for name in ("sniper", "scalper"):
        s_ = stats[name]
        day = now.strftime("%Y-%m-%d")
        if s_["today_pnl_sol"] <= -SL.SLEEVE_DAILY_LOSS_WARN_FRAC * cap and warn.get(name + "_day") != day:
            warn[name + "_day"] = day
            L(f"WARNING [{name}]: today's realized loss {s_['today_pnl_sol']:.4f} SOL >= 30% of the 20% sleeve cap; continuing (no pause, per user).")
        if (s_["trades"] >= SL.SLEEVE_MIN_TRADES_REVIEW and s_["expectancy_pct"] is not None and s_["expectancy_pct"] < 0
                and (s_["lcb_pct"] or 0) < 0 and warn.get(name + "_neg") != s_["trades"] // 10):
            warn[name + "_neg"] = s_["trades"] // 10
            L(f"WARNING [{name}]: negative expectancy {s_['expectancy_pct']}% over {s_['trades']} trades; continuing (no pause, per user).")
    exposure = sum(p["cost_sol"] for p in st["open_positions"] if p["strategy"] in SL.SLEEVES)

    def size_for():
        avail = cap - exposure
        if exposure == 0 and avail < SL.SLEEVE_MIN_POS_SOL:
            avail = SL.SLEEVE_MIN_POS_SOL  # minimum viable size so the sleeves keep trading
        size = min(avail, max(SL.SLEEVE_MIN_POS_SOL, cap / 2), st["cash"])
        return size if size >= SL.SLEEVE_MIN_POS_SOL else None

    def open_pos(name, c_sym, mint, pair_addr, pair, ps, size, why, extra):
        nonlocal exposure
        if too_old(pair):
            L(f"Skip [{name}] {c_sym}: pair/mint older than {MAX_COIN_AGE_MIN} min or age unknown (hard rule).")
            return
        liq = (pair.get("liquidity") or {}).get("usd") or 0
        tmpl = {"symbol": c_sym, "mint": mint, "strategy": name, "pair_address": pair_addr,
                "entry_signal": why, "tp1_done": False, "move_pct": 0.0, "peak_move_pct": 0.0}
        tmpl.update(extra)
        st["cash"] = round(st["cash"] - size, 6)
        st.setdefault("pending_fills", []).append(FD.new_pending(
            "buy", pair_addr, now_ts, mint=mint, symbol=c_sym, pair_address=pair_addr,
            reserved=size, strategy=name, pos_template=tmpl,
            decision_price_age_s=FD.price_age_s(pair, now_ts),
            created_at=tmpl.get("created_at"), signal_time=tmpl.get("signal_time"),
            stop_level=tmpl.get("stop_level")))
        cool.add(mint)
        exposure += size
        L(f"QUEUE BUY [{name}] {c_sym}: {why}. {size:.4f} SOL reserved; fill after {FD.FILL_DELAY_S:.0f}s. "
          f"liq ${liq:,.0f}, decision price_age={FD.price_age_s(pair, now_ts)}s. Exit plan: {tmpl.get('exit_plan')}.")

    notes = []
    # --- sniper: research-passed fresh pairs from sniper.py
    C = SL.SLEEVES["sniper"]
    if sum(1 for p in st["open_positions"] if p["strategy"] == "sniper") >= C["max_open"]:
        notes.append("sniper: 1 position open")
    else:
        took = False
        for x in snip_sigs:
            if x["mint"] in cool:
                continue
            pair = live.get(x["pair_address"])
            from common import price_sol_of
            ps = price_sol_of(pair, solusd) if pair else None
            if not ps:
                continue
            size = size_for()
            if not size:
                notes.append("sniper: no sleeve room/cash"); took = True; break
            why = (f"new pair (age {x['age_minutes']} min, detected {x['detection_latency_s']}s after creation) "
                   f"passed research: {x['research']}")
            open_pos("sniper", x["symbol"], x["mint"], x["pair_address"], pair, ps, size, why,
                     {"exit_plan": f"price SL {C['sl_move']}% | sell half at +{C['tp1_move']}% | trail {C['trail']:.0%} after +{C['trail_activate_move']}% | time stop {C['time_stop_min']}m if within ±{C['time_band']}% | liquidity exits",
                      "created_at": x.get("created_at"), "signal_time": x.get("signal_at"),
                      "stop_level": _stop_level(ps, C.get("sl_move"))})
            took = True
            break
        if not took:
            notes.append(f"sniper: no research-passed new pair ({len(snip_sigs)} fresh signals)")
    # --- scalper: liquid shortlisted tokens with a strong 5m flow burst that clears round-trip costs
    S = SL.SLEEVES["scalper"]
    if sum(1 for p in st["open_positions"] if p["strategy"] == "scalper") >= S["max_open"]:
        notes.append("scalper: 1 position open")
    else:
        size = size_for()
        best, rej = None, []
        if size:
            from common import price_sol_of
            for c in cands:
                if c["mint"] in cool:
                    continue
                pair = live.get(c["pair_address"])
                ps = price_sol_of(pair, solusd) if pair else None
                if not ps:
                    continue
                f = SL.snap_fields(pair)
                if f["liq"] < S["liq_min"]:
                    continue
                tx = f["buys_m5"] + f["sells_m5"]
                accel = f["vol_m5"] * 12 / f["vol_h1"] if f["vol_h1"] else 0
                br = f["buys_m5"] / tx if tx else 0
                rt = SL.round_trip_cost_pct(size, solusd, f["liq"])
                need = rt + S["margin_pct"]
                if tx < S["txns_5m_min"] or accel < S["accel_min"] or br < S["buy_ratio_min"]:
                    rej.append(f"{c['symbol']} flow weak"); continue
                cf = chart_for(c["mint"], c["pair_address"])
                if not cf or not (cf["breakout"] and cf["vol_confirm"] and cf["above_vwap"]) or cf["move_5"] > 0.20:
                    rej.append(f"{c['symbol']} no chart breakout ({chart.why_not(cf)})"); continue
                exp_move = cf["exp_move"]  # typical 10-min range from the chart = expected move
                if exp_move < need:
                    rej.append(f"{c['symbol']} expected move {exp_move:.1f}% < needed {need:.1f}% (round trip {rt:.1f}%)"); continue
                tp = max(need, 0.8 * exp_move)
                if best is None or accel > best[0]:
                    best = (accel, c, pair, ps, f, rt, tp, cf)
            if best:
                accel, c, pair, ps, f, rt, tp, cf = best
                sl = tp * S["sl_ratio"]
                why = (f"scalp: breakout with volume, 5m pace {accel:.1f}x; expected move {cf['exp_move']:.1f}% clears "
                       f"round-trip cost {rt:.1f}% + {S['margin_pct']}%; {chart.describe(cf)}")
                open_pos("scalper", c["symbol"], c["mint"], c["pair_address"], pair, ps, size, why,
                         {"tp_move": round(tp, 2), "sl_move": round(sl, 2),
                          "exit_plan": f"price TP +{tp:.1f}% | SL -{sl:.1f}% | time stop {S['time_stop_min']}m"})
            else:
                notes.append("scalper: none clears costs (" + "; ".join(rej[:2]) + ")" if rej else "scalper: no liquid flow burst")
        else:
            notes.append("scalper: no sleeve room/cash")
    if notes:
        L("No new entry: sleeves: " + " | ".join(notes) + ".")
    st["sleeves"] = sleeve_stats(st, now)
    st["sleeves"]["cap_sol"] = round(cap, 6)
    st["sleeves"]["exposure_sol"] = round(exposure, 6)


def finish(st, msgs, save_curve):
    t = iso()
    st["updated_at"] = t
    lab = read_json(os.path.join(BASE, "data", "lab_state.json"), None)
    if lab:  # strategy-lab shadow sleeves (separate virtual ledgers), shown on the site
        st["lab"] = lab
    try:
        import feeds as _feeds
        st["feeds"] = _feeds.status_for_state()
        # Keep a previously recorded go-live if this runner's feed_status is still empty.
        if (st["feeds"] or {}).get("go_live_unix"):
            st["feed_go_live_at"] = st["feeds"]["go_live_at"]
            st["feed_go_live_unix"] = st["feeds"]["go_live_unix"]
        else:
            st["feed_go_live_at"] = st.get("feed_go_live_at")
            st["feed_go_live_unix"] = st.get("feed_go_live_unix")
            if st.get("feed_go_live_unix") and st.get("feeds"):
                st["feeds"]["go_live_at"] = st.get("feed_go_live_at")
                st["feeds"]["go_live_unix"] = st.get("feed_go_live_unix")
    except Exception:
        st.setdefault("feeds", None)
    st["heartbeat"] = {"t": t, "loop_pid": pid_of("loop.pid"), "guard_pid": pid_of("guard.pid"),
                       "candidates": len(read_json(CANDS, []) or [])}
    if save_curve:
        st["equity_curve"].append({"t": t, "equity": st["equity"]})
        st["equity_curve"] = st["equity_curve"][-1000:]
    lg = st["log"]

    def kind(x):
        if x.startswith("No new entry: sleeves"):
            return "sleeves"
        return "main" if x.startswith("No new entry:") else None
    for m in msgs:
        k = kind(m["msg"])
        if k:  # status lines: keep only the latest of each kind near the tail
            for i in range(len(lg) - 1, max(-1, len(lg) - 6), -1):
                if kind(lg[i]["msg"]) == k:
                    del lg[i]
                    break
        lg.append(m)
    st["log"] = lg[-100:]
    atomic_write_json(STATE, st)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        flog("trader crashed (state not saved): " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
