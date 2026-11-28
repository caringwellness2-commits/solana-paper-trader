#!/usr/bin/env python3
"""Scout: finds Solana tokens and overwrites candidates.json. NEVER trades.
PAPER project only. Live public data only (DexScreener + RugCheck).

Universe + safety filters come from strategy_lib (strategy "flow-survivor"; see that file):
  pair age within [age_min_minutes, age_max_minutes]; liquidity >= liquidity_min_usd;
  1h volume >= volume_1h_min_usd; RugCheck: no "danger" risk, mint + freeze authority
  revoked, top-10 holders excluding LP/AMM/market accounts < top10_max_pct.
No score: `score` is null. Output: every passing token, ordered by volume_1h_usd desc.
The entry signal (5m flow/momentum) is evaluated by trader.py on live data.
"""
import math, os, sys, time, json, traceback, threading
from concurrent.futures import ThreadPoolExecutor
from common import (BASE, DEX, RUG, WSOL, STABLES, get_json, atomic_write_json, iso, now_utc,
                    sol_usd, tokens_pairs, price_sol_of)
from strategy_lib import load_params

OUT = os.path.join(BASE, "candidates.json")
LOG = os.path.join(BASE, "logs", "scout.log")
RC_CACHE = os.path.join(BASE, "logs", "rugcheck_cache.json")
RC_TTL = 600  # seconds: reuse a RugCheck report for 10 min to respect its rate limits
MAX_RC_CALLS = 12  # per run (scout every 30 s; reports cached 10 min; ~24 calls/min max)
RC_WORKERS = 2  # parallel RugCheck requests

SEARCH_TERMS = ["pump", "solana", "SOL", "pumpswap", "raydium", "meteora", "bonk", "meme", "WSOL"]


def log(msg):
    line = f"{iso()} {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f:
        f.write(line + "\n")


def lin(x, x0, x1, y0, y1):
    if x1 == x0:
        return y0
    t = max(0.0, min(1.0, (x - x0) / (x1 - x0)))
    return y0 + t * (y1 - y0)


GT = "https://api.geckoterminal.com/api/v2"  # free public API, no key (~30 req/min)
GT_LISTS = ["trending_pools?page=1", "new_pools?page=1", "pools?page=1&sort=h24_volume_usd_desc"]
PROFILE_EPS = ["/token-profiles/latest/v1", "/token-boosts/latest/v1", "/token-boosts/top/v1",
               "/community-takeovers/latest/v1"]


def discover_mints():
    """All 7 discovery calls in parallel. At one scout run per minute this is 4 req/min on the
    60/min profile/boost endpoints; searches + batch lookups ~15-25 req/min on the 300/min endpoints."""
    mints, errors = [], []
    urls = [("ep", ep, DEX + ep) for ep in PROFILE_EPS] + \
           [("q", q, f"{DEX}/latest/dex/search?q={q}") for q in SEARCH_TERMS] + \
           [("gt", g, f"{GT}/networks/solana/{g}") for g in GT_LISTS]

    def fetch(u):
        try:
            return u, get_json(u[2]), None
        except Exception as e:
            return u, None, e
    with ThreadPoolExecutor(len(urls)) as ex:
        results = list(ex.map(fetch, urls))
    for (kind, name, _), data, err in results:
        if err:
            errors.append(f"{name}: {err}"); continue
        if kind == "ep":
            for it in data or []:
                if it.get("chainId") == "solana" and it.get("tokenAddress"):
                    mints.append(it["tokenAddress"])
        elif kind == "gt":
            for pool in (data or {}).get("data") or []:
                bid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                if bid.startswith("solana_"):
                    mints.append(bid[len("solana_"):])
        else:
            for p in (data or {}).get("pairs") or []:
                if p.get("chainId") == "solana":
                    mints.append(p["baseToken"]["address"])
    seen, uniq = set(), []
    for m in mints:
        if m not in seen and m != WSOL and m not in STABLES:
            seen.add(m)
            uniq.append(m)
    return uniq, errors


def best_pairs(mints):
    """Deepest-liquidity Solana pair per mint where the mint is the BASE token."""
    best = {}
    for p in tokens_pairs(mints):
        if p.get("chainId") != "solana":
            continue
        m = p["baseToken"]["address"]
        if m not in mints:
            continue
        liq = (p.get("liquidity") or {}).get("usd") or 0
        if m not in best or liq > ((best[m].get("liquidity") or {}).get("usd") or 0):
            best[m] = p
    return best


_rc_lock = threading.Lock()


def rugcheck(mint, cache, budget):
    with _rc_lock:
        c = cache.get(mint)
        if c and time.time() - c["ts"] < RC_TTL:
            return c["report"]
        if budget[0] <= 0:
            return None
        budget[0] -= 1
    # get_json backs off 2s/4s on HTTP 429 and retries
    rep = get_json(f"{RUG}/v1/tokens/{mint}/report", timeout=20, sleep=0.2)
    slim = {k: rep.get(k) for k in ("mintAuthority", "freezeAuthority", "risks", "topHolders",
                                     "markets", "knownAccounts", "rugged", "graphInsidersDetected")}
    with _rc_lock:
        cache[mint] = {"ts": time.time(), "report": slim}
    return slim


