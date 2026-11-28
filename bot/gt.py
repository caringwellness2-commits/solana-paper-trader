"""GeckoTerminal public API client shared by every bot (PAPER trading only).
GeckoTerminal's free tier allows ~30 requests/min, so all processes share ONE budget:
  * a cross-process sliding-window limiter (logs/gt_bucket.json, fcntl lock), default 10 calls/min,
    with priorities: 0 = open positions (may use the whole budget, waits for its pacing slot),
    1 = entries/fills/sniper (keeps 3 spare), 2 = discovery/recorder/charts/social (keeps 6 spare);
  * a shared pool cache (data/gt_pools.json) so a pool fetched by one bot is reused by the others;
  * batched endpoints only: /pools/multi/{<=30 pools}, /tokens/multi/{<=30 mints}?include=top_pools;
  * calls are paced >= 5.5 s apart (a caller waits up to 10 s for its slot); on HTTP 429 every process backs off (8 s doubling to 64 s).
If the budget is exhausted or a call fails, GTBudget/GTError is raised: callers log and skip the
cycle. Nothing is ever invented: a pool that wasn't fetched recently is simply missing.
Pools are returned in the bots' common pair shape (pairAddress, baseToken, priceUsd, liquidity.usd,
volume.m5/h1/h6/h24, txns.m5.buys..., priceChange..., pairCreatedAt) so the strategy code is unchanged.
GeckoTerminal's own CDN caches responses for up to ~60 s, so data can be up to a minute old."""
import fcntl, json, os, time, datetime, hashlib
import requests

BASE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.geckoterminal.com/api/v2"
NET = "solana"
WSOL = "So11111111111111111111111111111111111111112"
# Measured on GitHub Actions (shared runner IPs): 24/min with bursts drew HTTP 429 on 1 in 3 calls,
# so: 12 calls/min, at least 4.5 s apart (no bursts), short shared back-off on 429.
BUDGET = int(os.environ.get("GT_BUDGET_PER_MIN", "10"))
MIN_GAP = float(os.environ.get("GT_MIN_GAP_S", "5.5"))
RESERVE = {0: 0, 1: 2, 2: 5}
LOGS = os.path.join(BASE, "logs"); DATA = os.path.join(BASE, "data")
BUCKET = os.path.join(LOGS, "gt_bucket.json")
LOCK = os.path.join(LOGS, "gt.lock")
POOLS = os.path.join(DATA, "gt_pools.json")
TOKPOOL = os.path.join(DATA, "gt_token_pool.json")
HTTPC = os.path.join(LOGS, "gt_http")
HDR = {"Accept": "application/json;version=20230302", "User-Agent": "paper-trader-sim/1.0 (paper trading only)"}
_s = requests.Session(); _s.headers.update(HDR)


class GTBudget(Exception):
    pass


class GTError(Exception):
    pass


class _Lock:
    def __enter__(self):
        os.makedirs(LOGS, exist_ok=True)
        self.f = open(LOCK, "a"); fcntl.flock(self.f, fcntl.LOCK_EX); return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN); self.f.close()


def _rj(p, d):
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return d


def _wj(p, o):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + f".tmp{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(o, f, separators=(",", ":"))
    os.replace(tmp, p)


def _acquire(prio, who):
    """Take one call slot. Waits (up to ~10 s) for the >= MIN_GAP pacing slot; raises GTBudget if
    the per-minute budget for this priority is used up or a 429 back-off is active."""
    deadline = time.time() + 10
    while True:
        now = time.time()
        with _Lock():
            b = _rj(BUCKET, {})
            calls = [t for t in b.get("calls", []) if now - t < 60]
            if now < b.get("backoff_until", 0):
                raise GTBudget(f"backing off after HTTP 429 ({b['backoff_until'] - now:.0f}s left)")
            if len(calls) >= BUDGET - RESERVE.get(prio, 6):
                b.setdefault("refused", {}); b["refused"][str(prio)] = b["refused"].get(str(prio), 0) + 1
                _wj(BUCKET, {**b, "calls": calls})
                raise GTBudget(f"GeckoTerminal budget: {len(calls)}/{BUDGET} calls in the last 60 s (priority {prio})")
            wait = MIN_GAP - (now - calls[-1]) if calls else 0
            if wait <= 0:
                calls.append(now)
                st = b.setdefault("by_who", {}); st[who] = st.get(who, 0) + 1
                b["total"] = b.get("total", 0) + 1
                _wj(BUCKET, {**b, "calls": calls})
                return
        if now + wait > deadline:
            raise GTBudget(f"GeckoTerminal pacing: no call slot within 10 s (priority {prio})")
        time.sleep(wait + 0.05 + 0.25 * prio + (os.getpid() % 7) * 0.03)  # open positions get the slot first


