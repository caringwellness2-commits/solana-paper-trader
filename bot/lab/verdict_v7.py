"""Verdict for lab v7 sleeves (live-paper only). Counts trades ENTERED after v7 went live (V7_LIVE_UTC).
Bar: >= 30 unique-mint trades, mean > 5% (sim real_v7 cost), > 0 after dropping the top 3, 0.52 SOL wallet
never below 0.30 at 0.05 SOL/trade. Also reports the 11% gross overlay (gross_pct - 11) and held_s."""
import json, urllib.request, random, datetime, sys
V7_LIVE_UTC = sys.argv[1] if len(sys.argv) > 1 else "2026-11-29T04:55:00Z"
LIVE = datetime.datetime.fromisoformat(V7_LIVE_UTC.replace("Z", "+00:00")).timestamp()
d = json.load(urllib.request.urlopen(f"https://caringwellness2-commits.github.io/solana-paper-trader/state.json?x={random.random()}"))
sl = d["lab"]["sleeves"]
print("state updated", d["updated_at"], "lab v", d["lab"]["version"], "| counting entries after", V7_LIVE_UTC)
names = [n for n, s in sl.items() if n.startswith("v7")] + ["curve_ride_70", "curve_ride_85", "snipe_fresh10", "snipe_fresh30",
        "snipe_fresh_pkdrain", "snipe_loose", "grad_liq15", "act_surge", "brk_flow", "young_mom_safe", "c_mig", "c_rand"]
for n in names:
    s = sl.get(n) or {}
    rows = []
    for r in s.get("recent") or []:
        if not isinstance(r, dict) or r.get("pnl_pct") is None:
            continue
        t_open = r.get("t_open")
        if t_open is None:
            try:
                t_open = datetime.datetime.fromisoformat(r["t"].replace("Z", "+00:00")).timestamp() - 60 * (r.get("held_min") or 0)
            except Exception:
                continue
        if t_open >= LIVE:
            rows.append((t_open, r))
    rows.sort(key=lambda x: x[0])
    seen, pct, gross, stress, feed_only = set(), [], [], [], []
    for _, r in rows:
        m = r.get("unique_mint") or r.get("mint") or r.get("symbol")
        if m in seen:
            continue
        seen.add(m); pct.append(float(r["pnl_pct"]))
        # risk review: stops overshoot +10..+17 pt beyond the modelled print -> stress stop exits by 10 more points
        stop = "stop" in (r.get("reason") or "").lower() and "time" not in (r.get("reason") or "").lower()
        stress.append(float(r["pnl_pct"]) - (10 if stop else 0))
        if not str(r.get("fill_source") or "").startswith("snapshot"):
            feed_only.append(float(r["pnl_pct"]))
        if r.get("gross_pct") is not None:
            gross.append(float(r["gross_pct"]) - 11)
    k = len(pct); mean = sum(pct) / k if k else None
    ex3 = (sum(sorted(pct)[:-3]) / (k - 3)) if k > 5 else None
    w = lo = 0.52
    for p in pct:
        w += 0.05 * p / 100; lo = min(lo, w)
    ov = sum(gross) / len(gross) if gross else None
    rugs = sum(1 for p in pct if p <= -90)
    ok = k >= 30 and mean > 5 and ex3 is not None and ex3 > 0 and lo >= 0.30
    v = "PASS" if ok else ("FAIL" if k >= 30 else f"UNDERPOWERED (n={k}<30)")
    hs = [r.get("held_s") for _, r in rows if r.get("held_s") is not None]
    sm = sum(stress) / len(stress) if stress else None
    fm = (sum(feed_only) / len(feed_only)) if feed_only else None
    print(f"{n:20} n={k:3} mean={None if mean is None else round(mean,2)} exTop3={None if ex3 is None else round(ex3,2)} "
          f"stopStress={None if sm is None else round(sm,2)} feedFillN={len(feed_only)} feedFillMean={None if fm is None else round(fm,2)} "
          f"overlay11={None if ov is None else round(ov,2)} rugs={rugs} minW={round(lo,3)} maxHeld_s={max(hs) if hs else None} "
          f"open={len(s.get('positions') or [])} cancels={s.get('cancels',0)} retired={bool(s.get('retired'))} -> {v}")
