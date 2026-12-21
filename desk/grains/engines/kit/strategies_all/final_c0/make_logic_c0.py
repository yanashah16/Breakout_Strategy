"""Plain-English strategy logic for every final pick (final_c0/picks.csv + yaml/<INST>/final_c0/*.yaml).

    python final_c0/make_logic_c0.py      -> final_c0/STRATEGY_LOGIC.md

Every number in the text comes from the strategy's yaml; settings the yaml leaves out are the engine defaults
(patterns/patterns_backtest.py COMMON + SETUP_KEYS, triangle/triangle_backtest.py TRI, grain_search/custom_patterns.py DEFAULTS).
"""
import sys
from pathlib import Path

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent; ROOT = HERE.parent; BT = ROOT.parent
sys.path.insert(0, str(BT / "patterns")); sys.path.insert(0, str(BT / "triangle")); sys.path.insert(0, str(ROOT / "grain_search"))
import patterns_backtest as pb          # noqa: E402
import triangle_backtest as _tb         # noqa: E402,F401  registers the triangle defaults in pb.SETUP_KEYS
import custom_patterns as cp            # noqa: E402

MKT = {"ZS": ("Soybeans", "CBOT:ZS1!", 0.25, 12.5), "ZC": ("Corn", "CBOT:ZC1!", 0.25, 12.5),
       "KC": ("Coffee", "ICEUS:KC1!", 0.05, 18.75), "CC": ("Cocoa", "ICEUS:CC1!", 1.0, 10.0), "SB": ("Sugar No. 11", "ICEUS:SB1!", 0.01, 11.2)}
SESSION = {"ZS": "CBOT grains: night 20:00-08:45 and day 09:30-14:20 New York (19:00-07:45 / 08:30-13:20 Chicago)",
           "ZC": "CBOT grains: night 20:00-08:45 and day 09:30-14:20 New York (19:00-07:45 / 08:30-13:20 Chicago)",
           "KC": "ICE coffee: 04:15-13:30 New York, no night session", "CC": "ICE cocoa: 04:45-13:30 New York, no night session",
           "SB": "ICE sugar: 03:30-13:00 New York, no night session"}
SOFT_OPEN = {"KC": "04:15", "CC": "04:45", "SB": "03:30"}
SOFT_CLOSE = {"KC": "13:30", "CC": "13:30", "SB": "13:00"}
ENGINE_SETUP = {"pullback": "pullback", "flag": "flag", "trendline": "trendline", "multitouch": "multitouch",
                "zoneline_bounce": "zoneline", "zoneline_retest": "zoneline", "triangle": "triangle"}


def g(v):
    """short number text"""
    if isinstance(v, bool): return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def hours_text(inst, w):
    if w in (None, "all"): return None
    a, b = str(w).split("-")
    if inst in SOFT_OPEN:
        o, c = SOFT_OPEN[inst], SOFT_CLOSE[inst]
        if a == "18:00": a = f"{o} (the open; window set as 18:00)"
        if b == "16:00": b = f"{c} (the close; window set as 16:00)"
    return f"only on bars that OPEN between {a} and {b} New York time"


def engine_params(pat, ps):
    setup = ENGINE_SETUP[pat]
    p = {**pb.COMMON, **pb.SETUP_KEYS[setup], **(pb.FLAG_EXTRA if setup == "flag" else {})}
    p["trend_ema"] = None                                     # run.py / strategy_sweep: no trend filter unless set
    p.update({k: v for k, v in ps.items() if not k.startswith("xf_") and k != "side"})
    return p


