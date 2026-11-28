#!/usr/bin/env python3
"""Shared avoid-filters, name/ticker index, creator-rug log, market-regime tags, and
buyer-velocity helpers for the strategy lab. PAPER only. No DexScreener. No invented data:
if a filter cannot be computed it is 'unknown' and does not skip."""
import json, os, re, time
from common import BASE, iso, read_json, atomic_write_json

DATA = os.path.join(BASE, "data")
NAME_INDEX = os.path.join(DATA, "name_index.json")
RUG_LOG = os.path.join(DATA, "creator_rug_log.json")
REGIME = os.path.join(DATA, "regime.json")
PUMP_COINS = os.path.join(DATA, "pump_coins.json")
CREATORS = os.path.join(DATA, "creators.json")
RC_SCOUT = os.path.join(BASE, "logs", "rugcheck_cache.json")
RC_SNIPER = os.path.join(BASE, "logs", "sniper_rc_cache.json")
SHAPE_LOG = os.path.join(DATA, "creator_tokens_shape.json")
SKIP_LOG = os.path.join(DATA, "avoid_skips.jsonl")
CAND_LOG = os.path.join(DATA, "h2h_candidates.jsonl")
TOP10_AVOID = 65.0
SINGLE_TAG = 30.0  # sensitivity tag only, not an official skip

# Sleeves that must stay unfiltered (locked test-rules.md + steering).
# Everything else in the *existing* v3 set gets the three A+ avoids; catalog R/C/H2H
# rows follow the ID index in test-rules.md (only the cut named in the row).
UNFILTERED_NAMES = {
    "snipe_loose",
    "h2h_sniper_live", "h2h_skip_fresh",
    "control_any", "ctrl_postmig_dip", "baseline_age30",
    "c_mig", "c_dip40", "c_age30", "c_rand",
    "r01", "r03", "r04", "r05", "r06", "r07", "r08", "r09", "r10", "r12",
}


