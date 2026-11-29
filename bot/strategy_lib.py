"""Shared strategy logic for trader.py (live) and tuner.py (replay), so both use identical
rules and the identical cost model. PAPER trading only.

Strategy "flow-survivor" (designed from the research listed in NOTES.md):
  * Universe (scout): survivors, not launches: pair age >= 2 h (the first minutes/hours are
    dominated by snipers, bundles and rugs) and <= 30 days; liquidity >= $40k so a ~$10-40
    paper order stays at the 1% slippage floor; 1h volume >= $30k.
  * Safety (scout, RugCheck): no "danger" risk, mint + freeze authority revoked,
    top-10 holders ex-LP < 30%.
  * Entry signal (trader, LIVE pair data at decision time): 5-minute volume pace at least
    `accel_min` x the 1h average pace (volume acceleration), 5m buy share >= `buy_ratio_min`,
    >= 25 5m transactions, 5m price change between +1% and +15% (momentum, not a blow-off),
    1h change > -10%. Candidates ranked by acceleration.
  * Sizing: fewer, larger positions because the fixed 0.002 SOL per side dominates small
    orders: 25% of equity, max 3 open, min 0.06 SOL.
  * Exits (net of estimated exit costs): hard stop, partial take-profit (sell half at +35%),
    trailing stop that activates at +25% and trails `trail` off the peak value, time stop for
    flat positions, emergency exit if liquidity < $5k or liquidity drained >40% since entry.
"""
import json, os

BASE = os.path.dirname(os.path.abspath(__file__))
STRATEGY_FILE = os.path.join(BASE, "strategy.json")

# Default / unknown-mcap fee. Official pump.fun schedule (docs/fees, updated 16 Nov 2026):
# bonding curve always 1.25%; PumpSwap canonical pools are tiered by SOL market cap.
FEE = 0.0125
NET = 0.002
# (upper exclusive, total fee). 98240 SOL and up: 0.30%.
_PUMPSWAP_SOL = (
    (420, 0.01250), (1470, 0.01200), (2460, 0.01150), (3440, 0.01100), (4420, 0.01050),
    (9820, 0.01000), (14740, 0.00950), (19650, 0.00900), (24560, 0.00850), (29470, 0.00800),
    (34380, 0.00750), (39300, 0.00700), (44210, 0.00650), (49120, 0.00600), (54030, 0.00550),
    (58940, 0.00525), (63860, 0.00500), (68770, 0.00475), (73681, 0.00450), (78590, 0.00425),
    (83500, 0.00400), (88400, 0.00375), (93330, 0.00350), (98240, 0.00325),
)


def swap_fee(dex=None, mcap_sol=None, on_curve=False):
    """Total platform fee as a fraction, per side. 1.25% if market cap is unknown."""
    d = (dex or "").lower().replace("_", "-")
    if on_curve or d in ("pump-fun", "pumpfun", "pump.fun"):
        return 0.0125
    if d in ("pumpswap", "pump-swap") and mcap_sol is not None:
        try:
            m = float(mcap_sol)
        except (TypeError, ValueError):
            return 0.0125
        for upper, fee in _PUMPSWAP_SOL:
            if m < upper:
                return fee
        return 0.0030
    return 0.0125


def mcap_sol_of(pair, solusd):
    """SOL market cap from a live pair, snapshot, or feed cache row."""
    if not pair:
        return None
    if pair.get("mcap_sol") is not None:
        try:
            return float(pair["mcap_sol"])
        except (TypeError, ValueError):
            pass
    usd = pair.get("marketCap") or pair.get("fdv") or pair.get("mcap")
    su = solusd or pair.get("sol_usd") or pair.get("solUsd")
    try:
        return (float(usd) / float(su)) if usd and su else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _dex_of(pair=None, dex=None):
    return dex or (pair or {}).get("dexId") or (pair or {}).get("dex")


def _on_curve(dex=None, on_curve=False):
    d = (dex or "").lower().replace("_", "-")
    return bool(on_curve or d in ("pump-fun", "pumpfun", "pump.fun"))


def pool_type_of(dex=None, on_curve=False):
    """bonding_curve, canonical_pumpswap, or other (non-canonical → 1.25% fee)."""
    if _on_curve(dex, on_curve):
        return "bonding_curve"
    d = (dex or "").lower().replace("_", "-")
    if d in ("pumpswap", "pump-swap"):
        return "canonical_pumpswap"
    return "other"


def fee_for(pair, solusd):
    dex = _dex_of(pair)
    return swap_fee(dex=dex, mcap_sol=mcap_sol_of(pair, solusd),
                    on_curve=_on_curve(dex))


