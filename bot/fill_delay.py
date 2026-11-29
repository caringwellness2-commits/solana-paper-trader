#!/usr/bin/env python3
"""Realistic paper-fill delay. Never fill at the decision-instant price.

Default: wait FILL_DELAY_S (2) after decision_time, then fill at the first *real*
price print at or after that moment. Official prints come from Solana
accountSubscribe reserve updates (open positions and pending fills) written to
data/recent_trades.jsonl / trade_cache.json. If that live account feed is up for
the mint, a 10 s window applies: no print => skip the entry, or keep the exit
pending and mark it delayed.

GeckoTerminal snapshots and Jupiter Price v3 are backup only. When the account
feed is down or the mint has no curve/pool subscription, we fill at the first
*later* GeckoTerminal snapshot in which the pool actually traded, and mark the
fill delayed if the wait exceeded 10 s. Jupiter marks are not used as official
fills (they can be several seconds stale). Official fills always go through this
helper. Mark-to-market may use the latest account (preferred), Jupiter, or
snapshot price.
"""
import json, os, time
from common import BASE, iso, read_json

FILL_DELAY_S = float(os.environ.get("FILL_DELAY_S", "2"))
FILL_TIMEOUT_S = float(os.environ.get("FILL_TIMEOUT_S", "10"))
TRADES = os.path.join(BASE, "data", "recent_trades.jsonl")
CACHE = os.path.join(BASE, "data", "trade_cache.json")
JUP_PRICES = os.path.join(BASE, "data", "jup_prices.json")
FEED_STATUS = os.path.join(BASE, "data", "feed_status.json")
LOG = os.path.join(BASE, "logs", "fills.log")
LIVE_SOURCES = ("account", "account_http", "account_reserves", "helius", "solana_account",
                "trade_feed", "pumpdev")  # pumpdev_create is a launch snapshot, not a later print


def log(m):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def go_live_unix():
    return (_load_status().get("go_live_unix"))


def _load_status():
    return read_json(FEED_STATUS, {}) or {}


def feed_era(ts=None):
    go = go_live_unix()
    if not go:
        return "poll"
    return "live_feed" if (ts if ts is not None else time.time()) >= go else "poll"


def data_source_of(fill_source):
    s = (fill_source or "")
    if s in LIVE_SOURCES or s.startswith("account"):
        return "account"
    if s.startswith("jupiter"):
        return "jupiter"
    if s in ("snapshot_after_delay", "snapshot", "geckoterminal"):
        return "geckoterminal"
    if s in ("none", None, ""):
        return "none"
    return s


def trades_for(pair=None, after_ts=None, before_ts=None, mint=None):
    """Official prints (account-reserve updates) with ts in [after_ts, before_ts].

    Matches mint or pair. Jupiter backups are stored on the cache but are not
    written to recent_trades.jsonl and are ignored here.
    """
    after_ts = after_ts or 0
    out, seen = [], set()

    def consider(r):
        if not r or not r.get("price_sol"):
            return
        src = r.get("source") or ""
        if src.startswith("jupiter") or src == "pumpdev_create":
            return  # launch snapshot / backup mark, not a post-decision print
        t = r.get("ts") or r.get("t") or r.get("receipt_ts")
        if t is None:
            return
        if t < after_ts:
            return
        if before_ts is not None and t > before_ts:
            return
        key = (t, r.get("mint"), r.get("price_sol"), r.get("signature") or r.get("slot"))
        if key in seen:
            return
        seen.add(key)
        out.append(r)

    cache = read_json(CACHE, {}) or {}
    for key in (mint, pair):
        if not key:
            continue
        rec = cache.get(key) or {}
        for tr in rec.get("trades") or []:
            consider(tr)
        # latest field only if it looks like a cached trade
        if rec.get("price_sol") and rec.get("ts"):
            consider(rec)
    if os.path.exists(TRADES):
        try:
            with open(TRADES) as f:
                lines = f.readlines()[-4000:]
            for line in lines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if mint and r.get("mint") == mint:
                    consider(r)
                elif pair and r.get("pair") == pair:
                    consider(r)
        except OSError:
            pass
    out.sort(key=lambda x: x.get("ts") or x.get("t") or x.get("receipt_ts"))
    return out


