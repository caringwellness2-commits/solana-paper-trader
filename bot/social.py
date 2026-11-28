"""Social analysis for a token (PAPER project; read-only public data, no accounts, never the
user's X account). Sources: DexScreener pair `info` (websites, socials) and, for pump.fun coins,
the coin's public metadata JSON (metadata_uri recorded by sniper.py: twitter/telegram/website/
description). Checks:
  * links present (count, which platforms)
  * website reachable (HTTP GET < 400 within 5 s)
  * recycled links: the same normalised link used by another mint (data/social_index.json)
  * X link type: a profile is fine; a link to a single tweet (/status/) is a known negative trait
  * description length (pump.fun metadata)
  * serial creator: creator launched >= 3 coins in 24 h (seen by sniper.py; data/creators.json)
X account age / post activity: no free unauthenticated endpoint exists, so it is recorded as
"unavailable" rather than guessed. Results cached 30 min per mint (data/social_cache.json)."""
import json, os, re, time
import requests
from common import BASE, read_json, atomic_write_json

CACHE = os.path.join(BASE, "data", "social_cache.json")
INDEX = os.path.join(BASE, "data", "social_index.json")
WATCH = os.path.join(BASE, "data", "sniper_watch.json")
CREATORS = os.path.join(BASE, "data", "creators.json")
TTL = 1800
UA = {"User-Agent": "Mozilla/5.0 (paper-trader research bot; read-only)"}


def norm(u):
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://(www\.)?", "", u).rstrip("/")
    u = u.replace("twitter.com/", "x.com/")
    return u


def reachable(url):
    try:
        r = requests.get(url, headers=UA, timeout=5, allow_redirects=True, stream=True)
        r.close()
        return r.status_code < 400
    except Exception:
        return False


def analyze(mint, pair, budget):
    """Returns a dict of social facts + `ok` and `reasons`. `budget` = [n] network checks left."""
    cache = read_json(CACHE, {}) or {}
    c = cache.get(mint)
    if c and time.time() - c["ts"] < TTL:
        return c["r"]
    if budget[0] <= 0:
        return None
    budget[0] -= 1
    info = (pair or {}).get("info") or {}
    links = {}
    for w in info.get("websites") or []:
        links.setdefault("website", w.get("url"))
    for s in info.get("socials") or []:
        t = (s.get("type") or "").lower()
        links.setdefault("x" if t in ("twitter", "x") else t, s.get("url"))
    desc_len = None
    w = (read_json(WATCH, {}) or {}).get(mint) or {}
    if w.get("metadata_uri"):
        try:
            md = requests.get(w["metadata_uri"], headers=UA, timeout=5).json()
            for k, key in (("twitter", "x"), ("telegram", "telegram"), ("website", "website")):
                if md.get(k):
                    links.setdefault(key, md[k])
            desc_len = len((md.get("description") or "").split())
        except Exception:
            pass
    r = {"links": links, "n_links": len(links), "desc_words": desc_len, "x_account_age": "unavailable (no free public endpoint)"}
    reasons = []
    if links.get("website"):
        r["website_reachable"] = reachable(links["website"])
        if not r["website_reachable"]:
            reasons.append("website unreachable")
    x = links.get("x") or ""
    r["x_single_tweet"] = "/status/" in x
    if r["x_single_tweet"]:
        reasons.append("X link points to a single tweet, not a profile")
    idx = read_json(INDEX, {}) or {}
    recycled = []
    for k, u in links.items():
        n = norm(u)
        if not n or n in ("x.com", "t.me", "pump.fun"):
            continue
        owners = idx.setdefault(n, [])
        if mint not in owners:
            owners.append(mint)
        if len([o for o in owners if o != mint]) > 0:
            recycled.append(k)
    atomic_write_json(INDEX, idx)
    r["recycled_links"] = recycled
    if recycled:
        reasons.append("recycled link(s) used by another token: " + ",".join(recycled))
    cr = w.get("creator")
    if cr:
        n = len(((read_json(CREATORS, {}) or {}).get(cr)) or [])
        r["creator_launches_24h"] = n
        if n >= 3:
            reasons.append(f"serial creator ({n} launches in 24 h)")
    if not links:
        reasons.append("no social links")
    r["ok"] = not reasons
    r["reasons"] = reasons
    r["summary"] = (f"{len(links)} links ({','.join(sorted(links))})" + (f", website {'up' if r.get('website_reachable') else 'down'}" if links.get('website') else "")
                    + (f", recycled {recycled}" if recycled else "") + (", X=single tweet" if r["x_single_tweet"] else "")
                    + (f", desc {desc_len} words" if desc_len is not None else ""))
    cache = {k: v for k, v in cache.items() if time.time() - v["ts"] < TTL}
    cache[mint] = {"ts": time.time(), "r": r}
    atomic_write_json(CACHE, cache)
    return r
