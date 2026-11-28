#!/usr/bin/env python3
"""Tuner: honest walk-forward replay of RECORDED live snapshots (data/*.jsonl) with the full
cost model and the exact strategy_lib rules. No lookahead: at each snapshot time the simulated
trader only sees that snapshot; exits are evaluated on later snapshots. Writes strategy.json.

Method: timeline split 70% train / 30% test. For every combo in the small TUNABLE_GRID, replay
both halves. Pick the combo with the best lower confidence bound (mean - 1 standard error) of
net return per trade on TRAIN (needs >= 30 train trades). Adopt it only if it also has >= 10
TEST trades and its TEST expectancy is not worse than the research defaults' TEST expectancy.
Otherwise keep defaults. Evidence for both is written to strategy.json. PAPER project only."""
import glob, json, math, os, sys, time, itertools, traceback
from collections import defaultdict
from common import BASE, iso, atomic_write_json
import strategy_lib as SL

DATA = os.path.join(BASE, "data")
LOG = os.path.join(BASE, "logs", "tuner.log")
NOTIONAL = 0.125   # SOL per simulated trade (~25% of the current equity)
MIN_TRAIN, MIN_TEST = 30, 10
DAYS = 3


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def load():
    rows = []
    import gzip
    files = sorted(glob.glob(os.path.join(DATA, "snapshots-*.jsonl*")))
    cutoff = time.time() - DAYS * 86400
    for fn in files:
        if os.path.getmtime(fn) < cutoff:
            continue
        with (gzip.open(fn, "rt") if fn.endswith(".gz") else open(fn)) as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    by_t = defaultdict(list)
    for r in rows:
        by_t[r["t"]].append(r)
    return [(t, by_t[t]) for t in sorted(by_t)], len(rows)


def safe(r, p):
    rc = r.get("rc")
    if not rc or rc.get("danger") or rc.get("rugged") or not rc.get("mint_revoked") or not rc.get("freeze_revoked"):
        return False
    t10 = rc.get("top10_ex_lp_pct")
    return (t10 is not None and t10 < p["top10_max_pct"] and p["age_min_minutes"] <= r["age_min"] <= p["age_max_minutes"]
            and r["liq"] >= p["liquidity_min_usd"] and r["vol_h1"] >= p["volume_1h_min_usd"])