def latest_feed_price(mint, pair=None, max_age_s=15, allow_jupiter=True, allow_snapshot=False):
    """Most recent price from the live account feed (preferred), else Jupiter backup.

    Returns dict or None: {price_sol, ts, source, liq_sol, liq_usd, age_s}.
    """
    cache = read_json(CACHE, {}) or {}
    rec = (cache.get(mint) if mint else None) or (cache.get(pair) if pair else None) or {}
    if allow_jupiter:
        # Jupiter Tokens v2 prices from jupfresh.py: used when the account feed has nothing fresher
        jc = read_json(JUP_PRICES, {}) or {}
        jr = (jc.get(mint) if mint else None) or (jc.get(pair) if pair else None) or {}
        rts = rec.get("ts") or rec.get("receipt_ts") or 0
        if jr.get("price_sol") and (jr.get("ts") or 0) > rts + 5:
            rec = jr
    if not rec or not rec.get("price_sol"):
        return None
    ts = rec.get("ts") or rec.get("receipt_ts")
    if not ts:
        return None
    age = time.time() - ts
    if age > max_age_s:
        return None
    src = rec.get("source") or ""
    if src.startswith("jupiter") and not allow_jupiter:
        return None
    if src in LIVE_SOURCES or src.startswith("account"):
        pass
    elif src.startswith("jupiter"):
        pass
    elif not allow_snapshot:
        return None
    return {"price_sol": rec["price_sol"], "ts": ts, "source": src or "account",
            "liq_sol": rec.get("liq_sol"), "liq_usd": rec.get("liq_usd"),
            "mcap_sol": rec.get("mcap_sol"), "age_s": round(age, 2)}


def mint_has_live_feed(mint, pair=None):
    """True if the account websocket is up and this mint is on it (or a very fresh account print exists)."""
    st = _load_status()
    acc = st.get("accounts") or {}
    if not acc.get("up"):
        return False
    if acc.get("quota_throttled"):
        return False
    watched = acc.get("watched_mints") or acc.get("subscribed") or []
    if mint and mint in watched:
        return True
    # subscribed may be pubkeys, not mints — also accept a fresh account print
    fp = latest_feed_price(mint, pair, max_age_s=30, allow_jupiter=False)
    return bool(fp)


def pool_traded(pair_obj):
    tx = ((pair_obj or {}).get("txns") or {}).get("m5") or {}
    return (tx.get("buys", 0) + tx.get("sells", 0)) > 0