def fee_info(pair=None, solusd=None, dex=None, mcap_sol=None, on_curve=False):
    """market_cap_sol, fee_rate and pool_type for a fill. Non-canonical pools are 1.25%."""
    pair = pair or {}
    dex = _dex_of(pair, dex)
    if mcap_sol is None:
        mcap_sol = mcap_sol_of(pair, solusd)
    ptype = pool_type_of(dex, on_curve=_on_curve(dex, on_curve))
    fee = swap_fee(dex=dex, mcap_sol=mcap_sol, on_curve=_on_curve(dex, on_curve))
    try:
        mcap_out = round(float(mcap_sol), 4) if mcap_sol is not None else None
    except (TypeError, ValueError):
        mcap_out = None
    return {"market_cap_sol": mcap_out, "fee_rate": fee, "pool_type": ptype}

DEFAULTS = {
    # universe / safety (scout). v2: younger floor (20 min, after the first post-launch/post-
    # graduation dump window) and lower liquidity floor, like the sniper that worked best.
    "age_min_minutes": 20, "age_max_minutes": 30 * 24 * 60,
    "liquidity_min_usd": 25000, "volume_1h_min_usd": 20000, "top10_max_pct": 30,
    # entry: flow (5m) + chart structure + social checks (trader)
    "accel_min": 1.3, "buy_ratio_min": 0.55, "txns_5m_min": 25,
    "chg_5m_min": -3.0, "chg_5m_max": 20.0, "chg_1h_min": -15.0,
    "require_chart": True, "require_social": True,
    # sizing
    "size_pct": 0.25, "max_open": 3, "min_position_sol": 0.06, "max_token_pct": 0.30,
    # exits on PRICE move from entry (what made the sniper work: room to breathe, let winners run)
    "stop_move": -18.0, "tp1_move": 40.0, "tp1_frac": 0.5,
    "trail_activate_move": 30.0, "trail": 0.20,
    "time_stop_min": 40, "time_band": 8.0,
    "liq_emergency_usd": 5000, "liq_drain_frac": 0.40,
    "cooldown_min": 120,
}
TUNABLE_GRID = {
    "accel_min": [1.0, 1.3, 1.6],
    "buy_ratio_min": [0.52, 0.55, 0.60],
    "stop_move": [-12.0, -18.0, -25.0],
    "trail": [0.15, 0.20, 0.30],
    "time_stop_min": [30, 60],
}
NAME = "flow-structure v2"


def load_params():
    p = dict(DEFAULTS)
    meta = {"name": NAME, "source": "research defaults", "tuned_at": None}
    try:
        with open(STRATEGY_FILE) as f:
            s = json.load(f)
        if s.get("adopted"):
            for k, v in (s.get("params") or {}).items():
                if k in TUNABLE_GRID and v in TUNABLE_GRID[k]:
                    p[k] = v
            meta = {"name": s.get("name", NAME), "source": "tuner", "tuned_at": s.get("updated_at")}
        else:
            meta["tuned_at"] = s.get("updated_at")
    except (FileNotFoundError, ValueError):
        pass
    return p, meta


def slip_pct(trade_usd, liq_usd, floor=1.0):
    if not liq_usd or liq_usd <= 0:
        return 100.0
    return min(100.0, max(floor, 100.0 * trade_usd / liq_usd))


# Real execution cost through Phantom (measured 29 Nov 2026 on a live 0.01 SOL round trip):
# 0.85% Phantom fee each way, ~205k lamports per round trip in network + priority + tip.
PHANTOM_FEE = 0.0085
PHANTOM_NET_SIDE = 0.0001025


V7_NET_SIDE = 0.0005    # sniping needs priority fee / tip: ~0.0005 SOL per side
V7_SLIP_FLOOR = 2.0     # min 2% slippage per side on young pools (sniper competition, gap-aware)


def real_cost_kw(cfg):
    """Cost kwargs for buy_fill/sell_value.
    phantom : venue fee + 0.85%/side + 102,500 lamports/side + max(1%, impact)   (~6.5% RT at 0.05 SOL)
    real_v7 : venue fee + 0.85%/side + 0.0005 SOL/side + max(2%, impact)         (~10.2% RT at 0.05 SOL)"""
    c = (cfg or {}).get("cost")
    if c == "phantom":
        return {"extra_fee": PHANTOM_FEE, "net": PHANTOM_NET_SIDE}
    if c == "real_v7":
        return {"extra_fee": PHANTOM_FEE, "net": V7_NET_SIDE, "slip_floor": V7_SLIP_FLOOR}
    return {}


