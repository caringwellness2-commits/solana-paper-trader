#!/usr/bin/env python3
"""Pre-registered catalog entries from /workspace/research/test-rules.md (locked).
Thresholds are used as written — no tuning. PAPER only."""
import math, time
import lab_filters as F

# Frozen head-to-head sizing (do not re-tune from a later balance).
H2H_SIZE_FRAC, H2H_MIN, H2H_MAX, H2H_FLOOR = 0.12, 0.04, 0.07, 0.20
# Catalog (C-* / R-*) sizing.
LAB_START, LAB_FIXED = 0.50, 0.04

E_STD = {"tp": 35, "sl": -25, "time": 60, "trail": None, "liq_emergency": 5000}
E_HOLD60 = {"tp": 100000, "sl": -100, "time": 60, "trail": None, "liq_emergency": 5000}
E_BRACKET = {"tp": 30, "sl": -30, "time": 1440, "trail": None, "liq_emergency": 5000}
# Live sniper exits are handled via strategy_lib.sleeve_exit (exit_style="sniper_live").
SNIPER_LIVE = {"tp": 60, "sl": -25, "time": 30, "trail": [40, 0.25], "liq_emergency": 5000,
               "time_band": 10, "partial_tp_frac": 0.5, "style": "sniper_live"}


def _age(meta):
    return meta.get("age")


def _liq(meta):
    return meta.get("liq") or 0


def _chg5(meta):
    return meta.get("chg5") if meta.get("chg5") is not None else meta.get("chg_m5")


def _buyers(meta):
    return meta.get("buyers")


def _unique(meta):
    return meta.get("unique_traders")


def _txn_buys(meta):
    return meta.get("buys") if meta.get("buys") is not None else meta.get("buys_m5") or 0


def _txn_sells(meta):
    return meta.get("sells") if meta.get("sells") is not None else meta.get("sells_m5") or 0


def _complete(meta):
    return bool(meta.get("complete") or (F.pump_coin(meta.get("mint") or "") or {}).get("complete"))


def _grad_gap(meta):
    if meta.get("grad_gap_s") is not None:
        return meta["grad_gap_s"]
    c = F.pump_coin(meta.get("mint") or "")
    created, pool_c = c.get("created"), c.get("pool_created")
    if created and pool_c:
        return round(pool_c - created, 1)
    return None


def _dex(meta):
    return (meta.get("dex") or "").lower().replace("_", "-")


def _is_pumpswap(meta):
    d = _dex(meta)
    return d in ("pumpswap", "pump-swap")