# ----------------------------------------------------------------------------- entry rules
def e_pullback(p):
    L = [f"Trend on the chart: EMA({p['ema_fast']}) above EMA({p['ema_slow']}) and the close above EMA({p['ema_slow']})"
         + (f"; EMA({p['ema_fast']}) also higher than {p['ema_slope_bars']} bars ago" if p.get("ema_slope_bars") else "") + ".",
         f"Impulse: the swing high (highest high of the last {p['swing_bars']} bars) stood at least {g(p['push_atr'])} x ATR above EMA({p['ema_fast']}),"
         f" and it is at least {p['min_pull_bars']} bars old."
         + (f" The swing high was a breakout: not below any high of the {p['new_high_bars']} bars before it." if p.get("new_high_bars") else ""),
         f"Pullback: price has fallen at least {g(p['pull_atr'])} x ATR from the swing high"
         + (f", a retracement of {g(p['retr_min'] or 0)} to {g(p['retr_max'] or 1)} of the impulse leg (lowest low of the {p['leg_bars']} bars before the swing high up to it)"
            if (p.get("retr_min") or p.get("retr_max")) else "")
         + f", and this bar's low reaches EMA({p['ema_fast']})" + (f" + {g(p['touch_atr'])} x ATR" if p["touch_atr"] else "") + ".",
         "Order: BUY STOP 1 tick above the signal bar's high, valid for the next bar only (placed again on every bar the setup still holds).",
         "One trade per swing high. Shorts are the mirror image (EMA fast below slow, swing low, rally to the fast EMA, sell stop 1 tick below the bar's low)."]
    if p.get("vol_min"): L.append(f"Volume: the signal bar's volume is at least {g(p['vol_min'])} x the average volume of the {p['vol_len']} bars before.")
    return L


def e_flag(p):
    L = [f"Pole: the highest high of the last {p['flag_max_bars']} bars is the pole top, {p['flag_min_bars']} to {p['flag_max_bars']} bars ago. "
         f"The pole runs from the lowest low of the {p['pole_bars']} bars before the top up to the top, and is at least {g(p['pole_atr'])} x ATR tall."
         + (f" The pole took at least {p['pole_min_bars']} bars." if p.get("pole_min_bars") else "")
         + (f" Pole height is at least {g(p['pole_min_datr'])} x the daily ATR(14) of the previous sessions." if p.get("pole_min_datr") else ""),
         f"Flag: the bars after the top make no new high; the deepest flag low gives back at most {g(p['max_retrace'])} of the pole; "
         f"the flag's height is at most {g(p['flag_max_pct'])} of the pole; the flag drifts sideways or down "
         f"(its last close is not above its first close + {g(p['flag_slope_atr'])} x ATR).",
         "Order: BUY STOP 1 tick above the flag high, next bar only (placed again while the flag holds). One trade per pole.",
         "Shorts: the mirror (bear flag, sell stop 1 tick below the flag low)."]
    if p.get("min_risk_atr"): L.append(f"Skip a flag whose height (entry level to flag low) is under {g(p['min_risk_atr'] - p['sl_atr'])} x ATR.")
    if p.get("adx_min"): L.append(f"Chart ADX(14) at least {g(p['adx_min'])} at the signal bar.")
    if p.get("adx_max"): L.append(f"Chart ADX(14) at most {g(p['adx_max'])} at the signal bar (a young trend).")
    if p.get("fast_slope_atr") is not None:
        L.append(f"Momentum: EMA({p['fast_ema']}) on {p['fast_tf']}-minute candles rose at least {g(p['fast_slope_atr'])} x ATR over the last {p['fast_slope_bars']} candles"
                 " (fell, for shorts); last completed candle.")
    return L


def e_trendline(p):
    L = [f"Pivots: a pivot high is a high above the {p['pv_left']} bars before and the {p['pv_right']} bars after it; it is known only {p['pv_right']} bars later.",
         f"Line (long): through the last two pivot highs, the second LOWER than the first (a falling line), {p['min_span']} to {p['max_span']} bars apart, "
         "with no close above the line between them" + (f" (up to {g(p['line_tol_atr'])} ATR tolerance)" if p["line_tol_atr"] else "") + ".",
         f"The line stays live for {p['max_age']} bars after the second pivot.",
         "Entry: at the CLOSE of the first bar that closes above the line" + (f" + {g(p['break_atr'])} x ATR" if p["break_atr"] else "") + ".",
         "Shorts: a rising line through two pivot lows, entry at the first close below it."]
    if p.get("min_risk_atr"):
        L.append(f"Skip the break if the entry is less than {g(p['min_risk_atr'] - p['sl_atr'])} x ATR above the lowest low since the first pivot (below the highest high, shorts).")
    if p.get("vol_min"): L.append(f"Volume: the breakout bar's volume is at least {g(p['vol_min'])} x the average volume of the {p['vol_len']} bars before.")
    return L


