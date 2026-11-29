"""Strategy lab: candidate entry rules + exit plans shared by the backtester (lab/backtest.py)
and the live shadow sleeves (shadow.py). PAPER trading only. Every rule looks only at data up to
and including the current bar (no lookahead). Bars are 1 minute; v = USD volume per minute
(OHLCV bar volume, or the 5-minute volume / 5 for our own snapshots)."""
import math

MIN_BARS = 36


def feats(c, v, i, liq=None, age=None, flow=None):
    """Features at bar i from closes c and per-minute volume v (lists/arrays). None if too short."""
    if i < MIN_BARS - 1 or c[i] <= 0:
        return None
    def r(n):
        j = i - n
        return c[i] / c[j] - 1 if j >= 0 and c[j] > 0 else None
    w30 = c[i - 29:i + 1]
    vw = v[i - 29:i + 1]
    sv = sum(vw)
    vwap = sum(a * b for a, b in zip(w30, vw)) / sv if sv > 0 else None
    v5 = sum(v[i - 4:i + 1]) / 5
    vbase = sum(v[i - 34:i - 4]) / 30
    lo = lambda a, b: min(c[a:b])
    n60 = max(0, i - 60)
    f = {
        "c": c[i], "r1": r(1), "r5": r(5), "r15": r(15), "r30": r(30), "r60": r(60),
        "hi30": max(c[i - 30:i]), "lo30": min(c[i - 30:i]),
        "hi60": max(c[n60:i + 1]),
        "vr": (v5 / vbase) if vbase > 0 else (9.9 if v5 > 0 else 0.0),
        "v5_usd": v5 * 5,
        "vwap": vwap,
        "hl": lo(i - 9, i + 1) > lo(i - 19, i - 9) > lo(i - 29, i - 19),
        "green2": c[i] > c[i - 1] > c[i - 2],
        "liq": liq, "age": age,
        "bs": (flow or {}).get("bs"), "tx5": (flow or {}).get("tx5"),
    }
    f["dd60"] = c[i] / f["hi60"] - 1 if f["hi60"] > 0 else 0
    f["range30"] = f["hi30"] / f["lo30"] - 1 if f["lo30"] > 0 else 9
    f["above_vwap"] = vwap is not None and c[i] > vwap
    return f


def _between(x, a, b):
    return x is not None and a <= x <= b


def _liq_ok(f, m=15000):
    return f["liq"] is None or f["liq"] >= m


