#!/usr/bin/env python3
"""Realistic paper-fill delay. Never fill at the decision-instant price.

Default: wait FILL_DELAY_S (2) after decision_time, then fill at the first *real trade*
price at or after that moment. If a live trade feed is present, a 10 s window applies:
no trade => skip the entry, or keep the exit pending and mark it delayed.

PumpPortal / PumpDev are NOT used (user has not approved that live feed). When only
periodic GeckoTerminal snapshots are available, we fill at the first *later* snapshot
in which the pool actually traded, and mark the fill delayed if the wait exceeded 10 s.
Mark-to-market may still use the latest snapshot; official fills always go through this
helper.
"""
import json, os, time
from common import BASE, iso, read_json

FILL_DELAY_S = float(os.environ.get("FILL_DELAY_S", "2"))
FILL_TIMEOUT_S = float(os.environ.get("FILL_TIMEOUT_S", "10"))
TRADES = os.path.join(BASE, "data", "recent_trades.jsonl")  # optional future feed (not PumpPortal)
LOG = os.path.join(BASE, "logs", "fills.log")


def log(m):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def trades_for(pair, after_ts, before_ts=None):
    """Trades from the optional on-disk feed with ts in [after_ts, before_ts]."""
    if not os.path.exists(TRADES):
        return []
    out = []
    try:
        with open(TRADES) as f:
            # last ~2000 lines is enough for a 10-60 s window
            lines = f.readlines()[-2000:]
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("pair") != pair:
                continue
            t = r.get("ts") or r.get("t")
            if t is None:
                continue
            if t < after_ts:
                continue
            if before_ts is not None and t > before_ts:
                continue
            if r.get("price_sol"):
                out.append(r)
    except OSError:
        return []
    out.sort(key=lambda x: x.get("ts") or x.get("t"))
    return out


def pool_traded(pair_obj):
    tx = ((pair_obj or {}).get("txns") or {}).get("m5") or {}
    return (tx.get("buys", 0) + tx.get("sells", 0)) > 0


def resolve(pending, now, live_pair, price_sol, fetched_at=None):
    """Decide whether a pending fill can land.

    pending: {side, decision_t, pair, delay_s?, ...}
    Returns:
      ('fill', price_sol, fill_ts, delay_s, source, delayed_flag)
      ('wait', reason)
      ('skip', reason)   # entries only; exits are never skipped, they wait
    """
    delay = float(pending.get("delay_s") or FILL_DELAY_S)
    decision = pending["decision_t"]
    ready = decision + delay
    side = pending.get("side")
    pair = pending.get("pair")
    if now < ready:
        return ("wait", f"landing delay {delay}s, {ready - now:.1f}s left")
    # 1) real trades from the optional feed
    hits = trades_for(pair, after_ts=ready, before_ts=now)
    if hits:
        t = hits[0]
        ts = t.get("ts") or t.get("t")
        return ("fill", t["price_sol"], ts, ts - decision, "trade_feed", (ts - decision) > FILL_TIMEOUT_S)
    # 2) a later live snapshot in which the pool traded, fetched after 'ready'
    fat = fetched_at if fetched_at is not None else (live_pair or {}).get("fetched_at")
    if price_sol and fat and fat >= ready and pool_traded(live_pair):
        delayed = (fat - decision) > FILL_TIMEOUT_S
        return ("fill", price_sol, fat, fat - decision, "snapshot_after_delay", delayed)
    waited = now - decision
    if side == "buy" and waited >= FILL_TIMEOUT_S and not hits:
        # With only a slow snapshot feed, give the next poll a chance a bit past 10 s
        # (otherwise almost every entry would skip). Hard-skip after 60 s with no trade.
        if waited >= 60:
            return ("skip", f"no trade observed within {waited:.0f}s of decision (timeout)")
        if fat and fat >= ready and live_pair and not pool_traded(live_pair):
            return ("skip", "no trade in the pool after the landing delay (unsellable / no print)")
        return ("wait", "waiting for a post-delay trade or snapshot")
    if side == "sell":
        return ("wait", "exit delayed: no post-delay trade yet")
    return ("wait", "waiting for a post-delay trade or snapshot")


def new_pending(side, pair, decision_t=None, **extra):
    row = {"side": side, "pair": pair, "decision_t": decision_t or time.time(),
           "delay_s": FILL_DELAY_S, "queued_at": iso()}
    row.update(extra)
    return row



FILL_LOG = os.path.join(BASE, "data", "fill_log.jsonl")


def log_fill(row):
    """Append one official fill (buy or sell) with liquidity, price age, and sell result."""
    os.makedirs(os.path.dirname(FILL_LOG), exist_ok=True)
    row = dict(row)
    row.setdefault("t", iso())
    with open(FILL_LOG, "a") as f:
        f.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
    side = row.get("side")
    res = row.get("sell_result")
    log(f"FILL {side} {row.get('sleeve','')} {row.get('symbol') or row.get('mint','')[:6]} "
        f"liq=${row.get('liq_usd') or 0:,.0f} price_age={row.get('price_age_s')}s "
        f"delay={row.get('fill_delay_s')}s src={row.get('fill_source')}"
        + (f" sell={res} ({row.get('sell_reason')})" if side == "sell" else ""))


def price_age_s(pair, now=None):
    now = now if now is not None else time.time()
    fat = (pair or {}).get("fetched_at")
    if not fat:
        return None
    return round(now - fat, 1)
