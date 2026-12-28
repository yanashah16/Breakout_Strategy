"""Strategy 2 - RSI + Supertrend + ADX + Bollinger mean reversion, after the YouTube video 5I2vtNovJcQ
("GPT: Mean Reversion strategy in Python makes 813%", the MeanReversionRSI strategy of jesse.trade).

    python mean_reversion/video_strategy.py mean_reversion/video_NQ.yaml
    python mean_reversion/video_strategy.py mean_reversion/video_ES.yaml

KNOWN from the strategy page's description: RSI 70/30 on a higher timeframe, Supertrend for the trend, ADX with
20/40 thresholds, Bollinger Bands for entry and exit, stop = 6 ATR.
NOT KNOWN (the code could not be read), so these are MY reading and are all settings in the yaml: timeframes,
indicator lengths, whether Supertrend must agree with the trade, how 20/40 is used, which band closes the trade.

  LONG   close below the lower band, higher-timeframe RSI < rsi_low, ADX between adx_min and adx_max, Supertrend per st_mode
  SHORT  the mirror image (upper band, RSI > 100 - rsi_low)
  EXIT   close beyond the middle / opposite band (exit_band, null = off), the profit target (target_atr x chart ATR, null =
         off, not in the video), the stop, max_hold_bars or flat_time
  FILTERS (not in the video, null / missing = off) day_ema (daily EMA, trade only with it), day_ibs (long only if the last session's
         IBS < it, short mirrored), day_vol_max (daily ATR5 / ATR50 below it), confirm (turn | ibs, as in intraday_strategy.py)
  SECOND RULE (not in the video) add_len (null = off): pullback of add_level daily ATRs over add_len bars, same rule and
         add_* settings as in intraday_strategy.py; same stop, target and exits; each rule has its own hours
  Missing keys: no rsi_tf = no RSI filter, no st_mode = no Supertrend filter, no adx_min / adx_max = no ADX filter, no exit_band = off.
  stop_unit: day (missing = chart) measures stop_atr and target_atr in daily ATR(14) instead of chart ATR.
Higher-timeframe values use only completed bars. Orders fill at the next bar's open.
"""
import numpy as np

from intraday_strategy import second_rule
from mr_engine import hours_mask, main, off


def signals(mk, p):
    b = mk.bars(p["timeframe"])
    z, k = b.get("z", int(p["bb_len"])), p["bb_mult"]
    eL, eS = z < -k, z > k
    if not off(p.get("rsi_tf")):                              # missing = no RSI filter
        r, lo = mk.htf(b, p["rsi_tf"], "rsi", int(p["rsi_len"])), p["rsi_low"]
        eL, eS = eL & (r < lo), eS & (r > 100 - lo)
    mode = p.get("st_mode", "off")                                       # with = trade with the Supertrend, against, off
    if mode not in ("with", "against", "off", False):         # yaml reads a bare off as False
        raise SystemExit(f"st_mode must be with / against / off, not {mode!r}")
    if mode in ("with", "against"):
        s = mk.htf(b, p["st_tf"], "st", float(p["st_factor"]), int(p["st_len"])) * (1 if mode == "with" else -1)
        eL, eS = eL & (s > 0), eS & (s < 0)
    if not (off(p.get("adx_min")) and off(p.get("adx_max"))):
        a = mk.htf(b, p["adx_tf"], "adx", int(p["adx_len"]))
    if not off(p.get("adx_min")):
        eL, eS = eL & (a >= p["adx_min"]), eS & (a >= p["adx_min"])
    if not off(p.get("adx_max")):
        eL, eS = eL & (a <= p["adx_max"]), eS & (a <= p["adx_max"])
    with np.errstate(invalid="ignore"):
        if not off(p.get("day_ema")):
            e = mk.htf(b, "D", "ema", int(p["day_ema"]))
            eL, eS = eL & (b.c > e), eS & (b.c < e)
        if not off(p.get("day_ibs")):
            e = mk.htf(b, "D", "ibs")
            eL, eS = eL & (e < p["day_ibs"]), eS & (e > 1 - p["day_ibs"])
        if not off(p.get("day_vol_max")):
            ok = mk.htf(b, "D", "atr", 5) / mk.htf(b, "D", "atr", 50) < p["day_vol_max"]
            eL, eS = eL & ok, eS & ok
    if p.get("confirm") == "turn":
        eL, eS = np.r_[False, eL[:-1]] & (b.c > b.o), np.r_[False, eS[:-1]] & (b.c < b.o)
    elif p.get("confirm") == "ibs":
        eL, eS = eL & (b.get("ibs") < 0.2), eS & (b.get("ibs") > 0.8)
    elif not off(p.get("confirm")):
        raise SystemExit("confirm must be turn, ibs or null")
    band = p.get("exit_band")
    if not off(band) and band not in ("middle", "opposite"):
        raise SystemExit("exit_band must be middle, opposite or null")
    x = np.inf if off(band) else 0.0 if band == "middle" else k
    atr = mk.htf(b, "D", "atr", 14) if p.get("stop_unit") == "day" else b.get("atr", int(p["atr_len"]))
    dist = np.full(b.n, np.nan) if off(p.get("stop_atr")) else p["stop_atr"] * atr
    goal = np.full(b.n, np.nan) if off(p.get("target_atr")) else p["target_atr"] * atr
    eS = eS & ~eL
    if not off(p.get("add_len")):
        ok = hours_mask(b, p.get("skip_hours"))
        eL, eS = eL & ok, eS & ok
        with np.errstate(invalid="ignore"):
            L2, S2 = second_rule(mk, b, p, mk.htf(b, "D", "atr", 14))
        L2 = L2 & ~eL
        S2 = S2 & ~eS & ~L2
        eL, eS = (eL | L2) & ~eS, (eS | S2) & ~eL & ~L2
    return b, eL, eS, (z > x) & ~eL, (z < -x) & ~eS, dist, goal


if __name__ == "__main__":
    main(signals, "video", "video_NQ.yaml")