def norm_text(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _ensure_data():
    os.makedirs(DATA, exist_ok=True)


def rc_report(mint):
    """Slim RugCheck report from either cache (no new HTTP)."""
    for path, key in ((RC_SCOUT, "report"), (RC_SNIPER, "r")):
        c = read_json(path, {}) or {}
        e = c.get(mint) or {}
        if e.get(key):
            return e[key]
        if e.get("report"):
            return e["report"]
    return None


def top10_ex_lp_pct(rep):
    if not rep:
        return None, None
    try:
        from scout import top10_ex_lp
        s, n = top10_ex_lp(rep)
        return (round(s, 2) if n else None), (max((h.get("pct") or 0) for h in (rep.get("topHolders") or []) or [0]) if n else None)
    except Exception:
        return None, None


def slim_creator_tokens(cts):
    """Keep mint + rug-ish flags only. Log the raw shape once (field names were unverified)."""
    if not cts:
        return []
    if not os.path.exists(SHAPE_LOG):
        _ensure_data()
        sample = cts[0] if isinstance(cts, list) and cts else cts
        try:
            atomic_write_json(SHAPE_LOG, {"logged_at": iso(), "type": type(cts).__name__,
                                          "sample": sample if not isinstance(sample, list) else sample[:2]})
        except Exception:
            pass
    out = []
    for t in (cts if isinstance(cts, list) else [cts]):
        if isinstance(t, str):
            out.append({"mint": t, "rugged": None})
            continue
        if not isinstance(t, dict):
            continue
        tok = t.get("token") if isinstance(t.get("token"), dict) else {}
        mint = t.get("mint") or t.get("address") or tok.get("mint") or tok.get("address")
        rugged = t.get("rugged")
        if rugged is None:
            rugged = tok.get("rugged")
        out.append({"mint": mint, "rugged": rugged, "score": t.get("score") or t.get("rugcheckScore") or tok.get("score")})
    return out


def _rug_log():
    return read_json(RUG_LOG, None) or {"creators": {}, "mints": {}}


def note_rugged(mint, creator=None, source="rugcheck"):
    if not mint:
        return
    _ensure_data()
    log = _rug_log()
    log["mints"][mint] = {"t": iso(), "source": source, "creator": creator}
    if creator:
        e = log["creators"].setdefault(creator, {"rugged_mints": [], "sources": []})
        if mint not in e["rugged_mints"]:
            e["rugged_mints"].append(mint)
        if source not in e["sources"]:
            e["sources"].append(source)
    atomic_write_json(RUG_LOG, log)


def prior_rug(creator, this_mint=None, this_created=None, creator_tokens=None):
    """Return (is_prior_rug, evidence or None). Unknown creator -> (None, 'unknown')."""
    if not creator:
        return None, "unknown"
    evidence = []
    log = _rug_log()
    own = (log.get("creators") or {}).get(creator) or {}
    for m in own.get("rugged_mints") or []:
        if m and m != this_mint:
            evidence.append({"mint": m, "source": "own_log"})
    for t in slim_creator_tokens(creator_tokens) if creator_tokens else []:
        m = t.get("mint")
        if not m or m == this_mint:
            continue
        if t.get("rugged") is True or (m in (log.get("mints") or {})):
            evidence.append({"mint": m, "source": "creatorTokens" if t.get("rugged") else "own_log"})
    return (True, evidence) if evidence else (False, None)


def update_name_index(mint, symbol=None, name=None, vol=0, liq=0, image_uri=None, t=None):
    if not mint:
        return
    _ensure_data()
    idx = read_json(NAME_INDEX, None) or {"symbols": {}, "names": {}, "images": {}}
    t = t or time.time()
    def add(bucket, key, rec):
        if not key:
            return
        lst = idx[bucket].setdefault(key, [])
        for e in lst:
            if e["mint"] == mint:
                e["vol"] = max(e.get("vol") or 0, vol or 0)
                e["liq"] = max(e.get("liq") or 0, liq or 0)
                if name:
                    e["name"] = name
                return
        lst.append(rec)
        lst.sort(key=lambda x: x.get("t") or 0)
        if len(lst) > 8:
            del lst[8:]
    rec = {"mint": mint, "symbol": symbol, "name": name, "t": t, "vol": vol or 0, "liq": liq or 0}
    add("symbols", norm_text(symbol), rec)
    add("names", norm_text(name) if name and norm_text(name) != norm_text(symbol) else None, rec)
    if image_uri:
        imgs = idx["images"].setdefault(image_uri, [])
        if mint not in imgs:
            imgs.append(mint)
    # cap index size
    for b in ("symbols", "names"):
        if len(idx[b]) > 40000:
            # drop oldest keys
            keys = sorted(idx[b], key=lambda k: (idx[b][k][0].get("t") if idx[b][k] else 0))
            for k in keys[: len(idx[b]) - 40000]:
                idx[b].pop(k, None)
    atomic_write_json(NAME_INDEX, idx)


def copycat_rank(mint, symbol=None, name=None, image_uri=None):
    """Rank 1 = earliest in the name/symbol cluster (original). Rank >= 2 is a copycat.
    Returns (rank, cluster_size, image_match_mints)."""
    idx = read_json(NAME_INDEX, None) or {"symbols": {}, "names": {}, "images": {}}
    cluster = {}
    for key, bucket in ((norm_text(symbol), "symbols"), (norm_text(name), "names")):
        if not key:
            continue
        for e in idx.get(bucket, {}).get(key) or []:
            cluster[e["mint"]] = min(cluster.get(e["mint"], e.get("t") or time.time()), e.get("t") or time.time())
    if mint not in cluster:
        cluster[mint] = time.time()
    ordered = sorted(cluster, key=lambda m: cluster[m])
    rank = ordered.index(mint) + 1 if mint in ordered else len(ordered)
    img_hits = [m for m in (idx.get("images") or {}).get(image_uri or "", []) if m != mint]
    return rank, len(cluster), img_hits


def applies_avoid_filters(cfg):
    if cfg.get("apply_avoid_filters") is False or cfg.get("control"):
        return False
    if cfg["name"] in UNFILTERED_NAMES:
        return False
    return bool(cfg.get("apply_avoid_filters", True))


def avoid_reasons(mint, meta=None):
    """Official H2H-A+ avoids. Returns (skip_reason or None, tags dict).
    Missing data => unknown, do not skip."""
    meta = meta or {}
    tags = {"top10": None, "top10_source": None, "single_holder": None, "prior_rug": None,
            "copycat_rank": None, "copycat_cluster": None, "copycat_image": False, "unknown": []}
    # 1. top-10 non-pool
    top10 = meta.get("top10")
    src = "rugcheck"
    if top10 is None:
        rep = meta.get("rc") or rc_report(mint)
        top10, single = top10_ex_lp_pct(rep)
        tags["single_holder"] = single
        if top10 is None:
            gt10 = meta.get("gt_top10")
            if gt10 is not None:
                top10, src = gt10, "gt_unadjusted"
            else:
                tags["unknown"].append("top10")
    tags["top10"] = top10
    tags["top10_source"] = src if top10 is not None else None
    if top10 is not None and top10 >= TOP10_AVOID:
        return f"top-10 non-pool holders {top10:.1f}% >= {TOP10_AVOID:.0f}%", tags
    if tags.get("single_holder") is not None and tags["single_holder"] >= SINGLE_TAG:
        tags["single_holder_flag"] = True  # sensitivity only

    # 2. prior-rug creator
    creator = meta.get("creator")
    pr, ev = prior_rug(creator, this_mint=mint, creator_tokens=meta.get("creator_tokens"))
    tags["prior_rug"] = pr
    tags["prior_rug_evidence"] = ev
    if pr is None:
        tags["unknown"].append("prior_rug")
    elif pr:
        return "creator has a prior rug", tags

    # 3. copycat name/symbol (rank >= 2). Official: earliest is allowed.
    rank, size, img = copycat_rank(mint, meta.get("symbol"), meta.get("name"), meta.get("image_uri"))
    tags["copycat_rank"] = rank
    tags["copycat_cluster"] = size
    tags["copycat_image"] = bool(img)
    if rank >= 2:
        return f"copycat {meta.get('symbol') or mint[:6]} (rank {rank} of {size})", tags
    return None, tags


def log_skip(name, mint, reason, tags=None):
    _ensure_data()
    with open(SKIP_LOG, "a") as f:
        f.write(json.dumps({"t": iso(), "sleeve": name, "mint": mint, "reason": reason, "tags": tags or {}},
                           separators=(",", ":")) + "\n")


def log_candidate(row):
    _ensure_data()
    row = dict(row)
    row.setdefault("t", iso())
    with open(CAND_LOG, "a") as f:
        f.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")


def update_regime(launches_1h=None, graduates_1h=None, sol_usd=None, seen=0):
    """Market-wide regime as a stratifier only (never an entry trigger). No DexScreener metas."""
    _ensure_data()
    r = read_json(REGIME, None) or {"history": []}
    now = time.time()
    if launches_1h is not None:
        r["launches_1h"] = launches_1h
    if graduates_1h is not None:
        r["graduates_1h"] = graduates_1h
    if sol_usd is not None:
        r["sol_usd"] = sol_usd
    r["updated_at"] = iso()
    r["utc_hour"] = time.gmtime(now).tm_hour
    hist = r.setdefault("history", [])
    hist.append([round(now), r.get("launches_1h"), r.get("graduates_1h"), r.get("sol_usd")])
    r["history"] = [h for h in hist if now - h[0] <= 7 * 86400][-2000:]
    xs = [h[1] for h in r["history"] if h[1] is not None]
    med = sorted(xs)[len(xs) // 2] if len(xs) >= 12 else None
    cur = r.get("launches_1h")
    if med and med > 0 and cur is not None:
        r["bucket"] = "hot" if cur >= 1.5 * med else "cold" if cur <= 0.6 * med else "normal"
    else:
        r["bucket"] = "unknown"
    r["launches_1h_median"] = med
    atomic_write_json(REGIME, r)
    return r


def current_regime():
    r = read_json(REGIME, None) or {}
    return {"bucket": r.get("bucket") or "unknown", "launches_1h": r.get("launches_1h"),
            "graduates_1h": r.get("graduates_1h"), "sol_usd": r.get("sol_usd"),
            "utc_hour": r.get("utc_hour") if r.get("utc_hour") is not None else time.gmtime().tm_hour}


def buyer_velocity(tx):
    """SOL-weighted distinct-buyer velocity proxy from a GeckoTerminal txns window:
    buyers / unique_traders. None if either field is missing (never invented)."""
    if not tx:
        return None
    b, u = tx.get("buyers"), tx.get("unique_traders")
    if b is None or not u:
        return None
    try:
        return round(float(b) / float(u), 4)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def pump_coin(mint):
    return ((read_json(PUMP_COINS, {}) or {}).get(mint)) or {}


def token_info_slim(mint, who="lab", fetch=True):
    """Holder / dev / graduation fields from the shared GeckoTerminal token-info cache.
    Fetch at most once per mint (ttl 30 min). On budget miss return None fields, never invent."""
    a = None
    if mint and fetch:
        try:
            import gt
            a = gt.token_info(mint, prio=2, who=who, ttl=1800)
        except Exception:
            a = None
    if not a:
        # stale/cached only
        try:
            import gt
            c = gt._rj(gt.INFO, {}) if hasattr(gt, "INFO") else {}
            a = ((c.get(mint) or {}).get("a"))
        except Exception:
            a = None
    if not a:
        return {"holder_count": None, "top10_gt": None, "dev_holding_pct": None,
                "mint_authority": None, "freeze_authority": None, "is_honeypot": None,
                "graduated_at": None, "token_info": False}
    holders = a.get("holders") or {}
    dist = holders.get("distribution_percentage") or {}
    lp = a.get("launchpad_details") or {}
    completed_at = lp.get("completed_at")
    return {
        "holder_count": holders.get("count"),
        "top10_gt": dist.get("top_10"),
        "dev_holding_pct": a.get("developer_holding_percentage"),
        "mint_authority": a.get("mint_authority"),
        "freeze_authority": a.get("freeze_authority"),
        "is_honeypot": a.get("is_honeypot"),
        "graduated_at": completed_at,
        "graduation_pct": lp.get("graduation_percentage"),
        "token_info": True,
    }


def entry_fields(mint, meta=None, fetch_info=False, who="lab"):
    """Fields test-rules.md names for R01–R12, logged at entry. Creator past-rug is included
    only when already in our rug log or a cached RugCheck report (else null, no extra calls).
    Graduation/migration time comes from pump.fun metadata we already store, or GT token info;
    PumpPortal is not used (user has not approved that feed)."""
    meta = meta or {}
    ti = token_info_slim(mint, who=who, fetch=fetch_info)
    rc = meta.get("rc") or rc_report(mint)
    top10_rc, single = top10_ex_lp_pct(rc) if rc else (meta.get("top10"), None)
    if top10_rc is None:
        top10_rc = meta.get("top10")
    pc = pump_coin(mint)
    created = meta.get("created") or pc.get("created")
    migrated = pc.get("pool_created") or None
    # GT launchpad completed_at may be an ISO string
    if not migrated and ti.get("graduated_at"):
        migrated = ti.get("graduated_at")
    pr, ev = None, None
    creator = meta.get("creator") or (rc or {}).get("creator") or pc.get("creator")
    if creator or (rc or {}).get("creatorTokens"):
        pr, ev = prior_rug(creator, this_mint=mint, creator_tokens=(rc or {}).get("creatorTokens"))
    # if we have no creator and no cached tokens, leave prior_rug null (not "unknown skip")
    risks = None
    if rc:
        risks = [{"name": r.get("name"), "level": r.get("level")} for r in (rc.get("risks") or [])[:12]]
    return {
        "holder_count": ti.get("holder_count"),
        "top10_gt": ti.get("top10_gt"),
        "top10_rc": top10_rc,
        "top10_source": "rugcheck" if top10_rc is not None else ("gt_unadjusted" if ti.get("top10_gt") is not None else None),
        "single_holder_pct": single,
        "dev_holding_pct": ti.get("dev_holding_pct"),
        "is_honeypot": ti.get("is_honeypot") if ti.get("is_honeypot") is not None else None,
        "rc_rugged": (rc or {}).get("rugged") if rc else None,
        "rc_danger": [r["name"] for r in (risks or []) if (r.get("level") or "").lower() == "danger"] if risks is not None else None,
        "rc_risks": risks,
        "insiders": (rc or {}).get("graphInsidersDetected") if rc else meta.get("insiders"),
        "insider_networks_n": len(rc.get("insiderNetworks") or []) if rc else None,
        "creator": creator,
        "prior_rug": pr,  # True/False, or None if not cheaply available
        "prior_rug_evidence": ev,
        "created_at": created,
        "migrated_at": migrated,
        "grad_gap_s": meta.get("grad_gap_s"),
        "complete": meta.get("complete") if meta.get("complete") is not None else pc.get("complete"),
        "dex": meta.get("dex"),
        "token_info_ok": ti.get("token_info"),
    }