def top10_ex_lp(rep):
    """Sum pct of top-10 holders after removing LP / AMM / market accounts."""
    excl = set()
    for addr, info in (rep.get("knownAccounts") or {}).items():
        if (info or {}).get("type") == "AMM":
            excl.add(addr)
    for mk in rep.get("markets") or []:
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if mk.get(k):
                excl.add(mk[k])
        for k in ("liquidityAAccount", "liquidityBAccount"):
            o = (mk.get(k) or {}).get("owner")
            if o:
                excl.add(o)
    holders = [h for h in (rep.get("topHolders") or [])
               if h.get("address") not in excl and h.get("owner") not in excl]
    holders.sort(key=lambda h: h.get("pct") or 0, reverse=True)
    return sum((h.get("pct") or 0) for h in holders[:10]), len(rep.get("topHolders") or [])


def main():
    t0 = time.time()
    rej = {k: 0 for k in ["no_pair", "age", "liquidity", "volume_1h",
                          "rugcheck_unavailable", "rugcheck_danger", "mint_authority",
                          "freeze_authority", "top10_concentration", "no_holder_data", "no_price"]}
    P, _meta = load_params()
    try:
        solusd = sol_usd()
    except Exception as e:
        log(f"SKIP cycle: SOL/USD unavailable ({e}); candidates.json left unchanged")
        return 0
    mints, errs = discover_mints()
    for e in errs:
        log(f"discovery warning: {e}")
    if not mints:
        log("SKIP cycle: DexScreener discovery returned nothing; candidates.json left unchanged")
        return 0
    try:
        pairs = best_pairs(mints)
    except Exception as e:
        log(f"SKIP cycle: pair lookup failed ({e}); candidates.json left unchanged")
        return 0

    nowms = time.time() * 1000
    pre = []
    for m in mints:
        p = pairs.get(m)
        if not p or not p.get("pairCreatedAt"):
            rej["no_pair"] += 1; continue
        age_min = (nowms - p["pairCreatedAt"]) / 60000
        liq = (p.get("liquidity") or {}).get("usd") or 0
        vol = (p.get("volume") or {}).get("h1") or 0
        ch = (p.get("priceChange") or {}).get("h1") or 0
        if not (P["age_min_minutes"] <= age_min <= P["age_max_minutes"]):
            rej["age"] += 1; continue
        if liq < P["liquidity_min_usd"]:
            rej["liquidity"] += 1; continue
        if vol < P["volume_1h_min_usd"]:
            rej["volume_1h"] += 1; continue
        pre.append((m, p, age_min, liq, vol, ch))

    cache = {}
    try:
        cache = json.load(open(RC_CACHE))
    except Exception:
        pass
    cache = {k: v for k, v in cache.items() if time.time() - v.get("ts", 0) < RC_TTL}
    budget = [MAX_RC_CALLS]
    out = []
    pre.sort(key=lambda x: -x[4])

    def rc(m):
        try:
            return rugcheck(m, cache, budget)
        except Exception as e:
            log(f"rugcheck error {m}: {e}")
            return None
    with ThreadPoolExecutor(RC_WORKERS) as ex:
        reps = list(ex.map(rc, [x[0] for x in pre]))
    for (m, p, age_min, liq, vol, ch), rep in zip(pre, reps):
        if rep is None:
            rej["rugcheck_unavailable"] += 1; continue
        risks = rep.get("risks") or []
        danger = [r.get("name") for r in risks if (r.get("level") or "").lower() == "danger"]
        warns = [r.get("name") for r in risks if (r.get("level") or "").lower() == "warn"]
        if danger or rep.get("rugged"):
            rej["rugcheck_danger"] += 1; continue
        if rep.get("mintAuthority") is not None:
            rej["mint_authority"] += 1; continue
        if rep.get("freezeAuthority") is not None:
            rej["freeze_authority"] += 1; continue
        top10, nh = top10_ex_lp(rep)
        if nh == 0:
            rej["no_holder_data"] += 1; continue
        if top10 >= P["top10_max_pct"]:
            rej["top10_concentration"] += 1; continue
        ps = price_sol_of(p, solusd)
        if not ps or not p.get("priceUsd"):
            rej["no_price"] += 1; continue
        notes = [f"top10 ex-LP {top10:.1f}%", "mint+freeze revoked"]
        notes += [f"warn: {w}" for w in warns] or ["no RugCheck warnings"]
        out.append({
            "symbol": p["baseToken"].get("symbol"),
            "mint": m,
            "pair_address": p["pairAddress"],
            "price_usd": float(p["priceUsd"]),
            "price_sol": ps,
            "liquidity_usd": liq,
            "volume_1h_usd": vol,
            "price_change_1h_pct": ch,
            "age_minutes": round(age_min, 1),
            "risk_notes": "; ".join(notes),
            "score": None,
            "top10_ex_lp_pct": round(top10, 2),
            "insiders_detected": rep.get("graphInsidersDetected"),
            "found_at": iso(),
        })
    try:
        atomic_write_json(RC_CACHE, cache)
    except Exception:
        pass
    if pre and rej["rugcheck_unavailable"] == len(pre):
        log(f"SKIP cycle: RugCheck unavailable for all {len(pre)} tokens that passed market filters; "
            f"candidates.json left unchanged. rejected={json.dumps(rej)}")
        return 0
    out.sort(key=lambda c: -c["volume_1h_usd"])
    atomic_write_json(OUT, out)
    log(f"scan done in {time.time()-t0:.0f}s: discovered={len(mints)} pairs_found={len(pairs)} "
        f"passed_market_filters={len(pre)} rugcheck_calls={MAX_RC_CALLS-budget[0]} "
        f"kept={len(out)} sol_usd={solusd} rejected={json.dumps(rej)}")
    for c in out[:3]:
        log(f"  top: {c['symbol']} liq=${c['liquidity_usd']:.0f} "
            f"vol1h=${c['volume_1h_usd']:.0f} ch1h={c['price_change_1h_pct']}%")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("scout crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
