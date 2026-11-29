"""Shared helpers for the PAPER-trading bots. No wallets, no keys, no real trades.
Data sources: GeckoTerminal public API (prices, liquidity, volume, txns, pools; see gt.py),
RugCheck public API, pump.fun public API."""
import json, os, time, tempfile, datetime
import requests

BASE = os.path.dirname(os.path.abspath(__file__))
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


import sys as _sys
import gt as _gt
_WHO = os.path.basename(_sys.argv[0] or "?").replace(".py", "")


def sol_usd():
    """Live SOL/USD from GeckoTerminal (shared cache first); if GeckoTerminal is rate-limited, the
    live Jupiter Price v3 value cached by jupfresh.py (<= 120 s old), else one direct Jupiter call."""
    try:
        return _gt.sol_usd(who=_WHO)
    except Exception as e:
        st = read_json(os.path.join(BASE, "data", "jup_state.json"), {}) or {}
        if st.get("sol_usd") and time.time() - (st.get("sol_usd_ts") or 0) < 120:
            return float(st["sol_usd"])
        try:
            import json as _j, urllib.request as _u
            w = "So11111111111111111111111111111111111111112"
            req = _u.Request(f"https://lite-api.jup.ag/price/v3?ids={w}", headers={"User-Agent": "paper-trader/1.0"})
            v = ((_j.loads(_u.urlopen(req, timeout=8).read()) or {}).get(w) or {}).get("usdPrice")
            if v:
                return float(v)
        except Exception:
            pass
        raise e


def tokens_pairs(mints, max_age=60, prio=2, max_calls=3):
    """Deepest pool per mint (mint = base token) from GeckoTerminal /tokens/multi (30 per call)."""
    return list(_gt.tokens_best_pairs(mints, max_age=max_age, prio=prio, who=_WHO, max_calls=max_calls).values())


def pair_by_address(pair_address, max_age=20, prio=1):
    return _gt.pools_multi([pair_address], max_age=max_age, prio=prio, who=_WHO).get(pair_address)


def pairs_by_addresses(addrs, max_age=20, prio=1, max_calls=4):
    """{pairAddress: pair} from GeckoTerminal /pools/multi (30 per call) + shared cache."""
    return _gt.pools_multi(addrs, max_age=max_age, prio=prio, who=_WHO, max_calls=max_calls)


def price_sol_of(pair, solusd):
    """price in SOL: GeckoTerminal's native-currency price (SOL on Solana), else priceUsd / SOL/USD."""
    if pair.get("priceNative"):
        return float(pair["priceNative"])
    pu = pair.get("priceUsd")
    if not pu or not solusd:
        return None
    return float(pu) / solusd