def resolve(pending, now, live_pair, price_sol, fetched_at=None):
    """Decide whether a pending fill can land.

    pending: {side, decision_t, pair, mint?, delay_s?, ...}
    Returns:
      ('fill', price_sol, fill_ts, delay_s, source, delayed_flag)
      ('wait', reason)
      ('skip', reason)   # entries only; exits are never skipped, they wait
    """
    delay = float(pending.get("delay_s") or FILL_DELAY_S)
    decision = pending["decision_t"]
    ready = decision + delay
    side = pending.get("side")
    pair = pending.get("pair") or pending.get("pair_address")
    mint = pending.get("mint")
    if now < ready:
        return ("wait", f"landing delay {delay}s, {ready - now:.1f}s left")
    hits = trades_for(pair, after_ts=ready, before_ts=now, mint=mint)
    if hits:
        t = hits[0]
        ts = t.get("ts") or t.get("t") or t.get("receipt_ts")
        src = t.get("source") or "account"
        return ("fill", t["price_sol"], ts, ts - decision, src, (ts - decision) > FILL_TIMEOUT_S)
    live = mint_has_live_feed(mint, pair)
    # backup snapshot only when this mint is not on the live account feed
    fat = fetched_at if fetched_at is not None else (live_pair or {}).get("fetched_at")
    if (not live) and price_sol and fat and fat >= ready and pool_traded(live_pair):
        delayed = (fat - decision) > FILL_TIMEOUT_S
        return ("fill", price_sol, fat, fat - decision, "snapshot_after_delay", delayed)
    waited = now - decision
    if side == "buy":
        # Live account feed for this mint: skip after 10 s with no print.
        if live and waited >= FILL_TIMEOUT_S:
            return ("skip", f"no account-reserve print within {waited:.0f}s of decision (live feed timeout)")
        # Snapshot-only path: give the next poll a chance a bit past 10 s
        # (otherwise almost every entry would skip). Hard-skip after 60 s.
        if waited >= 60:
            return ("skip", f"no trade observed within {waited:.0f}s of decision (timeout)")
        if fat and fat >= ready and live_pair and not pool_traded(live_pair):
            return ("skip", "no trade in the pool after the landing delay (unsellable / no print)")
        return ("wait", "waiting for a post-delay account print or snapshot")
    if side == "sell":
        return ("wait", "exit delayed: no post-delay account print or snapshot yet")
    return ("wait", "waiting for a post-delay account print or snapshot")


def new_pending(side, pair, decision_t=None, **extra):
    row = {"side": side, "pair": pair, "decision_t": decision_t or time.time(),
           "delay_s": FILL_DELAY_S, "queued_at": iso()}
    row.update(extra)
    return row