def e_multitouch(p):
    L = [f"Pivots: a high (low) above (below) the {p['pivot_bars']} bars on each side, known {p['pivot_bars']} bars later"
         + (f", with a swing of at least {g(p['prominence_atr'])} x ATR on both sides" if p["prominence_atr"] else "") + ".",
         f"Lines: every pair of the last {p['max_pivots']} pivots is a candidate line (falling through highs or rising through lows), "
         f"at most {g(p['slope_max_atr'])} ATR of slope per bar" + (f", pivots at least {p['min_gap_bars']} bars apart" if p["min_gap_bars"] else "") + ". "
         f"A candidate needs no close beyond it from its first pivot to now ({g(p['touch_atr'])} ATR tolerance). "
         f"The line with the most pivots within {g(p['touch_atr'])} ATR of it wins; it needs at least {p['min_touches']} touches. "
         "The active line is replaced whenever a new pivot finds a valid line.",
         "Entry: at the CLOSE of the first bar that closes" + (f" more than {g(p['break_atr'])} x ATR" if p["break_atr"] else "") +
         " through the line: falling line broken upward = LONG, rising line broken downward = SHORT.",
         f"Skip the trade if the structure stop (lowest low since the line's last touch for longs, highest high for shorts) is not between "
         f"{g(p['risk_min_atr'])} and {g(p['risk_max_atr'])} x ATR from the entry."]
    if p.get("min_risk_atr"): L.append(f"Also skip it if that distance is under {g(p['min_risk_atr'] - p['sl_atr'])} x ATR.")
    return L


def e_zoneline(p, mode):
    L = [f"Pivots: {p['pivot_bars']} bars on each side, with a swing of at least {g(p['prominence_atr'])} x ATR on both sides (known {p['pivot_bars']} bars later).",
         f"Zone line: a straight line through at least {p['min_touches']} pivots that sit within {g(p['zone_atr'])} x ATR of it, at least {p['min_gap_bars']} bars apart, "
         f"with at most {g(p['slope_max_atr'])} ATR of slope per bar, and no close beyond the zone (rising lines through lows, falling lines through highs)."]
    if mode == "bounce":
        L += ["BOUNCE entry (long at a rising line): the bar's low enters the zone, it closes above the line and is an up candle (close > open). Entry at that CLOSE.",
              f"The approach must be smooth: price fell at most {g(p['approach_max_atr'])} x ATR over the last {p['approach_bars']} bars."
              + (" The last pivot high must be above the one before (an uptrend)." if p["bounce_need_trend"] else ""),
              "Shorts: the mirror at a falling line (high enters the zone, close below the line, down candle)."]
    else:
        L += ["BREAK + RETEST entry (short at a rising line): a close breaks through the zone"
              + (" (and the last pivot high is below the one before)" if p["break_need_lh"] else "") + "; "
              f"within {p['retest_bars']} bars the high comes back into the zone (the retest); then, within {p['confirm_bars']} bars, a close below the retest bar's low = "
              "entry at that CLOSE. A close back through the zone cancels the setup.",
              "Longs: the mirror at a falling line (break up, retest from above, close above the retest bar's high)."]
    L.append(f"Skip the trade if the structure stop is not between {g(p['risk_min_atr'])} and {g(p['risk_max_atr'])} x ATR from the entry.")
    if p.get("min_risk_atr"): L.append(f"Also skip it if that distance is under {g(p['min_risk_atr'] - p['sl_atr'])} x ATR.")
    return L


def e_triangle(p):
    shapes = {"both": "ascending AND descending triangles", "ascending": "ascending triangles only", "descending": "descending triangles only"}[p["tri_shapes"]]
    L = [f"Pivots: a high (low) that is the highest (lowest) of the {p['pv_window']} bars on each side, used once {p['pv_window']} bars have closed after it.",
         f"At each bar take the pivots of the last {p['tri_lookback']} bars: the last {p['tri_pivots']} pivot highs and the last {p['tri_pivots']} pivot lows "
         "(at least 2 highs, 2 lows and 5 pivots in all).",
         f"Fit a straight line through the highs and one through the lows (slope as a share of the average price per pivot). Ascending triangle = flat top "
         f"(|slope of highs| <= {g(p['max_high_slope'])}) and rising lows (slope of lows >= {g(p['min_low_slope'])}); descending = the mirror. "
         f"Both lines need R-squared >= {g(p['min_r2'])}. Traded: {shapes}."]
    if p["tri_side"] == "breakout":
        L.append("Entry: " + ("STOP order for the next bar, 1 tick beyond the flat side" if p["tri_entry"] == "stop" else "at the close of the signal bar") +
                 ": ascending -> BUY above the flat top, descending -> SELL below the flat bottom. One trade per pattern.")
    else:
        L.append("Entry: AGAINST the triangle (ascending -> short, descending -> long). One trade per pattern.")
    if p.get("min_risk_atr"): L.append(f"Skip it if the last pivot on the sloped side is less than {g(p['min_risk_atr'] - p['sl_atr'])} x ATR from the entry level.")
    return L


