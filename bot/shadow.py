#!/usr/bin/env python3
"""Strategy-lab SHADOW sleeves (PAPER only). Each sleeve is an independent virtual ledger,
separate from the main portfolio, trading one candidate strategy on LIVE public data.
Same honest cost model as the main portfolio (strategy_lib.buy_fill / sell_value: official
pump.fun/PumpSwap fee schedule, slippage max(1,100*usd/liq) cap 100, 0.002 SOL per side).
Fills never use the decision-instant price: they wait FILL_DELAY_S (default 2 s) and land at
the first later trade/snapshot in which the pool actually traded (see fill_delay.py).
Writes data/lab_state.json; trader.py embeds it into state.json["lab"] for the site. Never pauses."""
import json, math, os, random, sys, time, traceback
from common import BASE, iso, read_json, atomic_write_json, sol_usd, pairs_by_addresses, price_sol_of
from strategy_lib import buy_fill, sell_value, sleeve_exit, fee_for, fee_info, real_cost_kw
import lab_strategies as L
import lab_filters as F
import lab_catalog as C
import fill_delay as FD

LAB = os.path.join(BASE, "data", "lab_state.json")
SERIES = os.path.join(BASE, "data", "series.json")
LATEST = os.path.join(BASE, "data", "latest.json")
CHECKED = os.path.join(BASE, "data", "sniper_checked.json")
STATE = os.path.join(BASE, "state.json")
LOG = os.path.join(BASE, "logs", "shadow.log")
START = 0.5
SIZE_FRAC, MAX_OPEN, MIN_POS = 0.30, 3, 0.03
COOLDOWN_S = 15 * 60
PROMOTE_MIN_TRADES = 30
LAB_VERSION = 7  # v7: Jupiter data feed, 60-min coin-age rule, v7 snipe sleeves; ledgers kept


SLEEVES = json.load(open(os.path.join(BASE, "lab_sleeves.json")))


def log(m):
    with open(LOG, "a") as f:
        f.write(f"{iso()} {m}\n")


def research_exclusions(r):
    """v3 research exclusions (instant graduation, serial deployer). Bundled 10-s count is
    unavailable on the free budget and is not guessed."""
    if r.get("grad_gap_s") is not None and 0 <= r["grad_gap_s"] < 5:
        return "instant graduation"
    if (r.get("creator_launches_24h") or 0) >= 3:
        return "serial deployer"
    return None


JUP_FRESH = os.path.join(BASE, "data", "jup_fresh.json")
SER_CACHE = {}
LAUNCH_ROWS = {}
MAX_COIN_AGE_MIN = 60  # hard rule (owner, 29 Nov 2026): never enter a coin whose pair or mint is older than 1 hour
CURVE_K = 30 * 1.073e9  # pump.fun virtual reserves: 30 SOL x 1.073B tokens; completes at 115 virtual SOL


def curve_pct_from_mcap_sol(mcap_sol):
    """Bonding-curve progress (% of the 793.1M sellable tokens sold) from SOL market cap (1B supply)."""
    if not mcap_sol or mcap_sol <= 0:
        return None
    vs = math.sqrt(mcap_sol * CURVE_K / 1e9)
    sold = 1.073e9 - CURVE_K / vs
    return max(0.0, min(100.0, 100.0 * sold / 7.931e8))


def jup_pair(it, addr):
    """GeckoTerminal-shaped pair dict built from a live Jupiter Tokens v2 item."""
    return {"pairAddress": addr, "baseToken": {"address": it["mint"], "symbol": it.get("symbol"), "name": it.get("name")},
            "dexId": it.get("dex"), "priceUsd": it.get("price_usd"), "priceNative": it.get("price_sol"),
            "liquidity": {"usd": it.get("liq") or 0}, "marketCap": it.get("mcap"), "fdv": it.get("fdv"),
            "txns": {"m5": {"buys": it.get("buys") or 0, "sells": it.get("sells") or 0}},
            "volume": {"m5": it.get("vol_m5") or 0}, "priceChange": {"m5": it.get("chg5") or 0},
            "pairCreatedAt": (it["fetched_at"] - (it.get("pair_age") or it.get("age") or 0) * 60) * 1000,
            "fetched_at": it.get("fetched_at"), "_source": "jupiter_tokens_v2"}


def v7_core(r, age_lo, age_hi, traders=15, holders=20, top10=30.0, dev=5.0, bs_min=0.55):
    """Anti-rug core for v7 snipes (Buildrr, DexSnipe, TerminalReview, SniperBotSolana; see preregistration).
    Unknown top-10 share fails (must be visible); unknown dev share passes (Jupiter omits it often)."""
    if r.get("age") is None or not (age_lo <= r["age"] <= age_hi):
        return False
    if r.get("mint_revoked") is not True or r.get("freeze_revoked") is not True:   # fail closed
        return False
    if (r.get("liq") or 0) < 5000:
        return False
    nb, ns = r.get("buys") or 0, r.get("sells") or 0
    if nb + ns < 20 or ns < 1 or nb / (nb + ns) < bs_min:   # real two-way flow, buyers dominate
        return False
    if (r.get("unique_traders") or 0) < traders or (r.get("holders") or 0) < holders:
        return False
    if r.get("top10") is None or r["top10"] > top10:
        return False
    if r.get("dev_pct") is None or r["dev_pct"] > dev:   # fail closed (Sniper Lead v7: unknown = skip)
        return False
    if r.get("dev_mints") is None or r["dev_mints"] >= 100:   # serial launcher / unknown creator history
        return False
    if r.get("buy_vol5") is not None and r.get("sell_vol5") is not None and r["buy_vol5"] <= r["sell_vol5"]:
        return False
    return -5 <= (r.get("chg5") or 0) <= 60


def _acc(r):
    v5, v1 = r.get("vol_m5") or 0, r.get("vol_h1") or 0
    return 12 * v5 / v1 if v1 > 0 else None


def _bs(r):
    nb, ns = r.get("buys") or 0, r.get("sells") or 0
    return nb / (nb + ns) if nb + ns else 0


def v7_spec_filters(r, holders):
    """Momentum Lead v7 §3 filters: dev <= 5% if known, top-10 < 35% (must be known), holders, creator < 100 launches,
    authorities revoked; token info must be present (no trading blind)."""
    if r.get("holders") is None or r.get("top10") is None:
        return False
    if r.get("mint_revoked") is not True or r.get("freeze_revoked") is not True:
        return False
    if r.get("dev_pct") is None or r["dev_pct"] > 5 or r.get("dev_mints") is None:   # fail closed
        return False
    return r["top10"] < 35 and r["holders"] >= holders and r["dev_mints"] < 100


def v7a_universe(r):
    return (r.get("age") is not None and 5 <= r["age"] <= 30 and (r.get("liq") or 0) >= 15000
            and v7_spec_filters(r, 100))


def v7_clean(r):
    """Sniper Lead V7-CLEAN, fail closed: coin <= 60 min, canonical PumpSwap pool 45-240 s after migration, liq >= $12k,
    buys >= 30 and buy share >= 0.60, holders >= 60, dev < 20%, top-10 <= 65%, creator <= 5 lifetime launches
    (Jupiter devMints stands in for 'launches in 24 h'), authorities revoked. Any missing field = skip."""
    need = ("age", "grad_age_s", "liq", "holders", "dev_pct", "top10", "dev_mints", "mint_revoked", "freeze_revoked")
    if any(r.get(k) is None for k in need):
        return False
    return (r["age"] <= MAX_COIN_AGE_MIN and 45 <= r["grad_age_s"] <= 240 and r.get("dex") == "pumpswap"
            and r["liq"] >= 12000 and (r.get("buys") or 0) >= 30 and _bs(r) >= 0.60 and r["holders"] >= 60
            and r["dev_pct"] < 20 and r["top10"] <= 65 and r["dev_mints"] <= 5 and r["mint_revoked"] and r["freeze_revoked"])