def buy_fill(size_sol, price_sol, solusd, liq_usd, fee=None, dex=None, mcap_sol=None, on_curve=False, pair=None,
             extra_fee=0.0, net=None, slip_floor=1.0):
    """Returns (qty, slippage_pct) for spending size_sol (incl. network cost) on a buy."""
    if pair is not None and fee is None:
        fee = fee_for(pair, solusd)
    if fee is None:
        fee = swap_fee(dex=dex, mcap_sol=mcap_sol, on_curve=on_curve)
    fee = fee + (extra_fee or 0.0)
    trade_sol = size_sol - (NET if net is None else net)
    if trade_sol <= 0 or not price_sol or price_sol <= 0:
        return 0.0, 100.0
    sp = slip_pct(trade_sol * solusd, liq_usd, slip_floor)
    qty = trade_sol * (1 - fee) / (price_sol * (1 + sp / 100))
    return qty, sp


def sell_value(qty, price_sol, solusd, liq_usd, fee=None, dex=None, mcap_sol=None, on_curve=False, pair=None,
               extra_fee=0.0, net=None, slip_floor=1.0):
    """Estimated proceeds (SOL) of selling qty now, after slippage, official fee and network cost."""
    if pair is not None and fee is None:
        fee = fee_for(pair, solusd)
    if fee is None:
        fee = swap_fee(dex=dex, mcap_sol=mcap_sol, on_curve=on_curve)
    fee = fee + (extra_fee or 0.0)
    gross = qty * price_sol
    sp = slip_pct(gross * solusd, liq_usd, slip_floor)
    return max(0.0, gross * (1 - sp / 100) * (1 - fee) - (NET if net is None else net)), sp


def snap_fields(pair):
    """Normalise a (GeckoTerminal) pair into the fields the strategy uses."""
    v = pair.get("volume") or {}
    tx = pair.get("txns") or {}
    pc = pair.get("priceChange") or {}
    m5 = tx.get("m5") or {}
    h1 = tx.get("h1") or {}
    return {
        "liq": (pair.get("liquidity") or {}).get("usd") or 0,
        "vol_m5": v.get("m5") or 0, "vol_h1": v.get("h1") or 0,
        "buys_m5": m5.get("buys", 0), "sells_m5": m5.get("sells", 0),
        "buys_h1": h1.get("buys", 0), "sells_h1": h1.get("sells", 0),
        "chg_m5": pc.get("m5") or 0, "chg_h1": pc.get("h1") or 0,
    }


def entry_signal(s, p):
    """s: snap_fields dict. Returns (ok, reason, rank)."""
    tx = s["buys_m5"] + s["sells_m5"]
    if s["vol_h1"] <= 0:
        return False, "no 1h volume", 0
    accel = (s["vol_m5"] * 12) / s["vol_h1"]
    br = s["buys_m5"] / tx if tx else 0
    if tx < p["txns_5m_min"]:
        return False, f"only {tx} txns in 5m (<{p['txns_5m_min']})", accel
    if accel < p["accel_min"]:
        return False, f"5m volume pace {accel:.2f}x of 1h avg (<{p['accel_min']})", accel
    if br < p["buy_ratio_min"]:
        return False, f"5m buy share {br:.0%} (<{p['buy_ratio_min']:.0%})", accel
    if not (p["chg_5m_min"] <= s["chg_m5"] <= p["chg_5m_max"]):
        return False, f"5m change {s['chg_m5']:+.1f}% outside {p['chg_5m_min']}..{p['chg_5m_max']}%", accel
    if s["chg_h1"] < p["chg_1h_min"]:
        return False, f"1h change {s['chg_h1']:+.1f}% (<{p['chg_1h_min']}%)", accel
    return True, (f"5m volume pace {accel:.2f}x 1h avg, 5m buy share {br:.0%} of {tx} txns, "
                  f"5m {s['chg_m5']:+.1f}%, 1h {s['chg_h1']:+.1f}%"), accel


def exit_decision(pos, move_pct, liq, held_min, p):
    """Main strategy exits on the live PRICE move from entry (move_pct, %). pos needs
    peak_move_pct, tp1_done, entry_liquidity_usd. Returns None/("partial",frac,reason)/("close",reason)."""
    if liq < p["liq_emergency_usd"]:
        return ("close", f"emergency exit: liquidity ${liq:,.0f} < ${p['liq_emergency_usd']:,}")
    el = pos.get("entry_liquidity_usd")
    if el and liq < el * (1 - p["liq_drain_frac"]):
        return ("close", f"liquidity drained {100*(1-liq/el):.0f}% since entry (rug risk)")
    if move_pct <= p["stop_move"]:
        return ("close", f"stop loss: price {move_pct:+.1f}% (limit {p['stop_move']}%)")
    if not pos.get("tp1_done") and move_pct >= p["tp1_move"]:
        return ("partial", p["tp1_frac"], f"partial take-profit: price {move_pct:+.1f}% >= +{p['tp1_move']}%, selling {p['tp1_frac']:.0%}")
    peak = pos.get("peak_move_pct", move_pct)
    if peak >= p["trail_activate_move"] and (1 + move_pct / 100) <= (1 + peak / 100) * (1 - p["trail"]):
        return ("close", f"trailing stop: peak {peak:+.1f}%, now {move_pct:+.1f}% (trail {p['trail']:.0%})")
    if held_min >= p["time_stop_min"] and abs(move_pct) <= p["time_band"]:
        return ("close", f"time stop: held {held_min:.0f} min, price {move_pct:+.1f}%")
    return None