def e_custom(pat, inst, q):
    if pat == "orb":
        op = cp.DAY_OPEN.get(inst, 570); o = f"{op // 60:02d}:{op % 60:02d}"
        return [f"Opening range = high and low of the first {q['or_min']} minutes of the day session (from {o} New York).",
                f"After the range: BUY STOP 1 tick above the range high and SELL STOP 1 tick below the range low, until {q['end']} New York. First touch of each side only;"
                " a bar that touches both sides is skipped." + (" Only the FIRST side that breaks trades that day." if q["first_only"] else "")]
    if pat == "pdhl":
        what = "the previous session" if int(q["days"]) == 1 else f"the previous {q['days']} sessions"
        return [f"Levels: the highest high and lowest low of {what} (session = 18:00-17:00 New York; for KC / CC / SB that is the trading day).",
                "BUY STOP 1 tick above the high, SELL STOP 1 tick below the low; first touch of each side per session; a bar that touches both is skipped."]
    if pat == "fade":
        return [f"Big bar: range (high - low) at least {g(q['k_atr'])} x ATR(14) of the bar before.",
                f"Up bar closing in the top {int(q['close_pct'] * 100)}% of its range -> SELL at its close; down bar closing in the bottom {int(q['close_pct'] * 100)}% -> BUY at its close (fade the move)."]
    if pat == "night_open":
        return [f"BUY at the OPEN of the bar that starts at {q['at']} New York (the CBOT night-session open, 19:00 Chicago) every session"
                + (f", except session weekday {q['skip_dow']}" if q.get("skip_dow") is not None else "") + ". In practice: a market / limit order in the pre-open so it fills in the opening match."]
    if pat == "donch":
        return [f"Donchian breakout: BUY at the close of the first bar that closes above the highest high of the {q['n']} bars before it; "
                f"SELL at the close of the first bar that closes below the lowest low of the {q['n']} bars before it."]
    if pat == "squeeze":
        return [f"Squeeze: Bollinger Bands ({q['len']}, 2 std) inside the Keltner channel (SMA {q['len']} +- {g(q['kck'])} x ATR(14)) for at least {q['min_sq']} bars in a row.",
                "On the first bar after the squeeze ends: close above the upper Bollinger band -> BUY at the close; close below the lower band -> SELL at the close."]
    if pat == "dip":
        return [f"Long: a new {q['n']}-bar high was made within the last {q['look']} bars; the previous close is at least {g(q['k'])} x ATR (previous bar) below the highest high of the "
                f"{q['look']} bars before this one (a dip); this bar is an up candle closing above the previous bar's high -> BUY at the close.",
                "Short: the mirror (recent new low, bounce of k x ATR, down candle closing below the previous low -> SELL at the close)."]
    if pat == "ema_cross":
        return [f"EMA({q['fast']}) crosses above EMA({q['slow']}) -> BUY at the close; crosses below -> SELL at the close (EMAs of the closes on the chart timeframe)."]
    if pat == "rsi_pb":
        return [f"RSI({q['n']}) crosses below {g(q['lvl'])} while the close is above EMA({q['trend']}) -> BUY at the close (a dip in an uptrend).",
                f"RSI({q['n']}) crosses above {g(100 - q['lvl'])} while the close is below EMA({q['trend']}) -> SELL at the close."]
    if pat == "inside_brk":
        nr = int(q["nr"])
        return ["Inside bar: high <= the previous bar's high and low >= the previous bar's low" + (f", and its range is the smallest of the last {nr} bars" if nr > 1 else "") + ".",
                "On the NEXT bar only: BUY STOP 1 tick above the inside bar's high, SELL STOP 1 tick below its low. If that bar touches both levels, no trade."]
    raise KeyError(pat)


ENTRY_KIND = {"pullback": 1, "flag": 1, "triangle": 1, "orb": 1, "pdhl": 1, "inside_brk": 1, "night_open": 1}


