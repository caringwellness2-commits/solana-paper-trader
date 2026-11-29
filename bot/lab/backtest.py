#!/usr/bin/env python3
"""Strategy-lab backtester. REAL data only:
  SNAP  = our own recorded live snapshots (data/snapshots-*; source field "src"), with liquidity + txn flow
  OHLCV = GeckoTerminal 1-minute candles pulled by lab/fetch_history.py (price + volume only;
          liquidity = our recorded median for that pool if we recorded it, else the pool's current
          reserve - an approximation, labelled)
Honest costs: slippage max(1, 100*trade_usd/liq) capped 100, official pump.fun fee
(1.25% on the bonding curve; canonical PumpSwap tiers by SOL market cap; 1.25% when
market cap is unknown or the pool is non-canonical) plus 0.002 SOL network per side,
position 0.15 SOL (30% of a 0.5 SOL shadow ledger). Exits fill at the CLOSE of the bar where they
trigger, except take-profits, which are capped AT the TP level (no windfall from 1-minute spikes). No lookahead: features use bars <= entry bar; the
entry fills at that bar's close. Strict time splits: 70/30 train/test and a 4-fold walk-forward
(choose the exit on earlier folds, score on the next fold). Series and events are sorted by (timestamp, mint, pool) so the 70/30 and held-out cuts are deterministic. Output: lab/backtest_results.json."""
import glob, gzip, json, math, os, sys, time, datetime, statistics
import numpy as np
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import lab_strategies as L
from strategy_lib import swap_fee, NET as OFFICIAL_NET

S = float(os.environ.get("LAB_POS_SOL", "0.15")); NET = OFFICIAL_NET  # 0.002 SOL/side
EXTRA_FEE = 0.0  # set to Phantom 0.85%/side in the REAL_COST pass
H = 90
COOLDOWN = 15
OUT = os.path.join(BASE, "lab", os.environ.get("LAB_OUT", "backtest_results.json"))


