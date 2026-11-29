#!/usr/bin/env python3
"""jupfresh: live young-token data from Jupiter's public Tokens API v2 (keyless lite-api).

Why: GeckoTerminal's shared 10 req/min budget starved the recorder (1 call in hours) and the
sniper, so the 1-minute series never reached 36 bars and candidate/curve prices were missing.
Jupiter Tokens v2 returns per-token price, liquidity, mcap, 5m buys/sells/traders, holder count,
creator launches/graduations, top-holder and dev share in ONE call for up to 100 mints.

Each run (every ~10 s):
  1 call  /tokens/v2/recent           -> newest pools (catches every new token)
  <=2 calls /tokens/v2/search?query=  -> tracked mints (open/pending positions first, then most active)
Writes data/jup_fresh.json (items for the sniper-style sleeves, keyed by mint), appends the rolling
1-minute series (data/series.json) and data/jup_prices.json (price cache for exits/fills).
Only live values; tokens without a price are skipped. PAPER project only."""
import json, os, time, urllib.request, datetime, traceback, math
from common import BASE, iso, read_json, atomic_write_json

DATA = os.path.join(BASE, "data")
OUT = os.path.join(DATA, "jup_fresh.json")
PRICES = os.path.join(DATA, "jup_prices.json")
SERIES = os.path.join(DATA, "series.json")
STATE = os.path.join(DATA, "jup_state.json")
LOG = os.path.join(BASE, "logs", "jupfresh.log")
API = "https://lite-api.jup.ag"
WSOL = "So11111111111111111111111111111111111111112"
MAX_AGE_MIN = 60          # hard rule: never trade coins older than 1 hour
TRACK_MAX = 200
CURVE_K = 30 * 1.073e9