# ----------------------------------------------------------------------------- filters
def filters(inst, pat, ps, p):
    F = []
    side = int(ps.get("side", 0) or 0)
    if side: F.append(("LONG trades only" if side == 1 else "SHORT trades only") + " (the other side's signals are ignored).")
    w = ps.get("hours") if pat not in ENGINE_SETUP else (p or {}).get("trade_hours")
    ht = hours_text(inst, w)
    if ht: F.append(f"Entries {ht}.")
    if p:
        if p.get("trend_ema"):
            sl = int(p.get("trend_slope") or 0)
            F.append(f"Higher-timeframe trend: on {p['trend_tf']}-minute candles (last completed one) longs need close > EMA({p['trend_ema']})"
                     + (f" and that EMA higher than {sl} candles ago" if sl else "") + "; shorts the mirror.")
        if p.get("st_tf"):
            F.append(f"Supertrend({p['st_atr']}, {g(p['st_mult'])}) on {p['st_tf']}-minute candles (last completed): green blocks shorts, red blocks longs.")
        if p.get("htf_adx_tf") and (p.get("htf_adx_min") or p.get("htf_adx_max")):
            t = []
            if p.get("htf_adx_min"): t.append(f"at least {g(p['htf_adx_min'])}")
            if p.get("htf_adx_max"): t.append(f"at most {g(p['htf_adx_max'])}")
            F.append(f"ADX({p['htf_adx_len']}) on {p['htf_adx_tf']}-minute candles (last completed) {' and '.join(t)}.")
        if p.get("atr_reg_min") is not None or p.get("atr_reg_max") is not None:
            t = []
            if p.get("atr_reg_min") is not None: t.append(f">= {g(p['atr_reg_min'])}")
            if p.get("atr_reg_max") is not None: t.append(f"<= {g(p['atr_reg_max'])}")
            F.append(f"Volatility regime: ATR(14) / its average over the last 20 sessions {' and '.join(t)} at the signal bar.")
    xs = {k: v for k, v in ps.items() if k.startswith("xf_") and v is not None}
    if "xf_rvol" in xs: F.append(f"Volume: signal-bar volume >= {g(xs['xf_rvol'])} x the average of the 20 bars before it.")
    if "xf_tvol" in xs: F.append(f"Volume: signal-bar volume >= {g(xs['xf_tvol'])} x the average volume of the same time-of-day bar over the last 20 sessions.")
    NAMES = {"adx": "Chart ADX(14) at the signal bar", "dadx": "Daily ADX(14), yesterday's value",
             "hvr": "Volatility rank (yesterday's 20-day historical volatility vs the last 252 days, 0-100; stand-in for IV rank)",
             "vix": "VIX close of the last trading day before the session", "vixr": "VIX rank (0-100 over the last 252 closes)"}
    for nm, lab in NAMES.items():
        lo, hi = xs.get(f"xf_{nm}_min"), xs.get(f"xf_{nm}_max")
        if lo is None and hi is None: continue
        t = " and ".join(x for x in ((f">= {g(lo)}" if lo is not None else ""), (f"<= {g(hi)}" if hi is not None else "")) if x)
        F.append(f"{lab} {t}.")
    if xs: F.append("(These filters look at the last COMPLETED bar when the order fills: the signal bar for close entries, the bar before the entry bar for stop orders.)")
    return F


