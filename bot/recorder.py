#!/usr/bin/env python3
"""Recorder: appends a live snapshot of every discovered Solana token (liquidity >= $10k,
pair age <= 30 days) to data/snapshots-YYYYMMDD.jsonl (UTC day). Used by tuner.py for honest
walk-forward replays. RugCheck flags are taken from the scout's cache (no extra RugCheck calls).
Only real, live GeckoTerminal values are written (shared ~24 req/min budget, priority 2:
up to 2 batched calls/run = 60 tokens, tracked tokens first; tokens not refreshed are skipped). Keeps 7 days of files. PAPER project only."""
import json, os, sys, time, glob, traceback, datetime
from common import BASE, iso, sol_usd, price_sol_of, read_json, tokens_pairs

DATA = os.path.join(BASE, "data")
LOG = os.path.join(BASE, "logs", "recorder.log")
RC_CACHE = os.path.join(BASE, "logs", "rugcheck_cache.json")
KEEP_DAYS = 4
TRACKED = os.path.join(BASE, "data", "tracked_mints.json")
SERIES = os.path.join(BASE, "data", "series.json")


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def rc_flags(rep):
    if not rep:
        return None
    from scout import top10_ex_lp
    risks = rep.get("risks") or []
    top10, nh = top10_ex_lp(rep)
    return {"danger": [r.get("name") for r in risks if (r.get("level") or "").lower() == "danger"],
            "warn": len([r for r in risks if (r.get("level") or "").lower() == "warn"]),
            "mint_revoked": rep.get("mintAuthority") is None,
            "freeze_revoked": rep.get("freezeAuthority") is None,
            "top10_ex_lp_pct": round(top10, 2) if nh else None,
            "insiders": rep.get("graphInsidersDetected"), "rugged": rep.get("rugged"),
            "creator": rep.get("creator")}


