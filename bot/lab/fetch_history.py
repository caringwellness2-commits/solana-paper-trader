#!/usr/bin/env python3
"""Pull REAL historical 1-minute OHLCV (GeckoTerminal public API) for a wide pool universe so the
strategy lab isn't limited to the few hours we recorded ourselves. Universe:
  - every pair we recorded in data/snapshots-* (210+),
  - the most active PumpSwap pools (pump.fun graduations), pages 1..10 by 24h volume (survivor-biased),
  - GeckoTerminal trending Solana pools (pages 1..5; survivor-biased, labelled as such).
Pool metadata (pool_created_at, reserve_in_usd, dex) from /pools/multi. Respects ~25 req/min.
Writes lab/hist/<pool>.json = {"meta":..., "bars":[[ts,o,h,l,c,v_usd],...], "src": [...]}.
No values are invented; pools whose calls fail are logged and skipped."""
import glob, gzip, json, os, sys, time, requests
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "lab", "hist"); os.makedirs(OUT, exist_ok=True)
GT = "https://api.geckoterminal.com/api/v2"
H = {"Accept": "application/json;version=20230302", "User-Agent": "paper-trader-lab"}
GAP = 2.4  # seconds between calls (~25/min)
last = [0.0]

def get(path, params=None):
    for a in range(4):
        w = GAP - (time.time() - last[0])
        if w > 0: time.sleep(w)
        last[0] = time.time()
        try:
            r = requests.get(GT + path, params=params, headers=H, timeout=20)
        except Exception as e:
            print("ERR", path, e, flush=True); time.sleep(5); continue
        if r.status_code == 429:
            time.sleep(20 + 10 * a); continue
        if r.status_code != 200:
            print("HTTP", r.status_code, path, flush=True); return None
        return r.json()
    return None

def main():
    src = {}
    for fn in glob.glob(os.path.join(BASE, "data", "snapshots-*.jsonl*")):
        op = gzip.open if fn.endswith(".gz") else open
        with op(fn, "rt") as f:
            for l in f:
                try: src.setdefault(json.loads(l)["pair"], set()).add("recorded")
                except Exception: pass
    for pg in range(1, 11):
        j = get("/networks/solana/dexes/pumpswap/pools", {"page": pg, "sort": "h24_volume_usd_desc"}) or {}
        for p in j.get("data", []): src.setdefault(p["attributes"]["address"], set()).add("pumpswap_active")
    for pg in range(1, 6):
        j = get("/networks/solana/trending_pools", {"page": pg}) or {}
        for p in j.get("data", []): src.setdefault(p["attributes"]["address"], set()).add("trending")
    pools = list(src)
    print("universe", len(pools), {k: sum(1 for v in src.values() if k in v) for k in ("recorded", "pumpswap_active", "trending")}, flush=True)
    meta = {}
    for i in range(0, len(pools), 30):
        j = get("/networks/solana/pools/multi/" + ",".join(pools[i:i + 30])) or {}
        for p in j.get("data", []):
            a = p["attributes"]
            meta[a["address"]] = {"name": a.get("name"), "created": a.get("pool_created_at"),
                                  "reserve_usd": float(a.get("reserve_in_usd") or 0),
                                  "dex": (p.get("relationships", {}).get("dex", {}).get("data") or {}).get("id"),
                                  "base": (p.get("relationships", {}).get("base_token", {}).get("data") or {}).get("id")}
    done = 0
    for pool in pools:
        fn = os.path.join(OUT, pool + ".json")
        if os.path.exists(fn) and time.time() - os.path.getmtime(fn) < 6 * 3600:
            continue
        j = get(f"/networks/solana/pools/{pool}/ohlcv/minute", {"aggregate": 1, "limit": 1000, "currency": "usd"})
        if not j:
            continue
        bars = (j.get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
        bars = sorted(bars)
        with open(fn, "w") as f:
            json.dump({"meta": meta.get(pool), "src": sorted(src[pool]), "bars": bars}, f)
        done += 1
        if done % 25 == 0: print("fetched", done, flush=True)
    print("DONE fetched", done, "of", len(pools), flush=True)

if __name__ == "__main__":
    main()