def ts(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()


def load_snap():
    rows = {}
    solusd = []
    for fn in sorted(glob.glob(os.path.join(BASE, "data", "snapshots-*.jsonl*"))):
        op = gzip.open if fn.endswith(".gz") else open
        with op(fn, "rt") as f:
            for l in f:
                try: r = json.loads(l)
                except Exception: continue
                rows.setdefault(r["pair"], []).append(r)
                if r.get("sol_usd"): solusd.append(r["sol_usd"])
    series = []
    for pair in sorted(rows, key=lambda p: (
            min((r.get("t") or "") for r in rows[p]),
            min((r.get("mint") or "") for r in rows[p]),
            p)):
        rs = rows[pair]
        rs.sort(key=lambda r: (r.get("t") or "", r.get("mint") or "", r.get("pair") or pair))
        t0 = int(ts(rs[0]["t"]) // 60)
        t1 = int(ts(rs[-1]["t"]) // 60)
        n = t1 - t0 + 1
        if n < L.MIN_BARS + 5:
            continue
        c = [None] * n; v = [0.0] * n; liq = [None] * n; age = [None] * n; flow = [None] * n; obs = [False] * n
        dex = [None] * n; mcap = [None] * n
        for r in rs:
            k = int(ts(r["t"]) // 60) - t0
            c[k] = r["price_sol"]; v[k] = (r.get("vol_m5") or 0) / 5; liq[k] = r.get("liq"); age[k] = r.get("age_min")
            dex[k] = r.get("dex") or r.get("dexId") or dex[k]
            su, usd = r.get("sol_usd"), r.get("mcap") or r.get("fdv")
            try:
                if usd and su:
                    mcap[k] = float(usd) / float(su)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            b, s_ = r.get("buys_m5") or 0, r.get("sells_m5") or 0
            flow[k] = {"bs": b / (b + s_) if b + s_ else None, "tx5": b + s_}; obs[k] = True
        for k in range(1, n):  # forward fill gaps (box pauses); entries need fresh observations
            if c[k] is None:
                c[k], v[k], liq[k], flow[k] = c[k - 1], v[k - 1], liq[k - 1], flow[k - 1]
                age[k] = (age[k - 1] + 1) if age[k - 1] is not None else None
                if dex[k] is None:
                    dex[k] = dex[k - 1]
                if mcap[k] is None:
                    mcap[k] = mcap[k - 1]
        series.append({"id": "snap:" + pair, "sym": rs[-1].get("symbol"), "t0": t0, "c": c, "v": v, "liq": liq,
                       "age": age, "flow": flow, "obs": obs, "dex": dex, "mcap_sol": mcap,
                       "mint": rs[-1].get("mint") or "", "pool": pair})
    series.sort(key=lambda s: (s["t0"], s.get("mint") or "", s.get("pool") or s["id"]))
    return series, (statistics.median(solusd) if solusd else None)


def load_ohlcv(rec_liq):
    series = []
    for fn in sorted(glob.glob(os.path.join(BASE, "lab", "hist", "*.json"))):
        try: d = json.load(open(fn))
        except Exception: continue
        bars = d.get("bars") or []
        if len(bars) < L.MIN_BARS + 5:
            continue
        bars = sorted(bars, key=lambda b: (b[0],))
        pool = os.path.basename(fn)[:-5]
        meta = d.get("meta") or {}
        t0 = int(bars[0][0] // 60); t1 = int(bars[-1][0] // 60)
        n = t1 - t0 + 1
        c = [None] * n; v = [0.0] * n
        for b in bars:
            k = int(b[0] // 60) - t0
            c[k] = float(b[4]); v[k] = float(b[5])
        for k in range(1, n):
            if c[k] is None: c[k] = c[k - 1]
        lq = rec_liq.get(pool) or meta.get("reserve_usd") or None
        created = None
        if meta.get("created"):
            try: created = datetime.datetime.fromisoformat(meta["created"].replace("Z", "+00:00")).timestamp() / 60
            except Exception: pass
        age = [((t0 + k) - created) if created else None for k in range(n)]
        dname = meta.get("dex") or meta.get("dexId")
        mint = (meta.get("base") or "").split("_")[-1] if meta.get("base") else (meta.get("mint") or "")
        series.append({"id": "ohlcv:" + pool, "sym": (meta.get("name") or "")[:24], "t0": t0, "c": c, "v": v,
                       "liq": [lq] * n, "age": age, "flow": [None] * n, "obs": [True] * n,
                       "src": d.get("src"), "liq_is_current": pool not in rec_liq,
                       "dex": [dname] * n, "mcap_sol": [None] * n,
                       "mint": mint, "pool": pool})
    series.sort(key=lambda s: (s["t0"], s.get("mint") or "", s.get("pool") or s["id"]))
    return series


def _fee_at(dex, mcap_sol):
    d = (dex or "")
    return swap_fee(dex=d, mcap_sol=mcap_sol,
                    on_curve=d.lower().replace("_", "-") in ("pump-fun", "pumpfun", "pump.fun"))


def attach_ohlcv_mcap(ohl, refs):
    """Scale a recorded snapshot mcap by the OHLCV close when we have a price reference."""
    for s in ohl:
        pool = s["id"].split(":", 1)[-1]
        ref = refs.get(pool)
        if not ref:
            continue
        if not s.get("dex") or not any(s["dex"]):
            s["dex"] = [ref.get("dex")] * len(s["c"])
        px, mc = ref.get("price_sol"), ref.get("mcap_sol")
        if not px or not mc:
            continue
        s["mcap_sol"] = [(mc * (c / px) if c else None) for c in s["c"]]


def snap_mcap_refs(snap):
    refs = {}
    for s in snap:
        pool = s["id"].split(":", 1)[-1]
        for i in range(len(s["c"]) - 1, -1, -1):
            if s["c"][i] and (s.get("mcap_sol") or [None])[i]:
                refs[pool] = {"price_sol": s["c"][i], "mcap_sol": s["mcap_sol"][i],
                              "dex": (s.get("dex") or [None])[i]}
                break
    return refs


def events_for(series, rule_name):
    rule = L.ENTRIES[rule_name][1]
    ev = []
    for si, s in enumerate(series):
        c, v = s["c"], s["v"]
        last = -10 ** 9
        if rule_name == "baseline_age30":
            ag = s["age"]
            for i in range(0, len(c) - 2):
                if ag[i] is not None and 30 <= ag[i] < 31 and (s["liq"][i] or 0) >= 10000:
                    ev.append((si, i)); break
            continue
        for i in range(L.MIN_BARS - 1, len(c) - 2):
            if i - last < COOLDOWN or not s["obs"][i]:
                continue
            if rule_name == "control_any":
                ok = (i % 30 == 0) and (s["liq"][i] is None or s["liq"][i] >= 15000)
            else:
                f = s["_f"][i]
                ok = f is not None and rule(f)
            if ok:
                ev.append((si, i)); last = i
    return ev


def precompute(series):
    for s in series:
        s["_f"] = [None] * len(s["c"])
        for i in range(L.MIN_BARS - 1, len(s["c"])):
            if s["obs"][i]:
                s["_f"][i] = L.feats(s["c"], s["v"], i, liq=s["liq"][i], age=s["age"][i], flow=s["flow"][i])


def paths(series, ev):
    E = len(ev)
    M = np.full((E, H + 1), np.nan); LQ = np.full((E, H + 1), np.nan); V = np.zeros((E, H + 1))
    F = np.full((E, H + 1), 0.0125); T = np.zeros(E); L0 = np.zeros(E)
    for e, (si, i0) in enumerate(ev):
        s = series[si]; c = s["c"]
        i = i0 + L.ENTRY_DELAY_BARS  # fill one bar after the signal (latency), at that bar's close
        p0 = c[i]
        j1 = min(len(c), i + H + 1)
        seg = np.array(c[i:j1], dtype=float)
        M[e, :len(seg)] = (seg / p0 - 1) * 100
        lq = [x if x is not None else np.nan for x in s["liq"][i:j1]]
        LQ[e, :len(lq)] = lq
        vv = s["v"][i:j1]; V[e, :len(vv)] = vv
        dex = (s.get("dex") or [None] * len(c))[i:j1]
        mcs = (s.get("mcap_sol") or [None] * len(c))[i:j1]
        for k in range(len(seg)):
            F[e, k] = _fee_at(dex[k] if k < len(dex) else None,
                              mcs[k] if k < len(mcs) else None)
        if len(seg) > 0 and len(seg) < H + 1:
            F[e, len(seg):] = F[e, len(seg) - 1]
        T[e] = (s["t0"] + i) * 60
        L0[e] = s["liq"][i] or np.nan
    # carry the last known value forward (series ended = close at last price)
    for A in (M, LQ):
        for k in range(1, H + 1):
            m = np.isnan(A[:, k]); A[m, k] = A[m, k - 1]
    return M, LQ, T, L0, V, F


def slip(usd, liq):
    out = np.where(np.isnan(liq) | (liq <= 0), 100.0, np.clip(100 * usd / np.where(liq > 0, liq, 1), 1, 100))
    return out


def pnl_pct(move, liq0, liq1, solusd, fee_in=0.0125, fee_out=0.0125):
    fee_in = fee_in + EXTRA_FEE; fee_out = fee_out + EXTRA_FEE
    s_in = slip(np.full_like(move, (S - NET) * solusd), liq0)
    qty_val = (S - NET) * (1 - fee_in) / (1 + s_in / 100)  # SOL value of tokens at entry price
    gross = qty_val * (1 + move / 100)
    s_out = slip(gross * solusd, liq1)
    proceeds = np.maximum(0, gross * (1 - s_out / 100) * (1 - fee_out) - NET)
    return (proceeds - S) / S * 100


def simulate(M, LQ, L0, ex, solusd, use_liq, V=None, F=None):
    E = M.shape[0]
    tm = ex["time"]
    W = M[:, 1:tm + 1]
    hit = (W <= ex["sl"]) | (W >= ex["tp"])
    if ex.get("trail"):
        act, g = ex["trail"]
        peak = np.maximum.accumulate(np.maximum(W, 0), axis=1)
        hit |= (peak >= act) & ((1 + W / 100) <= (1 + peak / 100) * (1 - g))
    if use_liq:
        hit |= LQ[:, 1:tm + 1] < 0.4 * L0[:, None]
    any_ = hit.any(axis=1)
    k = np.where(any_, hit.argmax(axis=1), tm - 1)
    if V is not None:  # sellability: you can only sell in a minute where the pool actually traded
        for e in range(E):
            j = k[e]
            while j < H - 1 and V[e, j + 1] <= 0:
                j += 1
            if j != k[e]:
                k[e] = j
        W = M[:, 1:]
    mv = W[np.arange(E), k]
    # conservative: a take-profit fills AT the TP level even if the bar closed higher (1-minute
    # spikes in thin pools are often not sellable); stops fill at the (worse) bar close
    mv = np.where(mv >= ex["tp"], ex["tp"], mv)
    lq1 = LQ[np.arange(E), k + 1]
    if F is None:
        fee_in = fee_out = 0.0125
    else:
        fee_in = F[:, 0]
        fee_out = F[np.arange(E), k + 1]
    return pnl_pct(mv, L0, lq1, solusd, fee_in, fee_out), k + 1


def pval_mean_gt0(x):
    """One-sided t-test p-value for mean > 0 (normal approx)."""
    x = np.asarray(x, dtype=float)
    if len(x) < 3 or np.std(x, ddof=1) == 0:
        return None
    t = x.mean() / (np.std(x, ddof=1) / math.sqrt(len(x)))
    return round(0.5 * math.erfc(t / math.sqrt(2)), 4)


def stats(x, frac=0.3):
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n == 0:
        return {"n": 0}
    eq = np.cumsum(x * frac / 100); peak = np.maximum.accumulate(np.concatenate([[0], eq]))[1:]
    sd = float(np.std(x, ddof=1)) if n > 1 else None
    return {"n": n, "win_rate": round(float((x > 0).mean()), 3), "mean_pct": round(float(x.mean()), 2),
            "median_pct": round(float(np.median(x)), 2),
            "avg_win_pct": round(float(x[x > 0].mean()), 2) if (x > 0).any() else None,
            "avg_loss_pct": round(float(x[x <= 0].mean()), 2) if (x <= 0).any() else None,
            "total_ledger_pct": round(float(eq[-1] * 100), 1),
            "max_dd_ledger_pct": round(float((peak - eq).max() * 100), 1),
            "lcb95_mean_pct": round(float(x.mean() - 1.96 * sd / math.sqrt(n)), 2) if sd else None,
            "mean_ex_top10_pct": round(float(np.sort(x)[:-10].mean()), 2) if n > 12 else None,
            "p_mean_gt0": pval_mean_gt0(x),
            "mean_ex_top3_pct": round(float(np.sort(x)[:-3].mean()), 2) if n > 5 else None,
            # wallet path for the v6 success bar: 0.52 SOL wallet, 0.05 SOL per trade, sequential
            "min_wallet_sol_at_0p05": round(float(0.52 + min(0.0, float(np.cumsum(x / 100 * 0.05).min()))), 4)}


def score(x):  # selection score on TRAIN: lower confidence bound of the mean (penalises small samples)
    if len(x) < 15:
        return -1e9
    return float(np.mean(x) - 1.0 * np.std(x, ddof=1) / math.sqrt(len(x)))


def run_dataset(name, series, solusd, use_liq, rules):
    """Pre-registered rules. Time order: DEV = first 80% of signals, HELD-OUT = last 20% (never used
    for any choice). Inside DEV: exit chosen on the first 70%, checked on the last 30%, plus a
    3-fold walk-forward. Controls use fixed pre-registered exits. Held-out p-values are compared
    to a Bonferroni threshold 0.05 / (number of rules)."""
    t0 = time.time()
    precompute(series)
    grid = list(L.exit_grid())
    res = {}
    for rn in rules:
        ev = events_for(series, rn)
        # depth cap: skip signals where our position would exceed 2% of pool liquidity
        ev = [(si, i) for si, i in ev if (series[si]["liq"][i] or 0) * L.DEPTH_CAP >= S * (solusd or 0)]
        if len(ev) < 20:
            res[rn] = {"events": len(ev), "note": "too few signals to test"}
            continue
        M, LQ, T, L0, V, F = paths(series, ev)
        # paths() built rows in ev order; sort by (fill timestamp, mint, pool) so the
        # 80/20 held-out and inner 70/30 cuts are identical on every run, including ties.
        mint = np.array([series[si].get("mint") or "" for si, _ in ev])
        pool = np.array([series[si].get("pool") or series[si]["id"] for si, _ in ev])
        order = np.lexsort((pool, mint, T))  # last key is primary
        M, LQ, T, L0, V, F = M[order], LQ[order], T[order], L0[order], V[order], F[order]
        n = len(T); dev_n = int(n * 0.8); cut = int(dev_n * 0.7)
        if rn in L.PREREG_EXIT:
            g_ex = [L.PREREG_EXIT[rn]]
        else:
            g_ex = grid
        sims = [simulate(M, LQ, L0, ex, solusd, use_liq, V, F)[0] for ex in g_ex]
        best = max(range(len(g_ex)), key=lambda g: score(sims[g][:cut]))
        hiwin = max(range(len(g_ex)), key=lambda g: (np.mean(sims[g][:cut] > 0), np.mean(sims[g][:cut])))
        folds = np.array_split(np.arange(dev_n), 4)
        oos, picks = [], []
        for k in range(1, 4):
            tr = np.concatenate(folds[:k]); te = folds[k]
            g = max(range(len(g_ex)), key=lambda gg: score(sims[gg][tr]))
            oos.extend(sims[g][te].tolist()); picks.append(L.exit_label(g_ex[g]))
        final = max(range(len(g_ex)), key=lambda g: score(sims[g][:dev_n]))  # chosen on all DEV only
        res[rn] = {
            "events": n, "pools": len(set(si for si, _ in ev)), "preregistered_exit": rn in L.PREREG_EXIT,
            "period_utc": [datetime.datetime.fromtimestamp(T[0], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
                           datetime.datetime.fromtimestamp(T[-1], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")],
            "heldout_from_utc": datetime.datetime.fromtimestamp(T[dev_n], datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
            "best_exit": g_ex[best], "best_exit_label": L.exit_label(g_ex[best]),
            "train": stats(sims[best][:cut]), "test": stats(sims[best][cut:dev_n]),
            "walk_forward_oos": stats(oos), "wf_exit_picks": picks,
            "final_exit_label": L.exit_label(g_ex[final]), "heldout": stats(sims[final][dev_n:]),
            "high_winrate_exit": L.exit_label(g_ex[hiwin]),
            "high_winrate_train": stats(sims[hiwin][:cut]), "high_winrate_test": stats(sims[hiwin][cut:dev_n]),
        }
    m = sum(1 for r in res.values() if "heldout" in r)
    for r in res.values():
        if "heldout" in r:
            p = r["heldout"].get("p_mean_gt0")
            r["bonferroni_threshold"] = round(0.05 / max(1, m), 4)
            r["significant_after_correction"] = bool(p is not None and p < 0.05 / max(1, m))
    print(f"{name}: {len(series)} series, {time.time()-t0:.0f}s", flush=True)
    return res


def main():
    global S, NET, EXTRA_FEE
    snap, solusd = load_snap()
    rec_liq = {}
    for s in snap:
        lq = [x for x in s["liq"] if x]
        if lq: rec_liq[s["id"][5:]] = statistics.median(lq)
    ohl = load_ohlcv(rec_liq)
    attach_ohlcv_mcap(ohl, snap_mcap_refs(snap))
    rules = list(L.ENTRIES)
    out = {"generated_utc": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
           "label": "BACKTEST on real recorded data (not live results)",
           "cost_model": "slippage max(1,100*trade_usd/liq) cap 100; official pump.fun fee (1.25% bonding curve; canonical PumpSwap tiers by SOL mcap; 1.25% if mcap unknown or non-canonical pool) + 0.002 SOL/side; " + f"{S} SOL positions (skipped if > 2% of pool liquidity); entry 1 bar after the signal; exits only in minutes with trades (sellability); stops/time exits at bar close, take-profits capped at the TP level",
           "sol_usd_median": solusd,
           "datasets": {}}
    out["datasets"]["SNAP"] = {"desc": "our recorded live snapshots (liquidity + txn flow)", "series": len(snap),
                               "results": run_dataset("SNAP", snap, solusd, True, rules)}
    out["datasets"]["OHLCV"] = {"desc": "GeckoTerminal 1m candles (no flow; liquidity = recorded median or current reserve)",
                                "series": len(ohl), "liq_from_current_reserve": sum(1 for s in ohl if s["liq_is_current"]),
                                "results": run_dataset("OHLCV", ohl, solusd, False, [r for r in rules if r != "flow_buyers"])}
    rec = [x for x in ohl if "recorded" in (x.get("src") or [])]
    out["datasets"]["OHLCV_REC"] = {"desc": "GeckoTerminal 1m candles for ONLY the pools our own recorder picked live (less survivor bias than trending/top-volume lists)",
                                    "series": len(rec), "results": run_dataset("OHLCV_REC", rec, solusd, False, [r for r in rules if r != "flow_buyers"])}
    out["survivor_bias_note"] = ("OHLCV includes pools taken from GeckoTerminal trending / top-24h-volume lists at fetch time; those "
                                 "pools survived by construction, so their past looks better than a live entry would have been. "
                                 "OHLCV_REC and SNAP use only pools our bot picked in real time.")
    # REAL_COST pass: Phantom 0.85%/side + ~205k lamports/round trip + venue fee + impact, 0.05 SOL size
    from strategy_lib import PHANTOM_FEE, PHANTOM_NET_SIDE
    S, NET, EXTRA_FEE = 0.05, PHANTOM_NET_SIDE, PHANTOM_FEE
    v6 = ["act_surge", "brk_flow", "young_mom_safe", "trend_pb_flow", "mature_scalp", "surv_brk", "dip_deep_bounce", "dip_reclaim",
          "baseline_age30", "control_any"]
    out["REAL_COST"] = {"cost_model": "real Phantom: venue fee (official pump.fun schedule) + 0.85%/side Phantom + 102,500 lamports/side "
                        "(~205k per round trip) + impact max(1%, 100*trade_usd/liq); 0.05 SOL positions; entry 1 bar after signal",
                        "success_bar": "live-paper: >=30 unique-mint trades, mean > ~5% after real costs, still > 0 after dropping top 3, "
                                       "0.52 SOL wallet never below 0.30 at 0.05 SOL per trade",
                        "datasets": {"SNAP": run_dataset("SNAP", snap, solusd, True, v6),
                                     "OHLCV": run_dataset("OHLCV", ohl, solusd, False, v6),
                                     "OHLCV_REC": run_dataset("OHLCV_REC", rec, solusd, False, v6)}}
    json.dump(out, open(OUT, "w"), indent=1, default=float)
    for ds, d in out["datasets"].items():
        print(f"\n== {ds} ({d['series']} series) ==")
        print(f"{'rule':16} {'n':>5} | {'exit (picked on train)':34} | {'TEST n':>6} {'win':>5} {'mean':>6} | {'WF n':>5} {'win':>5} {'mean':>6} | {'HOLD n':>6} {'win':>5} {'mean':>6} {'exTop10':>7} {'p':>6} sig")
        for rn, r in d["results"].items():
            if "test" not in r:
                print(f"{rn:16} {r['events']:>5} | {r.get('note','')}"); continue
            te, wf, ho = r["test"], r["walk_forward_oos"], r["heldout"]
            print(f"{rn:16} {r['events']:>5} | {r['best_exit_label'][:34]:34} | {te['n']:>6} {te['win_rate']:>5} {te['mean_pct']:>6} | {wf['n']:>5} {wf['win_rate']:>5} {wf['mean_pct']:>6} | {ho['n']:>6} {ho.get('win_rate')!s:>5} {ho.get('mean_pct')!s:>6} {ho.get('mean_ex_top10_pct')!s:>7} {ho.get('p_mean_gt0')!s:>6} {'YES' if r['significant_after_correction'] else 'no'}")


if __name__ == "__main__":
    main()