def main():
    t0 = time.time()
    try:
        solusd = sol_usd()
        uni = read_json(os.path.join(DATA, "universe.json"), {}) or {}  # scout's GeckoTerminal discoveries
        tracked = read_json(TRACKED, {}) or {}
        tracked = {m: ts for m, ts in tracked.items() if time.time() - ts < 6 * 3600}
        # keep following recently recorded tokens even after they drop out of discovery lists or
        # below $10k liquidity, so replays see rugs/collapses instead of silently losing them
        mints = list(dict.fromkeys(sorted(tracked, key=lambda m: -tracked[m]) + sorted(uni, key=lambda m: -uni[m])))
        pairs = {p["baseToken"]["address"]: p for p in tokens_pairs(mints, max_age=50, prio=2, max_calls=2)}
    except Exception as e:
        log(f"SKIP: live data unavailable ({e})")
        return 0
    cache = read_json(RC_CACHE, {}) or {}
    t = iso()
    nowms = time.time() * 1000
    rows = []
    for m, p in pairs.items():
        liq = (p.get("liquidity") or {}).get("usd") or 0
        if (liq < 10000 and m not in tracked) or not p.get("pairCreatedAt"):
            continue
        age = (nowms - p["pairCreatedAt"]) / 60000
        if age > 30 * 24 * 60:
            continue
        ps = price_sol_of(p, solusd)
        if not ps:
            continue
        v, tx, pc = p.get("volume") or {}, p.get("txns") or {}, p.get("priceChange") or {}
        tx5, tx15, tx30 = tx.get("m5") or {}, tx.get("m15") or {}, tx.get("m30") or {}
        import lab_filters as lf
        vel = {w: lf.buyer_velocity(tw) for w, tw in (("m5", tx5), ("m15", tx15), ("m30", tx30))}
        name = (p.get("baseToken") or {}).get("name")
        rows.append({
            "t": t, "mint": m, "pair": p["pairAddress"], "symbol": p["baseToken"].get("symbol"),
            "name": name, "dex": p.get("dexId"), "price_usd": float(p.get("priceUsd") or 0), "price_sol": ps,
            "sol_usd": solusd, "liq": liq, "fdv": p.get("fdv"), "mcap": p.get("marketCap"),
            "vol_m5": v.get("m5") or 0, "vol_h1": v.get("h1") or 0, "vol_h6": v.get("h6") or 0, "vol_h24": v.get("h24") or 0,
            "buys_m5": tx5.get("buys", 0), "sells_m5": tx5.get("sells", 0),
            "buys_h1": (tx.get("h1") or {}).get("buys", 0), "sells_h1": (tx.get("h1") or {}).get("sells", 0),
            "buyers_m5": tx5.get("buyers"), "sellers_m5": tx5.get("sellers"),
            "unique_traders_m5": tx5.get("unique_traders"),
            "buyers_m15": tx15.get("buyers"), "unique_traders_m15": tx15.get("unique_traders"),
            "buyers_m30": tx30.get("buyers"), "unique_traders_m30": tx30.get("unique_traders"),
            "buyer_vel_m5": vel["m5"], "buyer_vel_m15": vel["m15"], "buyer_vel_m30": vel["m30"],
            "chg_m5": pc.get("m5") or 0, "chg_h1": pc.get("h1") or 0, "chg_h6": pc.get("h6") or 0,
            "src": "geckoterminal", "age_min": round(age, 1), "rc": rc_flags((cache.get(m) or {}).get("report")),
        })
        try:
            lf.update_name_index(m, p["baseToken"].get("symbol"), name, vol=v.get("h24") or 0, liq=liq)
            if (rows[-1]["rc"] or {}).get("rugged") and (rows[-1]["rc"] or {}).get("creator"):
                lf.note_rugged(m, rows[-1]["rc"]["creator"], "rugcheck")
        except Exception:
            pass
    for r in rows:
        if r["liq"] >= 10000:
            tracked[r["mint"]] = time.time()
    from common import atomic_write_json
    atomic_write_json(TRACKED, tracked)
    os.makedirs(DATA, exist_ok=True)
    # hourly files so finished hours can be gzipped and committed once (GitHub Actions persistence)
    fn = os.path.join(DATA, f"snapshots-{datetime.datetime.now(datetime.timezone.utc):%Y%m%d%H}.jsonl")
    with open(fn, "a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
    # rolling 1-minute series per token (last 90 min) for chart analysis in trader.py
    ser = read_json(SERIES, {}) or {}
    tnow = time.time()
    for r in rows:
        ser.setdefault(r["mint"], []).append([round(tnow), r["price_sol"], round(r["vol_m5"] / 5, 2), round(r["liq"])])
    ser = {m: [x for x in v if tnow - x[0] <= 5400] for m, v in ser.items()}
    ser = {m: v for m, v in ser.items() if v}
    atomic_write_json(SERIES, ser)
    # latest live snapshot per token (pair, age, flow) for the strategy-lab shadow sleeves
    try:
        import lab_filters as lf
        reg = lf.current_regime()
    except Exception:
        reg = {}
    atomic_write_json(os.path.join(DATA, "latest.json"), {"t": tnow, "regime": reg, "rows": {r["mint"]: {
        "pair": r["pair"], "symbol": r["symbol"], "name": r.get("name"), "dex": r.get("dex"),
        "age": r["age_min"], "liq": r["liq"], "fdv": r.get("fdv"), "mcap": r.get("mcap"),
        "vol_m5": r.get("vol_m5"), "vol_h1": r.get("vol_h1"), "chg5": r.get("chg_m5"),
        "buys_m5": r.get("buys_m5"), "sells_m5": r.get("sells_m5"),
        "buyers": r.get("buyers_m5"), "sellers": r.get("sellers_m5"),
        "unique_traders": r.get("unique_traders_m5"),
        "buyer_vel_m5": r.get("buyer_vel_m5"), "buyer_vel_m15": r.get("buyer_vel_m15"),
        "buyer_vel_m30": r.get("buyer_vel_m30"),
        "bs": (r["buys_m5"] / (r["buys_m5"] + r["sells_m5"])) if (r["buys_m5"] + r["sells_m5"]) else None,
        "tx5": r["buys_m5"] + r["sells_m5"], "rc": r["rc"]} for r in rows}})
    cutoff = time.time() - KEEP_DAYS * 86400
    for old in glob.glob(os.path.join(DATA, "snapshots-*.jsonl*")):
        if os.path.getmtime(old) < cutoff:
            os.remove(old)
    log(f"recorded {len(rows)} snapshots of {len(pairs)} pairs in {time.time()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("recorder crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
