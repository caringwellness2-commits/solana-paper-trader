#!/usr/bin/env python3
"""Sniper scout: detects the newest Solana tokens as fast as free public sources allow and runs
an automated 'research' check before the trader may buy. NEVER trades itself; writes
sniper_signals.json (trader.py executes, sole writer of state.json). PAPER project only.

Sources (all free, no account): PumpDev subscribeNewToken (primary launch feed; optional
PUMPDEV_API_KEY), PumpPortal subscribeMigration (dedupe), then pump.fun public frontend API
(newest coins + recently traded, with created_timestamp) and GeckoTerminal new_pools
(pool_created_at; CDN-cached ~60 s) as poll fallback. Prices for open/pending positions come
from accountSubscribe reserve updates; GeckoTerminal / Jupiter v3 are backup.
Detection latency = first time we saw it - its creation time; measured and logged
(data/sniper_detections.jsonl).

Research (all must pass for a buy signal): GeckoTerminal-priced pool with liquidity >= $12k,
>= 30 txns in 5m with >= 60% buys, 5m change -5%..+40%, at least one social/website link in the
pump.fun metadata; RugCheck: no danger risk, mint+freeze revoked, top-10 ex-LP < 30%,
creator holds < 5%, LP locked/burned >= 90% when reported, insider-graph count <= 30.
Watches each coin for 30 min after creation; re-checks every run while it is young."""
import json, os, sys, time, traceback, datetime
from concurrent.futures import ThreadPoolExecutor
from common import BASE, RUG, iso, get_json, atomic_write_json, read_json, tokens_pairs
import gt
from strategy_lib import SLEEVES
from scout import top10_ex_lp
import social

C = SLEEVES["sniper"]
OUT = os.path.join(BASE, "sniper_signals.json")
LOG = os.path.join(BASE, "logs", "sniper.log")
WATCH = os.path.join(BASE, "data", "sniper_watch.json")
DET = os.path.join(BASE, "data", "sniper_detections.jsonl")
RCC = os.path.join(BASE, "logs", "sniper_rc_cache.json")
CREATORS = os.path.join(BASE, "data", "creators.json")
PUMP_COINS = os.path.join(BASE, "data", "pump_coins.json")
PUMP = "https://frontend-api-v3.pump.fun/coins"
GT = "https://api.geckoterminal.com/api/v2"
MAX_RC = 2      # RugCheck reports per run (scout uses its own budget)
RC_TTL = 300


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def _record_detect_latency(mint, w):
    """Write launch→detect once we have both timestamps (often created is back-filled from pump.fun)."""
    if not w or not w.get("created") or not w.get("detected"):
        return
    if w.get("_lat_logged"):
        return
    w["_lat_logged"] = True
    l = round(w["detected"] - w["created"], 2)
    try:
        os.makedirs(os.path.dirname(DET), exist_ok=True)
        with open(DET, "a") as f:
            f.write(json.dumps({"t": iso(), "mint": mint, "source": w.get("source"), "latency_s": l,
                                "detected": w.get("detected"), "created": w.get("created"),
                                "backfilled": True}) + "\n")
    except OSError:
        pass
    if (w.get("source") or "") in ("pumpdev", "pumpportal"):
        try:
            import feeds as _feeds
            _feeds.record_latency("launch_to_detect", l, source=w.get("source"), mint=mint)
        except Exception:
            pass


def fetch(url):
    try:
        return get_json(url, timeout=8, retries=2)
    except Exception as e:
        return e