# ----------------------------------------------------------------------------- exits
def exits(inst, tf, ex, kind):
    tick = MKT[inst][2]
    sl, cap, tp1, frac, lock, tv = (float(ex[k]) for k in ("sl_atr", "cap_pct", "tp1", "frac", "lock", "trail_v"))
    bars = int(ex["max_hold_min"]) // tf
    L = [f"Stop distance = the smaller of {g(sl)} x ATR(14) (at the signal bar) and {g(cap)}% of the price. R = this distance. "
         f"Skip the trade if it is under {ex['min_stop_ticks']} ticks (= {g(round(ex['min_stop_ticks'] * tick, 4))} in price).",
         "The stop is rounded to the tick against you; a stop the market gaps through fills at the bar's open."]
    if frac >= 1:
        L.append(f"Target: the WHOLE position exits at {g(tp1)} R (limit order).")
    else:
        L.append(f"Target 1: {int(round(frac * 100))}% of the position exits at {g(tp1)} R.")
        L.append("After target 1 the stop of the rest moves to " + ("break-even (the entry price)" if lock == 0 else f"entry + {g(lock)} R") + ".")
        if tv > 0:
            L.append(f"Then the rest trails {g(tv)} x ATR (the ATR of the signal bar, fixed) behind the best price since the entry; the trail only moves in your favour.")
        else:
            L.append("Then the rest trails AT the best price since the entry (trail 0 x ATR): it exits on the first bar that trades back below the high (above the low, shorts) made since the entry.")
    L.append(f"Time exit: close at the close of the {bars}th bar after the entry ({ex['max_hold_min']} minutes / {tf}-minute bars; counted in chart bars, so market-closed hours do not count).")
    L.append("Same bar: the stop is checked before the target (worst case). A moved stop counts from the next bar. One position at a time: signals while in a trade are skipped.")
    if kind == 2: L.append("Close entries cannot be stopped out on the entry bar itself (the fill is at its close).")
    return L


def stats_line(r):
    return (f"{r.trades} trades | win {r.win}% | net {r.netR:+.1f} R | max drawdown {r.ddR} R | **net/DD {r.ndd}** | PF {r.pf} | "
            f"profitable years {r.years_up} | shares at most {int(round(r.max_overlap * 100))}% of trades with any other {r.inst} pick")


def bk_section(y):
    return ["Engine: grain_breakout/bk.py on 1-minute bars (its own fills: 1 tick slippage per fill, commission 0). Pine: KC_bk_pivot_R1_day_session_a.pine on a 1-MINUTE chart.",
            "**Entry**",
            "- Levels: classic floor pivots from the PREVIOUS trading day's high, low and close: P = (H + L + C) / 3, R1 = 2P - L.",
            "- LONG only: BUY STOP 1 tick above yesterday's R1, live from the open (04:15) until 12:30 New York; at most one trade per day, only when flat.",
            "- Filter (weekly open bias): only when R1 is above this week's opening price (first trade of the week).",
            "**Exit**",
            "- Stop and trailing distance = 0.5 x the daily ATR (Wilder, 14 days, from the previous days; at least 4 ticks).",
            "- The stop starts 0.5 day-ATR below the fill and trails 0.5 day-ATR behind the highest price since the entry (only moves up).",
            "- Time exit: 13:25 New York on the NEXT trading day (hold up to 1 day) if the stop has not been hit."]


GENERAL = """# Strategy logic - final picks (2026-12-19)

{n} strategies on ZS, SB, ZC, KC, CC. Every one was optimised with **commission 0 + 1 tick slippage per fill**, on all the data
(Databento 1-minute bars: KC / CC / SB 2018-12-26 .. 2026-12-17, ZS / ZC 2016-10-17 .. 2026-10-26), and passed: net/DD > 10, trades in at least 7 calendar years with 60%+ of them profitable,
and at most 15% of its trades shared with any other strategy on the same market (a trade is "shared" when the other strategy has a trade on
the same side entered within 60 minutes).

## How every strategy works (common rules)

* **Bars**: chart bars are built from the 1-minute data on the clock (UTC-aligned buckets: a 60-minute bar runs 04:00-05:00, a 15-minute bar
  04:15-04:30 ...). All times are **New York** time. Prices are back-adjusted at contract rolls; the % stop cap uses the real (unadjusted) price.
* **ATR** = ATR(14) of the chart bars (Wilder / RMA, like TradingView's `ta.atr(14)`), the value of the signal bar.
* **Entry types**: *stop entries* = a stop order 1 tick beyond a level, live on the next bar (fill = the level, or the bar's open if it gaps
  through); *close entries* = market at the close of the signal bar; *open entry* = the open of a given bar.
* **No entries** on bars opening 16:45-18:00 New York (CME maintenance gap). One position at a time.
* **Stop** = min(sl_atr x ATR, cap_pct % of the price), at least min_stop_ticks (else the trade is skipped). R = the stop distance.
* **Target 1** at tp1 R takes `frac` of the position (frac 1 = the whole trade is a fixed target). After TP1 the rest's stop goes to
  entry + lock R (lock 0 = break-even) and then trails trail_v x ATR behind the best price.
* **Time exit** after max_hold_min / timeframe chart bars, at that bar's close.
* **Costs**: 1 tick against you on every fill (2 ticks per round trip), no commission. Results are in **R** (1 R = the money risked at the stop).
  Tick: ZS / ZC 0.25 = $12.50, KC 0.05 = $18.75, CC 1 = $10, SB 0.01 = $11.20.
* **Filters** (only where a strategy lists them) look at information known before the order fills: daily values are yesterday's,
  higher-timeframe candles are the last completed one.

## Files (in this zip)

* `yaml/<MARKET>/final_c0/<name>.yaml` - the exact settings; `python run.py yaml\\KC\\final_c0\\KC_60m_inside_brk_a.yaml` re-runs one (from bt\\strategies_all).
* `pine/<MARKET>/<name>.pine` - TradingView version (Pine v6), same rules. Chart symbol per market below.
* `picks.csv` - the table with profit by year.

## Contents

{toc}
"""