def _on_429(retry_after=None):
    with _Lock():
        b = _rj(BUCKET, {})
        k = min(3, b.get("k429", 0))
        wait = 8 * (2 ** k)  # 8, 16, 32, 64 s
        try:
            wait = max(wait, min(120, float(retry_after))) if retry_after else wait
        except ValueError:
            pass
        b["backoff_until"] = time.time() + wait
        b["t429"] = (b.get("t429", []) + [round(time.time())])[-60:]
        b["k429"] = k + 1; b["n429"] = b.get("n429", 0) + 1
        _wj(BUCKET, b)


def _on_ok():
    b = _rj(BUCKET, {})
    if b.get("k429"):
        with _Lock():
            b = _rj(BUCKET, {}); b["k429"] = 0; _wj(BUCKET, b)


def get(path, params=None, prio=2, who="?", ttl=0):
    """One budgeted GET. ttl>0 serves a cached response younger than ttl seconds."""
    key = None
    if ttl:
        key = os.path.join(HTTPC, hashlib.sha1((path + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest() + ".json")
        c = _rj(key, None)
        if c and time.time() - c["t"] < ttl:
            return c["d"]
    _acquire(prio, who)
    try:
        r = _s.get(API + path, params=params, timeout=(6, 15))
    except requests.RequestException as e:
        raise GTError(f"GeckoTerminal request failed: {str(e)[:120]}")
    if r.status_code == 429:
        _on_429(r.headers.get("Retry-After")); raise GTBudget("GeckoTerminal HTTP 429 (rate limited); all bots back off")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise GTError(f"GeckoTerminal HTTP {r.status_code} for {path[:80]}")
    _on_ok()
    d = r.json()
    if key:
        _wj(key, {"t": time.time(), "d": d})
    return d


def _f(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def adapt(pool, sym_by_id=None, name_by_id=None):
    """GeckoTerminal pool -> common pair dict (only real fields; absent stays absent)."""
    a = pool.get("attributes") or {}
    rel = pool.get("relationships") or {}
    bid = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
    qid = ((rel.get("quote_token") or {}).get("data") or {}).get("id", "")
    base = bid.split("_", 1)[1] if "_" in bid else bid
    quote = qid.split("_", 1)[1] if "_" in qid else qid
    name = a.get("name") or ""
    sym = (sym_by_id or {}).get(bid) or name.split(" / ")[0].strip() or base[:6]
    tok_name = (name_by_id or {}).get(bid) or name.split(" / ")[0].strip() or sym
    tx = a.get("transactions") or {}; vol = a.get("volume_usd") or {}; pc = a.get("price_change_percentage") or {}
    created = a.get("pool_created_at")
    try:
        cms = datetime.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp() * 1000 if created else None
    except Exception:
        cms = None
    return {
        "chainId": "solana", "dexId": ((rel.get("dex") or {}).get("data") or {}).get("id"),
        "pairAddress": a.get("address"), "baseToken": {"address": base, "symbol": sym, "name": tok_name},
        "quoteToken": {"address": quote},
        "priceUsd": a.get("base_token_price_usd"),
        "priceNative": a.get("base_token_price_native_currency"),  # in SOL (Solana's native currency)
        "quoteUsd": _f(a.get("quote_token_price_usd")),
        "liquidity": {"usd": _f(a.get("reserve_in_usd")) or 0},
        "volume": {k: _f(vol.get(k)) or 0 for k in ("m5", "m15", "m30", "h1", "h6", "h24")},
        "txns": {k: {"buys": (tx.get(k) or {}).get("buys", 0), "sells": (tx.get(k) or {}).get("sells", 0),
                     "buyers": (tx.get(k) or {}).get("buyers"), "sellers": (tx.get(k) or {}).get("sellers"),
                     "unique_traders": (tx.get(k) or {}).get("unique_traders")}
                 for k in ("m5", "m15", "m30", "h1", "h6", "h24")},
        "priceChange": {k: _f(pc.get(k)) or 0 for k in ("m5", "m15", "m30", "h1", "h6", "h24")},
        "pairCreatedAt": cms, "fdv": _f(a.get("fdv_usd")), "marketCap": _f(a.get("market_cap_usd")),
        "info": {}, "source": "geckoterminal", "fetched_at": time.time(),
    }


def _store(pairs):
    if not pairs:
        return
    now = time.time()
    with _Lock():
        c = _rj(POOLS, {})
        for p in pairs:
            if p.get("pairAddress"):
                c[p["pairAddress"]] = p
        c = {k: v for k, v in c.items() if now - v.get("fetched_at", 0) < 3 * 3600}
        _wj(POOLS, c)


def cached(addr, max_age):
    p = _rj(POOLS, {}).get(addr)
    return p if p and time.time() - p.get("fetched_at", 0) <= max_age else None


def pools_multi(addrs, max_age=20, prio=1, who="?", max_calls=4):
    """{pairAddress: pair} for the given pool addresses: cache hits younger than max_age, the rest
    fetched in batches of 30 (up to max_calls). Pools we could not refresh are omitted."""
    addrs = [a for a in dict.fromkeys(addrs) if a]
    c = _rj(POOLS, {})
    now = time.time()
    out = {a: c[a] for a in addrs if a in c and now - c[a].get("fetched_at", 0) <= max_age}
    need = [a for a in addrs if a not in out]
    got = []
    for i in range(0, min(len(need), 30 * max_calls), 30):
        try:
            d = get(f"/networks/{NET}/pools/multi/{','.join(need[i:i + 30])}", prio=prio, who=who) or {}
        except (GTBudget, GTError):
            if i == 0 and not out:
                raise
            break  # keep what we already have
        syms = {t["id"]: (t.get("attributes") or {}).get("symbol") for t in d.get("included") or [] if t.get("type") == "token"}
        for pool in d.get("data") or []:
            p = adapt(pool, syms); got.append(p); out[p["pairAddress"]] = p
    _store(got)
    return out


def tokens_best_pairs(mints, max_age=60, prio=2, who="?", max_calls=3):
    """{mint: deepest pair where mint is the base token} via /tokens/multi?include=top_pools
    (30 mints per call). Cache hits (token's last known top pool, fresher than max_age) are free."""
    mints = [m for m in dict.fromkeys(mints) if m and m != WSOL]
    tp = _rj(TOKPOOL, {})
    c = _rj(POOLS, {})
    now = time.time()
    out, need = {}, []
    for m in mints:
        pa = (tp.get(m) or {}).get("pool")
        p = c.get(pa) if pa else None
        if p and now - p.get("fetched_at", 0) <= max_age and now - tp[m]["t"] < 1800:
            out[m] = p
        else:
            need.append(m)
    got = []
    for i in range(0, min(len(need), 30 * max_calls), 30):
        try:
            d = get(f"/networks/{NET}/tokens/multi/{','.join(need[i:i + 30])}", {"include": "top_pools"}, prio=prio, who=who) or {}
        except (GTBudget, GTError):
            if i == 0 and not out:
                raise
            break  # keep what we already have
        attrs = {t["id"]: (t.get("attributes") or {}) for t in d.get("data") or []}
        syms = {i: a.get("symbol") for i, a in attrs.items()}
        names = {i: a.get("name") for i, a in attrs.items()}
        for pool in d.get("included") or []:
            if pool.get("type") != "pool":
                continue
            p = adapt(pool, syms, names); got.append(p)
            m = p["baseToken"]["address"]
            if m in need and (m not in out or p["liquidity"]["usd"] > out[m]["liquidity"]["usd"]):
                out[m] = p
    _store(got)
    if got:
        with _Lock():
            tp = _rj(TOKPOOL, {})
            for m, p in out.items():
                if m in need:
                    tp[m] = {"pool": p["pairAddress"], "t": now}
            tp = {k: v for k, v in tp.items() if now - v["t"] < 6 * 3600}
            _wj(TOKPOOL, tp)
    return out



INFO = os.path.join(DATA, "gt_token_info.json")


def token_info(mint, prio=2, who="?", ttl=1800):
    """GeckoTerminal /tokens/{mint}/info, fetched at most once per mint per ttl (shared file cache).
    Priority 2 so open-position refreshes stay first. Returns attributes dict or None (never invented)."""
    if not mint:
        return None
    now = time.time()
    with _Lock():
        c = _rj(INFO, {})
        e = c.get(mint)
        if e and now - e.get("t", 0) < ttl:
            return e.get("a")
    try:
        d = get(f"/networks/{NET}/tokens/{mint}/info", prio=prio, who=who, ttl=ttl)
    except (GTBudget, GTError):
        return None
    a = ((d or {}).get("data") or {}).get("attributes") or None
    if a is None:
        return None
    with _Lock():
        c = _rj(INFO, {})
        c[mint] = {"t": now, "a": a}
        c = {k: v for k, v in c.items() if now - v.get("t", 0) < 6 * 3600}
        if len(c) > 4000:
            oldest = sorted(c, key=lambda k: c[k].get("t", 0))[: len(c) - 4000]
            for k in oldest:
                c.pop(k, None)
        _wj(INFO, c)
    return a


def list_pools(path, params=None, prio=2, who="?", ttl=55):
    """A GeckoTerminal pool list (trending/new/top) -> list of pairs (also cached for other bots)."""
    d = get(path, params, prio=prio, who=who, ttl=ttl) or {}
    pairs = [adapt(p) for p in d.get("data") or []]
    _store(pairs)
    if pairs:  # remember each token's deepest known pool so later token lookups hit the cache
        now = time.time()
        with _Lock():
            tp = _rj(TOKPOOL, {}); c = _rj(POOLS, {})
            for p in pairs:
                m = p["baseToken"]["address"]; cur = c.get((tp.get(m) or {}).get("pool"))
                if not cur or cur["pairAddress"] == p["pairAddress"] or p["liquidity"]["usd"] >= cur["liquidity"]["usd"]:
                    tp[m] = {"pool": p["pairAddress"], "t": now}
            _wj(TOKPOOL, tp)
    return pairs


def sol_usd(who="?"):
    """SOL/USD: quote_token_price_usd of fresh SOL-quoted pools in the shared cache (free), else
    GeckoTerminal's simple token price (1 call, cached 60 s)."""
    c = _rj(POOLS, {})
    now = time.time()
    xs = sorted(p["quoteUsd"] for p in c.values()
                if p.get("quoteToken", {}).get("address") == WSOL and p.get("quoteUsd") and now - p.get("fetched_at", 0) < 120)
    if len(xs) >= 3:
        return xs[len(xs) // 2]
    d = get(f"/simple/networks/{NET}/token_price/{WSOL}", prio=1, who=who, ttl=60) or {}
    v = _f((((d.get("data") or {}).get("attributes") or {}).get("token_prices") or {}).get(WSOL))
    if not v:
        raise GTError("no live SOL/USD from GeckoTerminal")
    return v


def ohlcv_minute(pool, limit=60, prio=2, who="?", ttl=90):
    d = get(f"/networks/{NET}/pools/{pool}/ohlcv/minute", {"aggregate": 1, "limit": limit, "currency": "token"},
            prio=prio, who=who, ttl=ttl) or {}
    return ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []


def all_open_pools():
    """Pools held by the main portfolio AND every shadow sleeve: fetched together so one
    /pools/multi call refreshes all of them (cache shared by trader.py and shadow.py)."""
    st = _rj(os.path.join(BASE, "state.json"), {}) or {}
    lab = _rj(os.path.join(DATA, "lab_state.json"), {}) or {}
    a = [p.get("pair_address") for p in st.get("open_positions") or []]
    a += [p.get("pair") for sl in (lab.get("sleeves") or {}).values() for p in sl.get("positions") or []]
    return [x for x in dict.fromkeys(a) if x]


def budget_status():
    b = _rj(BUCKET, {})
    now = time.time()
    return {"calls_last_60s": len([t for t in b.get("calls", []) if now - t < 60]), "budget_per_min": BUDGET,
            "total_calls": b.get("total", 0), "http_429": b.get("n429", 0), "refused_by_priority": b.get("refused", {}),
            "calls_by_bot": b.get("by_who", {}), "backoff_s": max(0, round(b.get("backoff_until", 0) - now)),
            "http_429_last_10min": len([t for t in b.get("t429", []) if now - t < 600])}
