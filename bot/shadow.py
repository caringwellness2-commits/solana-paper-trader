#!/usr/bin/env python3
"""Strategy-lab SHADOW sleeves (PAPER only). Each sleeve is an independent virtual 0.5 SOL ledger,
separate from the main portfolio, trading one candidate strategy on LIVE public data so we collect
out-of-sample results fast. Same honest cost model as the main portfolio (strategy_lib.buy_fill /
sell_value: slippage max(1,100*usd/liq) cap 100, 1% fee, 0.002 SOL per side). Fills use a fresh
GeckoTerminal price (open positions refreshed when older than 20 s at top priority; entries use a
pool snapshot no older than 60 s); if live data is unavailable the cycle is skipped.
Writes data/lab_state.json; trader.py embeds it into state.json["lab"] for the site. Never pauses."""
import json, math, os, random, sys, time, traceback
from common import BASE, iso, read_json, atomic_write_json, sol_usd, pairs_by_addresses, price_sol_of
from strategy_lib import buy_fill, sell_value
import lab_strategies as L

LAB = os.path.join(BASE, "data", "lab_state.json")
SERIES = os.path.join(BASE, "data", "series.json")
LATEST = os.path.join(BASE, "data", "latest.json")
CHECKED = os.path.join(BASE, "data", "sniper_checked.json")
STATE = os.path.join(BASE, "state.json")
LOG = os.path.join(BASE, "logs", "shadow.log")
START = 0.5
SIZE_FRAC, MAX_OPEN, MIN_POS = 0.30, 3, 0.03
COOLDOWN_S = 15 * 60
PROMOTE_MIN_TRADES = 30
LAB_VERSION = 3  # v3: research exclusions, controls, depth cap, sellability, pre-registered

# Sleeves under live test. "bt" = which backtest picked the exit (see lab/backtest_results.json).
SLEEVES = json.load(open(os.path.join(BASE, "lab_sleeves.json")))


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def research_exclusions(r):
    """Research-driven exclusions (/workspace/research/solana-memecoin-patterns.md #2, #8, #14):
    instant 'bought-whole' graduations (pool within ~5 s of coin creation), serial deployers (>= 3
    launches in 24 h), and wash-trading-prone flow (judged on DISTINCT wallets, not txn counts).
    'Bundled launch' (31+ buyers in the first 10 s) needs per-trade history we can't afford on the
    free budget, so it is recorded as unavailable rather than guessed."""
    if r.get("grad_gap_s") is not None and 0 <= r["grad_gap_s"] < 5:
        return "instant graduation"
    if (r.get("creator_launches_24h") or 0) >= 3:
        return "serial deployer"
    return None


def sniper_rule(name, r):
    """Live-only variants on coins the sniper looked at (pairs <= 30 min old)."""
    if research_exclusions(r):
        return False
    ub, us = r.get("buyers"), r.get("sellers")
    if ub is None or us is None:
        return False  # no distinct-wallet data this cycle: skip, never guess
    tx = ub + us  # distinct wallets in 5 min (wash trades inflate raw txn counts)
    bs = ub / tx if tx else 0
    if name == "snipe_loose":  # no social / RugCheck requirement, just flow + liquidity
        return r["age"] <= 30 and r["liq"] >= 8000 and tx >= 20 and bs >= 0.55 and -10 <= r["chg5"] <= 60
    if name == "snipe_safe_quick":  # sniper's RugCheck safety, no social gate, quick exits
        return (r["age"] <= 30 and r["liq"] >= 10000 and tx >= 25 and bs >= 0.55 and -5 <= r["chg5"] <= 40
                and r.get("rc_danger") is False and r.get("rc_revoked") and (r.get("top10") or 100) < 35
                and (r.get("insiders") or 0) <= 30)
    return False