def r01(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (5 <= age <= 1440) or liq < 10000:
        return False
    rc = meta.get("rc") or F.rc_report(meta.get("mint"))
    # authorities must be known-null; missing => cannot pass
    mint_ok = meta.get("mint_revoked")
    freeze_ok = meta.get("freeze_revoked")
    if rc:
        mint_ok = rc.get("mintAuthority") is None if mint_ok is None else mint_ok
        freeze_ok = rc.get("freezeAuthority") is None if freeze_ok is None else freeze_ok
        danger = any((x.get("level") or "").lower() == "danger" for x in (rc.get("risks") or []))
        if danger or rc.get("rugged"):
            return False
    if meta.get("rc_danger"):
        return False
    if mint_ok is not True or freeze_ok is not True:
        return False
    if meta.get("is_honeypot") is True:
        return False
    return True


def r02(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (5 <= age <= 1440) or liq < 10000:
        return False
    reason, tags = F.avoid_reasons(meta.get("mint"), meta)
    # only the concentration cut
    if tags.get("top10") is None:
        return False  # official: need the number; if unknown, do not skip in A+ but R02 *is* this filter so no data => no entry
    return tags["top10"] < F.TOP10_AVOID


def r03(meta):
    if not _complete(meta):
        return False
    if not _is_pumpswap(meta) and meta.get("source") != "pumpswap":
        # still allow if pump coin has this as its migration pool
        c = F.pump_coin(meta.get("mint") or "")
        pool = (c.get("pump_swap_pool") or c.get("pool_address") or "").lower()
        if not pool or pool != (meta.get("pair") or "").lower():
            if not _is_pumpswap(meta):
                return False
    gap = _grad_gap(meta)
    if gap is None or gap < 150:
        return False
    age = _age(meta)
    # first close after migration + 1 min; keep a short window so we don't re-enter all day
    return age is not None and 1 <= age < 8


def r04(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (5 <= age <= 720) or liq < 10000:
        return False
    n = meta.get("creator_launches_24h")
    if n is None:
        return False  # creator known and count required
    return n < 3


def r05(meta):
    age = _age(meta)
    if age is None or not (5 <= age < 6):
        return False
    fdv = meta.get("fdv") or meta.get("mcap") or meta.get("fdv_usd")
    if fdv is None:
        return False  # data-miss, not a fail
    if not (10000 <= fdv <= 20000):
        return False
    b = _buyers(meta)
    if b is None:
        return False
    return b >= 10


def rule_b_universe(meta):
    """Rule B / R06 / H2H-B entry universe (no A+ avoids)."""
    if not _complete(meta):
        return False
    c = F.pump_coin(meta.get("mint") or "")
    pool = (c.get("pump_swap_pool") or c.get("pool_address") or "")
    if pool and meta.get("pair") and pool.lower() != meta["pair"].lower():
        return False
    gap = _grad_gap(meta)
    if gap is None or gap < 150:
        return False
    age = _age(meta)
    if age is None or age < 20:
        return False
    if _liq(meta) < 12000:
        return False
    ch = _chg5(meta)
    if ch is None or not (-5 <= ch <= 40):
        return False
    ub, us = _buyers(meta), meta.get("sellers")
    if ub is not None and us is not None:
        tot = ub + us
        if tot and ub / tot < 0.60:
            return False
        # unique buyers proxy: need >= 20 (official), reject if < 8
        if ub < 8:
            return False
        if ub < 20:
            return False
    else:
        # weaker txn fallback, tagged by caller
        b, s = _txn_buys(meta), _txn_sells(meta)
        tot = b + s
        if not tot or b / tot < 0.60:
            return False
    return True


def r06(meta):
    return rule_b_universe(meta)


def r07(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (5 <= age <= 30) or liq < 10000:
        return False
    # exact 10-s count is unavailable (no trade reconstruction / no PumpPortal). Use proxy only.
    # Official skip if insiders > 30 or insider/bundled supply >= 30%.
    ins = meta.get("insiders")
    if ins is None:
        rc = meta.get("rc") or F.rc_report(meta.get("mint"))
        ins = (rc or {}).get("graphInsidersDetected") if rc else None
    if ins is not None and ins > 30:
        return False  # skip heavy bundles = this rule's entry is "avoid bundles", so fail
    # insider supply proxy
    bundled = meta.get("bundled_pct")
    if bundled is not None and bundled >= 30:
        return False
    # If we have no proxy at all, cannot apply the skip; the rule is "avoid bundles" so
    # unknown means we cannot confirm it's clean — skip entry (don't guess a 10-s count).
    # Locked doc: "Do not guess a 10-s count." If proxy missing, we don't enter as "not bundled".
    if ins is None and bundled is None:
        return False
    return True


def r08(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (10 <= age <= 360) or liq < 12000:
        return False
    vel = F.buyer_velocity({"buyers": _buyers(meta), "unique_traders": _unique(meta)})
    if vel is not None:
        u = _unique(meta) or 0
        return vel >= 0.60 and u >= 10
    # no invent of SOL-weighted split
    return False


def r09(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (60 <= age <= 90) or liq < 10000:
        return False
    v = meta.get("vol_h1")
    if v is None:
        return False
    return v < 100000


def r10(meta, now=None):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (10 <= age <= 360) or liq < 10000:
        return False
    hour = time.gmtime(now or time.time()).tm_hour
    return 2 <= hour <= 9


def r11(meta):
    if not rule_b_universe(meta):
        return False
    n = meta.get("creator_launches_24h")
    if n is not None and n >= 3:
        return False
    rc = meta.get("rc") or F.rc_report(meta.get("mint"))
    if rc:
        if rc.get("rugged"):
            return False
        if rc.get("mintAuthority") is not None or rc.get("freezeAuthority") is not None:
            return False
    elif meta.get("rc_revoked") is False or meta.get("rc_danger"):
        return False
    # three A+ avoids applied by shadow because apply_avoid_filters=True
    return True


def r12(meta):
    age, liq = _age(meta), _liq(meta)
    if age is None or not (10 <= age <= 360) or liq < 12000:
        return False
    vm5, vh1 = meta.get("vol_m5"), meta.get("vol_h1")
    if vm5 is None or vh1 is None:
        return False
    if not (12 * vm5 >= 2 * vh1):
        return False
    ch = _chg5(meta)
    return ch is not None and 0 <= ch <= 15


def c_mig(meta):
    if not _complete(meta):
        return False
    # first minutes after migration (unfiltered, including instant grads)
    age = _age(meta)
    if age is None or age >= 3:
        return False
    if _liq(meta) <= 0:
        return False
    return True


def c_dip40(meta):
    if not _complete(meta):
        return False
    age = _age(meta)
    if age is None or age > 1440:
        return False
    dd = meta.get("dd60")
    if dd is None:
        return False
    return dd <= -0.40


def c_age30(meta):
    age = _age(meta)
    if age is None or not (30 <= age < 32):
        return False
    return _liq(meta) >= 5000


def c_rand(_meta):
    return True  # shadow picks uniformly every 30 min among liquid pools


def h2h_a(meta):
    """Rule A: live sniper as it runs (txn counts, social, RugCheck). No A+ avoids, no instant-grad cut."""
    age, liq = _age(meta), _liq(meta)
    if age is None or age > 30 or liq < 12000:
        return False
    b, s = _txn_buys(meta), _txn_sells(meta)
    if b + s < 30 or (b / max(1, b + s)) < 0.60:
        return False
    ch = _chg5(meta)
    if ch is None or not (-5 <= ch <= 40):
        return False
    if (meta.get("socials") or 0) < 1 and not meta.get("meta"):
        return False
    # must have passed live RugCheck-style gates when fields are present
    if meta.get("rc_danger"):
        return False
    if meta.get("rc_revoked") is False:
        return False
    if meta.get("top10") is not None and meta["top10"] >= 30:
        return False
    if meta.get("creator_pct") is not None and meta["creator_pct"] >= 5:
        return False
    if meta.get("lp_locked") is not None and meta["lp_locked"] < 90:
        return False
    if meta.get("insiders") is not None and meta["insiders"] > 30:
        return False
    # if we don't have rc fields, this coin didn't finish the live sniper research — don't guess a pass
    if meta.get("rc_revoked") is None and meta.get("top10") is None:
        return False
    return True


def h2h_ap(meta):
    return h2h_a(meta)  # avoids applied by shadow


def snipe_liq20(meta):
    """Identical to the live sniper (Rule A) except liq_min=20000. Control: h2h_sniper_live (12k)."""
    if _liq(meta) < 20000:
        return False
    return h2h_a(meta)


def grad_liq15(meta):
    """M2 GRAD-LIQ15 (Momentum Lead / fill-real v2 ladder): C-MIG + creator with no other launch seen in 24 h
    + liquidity >= $15k. Dev-buy <= 0.5 SOL is not in our live data and is NOT applied (logged as a gap)."""
    if not c_mig(meta):
        return False
    cl = meta.get("creator_launches_24h")
    return (cl is None or cl <= 1) and (_liq(meta) or 0) >= 15000


ENTRIES = {
    "grad_liq15": grad_liq15,
    "h2h_sniper_live": h2h_a,
    "h2h_sniper_filtered": h2h_ap,
    "snipe_liq20": snipe_liq20,
    "h2h_skip_fresh": rule_b_universe,
    "c_mig": c_mig,
    "c_dip40": c_dip40,
    "c_age30": c_age30,
    "c_rand": c_rand,
    "r01": r01, "r02": r02, "r03": r03, "r04": r04, "r05": r05, "r06": r06,
    "r07": r07, "r08": r08, "r09": r09, "r10": r10, "r11": r11, "r12": r12,
}


def halted(sl, cfg, now=None):
    now = now or time.time()
    start = cfg.get("ledger_start", sl.get("start_sol") or LAB_START)
    eq = sl.get("equity", start)
    if cfg.get("halt_dd"):
        if start and eq < start * (1 - cfg["halt_dd"]):
            return f"halt: equity {eq:.3f} is >= {cfg['halt_dd']*100:.0f}% below start {start}"
    if cfg.get("floor_sol") and eq < cfg["floor_sol"]:
        return f"halt: equity {eq:.3f} below floor {cfg['floor_sol']}"
    min_pos = cfg.get("min_pos", cfg.get("size_sol") or 0.04)
    if sl.get("cash", eq) < min_pos and cfg.get("fixed_size"):
        return f"halt: cash below {min_pos} SOL"
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    if (sl.get("day_pnl") or {}).get(day, 0) <= -0.05 and cfg.get("halt_day_sol"):
        return "halt: UTC day realized <= -0.05 SOL"
    return None