def liq_flow_ok(rows, now):
    """V7-FLOW inflow gate from the live liquidity series: +3% over the last 60 s and < 10% max drawdown in it."""
    w = [x for x in rows or [] if now - x[0] <= 75]
    if len(w) < 3:
        return False
    base = next((x[3] for x in w if now - x[0] >= 45), None)
    if not base:
        return False
    cur, hi = w[-1][3], max(x[3] for x in w)
    return cur >= base * 1.03 and min(x[3] for x in w) >= hi * 0.90


def v7_risk_ok(r):
    """Candle study risk rules: no entry in the first 10 s after launch; skip coins bought out whole at launch
    (graduated < 10 s after creation)."""
    if r.get("mint_age") is not None and r["mint_age"] * 60 < 10:
        return False
    if r.get("grad_gap_s") is not None and r["grad_gap_s"] < 10:
        return False
    return True


def sniper_rule(name, r):
    if name.startswith("v7") and not v7_risk_ok(r):
        return False
    if name == "v7_S1_curve70":
        ms = r.get("mcap_sol")   # 70 real SOL in the curve = vSol 100 = mcap ~311 SOL
        return (bool(r.get("on_curve")) and ms is not None and 300 <= ms <= 335 and (r.get("age") or 99) <= MAX_COIN_AGE_MIN
                and (r.get("buys") or 0) + (r.get("sells") or 0) >= 20)
    if name == "v7_S3_gradpool":
        return (r.get("dex") == "pumpswap" and r.get("grad_age_s") is not None and 0 <= r["grad_age_s"] <= 60
                and (r.get("age") or 99) <= MAX_COIN_AGE_MIN and (r.get("liq") or 0) >= 5000)
    if name == "v7_clean300":
        return v7_clean(r)
    if name == "v7_flow300":
        return v7_clean(r) and (r.get("unique_traders") or 0) >= 20 and liq_flow_ok(SER_CACHE.get(r["mint"]), time.time())
    if name == "v7_ctrl300":
        return sniper_rule("snipe_fresh10", r)
    if name == "v7A_surge":
        a = _acc(r)
        return (v7a_universe(r) and (r.get("buys") or 0) + (r.get("sells") or 0) >= 30 and _bs(r) >= 0.60
                and a is not None and a >= 2.0 and 0 <= (r.get("chg5") or 0) <= 15)
    if name == "v7A_chase":
        return v7a_universe(r) and (r.get("chg5") or 0) >= 10
    if name == "v7B_curve":
        a = _acc(r)
        ms = r.get("mcap_sol")
        return (bool(r.get("on_curve")) and r.get("age") is not None and 5 <= r["age"] <= 45 and ms is not None
                and 90 <= ms <= 280 and (r.get("liq") or 0) >= 8000 and v7_spec_filters(r, 60)
                and (r.get("buys") or 0) + (r.get("sells") or 0) >= 40 and _bs(r) >= 0.65
                and a is not None and a >= 2.5 and 3 <= (r.get("chg5") or 0) <= 20)
    if name == "v7_fresh_core":
        return v7_core(r, 1, 10)
    if name == "v7_fresh_age5":
        return v7_core(r, 5, 15)
    if name == "v7_fresh_strict":
        return v7_core(r, 2, 15, traders=25, holders=40, top10=25.0, dev=0.3) and r.get("dev_pct") is not None
    if name == "v7_creator_grad":
        return v7_core(r, 1, 30) and (r.get("dev_migrations") or 0) >= 1
    if name == "v7_nostop":
        return v7_core(r, 1, 10)
    if name == "v7_curve_late":
        return (bool(r.get("on_curve")) and r.get("curve_pct") is not None and 70 <= r["curve_pct"] <= 97
                and (r.get("age") or 99) <= MAX_COIN_AGE_MIN and (r.get("unique_traders") or 0) >= 20
                and (r.get("buys") or 0) / max(1, (r.get("buys") or 0) + (r.get("sells") or 0)) >= 0.55
                and r.get("top10") is not None and r["top10"] <= 35 and r.get("dev_mints") is not None and r["dev_mints"] < 100
                and r.get("dev_pct") is not None and r["dev_pct"] <= 5
                and r.get("mint_revoked") is True and r.get("freeze_revoked") is True)
    if research_exclusions(r):
        return False
    ub, us = r.get("buyers"), r.get("sellers")
    if ub is None or us is None:
        return False
    tx = ub + us
    bs = ub / tx if tx else 0
    if name in ("curve_ride_70", "curve_ride_85"):
        # near-bonding: still on the pump.fun curve, curve progress from SOL market cap
        if r.get("complete") or not r.get("on_curve") or r.get("curve_pct") is None:
            return False
        lo, hi = (70, 95) if name == "curve_ride_70" else (85, 98)
        return (lo <= r["curve_pct"] <= hi and tx >= 20 and bs >= 0.55 and (r.get("chg5") or 0) >= 0
                and (r.get("creator_launches_24h") or 0) <= 1 and r.get("rc_danger") is not True)
    if name in ("snipe_fresh10", "snipe_fresh30", "snipe_fresh_pkdrain"):
        # fresh pairs, first 10 minutes; DexSnipe/LatencyZero-style activity + safety gates
        return (r["age"] <= 10 and r["liq"] >= 8000 and tx >= 20 and bs >= 0.60 and -5 <= (r.get("chg5") or 0) <= 40
                and (r.get("creator_launches_24h") or 0) <= 1 and r.get("rc_danger") is not True
                and (r.get("top10") is None or r["top10"] < 35))
    if name == "snipe_loose":
        return r["age"] <= 30 and r["liq"] >= 8000 and tx >= 20 and bs >= 0.55 and -10 <= r["chg5"] <= 60
    if name == "snipe_safe_quick":
        return (r["age"] <= 30 and r["liq"] >= 10000 and tx >= 25 and bs >= 0.55 and -5 <= r["chg5"] <= 40
                and r.get("rc_danger") is False and r.get("rc_revoked") and (r.get("top10") or 100) < 35
                and (r.get("insiders") or 0) <= 30)
    return False


def new_ledger(s):
    start = float(s.get("ledger_start") or START)
    return {"name": s["name"], "desc": s["desc"],
            "sizing": s.get("sizing") or (
                f"fixed {s['size_sol']} SOL x max {s.get('max_open', 1)}" if s.get("fixed_size")
                else f"{int(s.get('size_frac', SIZE_FRAC)*100)}% x max {s.get('max_open', MAX_OPEN)}"),
            "exit": s["exit"], "exit_label": L.exit_label(s["exit"]),
            "kind": s["kind"], "cash": start, "equity": start, "positions": [], "recent": [],
            "n": 0, "wins": 0, "sum": 0.0, "sumsq": 0.0, "pnl_sol": 0.0, "peak_eq": start, "max_dd_pct": 0.0,
            "started_at": iso(), "last_entry": {}, "backtest": s.get("backtest"),
            "start_sol": start, "day_pnl": {}, "pending": [],
            "control": bool(s.get("control")), "apply_avoid_filters": F.applies_avoid_filters(s),
            "retired": bool(s.get("retired"))}


def load():
    lab = read_json(LAB, None)
    st = read_json(STATE, {}) or {}
    pub = st.get("lab")
    if pub and (not lab or (pub.get("updated_at") or "") > (lab.get("updated_at") or "")):
        lab = pub
    if not lab:
        lab = {"sleeves": {}, "version": LAB_VERSION, "version_history": []}
    elif lab.get("version") != LAB_VERSION:
        # Keep existing sleeve ledgers. New sleeves start fresh. Main portfolio is untouched.
        lab.setdefault("version_history", []).append({
            "from": lab.get("version"), "to": LAB_VERSION, "at": iso(),
            "note": ("v5: PumpDev launches + PumpPortal migrations + accountSubscribe prices; "
                     "snipe_liq20 added; dip_reclaim_tight and brk60_tight retired; "
                     "feed_era/data_source on trades. Existing results kept.")
        })
        lab["version"] = LAB_VERSION
        lab["filter_change_at"] = lab.get("filter_change_at") or iso()
    for s in SLEEVES:
        if s["name"] not in lab["sleeves"]:
            lab["sleeves"][s["name"]] = new_ledger(s)
        else:
            sl = lab["sleeves"][s["name"]]
            sl.update({"sizing": new_ledger(s)["sizing"], "desc": s["desc"], "exit": s["exit"],
                       "exit_label": L.exit_label(s["exit"]), "kind": s["kind"], "backtest": s.get("backtest"),
                       "control": bool(s.get("control")), "apply_avoid_filters": F.applies_avoid_filters(s),
                       "retired": bool(s.get("retired"))})
            sl.setdefault("pending", [])
            sl.setdefault("day_pnl", {})
            sl.setdefault("start_sol", float(s.get("ledger_start") or START))
            for row in sl.get("recent") or []:
                row.setdefault("feed_era", "poll")
                row.setdefault("data_source", row.get("fill_source") or "geckoterminal")
    lab["sleeves"] = {k: v for k, v in lab["sleeves"].items() if k in {s["name"] for s in SLEEVES}}
    return lab, st