def _unix(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            if v.isdigit() or (v.replace(".", "", 1).isdigit()):
                return float(v)
            s = v.replace("Z", "+00:00")
            import datetime
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def feeds_up_now():
    """Snapshot of which live feeds are connected right now."""
    try:
        import feeds as _feeds
        if hasattr(_feeds, "feeds_up_now"):
            return _feeds.feeds_up_now()
    except Exception:
        pass
    st = _load_status() or {}
    return {
        "pumpdev": bool((st.get("pumpdev") or {}).get("up")),
        "portal": bool((st.get("portal") or {}).get("up")),
        "accounts": bool((st.get("accounts") or {}).get("up")),
        "jupiter": bool((st.get("jupiter") or {}).get("ok")),
        "at": iso(),
    }


def _infer_on_curve(pair=None, mint=None, fill_source=None):
    pair = pair or {}
    d = (pair.get("dexId") or pair.get("dex") or "").lower().replace("_", "-")
    if d in ("pump-fun", "pumpfun", "pump.fun"):
        return True
    if d in ("pumpswap", "pump-swap"):
        return False
    mint = mint or pair.get("mint")
    if not mint:
        return False
    try:
        accs = read_json(os.path.join(BASE, "data", "feed_accounts.json"), {}) or {}
        acc = accs.get(mint) or {}
        if acc.get("pool") or acc.get("base_vault") or acc.get("quote_vault"):
            return False
        if acc.get("bonding_curve") and not acc.get("complete"):
            return True
    except Exception:
        pass
    return False


def _fee_fields(row, pair=None, solusd=None, mint=None):
    """market_cap_sol, fee_rate, pool_type. Non-canonical pools are 1.25%."""
    try:
        from strategy_lib import fee_info, mcap_sol_of
    except Exception:
        return
    mint = mint or row.get("mint")
    mcap = row.get("market_cap_sol")
    if mcap is None:
        fp_mcap = None
        try:
            fp = latest_feed_price(mint, row.get("pair"), max_age_s=60, allow_jupiter=True, allow_snapshot=True)
            if fp:
                fp_mcap = fp.get("mcap_sol")
        except Exception:
            fp_mcap = None
        mcap = fp_mcap
        if mcap is None:
            mcap = mcap_sol_of(pair or {}, solusd)
    on_curve = _infer_on_curve(pair, mint, row.get("fill_source"))
    if row.get("pool_type") == "bonding_curve":
        on_curve = True
    info = fee_info(pair=pair, solusd=solusd, dex=(row.get("dex") or row.get("dexId")),
                    mcap_sol=mcap, on_curve=on_curve)
    if row.get("fee") is not None and row.get("fee_rate") is None:
        info["fee_rate"] = row.get("fee")
    row.setdefault("market_cap_sol", info.get("market_cap_sol"))
    row.setdefault("fee_rate", info.get("fee_rate") if row.get("fee") is None else row.get("fee"))
    row.setdefault("pool_type", info.get("pool_type"))
    if row.get("fees") is None:
        row["fees"] = row.get("fee_rate") or row.get("fee")


def _timing_breakdown(row, pend, pos, decision_t, fill_t):
    created = _unix(row.get("created_at") or pend.get("created_at") or pos.get("created_at")
                    or pend.get("launch_time") or pos.get("launch_time"))
    detected = _unix(row.get("signal_time") or pend.get("signal_time") or pos.get("signal_time")
                     or pend.get("detected") or pos.get("detected") or pend.get("receipt_ts"))
    decision = _unix(decision_t)
    fill = _unix(fill_t)
    if created is not None and detected is not None:
        row.setdefault("detection_s", round(detected - created, 3))
    if detected is not None and decision is not None:
        row.setdefault("gate_wait_s", round(decision - detected, 3))
    if decision is not None and fill is not None and row.get("fill_delay_s") is None:
        row["fill_delay_s"] = round(fill - decision, 3)
    # launch-to-fill is the entry path (detection + gate wait + entry fill delay)
    entry_delay = pos.get("fill_delay_s") if pos.get("fill_delay_s") is not None else (
        row.get("fill_delay_s") if row.get("side") != "sell" else None)
    if row.get("entry_fill_delay_s") is None and entry_delay is not None and row.get("side") == "sell":
        row["entry_fill_delay_s"] = entry_delay
    if created is not None and fill is not None and row.get("side") != "sell":
        row.setdefault("launch_to_fill_s", round(fill - created, 3))
    elif created is not None and pos.get("fill_time") is not None:
        ft = _unix(pos.get("fill_time"))
        if ft is not None:
            row.setdefault("launch_to_fill_s", round(ft - created, 3))
    elif row.get("detection_s") is not None and row.get("gate_wait_s") is not None:
        delay = row.get("entry_fill_delay_s") if row.get("side") == "sell" else row.get("fill_delay_s")
        if delay is not None:
            row.setdefault("launch_to_fill_s", round(row["detection_s"] + row["gate_wait_s"] + float(delay), 3))


def stamp(row, pend=None, pos=None, fill_ts=None, fill_source=None, now=None, pair=None, solusd=None):
    """Add timing, prices, fee fields, feed_era, data_source and feeds_up onto a fill or trade."""
    now = now if now is not None else time.time()
    pend = pend or {}
    pos = pos or {}
    src = fill_source or row.get("fill_source") or pend.get("fill_source")
    decision_t = pend.get("decision_t") or pos.get("decision_t") or row.get("decision_t")
    fill_t = fill_ts or row.get("fill_time") or row.get("fill_t")
    era_t = fill_t or decision_t or now
    row.setdefault("signal_time", pend.get("signal_time") or pos.get("signal_time") or pend.get("queued_at"))
    row.setdefault("created_at", pend.get("created_at") or pos.get("created_at") or pend.get("launch_time") or pos.get("launch_time"))
    row.setdefault("decision_time", iso() if False else _iso_ts(decision_t))
    row.setdefault("fill_time", _iso_ts(fill_t))
    if row.get("entry_price") is None:
        row["entry_price"] = row.get("entry_price_sol") or pos.get("entry_price_sol") or pos.get("entry_price") or pend.get("entry_price")
    if row.get("exit_price") is None and (row.get("side") == "sell" or row.get("exit_price_sol") is not None):
        row["exit_price"] = row.get("exit_price_sol") or row.get("price_sol")
    row.setdefault("stop_level", pend.get("stop_level") or pos.get("stop_level"))
    row.setdefault("exit_reason", row.get("reason") or row.get("sell_reason") or pend.get("why"))
    row.setdefault("fees", row.get("fee") if row.get("fees") is None else row.get("fees"))
    row["feed_era"] = feed_era(era_t)
    row["data_source"] = data_source_of(src)
    _fee_fields(row, pair=pair, solusd=solusd, mint=row.get("mint") or pend.get("mint") or pos.get("mint"))
    _timing_breakdown(row, pend, pos, decision_t, fill_t)
    up = feeds_up_now()
    if row.get("feeds_up") is None:
        row["feeds_up"] = up
    # entry vs exit snapshots
    entry_up = pos.get("feeds_up") or pos.get("feeds_up_entry") or pend.get("feeds_up")
    if entry_up and row.get("feeds_up_entry") is None:
        row["feeds_up_entry"] = entry_up
    if row.get("side") == "sell" or row.get("closed_at") or row.get("exit_price") is not None:
        row.setdefault("feeds_up_exit", row.get("feeds_up") or up)
        if row.get("feeds_up_entry") is None and entry_up:
            row["feeds_up_entry"] = entry_up
    elif row.get("feeds_up_entry") is None:
        row["feeds_up_entry"] = row.get("feeds_up") or up
    # copy entry fee context onto an exit record for the auditor
    if pos and (row.get("side") == "sell" or row.get("closed_at")):
        if row.get("entry_market_cap_sol") is None:
            row["entry_market_cap_sol"] = pos.get("market_cap_sol")
        if row.get("entry_fee_rate") is None:
            row["entry_fee_rate"] = pos.get("fee_rate") if pos.get("fee_rate") is not None else pos.get("fee")
        if row.get("entry_pool_type") is None:
            row["entry_pool_type"] = pos.get("pool_type")
    return row


def _iso_ts(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        return ts
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))
    except Exception:
        return None