def main():
    P = pd.read_csv(HERE / "picks.csv")
    order = {"ZS": 0, "SB": 1, "ZC": 2, "KC": 3, "CC": 4}
    gorder = {"800+": 0, "400-799": 1, "200-399": 2}
    P = P.assign(_o=P.inst.map(order), _g=P.group.map(gorder)).sort_values(["_o", "_g", "ndd"], ascending=[True, True, False])
    out, toc = [], []
    for inst, d in P.groupby("inst", sort=False):
        nm, sym, tick, usd = MKT[inst]
        toc.append(f"* **{inst} - {nm}** ({len(d)}): " + ", ".join(f"[{r.name}](#{r.name.lower().replace('(', '').replace(')', '')})" for r in d.itertuples()))
        out.append(f"\n---\n\n# {inst} - {nm}\n\nChart: `{sym}` | tick {g(tick)} = ${g(usd)} | session: {SESSION[inst]}\n")
        for r in d.itertuples():
            y = yaml.safe_load((ROOT / r.yaml).read_text(encoding="utf-8"))
            out.append(f"\n## {r.name}\n")
            out.append(f"{r.group} trades group | {stats_line(r)}  \nBy year (net R): {r.by_year}  \nFiles: `{r.yaml}`, "
                       f"`pine\\{inst}\\{Path(r.yaml).stem if 'bk_' not in r.name else 'KC_bk_pivot_R1_day_session_a'}.pine`\n")
            if "engine" in y:
                out.append("\n".join(("\n" + x + "\n") if x.startswith("**") else (x if x.startswith("-") else x + "\n") for x in bk_section(y)) + "\n")
                continue
            pat, tf, ps, ex = y["pattern"], int(y["timeframe"]), dict(y["pattern_settings"]), y["exit"]
            p = None
            if pat in ENGINE_SETUP:
                p = engine_params(pat, ps)
                ent = {"pullback": e_pullback, "flag": e_flag, "trendline": e_trendline, "multitouch": e_multitouch, "triangle": e_triangle}.get(pat)
                ent = ent(p) if ent else e_zoneline(p, "bounce" if pat == "zoneline_bounce" else "retest")
                kind = 1 if pat in ("pullback", "flag", "triangle") else 2
                if pat == "triangle" and p["tri_entry"] != "stop": kind = 2
            else:
                q = dict(cp.DEFAULTS[pat]); q.update({k: v for k, v in ps.items() if k in q})
                ent = e_custom(pat, inst, q)
                kind = ENTRY_KIND.get(pat, 2)
            kt = {1: "stop order (next bar)", 2: "market at the signal bar's close"}[kind] if pat != "night_open" else "the open of the 20:00 bar"
            out.append(f"**Setup**: {tf}-minute chart, pattern `{pat}`, entry by {kt}.\n")
            out.append("**Entry**\n\n" + "\n".join(f"- {x}" for x in ent) + "\n")
            F = filters(inst, pat, ps, p)
            out.append("**Filters**\n\n" + ("\n".join(f"- {x}" for x in F) if F else "- none") + "\n")
            out.append("**Exit**\n\n" + "\n".join(f"- {x}" for x in exits(inst, tf, ex, kind)) + "\n")
    txt = GENERAL.format(n=len(P), toc="\n".join(toc)) + "\n".join(out) + "\n"
    (HERE / "STRATEGY_LOGIC.md").write_text(txt, encoding="utf-8")
    print("->", HERE / "STRATEGY_LOGIC.md", len(P), "strategies")


if __name__ == "__main__":
    main()
