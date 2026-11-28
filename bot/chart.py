"""Chart analysis from 1-minute closes + volumes (PAPER project). The SAME function is used live
(series recorded by recorder.py, or GeckoTerminal's public 1-minute OHLCV as a fallback) and in the
tuner's replay (series rebuilt from recorded snapshots, no lookahead), so backtests match live.

Features over the last 60 one-minute bars:
  vwap        volume-weighted average price (60 bars)
  above_vwap  last close > vwap
  ext_vwap    last close / vwap - 1        (extension; > 25% = chasing)
  dist_high   last close / 60-bar high - 1 (0 = at the high)
  higher_lows lows of the last three 10-bar segments strictly rising
  breakout    last close > highest close of the previous 20 bars, and those 20 bars ranged < 25%
              (breakout from a consolidation)
  vol_confirm mean volume of the last 5 bars >= 1.5x mean of the 30 bars before
  move_5      last close / close 5 bars ago - 1
  exp_move    median 10-bar range (high/low - 1), in %, used as the expected move for scalps
Signal (`trend_ok`): above_vwap and (breakout or higher_lows) and vol_confirm and ext_vwap <= 25%
and move_5 <= 20% (don't buy a vertical candle / a top)."""
import statistics


def features(closes, vols):
    n = len(closes)
    if n < 25 or min(closes) <= 0:
        return None
    c, v = closes[-60:], vols[-60:]
    sv = sum(v)
    vwap = sum(a * b for a, b in zip(c, v)) / sv if sv > 0 else sum(c) / len(c)
    last = c[-1]
    hi = max(c)
    segs = [c[-30:-20], c[-20:-10], c[-10:]] if len(c) >= 30 else None
    hl = bool(segs and min(segs[0]) < min(segs[1]) < min(segs[2]))
    prev = c[-21:-1]
    breakout = last > max(prev) and (max(prev) / min(prev) - 1) < 0.25
    rv = v[-35:-5]
    vol_confirm = bool(rv) and (sum(v[-5:]) / 5) >= 1.5 * (sum(rv) / len(rv)) and sum(rv) > 0
    move_5 = last / c[-6] - 1
    rngs = [max(c[i:i + 10]) / min(c[i:i + 10]) - 1 for i in range(0, len(c) - 9)]
    f = {"bars": len(c), "vwap": vwap, "above_vwap": last > vwap, "ext_vwap": round(last / vwap - 1, 4),
         "dist_high": round(last / hi - 1, 4), "higher_lows": hl, "breakout": breakout,
         "vol_confirm": vol_confirm, "move_5": round(move_5, 4),
         "exp_move": round(100 * statistics.median(rngs), 2) if rngs else 0}
    f["trend_ok"] = bool(f["above_vwap"] and (breakout or hl) and vol_confirm and f["ext_vwap"] <= 0.25 and move_5 <= 0.20)
    return f


def describe(f):
    if not f:
        return "chart: not enough bars"
    tags = [k for k in ("above_vwap", "breakout", "higher_lows", "vol_confirm") if f[k]]
    return (f"chart {f['bars']} bars: {'+'.join(tags) or 'no structure'}, {f['ext_vwap']:+.0%} vs VWAP, "
            f"{f['dist_high']:+.0%} from 60m high, 5m {f['move_5']:+.0%}, typical 10m range {f['exp_move']:.1f}%")


def why_not(f):
    if not f:
        return "not enough chart history"
    if not f["above_vwap"]:
        return "price below VWAP"
    if not (f["breakout"] or f["higher_lows"]):
        return "no breakout or higher lows"
    if not f["vol_confirm"]:
        return "no volume confirmation"
    if f["ext_vwap"] > 0.25:
        return f"extended {f['ext_vwap']:+.0%} above VWAP"
    if f["move_5"] > 0.20:
        return f"vertical 5m move {f['move_5']:+.0%} (top risk)"
    return "ok"