def log(m):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def get(path, timeout=12):
    req = urllib.request.Request(API + path, headers={"User-Agent": "paper-trader/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def ts_of(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def curve_pct(mcap_sol):
    if not mcap_sol or mcap_sol <= 0:
        return None
    vs = math.sqrt(mcap_sol * CURVE_K / 1e9)
    return max(0.0, min(100.0, 100.0 * (1.073e9 - CURVE_K / vs) / 7.931e8))


def sol_usd_jup():
    d = get(f"/price/v3?ids={WSOL}")
    v = ((d or {}).get(WSOL) or {}).get("usdPrice")
    return float(v) if v else None


def item_of(t, now, solusd):
    px = t.get("usdPrice")
    if not px or not solusd:
        return None
    fp = t.get("firstPool") or {}
    created = ts_of(fp.get("createdAt")) or ts_of(t.get("createdAt"))
    mint_created = ts_of(t.get("createdAt")) or created
    if not created:
        return None
    s5 = t.get("stats5m") or {}
    au = t.get("audit") or {}
    grad = t.get("graduatedPool")
    pump = (t.get("launchpad") or "") == "pump.fun"
    on_curve = bool(pump and not grad)
    pair = grad or fp.get("id") or t["id"]
    nb, ns = int(s5.get("numBuys") or 0), int(s5.get("numSells") or 0)
    mcap = t.get("mcap") or t.get("fdv")
    mcap_sol = (mcap / solusd) if mcap else None
    age = (now - created) / 60
    mint_age = (now - mint_created) / 60 if mint_created else age
    upd = ts_of(t.get("updatedAt")) or now
    return {
        "mint": t["id"], "symbol": t.get("symbol"), "name": t.get("name"), "pair": pair,
        "age": round(max(age, mint_age), 2), "pair_age": round(age, 2), "mint_age": round(mint_age, 2),
        "dex": "pump-fun" if on_curve else ("pumpswap" if (pump and grad) else (t.get("launchpad") or "jupiter")),
        "liq": float(t.get("liquidity") or 0), "fdv": t.get("fdv"), "mcap": mcap, "mcap_sol": mcap_sol,
        "price_usd": float(px), "price_sol": float(px) / solusd,
        "buys": nb, "sells": ns, "buyers": nb, "sellers": ns,  # Jupiter gives txn counts, not distinct wallets
        "unique_traders": s5.get("numTraders"), "net_buyers": s5.get("numNetBuyers"),
        "buy_vol5": s5.get("buyVolume"), "sell_vol5": s5.get("sellVolume"),
        "vol_m5": (s5.get("buyVolume") or 0) + (s5.get("sellVolume") or 0),
        "vol_h1": ((t.get("stats1h") or {}).get("buyVolume") or 0) + ((t.get("stats1h") or {}).get("sellVolume") or 0),
        "chg5": s5.get("priceChange") or 0,
        "holders": t.get("holderCount"), "creator": t.get("dev"),
        "dev_pct": au.get("devBalancePercentage"), "dev_mints": au.get("devMints"),
        "dev_migrations": au.get("devMigrations"), "top10": au.get("topHoldersPercentage"),
        "mint_revoked": au.get("mintAuthorityDisabled"), "freeze_revoked": au.get("freezeAuthorityDisabled"),
        "organic": t.get("organicScore"), "complete": bool(grad), "graduated_pool": grad,
        "grad_age_s": (now - ts_of(t.get("graduatedAt"))) if (grad and ts_of(t.get("graduatedAt"))) else None,
        "grad_gap_s": (ts_of(t.get("graduatedAt")) - mint_created) if (grad and ts_of(t.get("graduatedAt")) and mint_created) else None,
        "on_curve": on_curve, "curve_pct": curve_pct(mcap_sol) if on_curve else None,
        "socials": sum(1 for k in ("twitter", "website", "telegram") if t.get(k)),
        "updated_ts": upd, "fetched_at": now, "source": "jupiter_tokens_v2",
    }


def open_mints():
    st = read_json(os.path.join(DATA, "lab_state.json"), {}) or {}
    ms = []
    for sl in (st.get("sleeves") or {}).values():
        for p in list(sl.get("positions") or []) + list(sl.get("pending") or []):
            if p.get("mint"):
                ms.append(p["mint"])
    main = read_json(os.path.join(BASE, "state.json"), {}) or {}
    for p in main.get("open_positions") or []:
        if p.get("mint"):
            ms.append(p["mint"])
    return list(dict.fromkeys(ms))


def main():
    now = time.time()
    st = read_json(STATE, {}) or {}
    if now < (st.get("backoff_until") or 0):
        return 0
    calls, errs = 0, []
    try:
        solusd = sol_usd_jup(); calls += 1
    except Exception as e:
        solusd = (read_json(PRICES, {}) or {}).get("_sol_usd")
        errs.append(f"sol: {str(e)[:60]}")
    if solusd:
        st["sol_usd"], st["sol_usd_ts"] = solusd, now
    got = []
    try:
        got += get("/tokens/v2/recent") or []; calls += 1
    except Exception as e:
        errs.append(f"recent: {str(e)[:60]}")
        if "429" in str(e):
            st["backoff_until"] = now + 30
    track = st.get("track") or {}   # mint -> {first_seen, last_active, act}
    for t in got:
        track.setdefault(t["id"], {"first_seen": now, "last_active": now, "act": 0})
    # launches seen on the PumpDev websocket (sub-second) also enter the tracking set
    try:
        for m, row in list((read_json(os.path.join(DATA, "feed_launches.json"), {}) or {}).items())[-300:]:
            ts = row.get("ts") or row.get("receipt_ts") or 0
            if now - ts < 300 and m not in track:
                track[m] = {"first_seen": now, "last_active": now, "act": 0}
    except Exception:
        pass
    # prune: older than 60 min, or quiet for 6 min after the first 3 minutes
    track = {m: v for m, v in track.items()
             if now - v["first_seen"] < MAX_AGE_MIN * 60 + 600 and not (now - v["first_seen"] > 180 and now - v["last_active"] > 360)}
    must = [m for m in open_mints()]
    rest = sorted([m for m in track if m not in must], key=lambda m: (-(track[m].get("act") or 0), -track[m]["first_seen"]))
    want = (must + rest)[:TRACK_MAX]
    have = {t["id"] for t in got}
    q = [m for m in want if m not in have or m in must]
    for i in range(0, min(len(q), 200), 100):
        if now < (st.get("backoff_until") or 0):
            break
        try:
            got += get("/tokens/v2/search?query=" + ",".join(q[i:i + 100])) or []; calls += 1
        except Exception as e:
            errs.append(f"search: {str(e)[:60]}")
            if "429" in str(e):
                st["backoff_until"] = now + 30
    items = {}
    for t in got:
        try:
            it = item_of(t, now, solusd)
        except Exception:
            it = None
        if not it:
            continue
        items[it["mint"]] = it
        tr = track.setdefault(it["mint"], {"first_seen": now, "last_active": now, "act": 0})
        tr["act"] = it.get("unique_traders") or 0
        if (it["buys"] + it["sells"]) > 0:
            tr["last_active"] = now
    # merge with previous items (keep up to 3 min) so consumers always see the latest per mint
    prev = (read_json(OUT, {}) or {}).get("items") or {}
    for m, it in prev.items():
        if m not in items and now - (it.get("fetched_at") or 0) < 180:
            items[m] = it
    atomic_write_json(OUT, {"t": now, "sol_usd": solusd, "items": items, "calls": calls, "errors": errs,
                            "tracked": len(track)})
    pc = {"_sol_usd": solusd}
    for m, it in items.items():
        rec = {"price_sol": it["price_sol"], "ts": it["fetched_at"], "liq_usd": it["liq"],
               "liq_sol": (it["liq"] / solusd) if solusd else None, "pair": it["pair"], "source": "jupiter_tokens_v2"}
        pc[m] = rec
        pc[it["pair"]] = rec
    atomic_write_json(PRICES, pc)
    # rolling series (same shape as recorder: [t, price_sol, vol_usd_per_min, liq_usd]); young tokens only
    ser = read_json(SERIES, {}) or {}
    for m, it in items.items():
        if it["fetched_at"] != now or it["age"] > MAX_AGE_MIN + 30:
            continue
        rows = ser.setdefault(m, [])
        if rows and now - rows[-1][0] < 20:
            continue
        rows.append([round(now), it["price_sol"], round((it["vol_m5"] or 0) / 5, 2), round(it["liq"])])
    ser = {m: [x for x in v if now - x[0] <= 5400] for m, v in ser.items()}
    atomic_write_json(SERIES, {m: v for m, v in ser.items() if v})
    st["track"] = track
    st["last_run"] = now
    st["last_calls"] = calls
    st["last_errors"] = errs
    atomic_write_json(STATE, st)
    log(f"run {time.time()-now:.1f}s calls={calls} items={len(items)} tracked={len(track)} young<=60m={sum(1 for i in items.values() if i['age'] <= 60)} errs={errs}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        log("crash: " + traceback.format_exc().replace("\n", " | "))
        raise SystemExit(1)