def series_feats(ser, latest, now):
    out = {}
    for m, rows in ser.items():
        if not rows or now - rows[-1][0] > 120:
            continue
        t0 = int(rows[0][0] // 60); t1 = int(rows[-1][0] // 60)
        n = t1 - t0 + 1
        if n < L.MIN_BARS:
            continue
        c = [None] * n; v = [0.0] * n; ob = [False] * n
        for t, p, vpm, lq in rows:
            k = int(t // 60) - t0
            c[k] = p; v[k] = vpm; ob[k] = True
        if sum(ob[-L.MIN_BARS:]) < L.MIN_BARS - 8 or sum(ob[-16:]) < 14:
            continue
        for k in range(1, n):
            if c[k] is None:
                c[k], v[k] = c[k - 1], v[k - 1]
        if c[0] is None:
            continue
        lt = latest.get(m) or {}
        f = L.feats(c, v, n - 1, liq=rows[-1][3], age=lt.get("age"), flow={"bs": lt.get("bs"), "tx5": lt.get("tx5")})
        if f:
            out[m] = (f, lt)
    return out


def stats_of(sl):
    n = sl["n"]
    mean = sl["sum"] / n if n else None
    sd = math.sqrt(max(0.0, (sl["sumsq"] - n * mean * mean) / (n - 1))) if n > 1 else None
    ex10 = ((sl["sum"] - sum(sl.get("top10", []))) / (n - 10)) if n > 12 else None
    drop = 3 if n < 50 else 10
    exn = ((sl["sum"] - sum((sl.get("top10") or [])[:drop])) / (n - drop)) if n > drop + 2 else None
    p = None
    if sd and n > 2:
        t = mean / (sd / math.sqrt(n)); p = 0.5 * math.erfc(t / math.sqrt(2))
    return {"mean_ex_top10_pct": round(ex10, 2) if ex10 is not None else None,
            "mean_ex_topN_pct": round(exn, 2) if exn is not None else None,
            "p_mean_gt0": round(p, 4) if p is not None else None,
            "trades": n, "wins": sl["wins"], "win_rate": round(sl["wins"] / n, 3) if n else None,
            "avg_pnl_pct": round(mean, 2) if mean is not None else None,
            "lcb95_pct": round(mean - 1.96 * sd / math.sqrt(n), 2) if sd else None,
            "total_pnl_sol": round(sl["pnl_sol"], 6), "equity": round(sl["equity"], 6),
            "return_pct": round((sl["equity"] / (sl.get("start_sol") or START) - 1) * 100, 1),
            "max_dd_pct": round(sl["max_dd_pct"], 1),
            "open": len(sl["positions"]),
            "confidence": ("none yet" if n == 0 else "very low (<10 trades)" if n < 10 else
                           "low (<30 trades)" if n < PROMOTE_MIN_TRADES else
                           ("significant: edge > 0" if sd and mean - 1.96 * sd / math.sqrt(n) > 0 else "30+ trades, edge not proven"))}


def enrich(mint, rec=None, lt=None, feat=None):
    rec, lt = rec or {}, lt or {}
    pc = F.pump_coin(mint)
    rc = rec.get("rc") or lt.get("rc") or F.rc_report(mint)
    top10 = rec.get("top10")
    if top10 is None and isinstance(lt.get("rc"), dict):
        top10 = lt["rc"].get("top10_ex_lp_pct")
    if top10 is None and rc:
        top10, _ = F.top10_ex_lp_pct(rc if isinstance(rc, dict) and "topHolders" in rc else F.rc_report(mint))
    return {
        "mint": mint,
        "pair": rec.get("pair") or lt.get("pair"),
        "symbol": rec.get("symbol") or lt.get("symbol"),
        "name": rec.get("name") or lt.get("name") or pc.get("name"),
        "age": rec.get("age") if rec.get("age") is not None else lt.get("age"),
        "liq": rec.get("liq") if rec.get("liq") is not None else lt.get("liq"),
        "dex": rec.get("dex") or lt.get("dex"),
        "fdv": rec.get("fdv") or lt.get("fdv"), "mcap": rec.get("mcap") or lt.get("mcap"),
        "vol_m5": rec.get("vol_m5") if rec.get("vol_m5") is not None else lt.get("vol_m5"),
        "vol_h1": rec.get("vol_h1") if rec.get("vol_h1") is not None else lt.get("vol_h1"),
        "chg5": rec.get("chg5") if rec.get("chg5") is not None else lt.get("chg5"),
        "buys": rec.get("buys") if rec.get("buys") is not None else lt.get("buys_m5"),
        "sells": rec.get("sells") if rec.get("sells") is not None else lt.get("sells_m5"),
        "buyers": rec.get("buyers") if rec.get("buyers") is not None else lt.get("buyers"),
        "sellers": rec.get("sellers") if rec.get("sellers") is not None else lt.get("sellers"),
        "unique_traders": rec.get("unique_traders") if rec.get("unique_traders") is not None else lt.get("unique_traders"),
        "complete": rec.get("complete") if rec.get("complete") is not None else pc.get("complete"),
        "creator": rec.get("creator") or pc.get("creator") or ((rc or {}).get("creator") if isinstance(rc, dict) else None),
        "image_uri": rec.get("image_uri") or pc.get("image_uri"),
        "grad_gap_s": rec.get("grad_gap_s"),
        "creator_launches_24h": rec.get("creator_launches_24h"),
        "socials": rec.get("socials"), "meta": rec.get("meta"),
        "rc": rc if isinstance(rc, dict) and rc.get("topHolders") else F.rc_report(mint),
        "top10": top10, "creator_pct": rec.get("creator_pct"), "lp_locked": rec.get("lp_locked"),
        "insiders": rec.get("insiders") or (lt.get("rc") or {}).get("insiders") if isinstance(lt.get("rc"), dict) else rec.get("insiders"),
        "rc_danger": rec.get("rc_danger") if rec.get("rc_danger") is not None else bool((lt.get("rc") or {}).get("danger")) if isinstance(lt.get("rc"), dict) else None,
        "rc_revoked": rec.get("rc_revoked") if rec.get("rc_revoked") is not None else (
            (lt.get("rc") or {}).get("mint_revoked") and (lt.get("rc") or {}).get("freeze_revoked")
            if isinstance(lt.get("rc"), dict) else None),
        "dd60": (feat or {}).get("dd60"),
        "created": pc.get("created"),
    }


def size_for(sl, cfg, eq, liq, solusd):
    if cfg.get("fixed_size"):
        size = min(sl["cash"], float(cfg.get("size_sol") or 0.04))
    else:
        fr = cfg.get("size_frac", SIZE_FRAC)
        mn = cfg.get("min_pos", MIN_POS)
        mx = cfg.get("max_pos")
        size = min(sl["cash"], max(mn, eq * fr))
        if mx:
            size = min(size, mx)
    if solusd and liq:
        size = min(size, L.DEPTH_CAP * liq / solusd)
    need = cfg.get("min_pos", MIN_POS if not cfg.get("fixed_size") else cfg.get("size_sol") or 0.04)
    if size < need or liq <= 0:
        return 0
    return size


def record_close(sl, p, proceeds, pct, pnl, why, now, fill_meta=None):
    sl["cash"] += proceeds
    sl["n"] += 1; sl["wins"] += pnl > 0; sl["sum"] += pct; sl["sumsq"] += pct * pct; sl["pnl_sol"] += pnl
    sl["top10"] = sorted(sl.get("top10", []) + [pct], reverse=True)[:10]
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    sl.setdefault("day_pnl", {})
    sl["day_pnl"][day] = sl["day_pnl"].get(day, 0) + pnl
    row = {"t": iso(), "symbol": p["symbol"], "pnl_pct": round(pct, 2), "pnl_sol": round(pnl, 6),
           "held_min": round((now - p["t_open"]) / 60, 1), "reason": why, "unique_mint": p["mint"],
           "entry_price": p.get("entry_price"), "exit_price": (fill_meta or {}).get("price_sol") or (fill_meta or {}).get("exit_price"),
           "stop_level": p.get("stop_level"), "signal_time": p.get("signal_time"),
           "created_at": p.get("created_at"), "decision_time": p.get("decision_time"),
           "exit_reason": why, "fees": p.get("fee") or (fill_meta or {}).get("fee"),
           "held_s": round(now - p["t_open"], 1), "t_open": p.get("t_open"),
           "gross_pct": (round(((fill_meta or {}).get("price_sol") / p["entry_price"] - 1) * 100, 2)
                         if (fill_meta or {}).get("price_sol") and p.get("entry_price") else None)}
    if fill_meta:
        row.update(fill_meta)
    FD.stamp(row, pos=p, fill_ts=(fill_meta or {}).get("fill_ts"), fill_source=(fill_meta or {}).get("fill_source"),
             now=now, pair=(fill_meta or {}).get("pair_obj"), solusd=(fill_meta or {}).get("solusd"))
    row.pop("pair_obj", None)
    sl["recent"] = (sl["recent"] + [row])[-300:]
    if why and ("liquidity" in why.lower() or "emergency" in why.lower() or pnl / max(p["cost"], 1e-9) <= -0.80):
        try:
            F.note_rugged(p["mint"], p.get("creator"), "own_exit")
        except Exception:
            pass


def main():
    t0 = time.time()
    now = time.time()
    lab, st = load()
    ser = read_json(SERIES, {}) or {}
    latest_file = read_json(LATEST, {}) or {}
    latest = latest_file.get("rows") or {}
    feats = series_feats(ser, latest, now)
    SER_CACHE.clear(); SER_CACHE.update(ser)
    chk = read_json(CHECKED, {}) or {}
    fresh_chk = (chk.get("items") or []) if now - (chk.get("t") or 0) < 30 else []
    # Jupiter Tokens v2 young-token items (jupfresh.py): fills the gaps GeckoTerminal's rate limit leaves
    jup = read_json(JUP_FRESH, {}) or {}
    jup_items = {m: it for m, it in (jup.get("items") or {}).items() if now - (it.get("fetched_at") or 0) < 30}
    have = {r["mint"] for r in fresh_chk}
    fresh_chk = fresh_chk + [dict(it) for m, it in jup_items.items() if m not in have and it.get("age") is not None and it["age"] <= MAX_COIN_AGE_MIN]
    for r in fresh_chk:  # enrich sniper rows with Jupiter holder / creator fields where missing
        ji = jup_items.get(r["mint"])
        if ji:
            for k in ("holders", "dev_pct", "dev_mints", "dev_migrations", "top10", "unique_traders", "net_buyers",
                      "buy_vol5", "sell_vol5", "mint_revoked", "freeze_revoked", "on_curve", "curve_pct", "mint_age",
                      "graduated_pool", "liq"):
                if r.get(k) is None and ji.get(k) is not None:
                    r[k] = ji[k]
            if r.get("on_curve") is None:
                r["on_curve"] = ji.get("on_curve")
    rec_by = {r["mint"]: r for r in fresh_chk}
    LAUNCH_ROWS.clear(); LAUNCH_ROWS.update(read_json(os.path.join(BASE, "data", "feed_launches.json"), {}) or {})
    cfg_by = {s["name"]: s for s in SLEEVES}
    regime = F.current_regime()

    want = {}
    for s in SLEEVES:
        sl = lab["sleeves"][s["name"]]
        if s.get("retired"):
            sl["retired"] = True
            continue  # no new entries; exits and ledgers still run
        halt = C.halted(sl, s, now)
        if halt:
            sl["halt"] = halt
            continue
        sl.pop("halt", None)
        if len(sl["positions"]) + sum(1 for p in sl.get("pending") or [] if p.get("side") == "buy") >= s.get("max_open", MAX_OPEN):
            continue
        held = {p["mint"] for p in sl["positions"]} | {p.get("mint") for p in sl.get("pending") or []}
        cands, cool = [], s.get("cooldown_s") or COOLDOWN_S
        if s["kind"] == "sniper" and s["name"] == "v7A_rand":
            if now - max([0] + list(sl["last_entry"].values())) >= 600:
                pool = sorted([r for r in fresh_chk if r["mint"] not in held and v7a_universe(r)], key=lambda r: r["mint"])
                if pool:
                    r = random.Random(int(now // 600)).choice(pool)
                    cands.append((r["mint"], r["pair"], f"control: random eligible age {r['age']:.1f}m liq ${r['liq']:,.0f}"))
        elif s["kind"] == "sniper":
            if fresh_chk and not fresh_chk[0].get("_curve_done"):
                try:
                    _su = sol_usd()
                except Exception:
                    _su = None
                for r in fresh_chk:
                    r["_curve_done"] = True
                    if r.get("source") == "jupiter_tokens_v2":
                        continue
                    r["on_curve"] = str(r.get("dex") or "").lower() in ("pump-fun", "pumpfun", "pump.fun")
                    m_usd = r.get("mcap") or r.get("fdv")
                    r["curve_pct"] = curve_pct_from_mcap_sol(m_usd / _su) if (m_usd and _su and r["on_curve"]) else None
            for r in fresh_chk:
                if r["mint"] not in held and sniper_rule(s.get("entry") or s["name"], r):
                    cands.append((r["mint"], r["pair"], f"age {r['age']:.1f}m, liq ${r['liq']:,.0f}, 5m {r['buys']}b/{r['sells']}s, 5m {r['chg5']:+.1f}%"))
        elif s["kind"] == "baseline" or s["name"] in ("c_age30",):
            rule = C.ENTRIES.get(s["entry"])
            for m, lt in latest.items():
                if m in held or not lt.get("pair"):
                    continue
                meta = enrich(m, rec_by.get(m), lt, (feats.get(m) or (None, None))[0])
                ok = (30 <= (lt.get("age") or -1) < 32 and (lt.get("liq") or 0) >= 10000) if s["kind"] == "baseline" else (rule(meta) if rule else False)
                if ok:
                    cands.append((m, lt["pair"], f"age {lt.get('age'):.1f} min, liq ${lt.get('liq') or 0:,.0f}"))
        elif s["name"] in ("control_any", "c_rand"):
            if now - max([0] + list(sl["last_entry"].values())) >= 1800:
                floor = 10000
                pool = [(m, lt) for m, lt in latest.items() if (lt.get("liq") or 0) >= floor and lt.get("pair")]
                if s["name"] == "control_any":
                    pool = [(m, lt) for m, (f, lt) in feats.items() if (f["liq"] or 0) >= 15000 and lt.get("pair")]
                if pool:
                    m, lt = random.Random(int(now // 1800) ^ hash(s["name"]) & 0xffffffff).choice(sorted(pool, key=lambda x: x[0]))
                    cands.append((m, lt["pair"], "control: random liquid token"))
        elif s["kind"] in ("h2h", "catalog") and s["name"] not in ("c_rand", "c_age30"):
            rule = C.ENTRIES.get(s["entry"])
            if not rule:
                continue
            universe = []
            if s["kind"] == "h2h" or s["entry"] in ("r03", "r06", "r11", "c_mig", "grad_liq15", "h2h_sniper_live", "h2h_sniper_filtered", "h2h_skip_fresh"):
                universe += [(r["mint"], rec_by.get(r["mint"]), latest.get(r["mint"])) for r in fresh_chk]
            for m, lt in latest.items():
                universe.append((m, rec_by.get(m), lt))
            seen = set()
            for m, rec, lt in universe:
                if m in held or m in seen:
                    continue
                seen.add(m)
                pair = (rec or {}).get("pair") or (lt or {}).get("pair")
                if not pair:
                    continue
                meta = enrich(m, rec, lt, (feats.get(m) or (None, None))[0])
                try:
                    ok = rule(meta, now) if s["entry"] == "r10" else rule(meta)
                except TypeError:
                    ok = rule(meta)
                except Exception:
                    ok = False
                if ok:
                    cands.append((m, pair, f"{s['entry']} age {meta.get('age')}, liq ${meta.get('liq') or 0:,.0f}"))
                    if s["kind"] == "h2h":
                        F.log_candidate({"sleeve": s["name"], "mint": m, "pair": pair, "age": meta.get("age"),
                                         "liq": meta.get("liq"), "grad_gap_s": meta.get("grad_gap_s"),
                                         "buyers": meta.get("buyers"), "unique_traders": meta.get("unique_traders"),
                                         "complete": meta.get("complete"), "top10": meta.get("top10"),
                                         "creator_launches_24h": meta.get("creator_launches_24h")})
        else:
            rule = L.ENTRIES.get(s["entry"], (None, None))[1]
            if not rule:
                continue
            for m, (f, lt) in feats.items():
                if m in held or not lt.get("pair"):
                    continue
                try:
                    ok = rule(f)
                except Exception:
                    ok = False
                if ok:
                    cands.append((m, lt["pair"], f"r5 {100*(f['r5'] or 0):+.1f}%, r15 {100*(f['r15'] or 0):+.1f}%, vol x{f['vr']:.1f}, {100*f['dd60']:+.0f}% vs 60m high"))
        # avoid filters (official A+ three) — unknown does not skip
        kept = []
        for mint, pair, why in cands:
            if now - sl["last_entry"].get(mint, 0) < (s.get("cooldown_s") or COOLDOWN_S):
                continue
            ages = [x.get("age") for x in (rec_by.get(mint), jup_items.get(mint), latest.get(mint)) if x and x.get("age") is not None]
            ages += [jup_items[mint].get("mint_age")] if mint in jup_items and jup_items[mint].get("mint_age") is not None else []
            cts = (LAUNCH_ROWS.get(mint) or {}).get("created_ts")
            if cts:
                ages.append((now - float(cts)) / 60)   # coin age from the PumpDev create event
            if not ages or max(ages) > MAX_COIN_AGE_MIN:
                F.log_skip(s["name"], mint, f"coin age {max(ages) if ages else 'unknown'} min > {MAX_COIN_AGE_MIN} (hard rule)", ["age"])
                continue
            if F.applies_avoid_filters(s):
                meta = enrich(mint, rec_by.get(mint), latest.get(mint), (feats.get(mint) or (None, None))[0])
                reason, tags = F.avoid_reasons(mint, meta)
                if reason:
                    F.log_skip(s["name"], mint, reason, tags)
                    continue
            kept.append((mint, pair, why))
        if kept:
            want[s["name"]] = kept[: s.get("max_open", MAX_OPEN) - len(sl["positions"])]

    import gt
    pending_addrs = [p["pair"] for sl in lab["sleeves"].values() for p in sl.get("pending") or [] if p.get("pair")]
    pos_addrs = list(dict.fromkeys([p["pair"] for sl in lab["sleeves"].values() for p in sl["positions"]] + pending_addrs + gt.all_open_pools()))
    cand_addrs = list({c[1] for cs in want.values() for c in cs} - set(pos_addrs))
    live, raw = {}, {}
    solu = None
    if pos_addrs or cand_addrs:
        try:
            solu = sol_usd()
            if pos_addrs:
                raw.update(pairs_by_addresses(pos_addrs, max_age=25, prio=0, max_calls=2))
        except Exception as e:
            log(f"SKIP cycle: live prices unavailable ({str(e)[:120]})")
            return 0
        if cand_addrs:
            try:
                raw.update(pairs_by_addresses(cand_addrs, max_age=60, prio=1, max_calls=1))
            except Exception as e:
                log(f"entries skipped: candidate prices unavailable ({str(e)[:120]})")
        jby_pair = {it["pair"]: it for it in jup_items.values()}
        mint_of = {}
        for sl_ in lab["sleeves"].values():
            for q in list(sl_.get("positions") or []) + list(sl_.get("pending") or []):
                if q.get("pair") and q.get("mint"):
                    mint_of[q["pair"]] = q["mint"]
        for cs in want.values():
            for c in cs:
                mint_of.setdefault(c[1], c[0])
        for a in list(pos_addrs) + list(cand_addrs):
            if a in raw:
                continue
            it = jby_pair.get(a) or jup_items.get(mint_of.get(a, ""))
            if it:
                raw[a] = jup_pair(it, a)
        for p in raw.values():
            ps = price_sol_of(p, solu)
            if ps:
                live[p["pairAddress"]] = (ps, (p.get("liquidity") or {}).get("usd") or 0)
        # prefer a fresh account-reserve (or Jupiter backup) price for marks/stops
        for sl in lab["sleeves"].values():
            for pos in list(sl.get("positions") or []) + list(sl.get("pending") or []):
                fp = FD.latest_feed_price(pos.get("mint"), pos.get("pair") or pos.get("pair_address"), max_age_s=20)
                if fp and pos.get("pair"):
                    liq = live.get(pos.get("pair"), (None, 0))[1]
                    # keep one liquidity definition (total pool USD, both sides). The account feed's liq_sol is the
                    # SOL side only, so mixing it with GeckoTerminal/Jupiter totals faked ~50% "drains".
                    if str(fp.get("source") or "").startswith("jupiter") and fp.get("liq_usd"):
                        liq = fp["liq_usd"]
                    elif not liq and fp.get("liq_sol") and solu:
                        liq = 2 * fp["liq_sol"] * solu
                    live[pos.get("pair")] = (fp["price_sol"], liq or 0)
                    if pos.get("pair") in raw:
                        raw[pos.get("pair")]["fetched_at"] = fp["ts"]
                        raw[pos.get("pair")]["_feed_source"] = fp["source"]
        # one liquidity source per coin: Jupiter Tokens v2 total liquidity whenever we track the mint, so
        # peak/entry drain exits never compare GeckoTerminal reserve against Jupiter or account-feed numbers
        for sl_ in lab["sleeves"].values():
            for q in list(sl_.get("positions") or []) + list(sl_.get("pending") or []):
                ji = jup_items.get(q.get("mint") or "")
                if ji and ji.get("liq") and q.get("pair") in live:
                    live[q["pair"]] = (live[q["pair"]][0], ji["liq"])
        for a in cand_addrs:
            m = mint_of.get(a)
            ji = jup_items.get(m or "")
            if ji and ji.get("liq") and a in live:
                live[a] = (live[a][0], ji["liq"])
    msgs = []

    def resolve_pending(name, sl):
        still = []
        for pend in sl.get("pending") or []:
            pair = pend.get("pair")
            lv, pair_obj = live.get(pair), raw.get(pair) or {}
            price = lv[0] if lv else None
            liq = lv[1] if lv else 0
            action, *rest = FD.resolve(pend, now, pair_obj, price, pair_obj.get("fetched_at"))
            if action == "wait":
                still.append(pend); continue
            if action == "skip":
                reason = rest[0]
                if pend.get("side") == "buy":
                    sl["cash"] += pend.get("reserved") or 0
                    msgs.append(f"{name} SKIP BUY {pend.get('symbol') or pend.get('mint','')[:6]} ({reason})")
                    FD.log_fill({"side": "buy", "sleeve": name, "mint": pend.get("mint"), "symbol": pend.get("symbol"),
                                 "pair": pair, "liq_usd": liq, "price_age_s": FD.price_age_s(pair_obj, now),
                                 "decision_price_age_s": pend.get("decision_price_age_s"),
                                 "fill_delay_s": now - pend["decision_t"], "fill_source": "none",
                                 "sell_result": None, "skipped": True, "reason": reason},
                                pair=pair_obj, solusd=solu, pend=pend)
                else:
                    still.append(pend)  # exits are never skipped; wait
                    pend["delayed"] = True
                    pend["note"] = reason
                continue
            # fill
            fill_px, fill_ts, delay_s, source, delayed = rest
            ccfg = cfg_by.get(name) or {}
            if pend.get("side") == "buy" and ccfg.get("max_fill_delay_s"):
                dpx = pend.get("decision_px")
                stale = delay_s > ccfg["max_fill_delay_s"]
                chase = bool(dpx) and fill_px > dpx * (1 + ccfg.get("max_fill_slip_pct", 5) / 100)
                if stale or chase:
                    sl["cash"] += pend.get("reserved") or 0
                    reason = (f"cancelled: fill delay {delay_s:.1f}s > {ccfg['max_fill_delay_s']}s" if stale
                              else f"cancelled: fill price {100*(fill_px/dpx-1):+.1f}% vs decision > +{ccfg.get('max_fill_slip_pct', 5)}%")
                    msgs.append(f"{name} SKIP BUY {pend.get('symbol')} ({reason})")
                    sl["cancels"] = sl.get("cancels", 0) + 1
                    FD.log_fill({"side": "buy", "sleeve": name, "mint": pend.get("mint"), "symbol": pend.get("symbol"),
                                 "pair": pair, "liq_usd": liq, "fill_delay_s": round(delay_s, 2), "fill_source": source,
                                 "skipped": True, "reason": reason}, pair=pair_obj, solusd=solu, pend=pend)
                    continue
            fee = fee_for(pair_obj, solu) if pair_obj else None
            info = fee_info(pair=pair_obj, solusd=solu) if pair_obj else {"market_cap_sol": None, "fee_rate": fee, "pool_type": "other"}
            if fee is not None:
                info["fee_rate"] = fee
            if pend["side"] == "buy":
                size = pend["reserved"]
                qty, sp = buy_fill(size, fill_px, solu, liq, pair=pair_obj or None, **real_cost_kw(cfg_by.get(name)))
                if qty <= 0:
                    sl["cash"] += size
                    continue
                # token info once per mint at entry (cached)
                fields = F.entry_fields(pend["mint"], enrich(pend["mint"], rec_by.get(pend["mint"]), latest.get(pend["mint"])),
                                        fetch_info=True, who="shadow")
                ji = jup_items.get(pend["mint"])
                if ji:  # G5: GeckoTerminal token info is often missing (rate limit); fill from live Jupiter Tokens v2
                    fill = {"holder_count": ji.get("holders"), "top10_gt": ji.get("top10"), "dev_holding_pct": ji.get("dev_pct"),
                            "creator": ji.get("creator"), "dev_mints": ji.get("dev_mints"), "dev_migrations": ji.get("dev_migrations"),
                            "mint_revoked": ji.get("mint_revoked"), "freeze_revoked": ji.get("freeze_revoked"),
                            "unique_traders_m5": ji.get("unique_traders"), "mcap_sol": ji.get("mcap_sol"),
                            "vsol": (math.sqrt(32.19 * ji["mcap_sol"]) if ji.get("mcap_sol") else None),
                            "curve_pct": ji.get("curve_pct"), "on_curve": ji.get("on_curve"), "age_min": ji.get("age")}
                    for k, v in fill.items():
                        if fields.get(k) is None and v is not None:
                            fields[k] = v
                    if not fields.get("token_info_ok") and ji.get("holders") is not None:
                        fields["token_info_ok"] = True
                        fields["token_info_source"] = "jupiter_tokens_v2"
                pos = {"mint": pend["mint"], "pair": pair, "symbol": pend.get("symbol") or pend["mint"][:6],
                       "t_open": now, "opened_at": iso(), "entry_price": fill_px, "entry_liq": liq, "qty": qty,
                       "cost": size, "peak": 0.0, "value": round(sell_value(qty, fill_px, solu, liq, pair=pair_obj or None, **real_cost_kw(cfg_by.get(name)))[0], 6),
                       "why": pend.get("why"), "fee": fee, "fill_delay_s": round(delay_s, 2),
                       "fill_source": source, "delayed": delayed, "price_age_s": FD.price_age_s(pair_obj, now),
                       "decision_price_age_s": pend.get("decision_price_age_s"), "regime": regime,
                       "entry_fields": fields, "lab_version": LAB_VERSION, "creator": fields.get("creator"),
                       "signal_time": pend.get("signal_time") or pend.get("queued_at"),
                       "created_at": pend.get("created_at") or (fields or {}).get("created"),
                       "decision_time": pend.get("decision_t"), "fill_time": fill_ts,
                       "stop_level": pend.get("stop_level"),
                       "feed_era": FD.feed_era(fill_ts), "data_source": FD.data_source_of(source)}
                pos.update(info)
                pos["feeds_up"] = FD.feeds_up_now()
                pos["feeds_up_entry"] = pos["feeds_up"]
                sl["positions"].append(pos)
                sl["last_entry"][pend["mint"]] = now
                msgs.append(f"{name} BUY {pos['symbol']} {size:.3f} SOL after {delay_s:.1f}s ({pend.get('why')})")
                FD.log_fill({"side": "buy", "sleeve": name, "mint": pend["mint"], "symbol": pos["symbol"], "pair": pair,
                             "liq_usd": liq, "price_sol": fill_px, "price_age_s": pos["price_age_s"],
                             "decision_price_age_s": pend.get("decision_price_age_s"),
                             "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                             "fee": fee, "size_sol": size, "entry_fields": fields,
                             "market_cap_sol": pos.get("market_cap_sol"), "fee_rate": pos.get("fee_rate"),
                             "pool_type": pos.get("pool_type")},
                            pair=pair_obj, solusd=solu, pend=pend, pos=pos, fill_ts=fill_ts)
            else:
                # sell
                p = next((x for x in sl["positions"] if x["mint"] == pend["mint"] and x["pair"] == pair), None)
                if not p:
                    continue
                frac = pend.get("frac") or 1.0
                sell_qty = p["qty"] * frac
                proceeds, sp = sell_value(sell_qty, fill_px, solu, liq, pair=pair_obj or None, **real_cost_kw(cfg_by.get(name)))
                if frac < 1 and not pend.get("fail"):
                    cost_part = p["cost"] * frac
                    pnl, pct = proceeds - cost_part, (proceeds / cost_part - 1) * 100 if cost_part else 0
                    # unique-mint scoreboard: partials are not a closed trade
                    sl["cash"] += proceeds
                    p["qty"] -= sell_qty
                    p["cost"] = p["cost"] - cost_part
                    p["tp1_done"] = True
                    sl["positions"] = [x for x in sl["positions"] if x is p or x["mint"] != p["mint"]]
                    # keep remaining
                    if p not in sl["positions"]:
                        sl["positions"].append(p)
                    p["value"] = round(sell_value(p["qty"], fill_px, solu, liq, pair=pair_obj or None, **real_cost_kw(cfg_by.get(name)))[0], 6)
                    msgs.append(f"{name} PARTIAL {p['symbol']} {pct:+.1f}% ({pend.get('why')})")
                    FD.log_fill({"side": "sell", "sleeve": name, "mint": p["mint"], "symbol": p["symbol"], "pair": pair,
                                 "liq_usd": liq, "price_sol": fill_px, "price_age_s": FD.price_age_s(pair_obj, now),
                                 "decision_price_age_s": pend.get("decision_price_age_s"),
                                 "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                                 "fee": fee, "sell_result": "partial", "sell_reason": pend.get("why"),
                                 "pnl_sol": round(pnl, 6), "pnl_pct": round(pct, 2)},
                                pair=pair_obj, solusd=solu, pend=pend, pos=p, fill_ts=fill_ts)
                else:
                    result = "failed" if pend.get("fail") else "full"
                    reason = pend.get("why") or ""
                    if pend.get("fail") and proceeds <= 0:
                        proceeds = 0.0
                    pnl = proceeds - p["cost"]
                    pct = pnl / p["cost"] * 100 if p["cost"] else 0
                    record_close(sl, p, proceeds, pct, pnl, reason, now,
                                 {"fill_delay_s": round(delay_s, 2), "price_age_s": FD.price_age_s(pair_obj, now),
                                  "liq_usd": liq, "sell_result": result, "fill_source": source,
                                  "fill_ts": fill_ts, "price_sol": fill_px, "delayed": delayed, "fee": fee,
                                  "pair_obj": pair_obj, "solusd": solu})
                    sl["positions"] = [x for x in sl["positions"] if x is not p]
                    msgs.append(f"{name} SELL {p['symbol']} {pct:+.1f}% ({reason})")
                    FD.log_fill({"side": "sell", "sleeve": name, "mint": p["mint"], "symbol": p["symbol"], "pair": pair,
                                 "liq_usd": liq, "price_sol": fill_px, "price_age_s": FD.price_age_s(pair_obj, now),
                                 "decision_price_age_s": pend.get("decision_price_age_s"),
                                 "fill_delay_s": round(delay_s, 2), "fill_source": source, "delayed": delayed,
                                 "fee": fee, "sell_result": result, "sell_reason": reason,
                                 "pnl_sol": round(pnl, 6), "pnl_pct": round(pct, 2)},
                                pair=pair_obj, solusd=solu, pend=pend, pos=p, fill_ts=fill_ts)
        sl["pending"] = [p for p in still if p is not None]

    for name, sl in lab["sleeves"].items():
        resolve_pending(name, sl)

    # 3) exits — queue a delayed sell, never fill at the decision snapshot
    for name, sl in lab["sleeves"].items():
        cfg = cfg_by[name]
        keep = []
        pending_mints = {p.get("mint") for p in sl.get("pending") or [] if p.get("side") == "sell"}
        for p in sl["positions"]:
            lv = live.get(p["pair"])
            if not lv:
                keep.append(p); continue
            price, liq = lv
            pair_obj = raw.get(p["pair"]) or {}
            move = (price / p["entry_price"] - 1) * 100
            p["peak"] = max(p.get("peak", 0.0), move)
            held = (now - p["t_open"]) / 60
            p["last_move"] = round(move, 2)
            p["price_age_s"] = FD.price_age_s(pair_obj, now)
            p["value"] = round(sell_value(p["qty"], price, solu, liq, pair=pair_obj or None, **real_cost_kw(cfg_by.get(name)))[0], 6)
            if p["mint"] in pending_mints:
                keep.append(p); continue
            exc = sl.get("exit") or {}
            p["peak_liq"] = max(p.get("peak_liq") or 0, liq or 0)
            if exc.get("exit_on_migration") and not p.get("migrated_at"):
                pc = dict(F.pump_coin(p["mint"]) or {})
                ji = jup_items.get(p["mint"]) or {}
                if ji.get("graduated_pool"):
                    pc["complete"], pc["pump_swap_pool"] = True, ji["graduated_pool"]
                pool = pc.get("pump_swap_pool") or pc.get("pool_address")
                if pc.get("complete") and pool and pool != p["pair"]:
                    # curve completed: re-point the position at the PumpSwap pool and exit on its first live price
                    p["curve_pair"], p["pair"], p["migrated_at"] = p["pair"], pool, now
                    p["note"] = "migrated to PumpSwap; exit at the first live PumpSwap price"
                    keep.append(p); continue
                if (liq or 0) <= 0:
                    # a completed curve reads zero liquidity before the migration flag/pool is known: wait up to 5 min
                    p.setdefault("zero_liq_since", now)
                    if now - p["zero_liq_since"] < 300:
                        p["note"] = "curve liquidity 0 (likely completing/migrating); waiting for the PumpSwap pool"
                        keep.append(p); continue
                else:
                    p.pop("zero_liq_since", None)
            style = exc.get("style")
            frac, why = None, None
            hold_s = exc.get("max_hold_s")
            lad = exc.get("ladder")
            gms = exc.get("guard_mcap_sol")
            ji_now = jup_items.get(p["mint"]) or {}
            if exc.get("liq_entry_keep") and p.get("entry_liq") and liq is not None and liq < exc["liq_entry_keep"] * p["entry_liq"]:
                why = f"liquidity drain: {liq:,.0f} < {int(exc['liq_entry_keep']*100)}% of entry {p['entry_liq']:,.0f}"
            elif gms and (ji_now.get("mcap_sol") or 0) >= gms:
                why = f"migration guard: mcap {ji_now['mcap_sol']:.0f} SOL >= {gms}"
            elif hold_s and now - p["t_open"] >= hold_s:
                why = f"max hold {hold_s}s reached (move {move:+.1f}%)"
            elif lad and not p.get("tp1_done") and move >= lad[0]:
                frac, why = lad[1], f"ladder take-profit {move:+.1f}% >= +{lad[0]}% (sell {int(lad[1]*100)}%)"
            elif p.get("migrated_at") and now - p["migrated_at"] >= 2 and p["pair"] != p.get("curve_pair"):
                why = f"migration exit at first PumpSwap price (move {move:+.1f}%)"
            elif exc.get("liq_peak_drain") and p.get("peak_liq") and liq is not None and liq < (1 - exc["liq_peak_drain"]) * p["peak_liq"]:
                why = f"liquidity drain {100*(1-liq/p['peak_liq']):.0f}% from post-entry peak"
            if why:
                pass
            elif style == "sniper_live":
                d = sleeve_exit({"entry_liquidity_usd": p.get("entry_liq"), "peak_move_pct": p.get("peak"),
                                 "tp1_done": p.get("tp1_done")}, move, liq, held, "sniper")
                if d and d[0] == "partial":
                    frac, why = d[1], d[2]
                elif d and d[0] == "close":
                    why = d[1]
            else:
                why = L.exit_check(move, p["peak"], held, sl["exit"], liq, p["entry_liq"])
            if not why:
                keep.append(p); continue
            t5 = (pair_obj.get("txns") or {}).get("m5") or {}
            if (not exc.get("max_hold_s")) and ((t5.get("buys", 0) + t5.get("sells", 0)) == 0 and held < (sl["exit"].get("time") or 0) + 60
                    and not FD.latest_feed_price(p.get("mint"), p.get("pair"), max_age_s=15, allow_jupiter=False)):
                p["note"] = "exit due but no trades in the pool for 5 min (not sellable now)"
                FD.log_fill({"side": "sell", "sleeve": name, "mint": p["mint"], "symbol": p["symbol"], "pair": p["pair"],
                             "liq_usd": liq, "price_age_s": p["price_age_s"], "decision_price_age_s": p["price_age_s"],
                             "fill_delay_s": 0, "fill_source": "none", "sell_result": "failed",
                             "sell_reason": "no trades in window (deferred)", "deferred": True},
                            pair=pair_obj, solusd=solu, pos=p)
                keep.append(p); continue
            fail = liq <= 0 or (p.get("entry_liq") and liq < 0.05 * p["entry_liq"]) or (exc.get("fail_liq_usd") and liq < exc["fail_liq_usd"])
            sl.setdefault("pending", []).append(FD.new_pending(
                "sell", p["pair"], now, mint=p["mint"], symbol=p["symbol"], why=why, frac=frac or 1.0,
                fail=fail, decision_price_age_s=p["price_age_s"]))
            keep.append(p)
        sl["positions"] = keep

    # 4) entries — queue a delayed buy, never fill at the decision snapshot
    for name, cands in want.items():
        sl = lab["sleeves"][name]
        cfg = cfg_by[name]
        mo = cfg.get("max_open", MAX_OPEN)
        for mint, pair, why in cands:
            lv = live.get(pair)
            if not lv or len(sl["positions"]) + sum(1 for p in sl.get("pending") or [] if p.get("side") == "buy") >= mo:
                continue
            if any(p.get("mint") == mint for p in sl.get("pending") or []):
                continue
            price, liq = lv
            pair_obj = raw.get(pair) or {}
            eq = sl["cash"] + sum(p.get("value", p["cost"]) for p in sl["positions"])
            size = size_for(sl, cfg, eq, liq, solu)
            if size <= 0:
                continue
            sl["cash"] -= size  # reserve
            sym = next((r.get("symbol") for r in fresh_chk if r["mint"] == mint), None) or (latest.get(mint) or {}).get("symbol") or mint[:6]
            sl.setdefault("pending", []).append(FD.new_pending(
                "buy", pair, now, mint=mint, symbol=sym, why=why, reserved=size, decision_px=price,
                decision_price_age_s=FD.price_age_s(pair_obj, now)))
            msgs.append(f"{name} QUEUE BUY {sym} {size:.3f} SOL ({why})")

    # 5) equity, drawdown, prune
    main_st = ((st.get("sleeves") or {}).get("main") or {})
    n_nonctrl = sum(1 for s in SLEEVES if not s.get("control"))
    for name, sl in lab["sleeves"].items():
        sl["equity"] = sl["cash"] + sum(p.get("value", p["cost"]) for p in sl["positions"]) + sum(
            p.get("reserved") or 0 for p in sl.get("pending") or [] if p.get("side") == "buy")
        sl["peak_eq"] = max(sl["peak_eq"], sl["equity"])
        sl["max_dd_pct"] = max(sl["max_dd_pct"], (1 - sl["equity"] / sl["peak_eq"]) * 100 if sl["peak_eq"] else 0)
        sl["last_entry"] = {m: t for m, t in sl["last_entry"].items() if now - t < 6 * 3600}
        s = stats_of(sl)
        s["promotion_eligible"] = bool(s["trades"] >= PROMOTE_MIN_TRADES
                                       and s["p_mean_gt0"] is not None and s["p_mean_gt0"] < 0.05 / max(n_nonctrl, 1)
                                       and (s["mean_ex_top10_pct"] or s.get("mean_ex_topN_pct") or -1) > 0
                                       and s["avg_pnl_pct"] > (main_st.get("expectancy_pct") or 0)
                                       and s["win_rate"] >= (main_st.get("win_rate") or 0)
                                       and not cfg_by.get(name, {}).get("control"))
        sl["stats"] = s
    # dip_reclaim_big vs tight twin and vs C-DIP40
    def _cmp(a, b):
        sa, sb = (lab["sleeves"].get(a) or {}).get("stats") or {}, (lab["sleeves"].get(b) or {}).get("stats") or {}
        return {"a": a, "b": b, "a_trades": sa.get("trades"), "b_trades": sb.get("trades"),
                "a_win": sa.get("win_rate"), "b_win": sb.get("win_rate"),
                "a_avg_pct": sa.get("avg_pnl_pct"), "b_avg_pct": sb.get("avg_pnl_pct"),
                "a_pnl_sol": sa.get("total_pnl_sol"), "b_pnl_sol": sb.get("total_pnl_sol"),
                "a_dd": sa.get("max_dd_pct"), "b_dd": sb.get("max_dd_pct"),
                "note": "held-out live only; do not call a winner before 30 unique-mint trades"}
    lab["comparisons"] = [
        {"title": "dip_reclaim_big vs its tight twin (dip_reclaim_tight, retired) and vs C-DIP40 (unfiltered 40% post-graduation dip control)",
         "pairs": [_cmp("dip_reclaim_big", "dip_reclaim_tight"), _cmp("dip_reclaim_big", "c_dip40")]},
        {"title": "snipe_liq20 (liq $20k) vs its control h2h_sniper_live (live sniper, liq $12k). Pass: 30+ entries each, fewer liquidity-pull exits, higher mean net.",
         "pairs": [_cmp("snipe_liq20", "h2h_sniper_live")]}
    ]
    lab["updated_at"] = iso()
    lab["version"] = LAB_VERSION
    lab["promotion_rule"] = (f"Pre-registered (lab/preregistration.json, v{LAB_VERSION}). Promote to the main portfolio only after >= {PROMOTE_MIN_TRADES} live closed unique-mint "
                             f"trades with average P&L > 0 after costs at p < 0.05/{n_nonctrl} (Bonferroni over {n_nonctrl} non-control sleeves), "
                             "average still > 0 after dropping the best 3 (n<50) or 10 (n>=50) trades, average P&L and win rate at least main's; "
                             "controls/baselines are never promoted. Official fills use the 2s landing delay and the pump.fun fee schedule.")
    lab["ledger_start_sol"] = START
    lab["fill_delay_s"] = FD.FILL_DELAY_S
    lab["fee_model"] = "pump.fun official (16 Nov 2026): 1.25%/side on the bonding curve and on PumpSwap below 420 SOL mcap; stepwise down by SOL mcap (1.00% from 4420 SOL); 1.25% if mcap unknown; + 0.002 SOL/side + max(1%, AMM impact)"
    bt = read_json(os.path.join(BASE, "lab", "backtest_results.json"), None)
    if bt:
        rows = []
        for ds, d in bt["datasets"].items():
            for rn, r in d["results"].items():
                if "test" in r:
                    rows.append({"dataset": ds, "rule": rn, "signals": r["events"], "exit": r["best_exit_label"],
                                 "test": {k: r["test"].get(k) for k in ("n", "win_rate", "mean_pct", "median_pct")},
                                 "wf": {k: r["walk_forward_oos"].get(k) for k in ("n", "win_rate", "mean_pct", "lcb95_mean_pct", "max_dd_ledger_pct")},
                                 "ho": {k: (r.get("heldout") or {}).get(k) for k in ("n", "win_rate", "mean_pct", "mean_ex_top10_pct", "p_mean_gt0")},
                                 "sig": r.get("significant_after_correction"),
                                 "hiwin_exit": r["high_winrate_exit"],
                                 "hiwin_test": {k: r["high_winrate_test"].get(k) for k in ("n", "win_rate", "mean_pct", "avg_win_pct", "avg_loss_pct")}})
        lab["backtest"] = {"survivor_bias_note": bt.get("survivor_bias_note"), "label": bt["label"], "generated_utc": bt["generated_utc"], "cost_model": bt["cost_model"],
                           "series": {ds: d["series"] for ds, d in bt["datasets"].items()}, "rows": rows}
    lab["sizing"] = (f"Existing sleeves: default {int(SIZE_FRAC*100)}% of equity, max {MAX_OPEN} open, min {MIN_POS} SOL. "
                     "H2H arms: 12% / 0.04–0.07 SOL, max 1, ledger 0.322 SOL (live equity at v4 start). "
                     "C-* and R-* : fixed 0.04 SOL, 0.50 SOL ledger, max 1.")
    lab["data_source"] = ("Launches: PumpDev subscribeNewToken. Migrations: PumpPortal subscribeMigration (dedupe). "
                          "Open/pending prices: Solana accountSubscribe at processed on bonding-curve / PumpSwap vaults "
                          "(Helius if a key is set, else public mainnet WS). "
                          "GeckoTerminal (shared 10 req/min) and Jupiter Price v3 are backup only. No DexScreener. "
                          "No PumpDev trade stream (anonymous quota 1k msgs/month/IP). "
                          "Fills wait 2s and use the first later account-reserve print (or a snapshot if that mint is not on the live account feed). "
                          "Each trade is tagged feed_era (poll vs live_feed) and data_source. Market regime is a stratifier only.")
    try:
        import feeds as _feeds
        lab["feeds"] = _feeds.status_for_state()
        lab["feed_go_live_at"] = (lab["feeds"] or {}).get("go_live_at")
    except Exception:
        lab["feeds"] = FD._load_status() if hasattr(FD, "_load_status") else None
    try:
        lab["gt_budget"] = gt.budget_status()
    except Exception:
        pass
    lab["regime"] = regime
    atomic_write_json(LAB, lab)
    for m in msgs:
        log(m)
    log(f"run {time.time()-t0:.1f}s: tokens with features {len(feats)}, sniper-checked {len(fresh_chk)}, "
        f"candidates {sum(len(c) for c in want.values())}, live prices {len(live)}, pending "
        f"{sum(len(sl.get('pending') or []) for sl in lab['sleeves'].values())}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("shadow crashed: " + traceback.format_exc().replace("\n", " | "))
        sys.exit(1)