def new_ledger(s):
    return {"name": s["name"], "desc": s["desc"], "sizing": f"{int(s.get('size_frac', SIZE_FRAC)*100)}% x max {s.get('max_open', MAX_OPEN)}", "exit": s["exit"], "exit_label": L.exit_label(s["exit"]),
            "kind": s["kind"], "cash": START, "equity": START, "positions": [], "recent": [],
            "n": 0, "wins": 0, "sum": 0.0, "sumsq": 0.0, "pnl_sol": 0.0, "peak_eq": START, "max_dd_pct": 0.0,
            "started_at": iso(), "last_entry": {}, "backtest": s.get("backtest")}


def load():
    lab = read_json(LAB, None)
    st = read_json(STATE, {}) or {}
    pub = st.get("lab")
    if pub and (not lab or (pub.get("updated_at") or "") > (lab.get("updated_at") or "")):
        lab = pub  # restore from the published state (survives Actions run hand-offs)
    if not lab or lab.get("version") != LAB_VERSION:
        lab = {"sleeves": {}, "version": LAB_VERSION}  # new lab version: fresh shadow ledgers (main portfolio untouched)
    for s in SLEEVES:
        if s["name"] not in lab["sleeves"]:
            lab["sleeves"][s["name"]] = new_ledger(s)
        else:
            lab["sleeves"][s["name"]].update({"sizing": f"{int(s.get('size_frac', SIZE_FRAC)*100)}% x max {s.get('max_open', MAX_OPEN)}", "desc": s["desc"], "exit": s["exit"], "exit_label": L.exit_label(s["exit"]),
                                              "kind": s["kind"], "backtest": s.get("backtest")})
    lab["sleeves"] = {k: v for k, v in lab["sleeves"].items() if k in {s["name"] for s in SLEEVES}}
    return lab, st