FILL_LOG = os.path.join(BASE, "data", "fill_log.jsonl")


def log_fill(row, pair=None, solusd=None, pend=None, pos=None, fill_ts=None, fill_source=None, now=None):
    """Append one official fill (buy or sell) with liquidity, price age, sell result, era, fees."""
    os.makedirs(os.path.dirname(FILL_LOG), exist_ok=True)
    row = stamp(dict(row), pend=pend, pos=pos, fill_ts=fill_ts,
                fill_source=fill_source or (row or {}).get("fill_source"),
                now=now, pair=pair, solusd=solusd)
    row.setdefault("t", iso())
    with open(FILL_LOG, "a") as f:
        f.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
    side = row.get("side")
    res = row.get("sell_result")
    log(f"FILL {side} {row.get('sleeve','')} {row.get('symbol') or (row.get('mint') or '')[:6]} "
        f"liq=${row.get('liq_usd') or 0:,.0f} price_age={row.get('price_age_s')}s "
        f"delay={row.get('fill_delay_s')}s src={row.get('fill_source')} era={row.get('feed_era')} "
        f"data={row.get('data_source')} fee={row.get('fee_rate')} pool={row.get('pool_type')} "
        f"mcap_sol={row.get('market_cap_sol')}"
        + (f" sell={res} ({row.get('sell_reason')})" if side == "sell" else ""))


def price_age_s(pair, now=None, feed=None):
    now = now if now is not None else time.time()
    if feed and feed.get("ts"):
        return round(now - feed["ts"], 1)
    fat = (pair or {}).get("fetched_at")
    if not fat:
        return None
    return round(now - fat, 1)