# ---------------------------------------------------------------------------------------------
# Sleeves: "sniper" (fresh pairs that pass automated research) and "scalper" (quick trades on
# liquid tokens). Together capped at 20% of equity. Sleeve exits use the PRICE move from entry
# (gross), because at small sizes the net P&L starts ~10-15% below zero from fixed costs; the
# realized P&L recorded is always net of the full cost model.
SLEEVE_CAP_PCT = 0.20
SLEEVE_MIN_POS_SOL = 0.035      # below this the 0.002 SOL/side network cost exceeds ~6% per side
SLEEVE_DAILY_LOSS_WARN_FRAC = 0.30  # WARN (never pause, per user) if today's realized loss >= 30% of the cap
SLEEVE_MIN_TRADES_REVIEW = 30       # WARN (never pause) if expectancy and its lower bound are both < 0
SLEEVES = {
    "sniper": {"max_open": 1, "max_age_min": 30, "liq_min": 12000, "txns_5m_min": 30,
               "buy_ratio_min": 0.60, "chg_5m_min": -5.0, "chg_5m_max": 40.0, "top10_max": 30.0,
               "creator_max_pct": 5.0, "lp_locked_min": 90.0, "insiders_max": 30,
               "signal_ttl_s": 120,
               "sl_move": -25.0, "tp1_move": 60.0, "tp1_frac": 0.5, "trail_activate_move": 40.0,
               "trail": 0.25, "time_stop_min": 30, "time_band": 10.0},
    # v2: chart breakout + volume confirmation; expected move = typical 10-min range from the chart
    "scalper": {"max_open": 1, "liq_min": 50000, "accel_min": 1.5, "buy_ratio_min": 0.55,
                "txns_5m_min": 30, "margin_pct": 2.0, "time_stop_min": 15, "sl_ratio": 0.6},
}


def round_trip_cost_pct(size_sol, solusd, liq_usd):
    sp = slip_pct((size_sol - NET) * solusd, liq_usd)
    fee = swap_fee()
    return 100 * (2 * NET / size_sol) + 2 * 100 * fee + 2 * sp


def sleeve_exit(pos, move_pct, liq, held_min, cfg_name):
    """move_pct: live price vs entry price, in %. Returns None/("partial",frac,reason)/("close",reason)."""
    c = SLEEVES[cfg_name]
    if liq < 5000:
        return ("close", f"emergency exit: liquidity ${liq:,.0f} < $5k")
    el = pos.get("entry_liquidity_usd")
    if el and liq < el * 0.6:
        return ("close", f"liquidity drained {100*(1-liq/el):.0f}% since entry (rug risk)")
    peak = pos.get("peak_move_pct", move_pct)
    if cfg_name == "scalper":
        if move_pct >= pos["tp_move"]:
            return ("close", f"scalp take-profit: price {move_pct:+.1f}% >= +{pos['tp_move']:.1f}% target")
        if move_pct <= -pos["sl_move"]:
            return ("close", f"scalp stop: price {move_pct:+.1f}% <= -{pos['sl_move']:.1f}%")
        if held_min >= c["time_stop_min"]:
            return ("close", f"scalp time stop: {held_min:.0f} min, price {move_pct:+.1f}%")
        return None
    if move_pct <= c["sl_move"]:
        return ("close", f"sniper stop: price {move_pct:+.1f}% (limit {c['sl_move']}%)")
    if not pos.get("tp1_done") and move_pct >= c["tp1_move"]:
        return ("partial", c["tp1_frac"], f"sniper partial take-profit: price {move_pct:+.1f}% >= +{c['tp1_move']}%")
    if peak >= c["trail_activate_move"] and (1 + move_pct / 100) <= (1 + peak / 100) * (1 - c["trail"]):
        return ("close", f"sniper trailing stop: peak {peak:+.1f}%, now {move_pct:+.1f}%")
    if held_min >= c["time_stop_min"] and abs(move_pct) <= c["time_band"]:
        return ("close", f"sniper time stop: {held_min:.0f} min, price {move_pct:+.1f}%")
    return None