def main():
    t0 = time.time()
    watch = read_json(WATCH, {}) or {}
    now = time.time()
    creators = read_json(CREATORS, {}) or {}
    pump_coins = read_json(PUMP_COINS, {}) or {}
    # Live launch feed (PumpDev new-token, PumpPortal migrations) — detected at receipt, not poll.
    new_det, errs = [], []
    launches = read_json(os.path.join(BASE, "data", "feed_launches.json"), {}) or {}
    for m, ev in (launches or {}).items():
        receipt = ev.get("receipt_ts") or ev.get("detected") or ev.get("ts")
        if not m or not receipt or now - receipt > C["max_age_min"] * 60:
            continue
        created = ev.get("created_ts")
        src = ev.get("source") or "pumpdev"
        if m not in watch:
            watch[m] = {"symbol": ev.get("symbol") or "?", "created": created, "detected": receipt,
                        "source": src, "creator": ev.get("creator"), "name": ev.get("name"),
                        "bonding_curve": ev.get("bondingCurveKey")}
            new_det.append((m, watch[m]))
        else:
            w = watch[m]
            if created and not w.get("created"):
                w["created"] = created
            if receipt < (w.get("detected") or receipt):
                w["detected"] = receipt
                if w.get("source") not in ("pumpdev", "pumpportal"):
                    w["source"] = src
        if ev.get("bondingCurveKey") or ev.get("creator") or ev.get("complete"):
            pc = pump_coins.setdefault(m, {})
            pc.update({k: v for k, v in {
                "symbol": ev.get("symbol") or pc.get("symbol"),
                "name": ev.get("name") or pc.get("name"),
                "creator": ev.get("creator") or pc.get("creator"),
                "created": created or pc.get("created"),
                "complete": ev.get("complete") or pc.get("complete"),
                "bonding_curve": ev.get("bondingCurveKey") or pc.get("bonding_curve"),
                "pump_swap_pool": ev.get("pool") or pc.get("pump_swap_pool"),
                "seen": now,
            }.items() if v is not None})
    urls = {
        "pump_new": f"{PUMP}?offset=0&limit=50&sort=created_timestamp&order=DESC&includeNsfw=false",
        "pump_active": f"{PUMP}?offset=0&limit=50&sort=last_trade_timestamp&order=DESC&includeNsfw=false",
    }
    with ThreadPoolExecutor(len(urls)) as ex:
        res = dict(zip(urls, ex.map(fetch, urls.values())))
    # GeckoTerminal new_pools: CDN-cached ~60 s and the budget is shared, so at most every ~60 s
    if int(now // 5) % 12 == 0:
        try:
            res["gt_new"] = gt.list_pools("/networks/solana/new_pools", {"page": 1}, prio=1, who="sniper", ttl=25)
        except Exception as e:
            res["gt_new"] = e
    det_t = time.time()
    for k, v in res.items():
        if isinstance(v, Exception):
            errs.append(f"{k}: {str(v)[:80]}")
    for k in ("pump_new", "pump_active"):
        v = res.get(k)
        if isinstance(v, list):
            for c in v:
                m, ct = c.get("mint"), c.get("created_timestamp")
                if not m or not ct:
                    continue
                if now - ct / 1000 > C["max_age_min"] * 60:
                    continue  # recently traded but old coin: not a new pair
                w = watch.get(m)
                if w is None:
                    w = watch[m] = {"symbol": c.get("symbol"), "created": ct / 1000, "detected": det_t,
                                    "source": k}
                    new_det.append((m, w))
                elif not w.get("created"):
                    w["created"] = ct / 1000
                    _record_detect_latency(m, w)
                w["mcap"] = c.get("usd_market_cap")
                w["complete"] = c.get("complete")
                w["metadata_uri"] = c.get("metadata_uri")
                w["creator"] = c.get("creator")
                w["links"] = {k: c.get(k) for k in ("twitter", "telegram", "website") if c.get(k)}
                if k == "pump_new" and c.get("creator"):
                    lst = creators.setdefault(c["creator"], [])
                    if m not in lst:
                        lst.append(m)
                # 24 h pump.fun metadata (Rule B / C-* / copycats). Not limited to the 30-min watch.
                pc = pump_coins.setdefault(m, {})
                pc.update({"symbol": c.get("symbol"), "name": c.get("name"), "creator": c.get("creator"),
                           "created": ct / 1000, "complete": c.get("complete"),
                           "bonding_curve": c.get("associated_bonding_curve") or c.get("bonding_curve") or pc.get("bonding_curve"),
                           "pump_swap_pool": c.get("pump_swap_pool") or c.get("pool_address"),
                           "pool_address": c.get("pool_address") or c.get("pump_swap_pool"),
                           "image_uri": c.get("image_uri"), "links": {kk: c.get(kk) for kk in ("twitter", "telegram", "website") if c.get(kk)},
                           "seen": now})
    v = res.get("gt_new")
    if isinstance(v, list):
        for p in v:
            m = p["baseToken"]["address"]
            if not m or not p.get("pairCreatedAt"):
                continue
            if m not in watch:
                watch[m] = {"symbol": p["baseToken"]["symbol"], "created": p["pairCreatedAt"] / 1000, "detected": det_t,
                            "source": "gt_new", "reserve_usd": p["liquidity"]["usd"]}
                new_det.append((m, watch[m]))
    # latency records for new detections with known creation time
    lat = []
    os.makedirs(os.path.dirname(DET), exist_ok=True)
    with open(DET, "a") as f:
        for m, w in new_det:
            if w.get("created"):
                l = round(w["detected"] - w["created"], 2)
                lat.append((w["source"], l))
                f.write(json.dumps({"t": iso(), "mint": m, "source": w["source"], "latency_s": l,
                                    "detected": w.get("detected"), "created": w.get("created")}) + "\n")
                w["_lat_logged"] = True
                if (w.get("source") or "") in ("pumpdev", "pumpportal"):
                    try:
                        import feeds as _feeds
                        _feeds.record_latency("launch_to_detect", l, source=w.get("source"), mint=mint if False else m)
                    except Exception:
                        pass
            else:
                f.write(json.dumps({"t": iso(), "mint": m, "source": w.get("source"), "latency_s": None,
                                    "detected": w.get("detected")}) + "\n")
    # prune: keep 30 min after creation (or 30 min after detection if creation unknown)
    watch = {m: w for m, w in watch.items() if now - (w.get("created") or w["detected"]) <= C["max_age_min"] * 60}
    # deeper check only for coins plausibly tradable: graduated / big enough / from DEX lists
    focus = [m for m, w in watch.items()
             if w["source"] == "gt_new" or w.get("complete") or (w.get("mcap") or 0) >= 20000]
    focus = sorted(focus, key=lambda m: -(watch[m].get("mcap") or 0))[:30]
    signals, checked, passed, reasons = [], 0, 0, {}
    pairs = {}
    if focus:
        try:
            for p in tokens_pairs(focus, max_age=30, prio=1, max_calls=1):
                if p.get("chainId") != "solana":
                    continue
                b = p["baseToken"]["address"]
                if b in watch and ((p.get("liquidity") or {}).get("usd") or 0) > ((pairs.get(b, {}).get("liquidity") or {}).get("usd") or 0):
                    pairs[b] = p
        except Exception as e:
            errs.append(f"geckoterminal pools: {str(e)[:80]}")
    rcc = read_json(RCC, {}) or {}
    rcc = {k: v for k, v in rcc.items() if now - v["ts"] < RC_TTL}
    rc_budget = MAX_RC
    soc_budget = [3]

    def why(m, msg):
        reasons[msg.split(":")[0]] = reasons.get(msg.split(":")[0], 0) + 1
        return msg

    seen = []  # every priced coin we looked at + how far it got (strategy-lab shadow sniper variants)
    for m in focus:
        p = pairs.get(m)
        w = watch[m]
        if not p:
            why(m, "no priced pair yet"); continue
        if not w.get("created") and p.get("pairCreatedAt"):
            w["created"] = p["pairCreatedAt"] / 1000
            l = round(w["detected"] - w["created"], 2)
            _record_detect_latency(m, w)
            with open(DET, "a") as f:
                f.write(json.dumps({"t": iso(), "mint": m, "source": w["source"], "latency_s": l}) + "\n")
        checked += 1
        age_min = (now - (p.get("pairCreatedAt", 0) / 1000)) / 60
        liq = (p.get("liquidity") or {}).get("usd") or 0
        tx = ((p.get("txns") or {}).get("m5") or {})
        b, s = tx.get("buys", 0), tx.get("sells", 0)
        ch = ((p.get("priceChange") or {}).get("m5")) or 0
        socials = len(w.get("links") or {})  # pump.fun metadata links (GeckoTerminal has no socials in pool data)
        created = w.get("created") or (pump_coins.get(m) or {}).get("created")
        rec = {"mint": m, "symbol": p["baseToken"].get("symbol"), "name": (p["baseToken"].get("name") or (pump_coins.get(m) or {}).get("name")),
               "pair": p["pairAddress"], "age": round(age_min, 2), "dex": p.get("dexId"),
               "liq": liq, "fdv": p.get("fdv"), "mcap": p.get("marketCap"),
               "buys": b, "sells": s, "chg5": ch, "socials": socials, "meta": bool(w.get("metadata_uri") or (pump_coins.get(m) or {}).get("links")),
               "latency": round(w["detected"] - created, 2) if created else None, "fail": None,
               "buyers": tx.get("buyers"), "sellers": tx.get("sellers"), "unique_traders": tx.get("unique_traders"),
               "vol_m5": (p.get("volume") or {}).get("m5"), "vol_h1": (p.get("volume") or {}).get("h1"),
               "complete": w.get("complete") if w.get("complete") is not None else (pump_coins.get(m) or {}).get("complete"),
               "creator": w.get("creator") or (pump_coins.get(m) or {}).get("creator"),
               "image_uri": (pump_coins.get(m) or {}).get("image_uri"),
               # created->pool gap: pump.fun coin creation vs. GeckoTerminal pool creation (instant "bought-whole" graduates)
               "grad_gap_s": (round(p["pairCreatedAt"] / 1000 - created, 1)
                              if created and p.get("pairCreatedAt") and (w.get("source") in ("pump_new", "pump_active") or (pump_coins.get(m) or {}).get("created")) else None),
               "creator_launches_24h": len(creators.get(w.get("creator") or (pump_coins.get(m) or {}).get("creator"), [])) if (w.get("creator") or (pump_coins.get(m) or {}).get("creator")) else None}
        if created and p.get("pairCreatedAt") and m in pump_coins:
            pump_coins[m]["pool_created"] = p["pairCreatedAt"] / 1000
        seen.append(rec)
        if age_min > C["max_age_min"]:
            rec["fail"] = "age"; why(m, "pair older than 30 min"); continue
        if liq < C["liq_min"]:
            why(m, f"liquidity: ${liq:,.0f}"); continue
        if b + s < C["txns_5m_min"] or b / max(1, b + s) < C["buy_ratio_min"]:
            why(m, f"flow: {b} buys/{s} sells in 5m"); continue
        if not (C["chg_5m_min"] <= ch <= C["chg_5m_max"]):
            why(m, f"5m change: {ch:+.1f}%"); continue
        if socials < 1 and not w.get("metadata_uri"):
            why(m, "no socials/website in pump.fun metadata"); continue
        rep = (rcc.get(m) or {}).get("r")
        if rep is None:
            if rc_budget <= 0:
                why(m, "rugcheck: deferred (budget)"); continue
            rc_budget -= 1
            try:
                rep = get_json(f"{RUG}/v1/tokens/{m}/report", timeout=15, retries=2)
            except Exception as e:
                why(m, f"rugcheck: unavailable"); continue
            try:
                import lab_filters as _lf
                cts = _lf.slim_creator_tokens(rep.get("creatorTokens"))
            except Exception:
                cts = None
            slim = {k: rep.get(k) for k in ("risks", "mintAuthority", "freezeAuthority", "topHolders", "markets",
                                           "knownAccounts", "creatorBalance", "token", "graphInsidersDetected", "rugged",
                                           "creator", "insiderNetworks")}
            slim["creatorTokens"] = cts
            if slim.get("rugged") and slim.get("creator"):
                try:
                    import lab_filters as _lf
                    _lf.note_rugged(m, slim.get("creator"), "rugcheck")
                except Exception:
                    pass
            rep = slim
            rcc[m] = {"ts": now, "r": rep}
        danger = [r.get("name") for r in rep.get("risks") or [] if (r.get("level") or "").lower() == "danger"]
        top10, nh = top10_ex_lp(rep)
        supply = ((rep.get("token") or {}).get("supply")) or 0
        creator_pct = 100 * (rep.get("creatorBalance") or 0) / supply if supply else None
        lp_locks = [((mk.get("lp") or {}).get("lpLockedPct")) for mk in rep.get("markets") or []]
        lp_locks = [x for x in lp_locks if x is not None]
        lp_locked = max(lp_locks) if lp_locks else None
        ins = rep.get("graphInsidersDetected") or 0
        rec.update({"rc_danger": bool(danger or rep.get("rugged")),
                    "rc_revoked": rep.get("mintAuthority") is None and rep.get("freezeAuthority") is None,
                    "top10": round(top10, 2) if nh else None, "creator_pct": creator_pct, "lp_locked": lp_locked, "insiders": ins})
        fail = None
        if danger or rep.get("rugged"):
            fail = f"rugcheck danger: {', '.join(danger)[:80]}"
        elif rep.get("mintAuthority") is not None or rep.get("freezeAuthority") is not None:
            fail = "rugcheck: mint/freeze authority not revoked"
        elif not nh or top10 >= C["top10_max"]:
            fail = f"holders: top10 ex-LP {top10:.1f}%"
        elif creator_pct is not None and creator_pct >= C["creator_max_pct"]:
            fail = f"creator: holds {creator_pct:.1f}%"
        elif lp_locked is not None and lp_locked < C["lp_locked_min"]:
            fail = f"lp: only {lp_locked:.0f}% locked/burned"
        elif ins > C["insiders_max"]:
            fail = f"insiders: graph detected {ins}"
        if not fail:
            soc = social.analyze(m, p, soc_budget)
            if soc is None:
                fail = "social: deferred (budget)"
            elif not soc["ok"]:
                fail = "social: " + "; ".join(soc["reasons"])
        if fail:
            rec["fail"] = fail[:60]; why(m, fail); continue
        passed += 1
        signals.append({
            "mint": m, "symbol": p["baseToken"].get("symbol"), "pair_address": p["pairAddress"],
            "signal_at": iso(), "created_at": iso(datetime.datetime.fromtimestamp(w["created"], datetime.timezone.utc)) if w.get("created") else None,
            "detection_latency_s": round(w["detected"] - w["created"], 2) if w.get("created") else None,
            "age_minutes": round(age_min, 1), "liquidity_usd": liq,
            "research": (f"liq ${liq:,.0f}; 5m {b} buys/{s} sells ({b/max(1,b+s):.0%} buys), 5m {ch:+.1f}%; "
                         f"{socials} socials; RugCheck: no danger, mint+freeze revoked, top10 ex-LP {top10:.1f}%, "
                         f"creator {creator_pct if creator_pct is None else round(creator_pct,2)}%, "
                         f"LP locked {lp_locked}%, insiders {ins}; social: {soc['summary']}"),
            "social": soc,
        })
    atomic_write_json(RCC, rcc)
    atomic_write_json(WATCH, watch)
    # creators seen in the last 24 h (serial-launch signal for social.py)
    live_m = set(watch)
    creators = {cr: ms[-50:] for cr, ms in creators.items() if any(m in live_m for m in ms) or len(ms) >= 3}
    if len(creators) > 20000:
        creators = dict(list(creators.items())[-20000:])
    atomic_write_json(CREATORS, creators)
    pump_coins = {m: v for m, v in pump_coins.items() if now - (v.get("seen") or v.get("created") or 0) <= 24 * 3600}
    if len(pump_coins) > 20000:
        pump_coins = dict(list(pump_coins.items())[-20000:])
    atomic_write_json(PUMP_COINS, pump_coins)
    try:
        import lab_filters as _lf
        # launches / graduates in the last hour from coins we actually saw (not a full-chain census)
        launches = sum(1 for v in pump_coins.values() if v.get("created") and now - v["created"] <= 3600)
        grads = sum(1 for v in pump_coins.values() if v.get("complete") and v.get("created") and now - v["created"] <= 3600)
        _lf.update_regime(launches_1h=launches, graduates_1h=grads)
        for m, v in list(pump_coins.items())[-80:]:
            _lf.update_name_index(m, v.get("symbol"), v.get("name"), image_uri=v.get("image_uri"), t=v.get("created"))
    except Exception:
        pass
    atomic_write_json(OUT, {"updated_at": iso(), "signals": signals})
    atomic_write_json(os.path.join(BASE, "data", "sniper_checked.json"), {"t": time.time(), "items": seen})
    ls = sorted(l for _, l in lat)
    med = ls[len(ls) // 2] if ls else None
    log(f"run {time.time()-t0:.1f}s: new={len(new_det)} watch={len(watch)} focus={len(focus)} checked={checked} "
        f"signals={passed} latency_s(min/median)={ls[0] if ls else None}/{med} by_source="
        f"{ {src: min(l for s2, l in lat if s2 == src) for src in set(s for s, _ in lat)} } "
        f"rejects={json.dumps(reasons)}" + (f" errors={errs}" if errs else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("sniper crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
