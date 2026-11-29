#!/usr/bin/env python3
"""Build live_signals.json from state.json: open entries, pending entries and exit signals
for the sleeves an external executor follows. Read-only on state; PAPER signals only."""
import json, os, time

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state.json")
OUT = os.path.join(BASE, "live_signals.json")
SLEEVES = ("baseline_age30", "dip_deep_bounce")
RECENT_EXITS = 10


def _iso(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        return ts
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))
    except Exception:
        return None


def _params(ex):
    ex = ex or {}
    return {"tp_pct": ex.get("tp"), "sl_pct": ex.get("sl"), "time_stop_min": ex.get("time"),
            "trail": ex.get("trail"), "liq_emergency_usd": ex.get("liq_emergency")}


def _exit_check(p, prm, now):
    move = p.get("last_move")
    held = (now - p["t_open"]) / 60 if p.get("t_open") else None
    if move is not None and prm.get("tp_pct") is not None and move >= prm["tp_pct"]:
        return True, f"take-profit {move:+.1f}% >= {prm['tp_pct']}%"
    if move is not None and prm.get("sl_pct") is not None and move <= prm["sl_pct"]:
        return True, f"stop-loss {move:+.1f}% <= {prm['sl_pct']}%"
    if held is not None and prm.get("time_stop_min") and held >= prm["time_stop_min"]:
        return True, f"time stop {held:.0f} min >= {prm['time_stop_min']} min"
    return False, None


def build(st, now=None):
    now = now or time.time()
    lab = (st or {}).get("lab") or {}
    sleeves = lab.get("sleeves") or {}
    out = {"generated_at": _iso(now), "state_updated_at": (st or {}).get("updated_at"),
           "note": "PAPER-trading signals from the strategy lab. Prices are SOL per token. "
                   "Not financial advice; backtest edges for these sleeves are not significant.",
           "sleeves": {}, "open": [], "pending_entries": [], "exit_signals": [], "recent_exits": []}
    for name in SLEEVES:
        sl = sleeves.get(name)
        if not sl:
            out["sleeves"][name] = {"present": False}
            continue
        prm = _params(sl.get("exit"))
        out["sleeves"][name] = {"present": True, "retired": bool(sl.get("retired")),
                                "control": bool(sl.get("control")), "params": prm,
                                "exit_label": sl.get("exit_label"),
                                "equity_sol": sl.get("equity"), "closed_trades": sl.get("n")}
        pend_sells = {}
        for pd in sl.get("pending") or []:
            if pd.get("side") == "sell":
                pend_sells[pd.get("mint")] = pd
            elif pd.get("side") == "buy":
                out["pending_entries"].append({
                    "mint": pd.get("mint"), "sleeve": name, "symbol": pd.get("symbol"),
                    "pair": pd.get("pair"), "signal_time": pd.get("signal_time") or pd.get("queued_at"),
                    "decision_time": _iso(pd.get("decision_t")), "why": pd.get("why"), "params": prm})
        for p in sl.get("positions") or []:
            flag, reason = _exit_check(p, prm, now)
            ps = pend_sells.get(p.get("mint"))
            if ps:
                flag, reason = True, ps.get("why") or reason or "exit queued"
            row = {"mint": p.get("mint"), "sleeve": name, "symbol": p.get("symbol"), "pair": p.get("pair"),
                   "signal_time": p.get("signal_time"), "entry_time": p.get("opened_at"),
                   "entry_price_sol": p.get("entry_price"), "last_move_pct": p.get("last_move"),
                   "peak_move_pct": p.get("peak"), "params": prm,
                   "stop_price_sol": (p["entry_price"] * (1 + prm["sl_pct"] / 100)
                                      if p.get("entry_price") and prm.get("sl_pct") is not None else None),
                   "tp_price_sol": (p["entry_price"] * (1 + prm["tp_pct"] / 100)
                                    if p.get("entry_price") and prm.get("tp_pct") is not None else None),
                   "time_stop_at": (_iso(p["t_open"] + prm["time_stop_min"] * 60)
                                    if p.get("t_open") and prm.get("time_stop_min") else None),
                   "exit_signal": bool(flag), "exit_reason": reason,
                   "feed_era": p.get("feed_era"), "pool_type": p.get("pool_type")}
            out["open"].append(row)
            if flag:
                out["exit_signals"].append({"mint": row["mint"], "sleeve": name, "symbol": row["symbol"],
                                            "reason": reason, "at": _iso(now)})
        for r in (sl.get("recent") or [])[-RECENT_EXITS:]:
            out["recent_exits"].append({"mint": r.get("unique_mint") or r.get("mint"), "sleeve": name,
                                        "symbol": r.get("symbol"), "exit_time": r.get("t"),
                                        "entry_price_sol": r.get("entry_price"),
                                        "exit_price_sol": r.get("exit_price"),
                                        "pnl_pct": r.get("pnl_pct"), "reason": r.get("reason")})
    out["recent_exits"].sort(key=lambda r: r.get("exit_time") or "")
    out["recent_exits"] = out["recent_exits"][-RECENT_EXITS:]
    return out


def write(st=None):
    if st is None:
        with open(STATE) as f:
            st = json.load(f)
    data = json.dumps(build(st), indent=1, default=str).encode()
    with open(OUT + ".tmp", "wb") as f:
        f.write(data)
    os.replace(OUT + ".tmp", OUT)
    return data


if __name__ == "__main__":
    print(write().decode()[:2000])