# name -> (description, rule). Rules are deliberately simple so they generalise.
ENTRIES = {
    "brk30_vol": ("30-min high breakout on a 2x volume spike, not already +25% in 5m",
                  lambda f: _liq_ok(f) and f["c"] > f["hi30"] and f["vr"] >= 2 and _between(f["r5"], 0, 0.25)),
    "brk60_strong": ("60-min high breakout with +10% in 15m, above VWAP, 1.5x volume",
                     lambda f: _liq_ok(f) and f["c"] >= f["hi60"] and (f["r15"] or 0) >= 0.10 and f["vr"] >= 1.5 and f["above_vwap"]),
    "mom15_hl": ("momentum: +15% in 15m, +3% in 5m, higher lows",
                 lambda f: _liq_ok(f) and (f["r15"] or 0) >= 0.15 and (f["r5"] or 0) >= 0.03 and f["hl"]),
    "dip_reclaim": ("mean reversion: 25%+ below 60-min high, not dead (r60 > -60%), two green minutes",
                    lambda f: _liq_ok(f) and f["dd60"] <= -0.25 and (f["r60"] or -1) >= -0.6 and f["green2"] and f["vr"] >= 1.0),
    "dip_deep_bounce": ("mean reversion: -35% in 30m then a +2% green minute",
                        lambda f: _liq_ok(f) and (f["r30"] or 0) <= -0.35 and (f["r1"] or 0) >= 0.02),
    "vol_spike": ("volume spike scalp: 3x volume, green minute, 0..+10% in 5m",
                  lambda f: _liq_ok(f) and f["vr"] >= 3 and (f["r1"] or 0) > 0 and _between(f["r5"], 0, 0.10)),
    "trend_pullback": ("uptrend pullback: +30% in 60m, 8-20% off the high, above VWAP",
                       lambda f: _liq_ok(f) and (f["r60"] or 0) >= 0.30 and -0.20 <= f["dd60"] <= -0.08 and f["above_vwap"]),
    "quiet_breakout": ("breakout from a tight 30-min range (<10%) on 2x volume",
                       lambda f: _liq_ok(f) and f["range30"] <= 0.10 and f["c"] > f["hi30"] and f["vr"] >= 2),
    "grad_early": ("young pool (<= 90 min old, e.g. fresh pump.fun graduation) with +5% in 5m on 1.5x volume",
                   lambda f: _liq_ok(f, 10000) and f["age"] is not None and f["age"] <= 90 and (f["r5"] or 0) >= 0.05 and f["vr"] >= 1.5),
    "flow_buyers": ("order flow (needs live txn counts): >= 60% buys, >= 50 txns/5m, 0..+15% in 5m",
                    lambda f: _liq_ok(f) and f["bs"] is not None and f["bs"] >= 0.60 and (f["tx5"] or 0) >= 50 and _between(f["r5"], 0, 0.15)),
    # v6 (29 Nov 2026): web-research rule sets, pre-registered with FIXED exits (no tuning).
    "act_surge": ("activity surge (Reddit 'volume surfing' / LatencyZero activity metrics): >=40 txns/5m, >=60% buys, "
                  "0..+15% in 5m, liq >= $8k, pool 10 min..6 h old",
                  lambda f: _liq_ok(f, 8000) and f["age"] is not None and 10 <= f["age"] <= 360 and f["bs"] is not None
                  and f["bs"] >= 0.60 and (f["tx5"] or 0) >= 40 and _between(f["r5"], 0, 0.15)),
    "brk_flow": ("30-min breakout on 3x volume with >=55% buys and >=30 txns/5m, liq >= $10k",
                 lambda f: _liq_ok(f, 10000) and f["c"] > f["hi30"] and f["vr"] >= 3 and f["bs"] is not None
                 and f["bs"] >= 0.55 and (f["tx5"] or 0) >= 30),
    "young_mom_safe": ("young momentum (DexSnipe-style safety via avoid filters): pool 5-60 min, liq >= $10k, "
                       "+5% in 5m on 2x volume, >=55% buys",
                       lambda f: _liq_ok(f, 10000) and f["age"] is not None and 5 <= f["age"] <= 60
                       and (f["r5"] or 0) >= 0.05 and f["vr"] >= 2 and (f["bs"] is None or f["bs"] >= 0.55)),
    "trend_pb_flow": ("uptrend pullback with healthy flow: +30% in 60m, 10-25% off the high, >=55% buys, >=30 txns/5m",
                      lambda f: _liq_ok(f, 10000) and (f["r60"] or 0) >= 0.30 and -0.25 <= f["dd60"] <= -0.10
                      and f["bs"] is not None and f["bs"] >= 0.55 and (f["tx5"] or 0) >= 30),
    "mature_scalp": ("older deep pool scalp (clusterz 'older token'): pool >= 6 h, liq >= $40k, 2x volume, "
                     "0..+8% in 5m, >=60% buys",
                     lambda f: _liq_ok(f, 40000) and f["liq"] is not None and f["age"] is not None and f["age"] >= 360
                     and f["vr"] >= 2 and _between(f["r5"], 0, 0.08) and f["bs"] is not None and f["bs"] >= 0.60),
    "surv_brk": ("M1 SURV-BRK liquid-survivor breakout (Momentum Lead; Arrow/Parasol): pool >= 12 h, liq >= $50k, "
                 "5m volume >= 3x the 30m pace, >=58% buys, +2..+10% in 5m (FDV band not available in bars, not applied)",
                 lambda f: _liq_ok(f, 50000) and f["age"] is not None and f["age"] >= 720 and f["vr"] >= 3
                 and f["bs"] is not None and f["bs"] >= 0.58 and _between(f["r5"], 0.02, 0.10)),
    "control_any": ("CONTROL: enter any liquid token every 30 min regardless of signal (shows the cost drag)",
                    None),  # handled by the engines (every 30th bar)
    # research controls (/workspace/research/solana-memecoin-patterns.md #4, #16): pre-registered, NOT tuned
    "ctrl_postmig_dip": ("NEGATIVE CONTROL (published -15.7%/trade): pool <= 24 h old, >= 40% below its 60-min high; +30%/-30% bracket",
                         lambda f: f["age"] is not None and f["age"] <= 1440 and f["dd60"] <= -0.40),
    "baseline_age30": ("BASELINE: buy every pool at 30 minutes old, hold 60 minutes (calibration)", None),  # engines
}