def tmin(t):
    return time.mktime(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ")) / 60


def replay(timeline, p):
    """Walk-forward: at each snapshot time only data up to that time is used. Chart features are
    built from the per-token series of snapshots seen so far (same chart.features as live).
    Social checks cannot be replayed (not in older snapshots) and are skipped in backtests."""
    import chart
    open_pos, cool, trades = {}, {}, []
    series = defaultdict(lambda: ([], []))
    for t, snaps in timeline:
        now = tmin(t)
        cur = {r["mint"]: r for r in snaps}
        for r in snaps:
            cs, vs = series[r["mint"]]
            cs.append(r["price_sol"]); vs.append(r["vol_m5"] / 5)
            if len(cs) > 90:
                del cs[0]; del vs[0]
        for m in list(open_pos):
            pos = open_pos[m]
            r = cur.get(m)
            if not r:
                continue
            val, _ = SL.sell_value(pos["qty"], r["price_sol"], r["sol_usd"], r["liq"])
            move = (r["price_sol"] / pos["entry"] - 1) * 100
            pos["peak_move_pct"] = max(pos["peak_move_pct"], move)
            pos["last_val"] = val
            d = SL.exit_decision(pos, move, r["liq"], now - pos["t0"], p)
            if d and d[0] == "partial":
                frac = d[1]
                proceeds, _ = SL.sell_value(pos["qty"] * frac, r["price_sol"], r["sol_usd"], r["liq"])
                pos["realized"] += proceeds
                pos["qty"] *= (1 - frac)
                pos["tp1_done"] = True
            elif d:
                pos["realized"] += val
                trades.append(pos["realized"] / pos["cost0"] - 1)
                del open_pos[m]
                cool[m] = now
        if len(open_pos) < p["max_open"]:
            sig = []
            for r in snaps:
                m = r["mint"]
                if m in open_pos or now - cool.get(m, -1e9) < p["cooldown_min"] or not safe(r, p):
                    continue
                ok, _, rank = SL.entry_signal(r, p)
                if not ok:
                    continue
                if p.get("require_chart"):
                    cs, vs = series[m]
                    f = chart.features(cs, vs)
                    if not (f and f["trend_ok"]):
                        continue
                sig.append((rank, r))
            sig.sort(key=lambda x: -x[0])
            for rank, r in sig[: p["max_open"] - len(open_pos)]:
                qty, _ = SL.buy_fill(NOTIONAL, r["price_sol"], r["sol_usd"], r["liq"])
                val, _ = SL.sell_value(qty, r["price_sol"], r["sol_usd"], r["liq"])
                open_pos[r["mint"]] = {"qty": qty, "cost0": NOTIONAL, "t0": now, "entry": r["price_sol"],
                                       "peak_move_pct": 0.0, "tp1_done": False, "entry_liquidity_usd": r["liq"],
                                       "realized": 0.0, "last_val": val}
    for pos in open_pos.values():  # mark-to-market at last seen value, net of exit costs
        trades.append((pos["realized"] + pos["last_val"]) / pos["cost0"] - 1)
    return stats(trades)


V1_ENTRY = {"age_min_minutes": 120, "liquidity_min_usd": 40000, "volume_1h_min_usd": 30000, "accel_min": 1.5,
            "buy_ratio_min": 0.58, "chg_5m_min": 1.0, "chg_5m_max": 15.0, "chg_1h_min": -10.0,
            "require_chart": False, "stop_move": -10.0, "tp1_move": 42.0, "trail_activate_move": 32.0,
            "trail": 0.15, "time_stop_min": 45, "time_band": 3.0}
# v1 used net-of-cost exits (-15% net SL ~ -10% price at its size, +35% net TP ~ +42% price);
# V1_ENTRY approximates it on the price scale for an apples-to-apples backtest comparison.


def stats(tr):
    n = len(tr)
    if not n:
        return {"trades": 0, "win_rate": None, "expectancy_pct": None, "lcb_pct": None, "total_pct_of_notional": 0}
    mean = sum(tr) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in tr) / (n - 1)) if n > 1 else 0
    se = sd / math.sqrt(n) if n > 1 else abs(mean)
    return {"trades": n, "win_rate": round(sum(1 for x in tr if x > 0) / n, 3),
            "expectancy_pct": round(100 * mean, 2), "lcb_pct": round(100 * (mean - se), 2),
            "total_pct_of_notional": round(100 * sum(tr), 1),
            "median_pct": round(100 * sorted(tr)[n // 2], 2)}


def main():
    t0 = time.time()
    timeline, nrows = load()
    out = {"updated_at": iso(), "name": SL.NAME, "adopted": False, "params": {},
           "data": {"snapshots": nrows, "timesteps": len(timeline),
                    "from": timeline[0][0] if timeline else None, "to": timeline[-1][0] if timeline else None},
           "notional_sol": NOTIONAL, "method": "walk-forward 70/30, pick by train LCB, adopt if test >= defaults"}
    if len(timeline) < 60:
        out["note"] = f"only {len(timeline)} timesteps recorded; need >= 60 before tuning. Using research defaults."
        atomic_write_json(os.path.join(BASE, "strategy.json"), out)
        log(out["note"]); return 0
    cut = int(len(timeline) * 0.7)
    train, test = timeline[:cut], timeline[cut:]
    base = dict(SL.DEFAULTS)
    d_train, d_test = replay(train, base), replay(test, base)
    out["defaults_evidence"] = {"train": d_train, "test": d_test}
    v1 = dict(base); v1.update(V1_ENTRY)
    no_chart = dict(base); no_chart["require_chart"] = False
    out["backtest_compare_full_period"] = {
        "label": "BACKTEST on recorded real snapshots (not live results); social filter not replayable",
        "v1_flow_survivor_approx": replay(timeline, v1),
        "v2_flow_structure": replay(timeline, base),
        "v2_without_chart_filter": replay(timeline, no_chart)}
    keys = list(SL.TUNABLE_GRID)
    best = None
    for combo in itertools.product(*[SL.TUNABLE_GRID[k] for k in keys]):
        p = dict(base); p.update(dict(zip(keys, combo)))
        s = replay(train, p)
        if s["trades"] >= MIN_TRAIN and (best is None or s["lcb_pct"] > best[1]["lcb_pct"]):
            best = (dict(zip(keys, combo)), s)
    if best is None:
        out["note"] = (f"no combo reached {MIN_TRAIN} simulated train trades yet "
                       f"(defaults: train {d_train['trades']}, test {d_test['trades']}). Using research defaults.")
    else:
        p = dict(base); p.update(best[0])
        bt = replay(test, p)
        out["best_evidence"] = {"params": best[0], "train": best[1], "test": bt}
        dexp = d_test["expectancy_pct"] if d_test["trades"] else -1e9
        if bt["trades"] >= MIN_TEST and bt["expectancy_pct"] is not None and bt["expectancy_pct"] >= dexp:
            out["adopted"], out["params"] = True, best[0]
            out["note"] = (f"adopted: train {best[1]['trades']} trades LCB {best[1]['lcb_pct']}%, "
                           f"test {bt['trades']} trades expectancy {bt['expectancy_pct']}% (defaults {d_test['expectancy_pct']}%)")
        else:
            out["note"] = "best train combo did not hold up out-of-sample; keeping research defaults"
    # separate judgement of each strategy sleeve from the REAL paper trades in state.json
    try:
        st = json.load(open(os.path.join(BASE, "state.json")))
        rev = {}
        for name in ("main", "sniper", "scalper"):
            r = [c["pnl_pct"] / 100 for c in st.get("closed_trades", []) if c.get("strategy", "main") == name]
            rev[name] = stats(r)
            if rev[name]["trades"] >= 30 and rev[name]["expectancy_pct"] < 0 and (rev[name]["lcb_pct"] or 0) < 0:
                rev[name]["verdict"] = "negative expectancy (warning only; sleeves never pause per user)"
        out["sleeves_review"] = rev
    except Exception as e:
        out["sleeves_review"] = {"error": str(e)[:100]}
    out["runtime_s"] = round(time.time() - t0, 1)
    atomic_write_json(os.path.join(BASE, "strategy.json"), out)
    log(f"{out['note']} | data {nrows} snapshots / {len(timeline)} timesteps | {out['runtime_s']}s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("tuner crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
