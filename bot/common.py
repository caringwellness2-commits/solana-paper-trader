"""Shared helpers for the PAPER-trading bots. No wallets, no keys, no real trades.
Data sources: DexScreener public API and RugCheck public API only."""
import json, os, time, tempfile, datetime
import requests

BASE = os.path.dirname(os.path.abspath(__file__))
DEX = "https://api.dexscreener.com"
RUG = "https://api.rugcheck.xyz"
WSOL = "So11111111111111111111111111111111111111112"
STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
           "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}  # USDT
UA = {"User-Agent": "paper-trader-sim/1.0 (paper trading only)", "Accept": "application/json"}

_session = requests.Session()
_session.headers.update(UA)


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt=None):
    return (dt or now_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def get_json(url, timeout=12, retries=3, sleep=0.0):
    """GET with timeout, retries and backoff on 429/5xx. Returns parsed JSON or raises."""
    last = None
    for attempt in range(retries):
        try:
            r = _session.get(url, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                last = RuntimeError(f"HTTP {r.status_code} for {url}")
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            time.sleep(sleep)
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            time.sleep(1 + attempt)
    raise RuntimeError(f"request failed: {url}: {last}")


def atomic_write_json(path, obj):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp_", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def sol_usd():
    """Live SOL/USD from DexScreener: deepest Solana WSOL/USDC-or-USDT pair."""
    pairs = get_json(f"{DEX}/token-pairs/v1/solana/{WSOL}")
    best = None
    for p in pairs or []:
        if p.get("chainId") != "solana":
            continue
        if p["baseToken"]["address"] == WSOL and p["quoteToken"]["address"] in STABLES:
            liq = (p.get("liquidity") or {}).get("usd") or 0
            if best is None or liq > best[0]:
                best = (liq, float(p["priceUsd"]))
    if not best or best[1] <= 0:
        raise RuntimeError("no live SOL/USD pair from DexScreener")
    return best[1]


def tokens_pairs(mints):
    """Batch pair lookup: /tokens/v1/solana/{up to 30 comma-separated mints}."""
    from concurrent.futures import ThreadPoolExecutor
    mints = list(mints)
    chunks = [",".join(mints[i:i + 30]) for i in range(0, len(mints), 30)]
    out = []
    with ThreadPoolExecutor(4) as ex:
        for res in ex.map(lambda c: get_json(f"{DEX}/tokens/v1/solana/{c}") or [], chunks):
            out.extend(res)
    return out


def pair_by_address(pair_address):
    d = get_json(f"{DEX}/latest/dex/pairs/solana/{pair_address}")
    pairs = (d or {}).get("pairs") or []
    return pairs[0] if pairs else None


def price_sol_of(pair, solusd):
    """price_sol: priceNative when quote is SOL, else priceUsd / live SOL/USD."""
    if pair["quoteToken"]["address"] == WSOL and pair.get("priceNative"):
        return float(pair["priceNative"])
    pu = pair.get("priceUsd")
    if not pu:
        return None
    return float(pu) / solusd


def pairs_by_addresses(addrs):
    """Batch live pair lookup: /latest/dex/pairs/solana/{up to 30 comma-separated pair addresses}.
    Returns {pairAddress: pair}."""
    out = {}
    addrs = [a for a in dict.fromkeys(addrs) if a]
    for i in range(0, len(addrs), 30):
        d = get_json(f"{DEX}/latest/dex/pairs/solana/{','.join(addrs[i:i + 30])}", sleep=0)
        for p in (d or {}).get("pairs") or []:
            out[p["pairAddress"]] = p
    return out