# Research-driven controls use fixed, pre-registered exits (no tuning, so they stay honest controls)
PREREG_EXIT = {"ctrl_postmig_dip": {"tp": 30, "sl": -30, "time": 90, "trail": None},
               # v6 web-research sleeves: exits fixed before any test
               "act_surge": {"tp": 100, "sl": -30, "time": 60, "trail": [40, 0.20]},
               "brk_flow": {"tp": 100, "sl": -30, "time": 90, "trail": [50, 0.20]},
               "young_mom_safe": {"tp": 80, "sl": -25, "time": 30, "trail": [25, 0.20]},
               "trend_pb_flow": {"tp": 40, "sl": -20, "time": 45, "trail": None},
               "mature_scalp": {"tp": 20, "sl": -12, "time": 30, "trail": None},
               "surv_brk": {"tp": 1000, "sl": -12, "time": 60, "trail": [20, 0.15]},
               "baseline_age30": {"tp": 100000, "sl": -100, "time": 60, "trail": None}}
DEPTH_CAP = 0.02   # never trade more than 2% of pool liquidity (fills capped by pool depth)
ENTRY_DELAY_BARS = 1  # backtest fills one bar (~60 s) after the signal (latency)

# Exit grid swept by the backtester. tp/sl in %, time in minutes, trail = (activate %, give-back fraction)
TP = [8, 12, 20, 35, 60, 100]
SL = [-8, -15, -25, -40]
TIME = [10, 30, 90]
TRAIL = [None, (15, 0.35)]


def exit_grid():
    for tp in TP:
        for sl in SL:
            for tm in TIME:
                for tr in TRAIL:
                    if tr and tr[0] >= tp:
                        continue
                    yield {"tp": tp, "sl": sl, "time": tm, "trail": tr}


def exit_check(move_pct, peak_pct, held_min, ex, liq=None, entry_liq=None):
    """Return a reason string to close, else None. move/peak are gross price moves in %."""
    if ex.get("liq_emergency") and liq is not None and liq < ex["liq_emergency"]:
        return f"emergency exit: liquidity ${liq:,.0f} < ${ex['liq_emergency']:,.0f}"
    if entry_liq and liq is not None and liq < 0.4 * entry_liq:
        return f"liquidity drain ({liq:,.0f} < 40% of entry {entry_liq:,.0f})"
    if move_pct <= ex["sl"]:
        return f"stop {move_pct:+.1f}% <= {ex['sl']}%"
    if move_pct >= ex["tp"]:
        return f"take-profit {move_pct:+.1f}% >= +{ex['tp']}%"
    tr = ex.get("trail")
    if tr and peak_pct >= tr[0]:
        floor = ((1 + peak_pct / 100) * (1 - tr[1]) - 1) * 100
        if move_pct <= floor:
            return f"trailing stop (peak {peak_pct:+.1f}%, now {move_pct:+.1f}%)"
    if held_min >= ex["time"]:
        band = ex.get("time_band")
        if band is not None and abs(move_pct) > band:
            return None
        return f"time stop {held_min:.0f}m (move {move_pct:+.1f}%)"
    return None


def exit_label(ex):
    s = f"TP +{ex['tp']}% / SL {ex['sl']}% / {ex['time']}m"
    if ex.get("trail"):
        s += f" / trail {int(ex['trail'][1]*100)}% after +{ex['trail'][0]}%"
    return s


def lcb(xs, z=1.96):
    n = len(xs)
    if n < 2:
        return None
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return m - z * sd / math.sqrt(n)