def series_feats(ser, latest, now):
    out = {}
    for m, rows in ser.items():
        if not rows or now - rows[-1][0] > 120:
            continue
        t0 = int(rows[0][0] // 60); t1 = int(rows[-1][0] // 60)
        n = t1 - t0 + 1
        if n < L.MIN_BARS:
            continue
        c = [None] * n; v = [0.0] * n; ob = [False] * n
        for t, p, vpm, lq in rows:
            k = int(t // 60) - t0
            c[k] = p; v[k] = vpm; ob[k] = True
        # need real observations, not forward-filled gaps (e.g. after a run hand-off)
        if sum(ob[-L.MIN_BARS:]) < L.MIN_BARS - 8 or sum(ob[-16:]) < 14:
            continue
        for k in range(1, n):
            if c[k] is None:
                c[k], v[k] = c[k - 1], v[k - 1]
        if c[0] is None:
            continue
        lt = latest.get(m) or {}
        f = L.feats(c, v, n - 1, liq=rows[-1][3], age=lt.get("age"), flow={"bs": lt.get("bs"), "tx5": lt.get("tx5")})
        if f:
            out[m] = (f, lt)
    return out


def stats_of(sl):
    n = sl["n"]
    mean = sl["sum"] / n if n else None
    sd = math.sqrt(max(0.0, (sl["sumsq"] - n * mean * mean) / (n - 1))) if n > 1 else None
    ex10 = ((sl["sum"] - sum(sl.get("top10", []))) / (n - 10)) if n > 12 else None
    p = None
    if sd and n > 2:
        t = mean / (sd / math.sqrt(n)); p = 0.5 * math.erfc(t / math.sqrt(2))
    return {"mean_ex_top10_pct": round(ex10, 2) if ex10 is not None else None, "p_mean_gt0": round(p, 4) if p is not None else None,
            "trades": n, "wins": sl["wins"], "win_rate": round(sl["wins"] / n, 3) if n else None,
            "avg_pnl_pct": round(mean, 2) if mean is not None else None,
            "lcb95_pct": round(mean - 1.96 * sd / math.sqrt(n), 2) if sd else None,
            "total_pnl_sol": round(sl["pnl_sol"], 6), "equity": round(sl["equity"], 6),
            "return_pct": round((sl["equity"] / START - 1) * 100, 1), "max_dd_pct": round(sl["max_dd_pct"], 1),
            "open": len(sl["positions"]),
            "confidence": ("none yet" if n == 0 else "very low (<10 trades)" if n < 10 else
                           "low (<30 trades)" if n < PROMOTE_MIN_TRADES else
                           ("significant: edge > 0" if sd and mean - 1.96 * sd / math.sqrt(n) > 0 else "30+ trades, edge not proven"))}


def main():
    t0 = time.time()
    now = time.time()
    lab, st = load()
    ser = read_json(SERIES, {}) or {}
    latest = (read_json(LATEST, {}) or {}).get("rows") or {}
    feats = series_feats(ser, latest, now)
    chk = read_json(CHECKED, {}) or {}
    fresh_chk = (chk.get("items") or []) if now - (chk.get("t") or 0) < 30 else []
    # 1) candidates per sleeve
    want = {}  # sleeve -> [(mint, pair, why)]
    for s in SLEEVES:
        sl = lab["sleeves"][s["name"]]
        if len(sl["positions"]) >= s.get("max_open", MAX_OPEN):
            continue
        held = {p["mint"] for p in sl["positions"]}
        cands = []
        if s["kind"] == "sniper":
            for r in fresh_chk:
                if r["mint"] not in held and sniper_rule(s["name"], r):
                    cands.append((r["mint"], r["pair"], f"age {r['age']:.1f}m, liq ${r['liq']:,.0f}, 5m {r['buys']}b/{r['sells']}s, 5m {r['chg5']:+.1f}%"))
        elif s["kind"] == "baseline":
            for m, lt in latest.items():
                if m not in held and lt.get("pair") and lt.get("age") is not None and 30 <= lt["age"] < 32 and (lt.get("liq") or 0) >= 10000:
                    cands.append((m, lt["pair"], f"baseline: pool age {lt['age']:.1f} min"))
        elif s["name"] == "control_any":
            if now - max([0] + list(sl["last_entry"].values())) >= 1800:
                pool = [(m, lt) for m, (f, lt) in feats.items() if (f["liq"] or 0) >= 15000 and lt.get("pair")]
                if pool:
                    m, lt = random.Random(int(now // 1800)).choice(sorted(pool, key=lambda x: x[0]))
                    cands.append((m, lt["pair"], "control: random liquid token"))
        else:
            rule = L.ENTRIES[s["entry"]][1]
            for m, (f, lt) in feats.items():
                if m in held or not lt.get("pair"):
                    continue
                try:
                    ok = rule(f)
                except Exception:
                    ok = False
                if ok:
                    cands.append((m, lt["pair"], f"r5 {100*(f['r5'] or 0):+.1f}%, r15 {100*(f['r15'] or 0):+.1f}%, vol x{f['vr']:.1f}, {100*f['dd60']:+.0f}% vs 60m high"))
        cands = [c for c in cands if now - sl["last_entry"].get(c[0], 0) >= COOLDOWN_S]
        if cands:
            want[s["name"]] = cands[:s.get("max_open", MAX_OPEN) - len(sl["positions"])]
    # 2) live GeckoTerminal prices: open positions first (priority 0), then entry candidates (priority 1)
    import gt
    pos_addrs = list(dict.fromkeys([p["pair"] for sl in lab["sleeves"].values() for p in sl["positions"]] + gt.all_open_pools()))
    cand_addrs = list({c[1] for cs in want.values() for c in cs} - set(pos_addrs))
    live, raw = {}, {}
    solusd = None
    if pos_addrs or cand_addrs:
        try:
            solusd = sol_usd()
            if pos_addrs:
                raw.update(pairs_by_addresses(pos_addrs, max_age=25, prio=0, max_calls=2))
        except Exception as e:
            log(f"SKIP cycle: live prices unavailable ({str(e)[:120]})")
            return 0
        if cand_addrs:
            try:
                raw.update(pairs_by_addresses(cand_addrs, max_age=60, prio=1, max_calls=1))
            except Exception as e:
                log(f"entries skipped: candidate prices unavailable ({str(e)[:120]})")
        for p in raw.values():
            ps = price_sol_of(p, solusd)
            if ps:
                live[p["pairAddress"]] = (ps, (p.get("liquidity") or {}).get("usd") or 0)
    msgs = []
    # 3) exits
    for name, sl in lab["sleeves"].items():
        keep = []
        for p in sl["positions"]:
            lv = live.get(p["pair"])
            if not lv:
                keep.append(p); continue
            price, liq = lv
            move = (price / p["entry_price"] - 1) * 100
            p["peak"] = max(p.get("peak", 0.0), move)
            held = (now - p["t_open"]) / 60
            p["last_move"] = round(move, 2)
            p["price_age_s"] = round(now - (raw.get(p["pair"]) or {}).get("fetched_at", now))
            p["value"] = round(sell_value(p["qty"], price, solusd, liq)[0], 6)
            why = L.exit_check(move, p["peak"], held, sl["exit"], liq, p["entry_liq"])
            if not why:
                keep.append(p); continue
            t5 = ((raw.get(p["pair"]) or {}).get("txns") or {}).get("m5") or {}
            if (t5.get("buys", 0) + t5.get("sells", 0)) == 0 and held < sl["exit"]["time"] + 60:
                p["note"] = "exit due but no trades in the pool for 5 min (not sellable now)"
                keep.append(p); continue
            proceeds, sp = sell_value(p["qty"], price, solusd, liq)
            pnl = proceeds - p["cost"]
            pct = pnl / p["cost"] * 100
            sl["cash"] += proceeds
            sl["n"] += 1; sl["wins"] += pnl > 0; sl["sum"] += pct; sl["sumsq"] += pct * pct; sl["pnl_sol"] += pnl
            sl["top10"] = sorted(sl.get("top10", []) + [pct], reverse=True)[:10]
            sl["recent"] = (sl["recent"] + [{"t": iso(), "symbol": p["symbol"], "pnl_pct": round(pct, 2),
                                            "pnl_sol": round(pnl, 6), "held_min": round(held, 1), "reason": why}])[-15:]
            msgs.append(f"{name} SELL {p['symbol']} {pct:+.1f}% ({why})")
        sl["positions"] = keep
    # 4) entries at the fresh live price
    cfg = {s["name"]: s for s in SLEEVES}
    for name, cands in want.items():
        sl = lab["sleeves"][name]
        mo, fr = cfg[name].get("max_open", MAX_OPEN), cfg[name].get("size_frac", SIZE_FRAC)
        for mint, pair, why in cands:
            lv = live.get(pair)
            if not lv or len(sl["positions"]) >= mo:
                continue
            price, liq = lv
            eq = sl["cash"] + sum(p.get("value", p["cost"]) for p in sl["positions"])
            size = min(sl["cash"], max(MIN_POS, eq * fr))
            size = min(size, L.DEPTH_CAP * liq / solusd) if solusd else 0  # fills capped at 2% of pool depth
            if size < MIN_POS or liq <= 0:
                continue
            qty, sp = buy_fill(size, price, solusd, liq)
            sym = next((r.get("symbol") for r in fresh_chk if r["mint"] == mint), None) or (latest.get(mint) or {}).get("symbol") or mint[:6]
            sl["cash"] -= size
            sl["positions"].append({"mint": mint, "pair": pair, "symbol": sym, "t_open": now, "opened_at": iso(),
                                    "entry_price": price, "entry_liq": liq, "qty": qty, "cost": size, "peak": 0.0,
                                    "value": round(sell_value(qty, price, solusd, liq)[0], 6), "why": why})
            sl["last_entry"][mint] = now
            msgs.append(f"{name} BUY {sym} {size:.3f} SOL ({why})")
    # 5) equity, drawdown, prune
    main_st = ((st.get("sleeves") or {}).get("main") or {})
    cfg_by = {s["name"]: s for s in SLEEVES}
    for name, sl in lab["sleeves"].items():
        sl["equity"] = sl["cash"] + sum(p.get("value", p["cost"]) for p in sl["positions"])
        sl["peak_eq"] = max(sl["peak_eq"], sl["equity"])
        sl["max_dd_pct"] = max(sl["max_dd_pct"], (1 - sl["equity"] / sl["peak_eq"]) * 100)
        sl["last_entry"] = {m: t for m, t in sl["last_entry"].items() if now - t < 6 * 3600}
        s = stats_of(sl)
        s["promotion_eligible"] = bool(s["trades"] >= PROMOTE_MIN_TRADES
                                       and s["p_mean_gt0"] is not None and s["p_mean_gt0"] < 0.05 / len(SLEEVES)
                                       and (s["mean_ex_top10_pct"] or -1) > 0
                                       and s["avg_pnl_pct"] > (main_st.get("expectancy_pct") or 0)
                                       and s["win_rate"] >= (main_st.get("win_rate") or 0)
                                       and not cfg_by.get(name, {}).get("control"))
        sl["stats"] = s
    lab["updated_at"] = iso()
    lab["promotion_rule"] = (f"Pre-registered (lab/preregistration.json). Promote to the main portfolio only after >= {PROMOTE_MIN_TRADES} live closed "
                             f"trades with average P&L > 0 after costs at p < 0.05/{len(SLEEVES)} (Bonferroni over all sleeves), "
                             "average still > 0 after dropping the 10 best trades, average P&L and win rate at least main's; "
                             "controls/baselines are never promoted.")
    lab["ledger_start_sol"] = START
    bt = read_json(os.path.join(BASE, "lab", "backtest_results.json"), None)
    if bt:
        rows = []
        for ds, d in bt["datasets"].items():
            for rn, r in d["results"].items():
                if "test" in r:
                    rows.append({"dataset": ds, "rule": rn, "signals": r["events"], "exit": r["best_exit_label"],
                                 "test": {k: r["test"].get(k) for k in ("n", "win_rate", "mean_pct", "median_pct")},
                                 "wf": {k: r["walk_forward_oos"].get(k) for k in ("n", "win_rate", "mean_pct", "lcb95_mean_pct", "max_dd_ledger_pct")},
                                 "ho": {k: (r.get("heldout") or {}).get(k) for k in ("n", "win_rate", "mean_pct", "mean_ex_top10_pct", "p_mean_gt0")},
                                 "sig": r.get("significant_after_correction"),
                                 "hiwin_exit": r["high_winrate_exit"],
                                 "hiwin_test": {k: r["high_winrate_test"].get(k) for k in ("n", "win_rate", "mean_pct", "avg_win_pct", "avg_loss_pct")}})
        lab["backtest"] = {"survivor_bias_note": bt.get("survivor_bias_note"), "label": bt["label"], "generated_utc": bt["generated_utc"], "cost_model": bt["cost_model"],
                           "series": {ds: d["series"] for ds, d in bt["datasets"].items()}, "rows": rows}
    lab["sizing"] = f"Default {int(SIZE_FRAC*100)}% of sleeve equity per trade, max {MAX_OPEN} open, min {MIN_POS} SOL (exceptions shown per sleeve)"
    lab["data_source"] = ("GeckoTerminal (shared 10 req/min budget, calls >= 5.5 s apart; all open positions refreshed together, "
                          "target every ~25 s, slower when GeckoTerminal rate-limits the shared GitHub runner IP; its own cache can add up to ~60 s)")
    try:
        import gt
        lab["gt_budget"] = gt.budget_status()
    except Exception:
        pass
    atomic_write_json(LAB, lab)
    for m in msgs:
        log(m)
    log(f"run {time.time()-t0:.1f}s: tokens with features {len(feats)}, sniper-checked {len(fresh_chk)}, "
        f"candidates {sum(len(c) for c in want.values())}, live prices {len(live)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("shadow crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
