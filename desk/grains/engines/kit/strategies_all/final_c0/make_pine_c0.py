"""yaml\\<INST>\\final_c0\\*.yaml -> final_c0\\pine\\<INST>\\*.pine   (TradingView versions of the 2026-12-19 final picks)

    python final_c0/make_pine_c0.py            (from strategies_all; every pick)
    python final_c0/make_pine_c0.py KC_60m     (only names that contain this text)

Builds on grain_search/make_grain_pine.py (same trade management, same chart-pattern detectors) and adds:
  * the new patterns donch, squeeze, dip, ema_cross, rsi_pb, inside_brk, orb, pdhl and both triangle shapes
  * the xf_* filters (grain_search/xfilters.py): relative volume, time-of-day volume, chart ADX, daily ADX,
    volatility rank (20-day HV percentile over 252 days, yesterday) and VIX level / rank (last close before the session)
  * ICE softs (KC CC SB): exchange, tick value and day-session hours
Costs: commission 0 + 1 tick slippage per fill, booked as a cash commission per contract (Pine's slippage does not apply
to limit exits, the Python engine charges every fill).
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "grain_search"))
import make_grain_pine as mg            # noqa: E402
cp, pb = mg.cp, mg.pb

YROOT = ROOT / "yaml"
OUT = HERE / "pine"
EXCH = {"ZS": "CBOT", "ZC": "CBOT", "KC": "ICEUS", "CC": "ICEUS", "SB": "ICEUS"}
TICK_USD = {"ZS": 12.5, "ZC": 12.5, "KC": 18.75, "CC": 10.0, "SB": 11.2}
# ICE day session, New York minutes (open, close) and the orb range start
SOFT_SES = {"KC": (255, 810), "CC": (285, 810), "SB": (210, 780)}
KIND2 = {"trendline", "multitouch", "zoneline", "fade", "donch", "squeeze", "dip", "ema_cross", "rsi_pb"}

DET = dict(mg.DET)
DET["triangle"] = '''
// triangle breakout. Ascending (flat highs, rising lows) -> BUY STOP above the flat top; descending = the same on
// mirrored prices -> SELL STOP below the flat bottom. Stop reference = the last pivot of the sloped side.
f_fit(array<float> y) =>                                             // y oldest first -> slope / |mean|, R^2 against 0,1,2..
    int m = array.size(y)
    float mx = (m - 1) / 2.0
    float my = array.avg(y)
    float sxx = 0.0
    float sxy = 0.0
    float syy = 0.0
    for k = 0 to m - 1
        sxx += math.pow(k - mx, 2)
        sxy += (k - mx) * (array.get(y, k) - my)
        syy += math.pow(array.get(y, k) - my, 2)
    float b = sxy / sxx
    float ssr = 0.0
    for k = 0 to m - 1
        ssr += math.pow(array.get(y, k) - (my + b * (k - mx)), 2)
    [b / math.abs(my), syy == 0 ? 1.0 : 1.0 - ssr / syy]
f_tri(float mh, float ml) =>
    bool isPh = mh[pvWin] >= ta.highest(mh, 2 * pvWin + 1)               // pivot at bar_index - pvWin
    bool isPl = ml[pvWin] <= ta.lowest(ml, 2 * pvWin + 1)
    float lvl = na
    float stp = na
    int   anc = -1
    if bar_index > triLook + 2 * pvWin + 1
        yh = array.new_float()
        yl = array.new_float()
        int first = -1
        for k = pvWin to triLook
            if isPh[k - pvWin] and array.size(yh) < triPiv
                array.unshift(yh, mh[k])
                first := bar_index - k
            if isPl[k - pvWin] and array.size(yl) < triPiv
                array.unshift(yl, ml[k])
        if array.size(yh) >= 2 and array.size(yl) >= 2 and array.size(yh) + array.size(yl) >= 5
            [sh, r2h] = f_fit(yh)
            [sl, r2l] = f_fit(yl)
            if math.abs(sh) <= flatMax and sl >= slopeMn and r2h >= r2Min and r2l >= r2Min
                lvl := array.max(yh) + syminfo.mintick
                stp := array.last(yl)
                anc := first
    [lvl, stp, anc]
[aLv, aSt, aAn] = f_tri(high, low)
[dLv, dSt, dAn] = f_tri(-low, -high)
float sigL = triAsc ? aLv : na
float stpL = aSt
float sigS = triDesc ? -dLv : na
float stpS = -dSt
int   ancL = aAn * 2 + 1
int   ancS = dAn * 2
'''
DET["donch"] = '''
// close crosses above the highest high of the N bars before (below the lowest low) -> enter at the close
dnHH = ta.highest(high, donN)[1]
dnLL = ta.lowest(low, donN)[1]
float sigL = close > dnHH and close[1] <= dnHH[1] ? close : na
float sigS = close < dnLL and close[1] >= dnLL[1] ? close : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["squeeze"] = '''
// Bollinger(len, 2) inside Keltner(len, k x ATR) for >= N bars, then the first close outside the Bollinger band
sqBasis = ta.sma(close, sqLen)
sqDev   = ta.stdev(close, sqLen)
bool sqOn = 2 * sqDev < sqK * atrv
var int sqRun = 0
int sqPrev = sqRun
sqRun := sqOn ? sqRun + 1 : 0
bool sqRel = not sqOn and sqPrev >= sqMin
float sigL = sqRel and close > sqBasis + 2 * sqDev ? close : na
float sigS = sqRel and close < sqBasis - 2 * sqDev ? close : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["dip"] = '''
// a new N-bar high in the last L bars, a pullback of >= k x ATR from the high of those L bars, then a bullish bar
// closing above the previous high -> buy at the close (mirror for shorts)
dpNewH = high >= ta.highest(high, dipN)
dpNewL = low <= ta.lowest(low, dipN)
dpRecH = ta.highest(dpNewH ? 1 : 0, dipLook)[1] > 0
dpRecL = ta.highest(dpNewL ? 1 : 0, dipLook)[1] > 0
dpHi   = ta.highest(high, dipLook)[1]
dpLo   = ta.lowest(low, dipLook)[1]
float sigL = dpRecH and dpHi - close[1] >= dipK * atrv[1] and close > open and close > high[1] ? close : na
float sigS = dpRecL and close[1] - dpLo >= dipK * atrv[1] and close < open and close < low[1] ? close : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["ema_cross"] = '''
// EMA(fast) crosses EMA(slow) -> enter at the close
ecD = ta.ema(close, ecFast) - ta.ema(close, ecSlow)
float sigL = bar_index >= ecSlow and ecD > 0 and ecD[1] <= 0 ? close : na
float sigS = bar_index >= ecSlow and ecD < 0 and ecD[1] >= 0 ? close : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["rsi_pb"] = '''
// RSI(n) crosses below lvl while the close is above EMA(trend) -> buy; above 100-lvl under it -> sell (at the close)
rsV = ta.rsi(close, rsN)
rsT = ta.ema(close, rsTrend)
float sigL = bar_index >= rsTrend and rsV < rsLvl and rsV[1] >= rsLvl and close > rsT ? close : na
float sigS = bar_index >= rsTrend and rsV > 100 - rsLvl and rsV[1] <= 100 - rsLvl and close < rsT ? close : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["inside_brk"] = '''
// inside bar (optionally also the narrowest of the last N bars) -> BUY STOP 1 tick above its high and SELL STOP 1 tick
// below its low, for the next bar only
ibRg = high - low
ibLow = ta.lowest(ibRg, math.max(ibNr, 1))
bool ibOk = high <= high[1] and low >= low[1] and (ibNr <= 1 or ibRg <= ibLow)
float sigL = ibOk ? high + syminfo.mintick : na
float sigS = ibOk ? low - syminfo.mintick : na
float stpL = na
float stpS = na
ancL = bar_index
ancS = bar_index
'''
DET["orb"] = '''
// opening range of the day session (first orMin minutes from orOpen, New York) -> BUY STOP 1 tick above its high /
// SELL STOP 1 tick below its low, first touch per side per day (first only: the first side that breaks ends the day)
orKey = year(time, "America/New_York") * 10000 + month(time, "America/New_York") * 100 + dayofmonth(time, "America/New_York")
var float orH = na
var float orL = na
var int   orDay = -1
if orKey != orDay
    orDay := orKey
    orH := na
    orL := na
if nyMin >= orOpen and nyMin < orOpen + orMin
    orH := na(orH) ? high : math.max(orH, high)
    orL := na(orL) ? low : math.min(orL, low)
bool orReady = not na(orH) and f_next(nyMin) >= orOpen + orMin and f_next(nyMin) > nyMin
float sigL = orReady ? orH + syminfo.mintick : na
float sigS = orReady ? orL - syminfo.mintick : na
float stpL = na
float stpS = na
ancL = orKey
ancS = orKey
'''
DET["pdhl"] = '''
// break of the previous N sessions' high / low (session = 18:00-17:00 New York; ICE: the calendar day):
// stop order 1 tick beyond, first touch per side per session
pdKey = dayofmonth(time + 21600000, "America/New_York")
var array<float> pdHs = array.new_float()
var array<float> pdLs = array.new_float()
var float pdH = na
var float pdL = na
var int   pdId = 0
if ta.change(pdKey) != 0 and not na(pdH)
    array.push(pdHs, pdH)
    array.push(pdLs, pdL)
    if array.size(pdHs) > pdDays
        array.shift(pdHs)
        array.shift(pdLs)
    pdId += 1
    pdH := high
    pdL := low
else
    pdH := na(pdH) ? high : math.max(pdH, high)
    pdL := na(pdL) ? low : math.min(pdL, low)
// the order is for the next bar: when that bar opens a new session, today's high / low already count
bool pdNextNew = (f_next(nyMin) + 360) % 1440 < (nyMin + 360) % 1440
int  pdNeed = pdNextNew ? pdDays - 1 : pdDays
float sigL = na
float sigS = na
if array.size(pdHs) >= pdNeed
    float hh = pdNextNew ? pdH : -1e300
    float ll = pdNextNew ? pdL : 1e300
    int sz = array.size(pdHs)
    if pdNeed > 0
        for q = sz - pdNeed to sz - 1
            hh := math.max(hh, array.get(pdHs, q))
            ll := math.min(ll, array.get(pdLs, q))
    sigL := hh + syminfo.mintick
    sigS := ll - syminfo.mintick
float stpL = na
float stpS = na
ancL = pdId + (pdNextNew ? 1 : 0)
ancS = ancL
'''

XF_DAILY = '''
// ---------------------------------------------------------------- xf filters: daily values (yesterday's, no look-ahead)
f_rank(float x, int n) =>                                            // % of the last n values (this one included) <= this one
    int cnt = 0
    int tot = 0
    for i = 0 to n - 1
        v = x[i]
        if not na(v)
            tot += 1
            if v <= x
                cnt += 1
    tot >= 60 ? 100.0 * cnt / tot : na
f_ymd(int t, string tz) => year(t, tz) * 10000 + month(t, tz) * 100 + dayofmonth(t, tz)
sesYmd = f_ymd(time + 21600000, "America/New_York")                  // session date (18:00 New York starts the next one)
'''
XF_HV = '''
// volatility rank: 20-day historical volatility of the back-adjusted daily closes vs its last 252 days (IV-rank stand-in)
tkAdj = ticker.modify(syminfo.tickerid, backadjustment = backadjustment.on)
f_hvr() =>
    r = (close - close[1]) / math.abs(close[1])
    f_rank(ta.stdev(r, 20), 252)
f_dadx() =>
    [p_, m_, a_] = ta.dmi(14, 14)
    a_
[xfHvr, xfDadx] = request.security(tkAdj, "D", [f_hvr()[1], f_dadx()[1]], lookahead = barmerge.lookahead_on)
'''
XF_VIX = '''
// VIX close and its 252-day rank of the last trading day BEFORE the session date
[vxT0, vxC0, vxR0] = request.security("CBOE:VIX", "D", [time, close, f_rank(close, 252)], lookahead = barmerge.lookahead_on)
[vxC1, vxR1] = request.security("CBOE:VIX", "D", [close[1], f_rank(close, 252)[1]], lookahead = barmerge.lookahead_on)
bool vxDone = f_ymd(vxT0 + 43200000, "America/Chicago") < sesYmd
xfVix  = vxDone ? vxC0 : vxC1
xfVixr = vxDone ? vxR0 : vxR1
'''
XF_TVOL = '''
// time-of-day volume: this bar's volume / average volume of the same clock bar over the last 20 sessions
type VolHist
    array<float> v
var map<int, VolHist> tvMap = map.new<int, VolHist>()
float xfTvol = na
VolHist vh_ = map.get(tvMap, nyMin)
if na(vh_)
    vh_ := VolHist.new(array.new_float())
    map.put(tvMap, nyMin, vh_)
if array.size(vh_.v) >= 10
    xfTvol := volume / array.avg(vh_.v)
array.push(vh_.v, volume)
if array.size(vh_.v) > 20
    array.shift(vh_.v)
'''
XF_KEYS = {  # key -> (input var, title, pine value, op)
    "xf_rvol": ("xfRvolMin", "Volume / avg of 20 bars before, at least", "xfRvol", ">="),
    "xf_tvol": ("xfTvolMin", "Volume / same-time avg of 20 sessions, at least", "xfTvol", ">="),
    "xf_adx_min": ("xfAdxMin", "Chart ADX(14) at least", "xfAdx", ">="),
    "xf_adx_max": ("xfAdxMax", "Chart ADX(14) at most", "xfAdx", "<="),
    "xf_dadx_min": ("xfDadxMin", "Daily ADX(14), yesterday, at least", "xfDadx", ">="),
    "xf_dadx_max": ("xfDadxMax", "Daily ADX(14), yesterday, at most", "xfDadx", "<="),
    "xf_hvr_min": ("xfHvrMin", "Volatility rank 0-100 at least", "xfHvr", ">="),
    "xf_hvr_max": ("xfHvrMax", "Volatility rank 0-100 at most", "xfHvr", "<="),
    "xf_vix_min": ("xfVixMin", "VIX (last close before the session) at least", "xfVix", ">="),
    "xf_vix_max": ("xfVixMax", "VIX (last close before the session) at most", "xfVix", "<="),
    "xf_vixr_min": ("xfVixrMin", "VIX rank 0-100 (252 days) at least", "xfVixr", ">="),
    "xf_vixr_max": ("xfVixrMax", "VIX rank 0-100 (252 days) at most", "xfVixr", "<="),
}


def soft_help(inst):
    op, cl = SOFT_SES[inst]
    old = mg.HELP[mg.HELP.index("// open time of the NEXT bar"):mg.HELP.index("f_stopTk")]
    new = (f"// open time of the NEXT bar: ICE {inst} trades {op // 60:02d}:{op % 60:02d}-{cl // 60:02d}:{cl % 60:02d} New York\n"
           "f_next(int m) =>\n"
           "    int n = m + tfMin\n"
           f"    n >= {cl} or m < {op} ? {op} : n\n")
    return mg.HELP.replace(old, new)


def xf_parts(xs, I):
    """-> (code blocks, conditions) for the xf_* filters a strategy uses"""
    if not xs:
        return "", []
    I.grp("Filters (volume / ADX / volatility / VIX)")
    code, conds = "", []
    if "xf_rvol" in xs:
        code += "\nxfRvol = volume / ta.sma(volume, 20)[1]\n"
    if "xf_tvol" in xs:
        code += XF_TVOL
    if "xf_adx_min" in xs or "xf_adx_max" in xs:
        code += "\n[xfDp_, xfDm_, xfAdx] = ta.dmi(14, 14)\n"
    daily = any(k.startswith(("xf_dadx", "xf_hvr", "xf_vix")) for k in xs)
    if daily:
        code += XF_DAILY
    if any(k.startswith(("xf_dadx", "xf_hvr")) for k in xs):
        code += XF_HV
    if any(k.startswith("xf_vix") for k in xs):
        code += XF_VIX
    for k, v in xs.items():
        var, title, val, op = XF_KEYS[k]
        I.f(var, v, title)
        conds.append(f"{val} {op} {var}")
    return code, conds


def build(path):
    y = yaml.safe_load(path.read_text())
    inst = y["instrument"]
    head = [ln[2:] for ln in path.read_text().splitlines() if ln.startswith("# ")]
    name, tf, pat, ex = y["name"], int(y["timeframe"]), y["pattern"], y["exit"]
    ps = dict(y["pattern_settings"])
    xs = {k: ps.pop(k) for k in [k for k in ps if k.startswith("xf_")] if ps[k] is not None}
    side = int(ps.pop("side", 0) or 0)
    costs = y["costs"]
    fee = float(costs["commission"]) + float(costs["slippage_ticks"]) * TICK_USD[inst]
    I = mg.Inputs()
    I.grp("Pattern")
    filt, htf = [], []
    if pat in cp.PATTERNS:
        p = {**cp.DEFAULTS[pat], **ps}
        setup = pat
    else:
        setup = ps["setup"]
        p = {**pb.COMMON, **pb.SETUP_KEYS[setup], **(pb.FLAG_EXTRA if setup == "flag" else {}), "trend_ema": None, **ps}
        if p["atr_reg_bars"] == "auto":
            p["atr_reg_bars"] = 28800 // tf
    det = DET.get(setup, "")
    g = lambda k: p.get(k) or 0
    hours = ""                                   # entry window for the custom patterns (New York)
    hrs = lambda v: "" if v in (None, "all") else str(v)
    if setup == "flag":
        I.i("poleBars", p["pole_bars"], "Pole bars"); I.f("poleAtr", p["pole_atr"], "Pole height (x ATR)")
        I.i("poleMinB", g("pole_min_bars"), "Pole min length (bars, 0 = off)")
        I.i("flagMin", p["flag_min_bars"], "Flag min bars"); I.i("flagMax", p["flag_max_bars"], "Flag max bars")
        I.f("maxRetr", p["max_retrace"], "Max retrace (of pole)"); I.f("flagPct", p["flag_max_pct"], "Max flag height (of pole)")
        I.f("flagSlope", p["flag_slope_atr"], "Flag slope allowance (x ATR)")
        assert not p["pole_max_bar"] and p["trend_slope_atr"] is None, name
    elif setup == "pullback":
        assert not p["pb_max"] and not p["sig_close"] and not p["min_trend_bars"] and not p["max_room_r"], name
        for a, b, kind, t in (("emaFast", "ema_fast", "i", "Fast EMA"), ("emaSlow", "ema_slow", "i", "Slow EMA"),
                              ("emaSlopeB", "ema_slope_bars", "i", "Fast EMA rising over N bars (0 = off)"),
                              ("swingBars", "swing_bars", "i", "Swing lookback (bars)"), ("pushAtr", "push_atr", "f", "Impulse above the EMA (x ATR)"),
                              ("newHigh", "new_high_bars", "i", "Swing = new N-bar high (0 = off)"),
                              ("minPullB", "min_pull_bars", "i", "Min pullback bars"), ("pullAtr", "pull_atr", "f", "Min pullback (x ATR)"),
                              ("touchAtr", "touch_atr", "f", "EMA touch zone (x ATR)"), ("legBars", "leg_bars", "i", "Impulse leg lookback"),
                              ("retrMin", "retr_min", "f", "Min retrace (0 = off)"), ("retrMax", "retr_max", "f", "Max retrace (0 = off)"),
                              ("maxRiskAtr", "max_risk_atr", "f", "Max pattern risk (x ATR, 0 = off)")):
            getattr(I, kind)(a, g(b), t)
    elif setup == "trendline":
        assert not p["line_tol_atr"] and p["slope_min"] is None and p["slope_max"] is None, name
        I.i("pvLeft", p["pv_left"], "Pivot bars left"); I.i("pvRight", p["pv_right"], "Pivot bars right")
        I.i("minSpan", p["min_span"], "Min bars between pivots"); I.i("maxSpan", p["max_span"], "Max bars between pivots")
        I.i("maxAge", p["max_age"], "Line live for N bars"); I.f("breakAtr", p["break_atr"], "Break beyond the line (x ATR)")
    elif setup in ("multitouch", "zoneline"):
        assert p["line_on"] == "wick" and p["stop_mode"] == "swing", name
        I.i("pivotBars", p["pivot_bars"], "Pivot bars each side"); I.f("promAtr", p["prominence_atr"], "Pivot prominence (x ATR)")
        I.i("maxPiv", p["max_pivots"], "Pivots kept"); I.i("minTouch", p["min_touches"], "Min touches")
        I.i("minGap", p["min_gap_bars"], "Min bars between touches")
        I.f("tolAtr", p["touch_atr" if setup == "multitouch" else "zone_atr"], "Touch tolerance / zone (x ATR)")
        I.f("slopeMin", p["slope_min_atr"], "Min slope (ATR per bar)"); I.f("slopeMax", p["slope_max_atr"], "Max slope (ATR per bar)")
        if setup == "multitouch":
            I.i("minSpan", p["min_span_bars"] or 3 * int(p["pivot_bars"]), "Min line length (bars)")
            I.f("breakAtr", p["break_atr"], "Break beyond the line (x ATR)")
        else:
            I.b("needTrend", p["bounce_need_trend"], "Bounce: last pivot high above the one before")
            I.i("apprBars", p["approach_bars"], "Bounce: approach bars"); I.f("apprMax", g("approach_max_atr"), "Bounce: max approach (x ATR, 0 = off)")
            I.b("needLH", p["break_need_lh"], "Retest: last pivot high below the one before")
            I.i("retestBars", p["retest_bars"], "Retest within N bars"); I.i("confirmB", p["confirm_bars"], "Confirm within N bars")
            pick = {"bounce": "sigL = nEb\nstpL = nSb\nsigS = -fEb\nstpS = -fSb",
                    "retest": "sigL = -fEr\nstpL = -fSr\nsigS = nEr\nstpS = nSr"}[p["entry_mode"]]
            det = det.replace("@PICK@", pick)
        I.f("riskMin", p["risk_min_atr"], "Min pattern stop (x ATR)"); I.f("riskMax", p["risk_max_atr"], "Max pattern stop (x ATR)")
        filt.append(("(sigL - stpL) / atrv >= riskMin and (sigL - stpL) / atrv <= riskMax",
                     "(stpS - sigS) / atrv >= riskMin and (stpS - sigS) / atrv <= riskMax"))
    elif setup == "triangle":
        assert (p["tri_side"], p["tri_entry"]) == ("breakout", "stop") and not p["tri_sl_pct"], name
        I.i("triLook", p["tri_lookback"], "Lookback (bars)"); I.i("pvWin", p["pv_window"], "Pivot bars each side")
        I.i("triPiv", p["tri_pivots"], "Pivots per side")
        I.lines.append(f'flatMax     = input.float({float(p["max_high_slope"])!r}, "Flat side max slope", step=0.0001, group="Pattern")')
        I.lines.append(f'slopeMn     = input.float({float(p["min_low_slope"])!r}, "Sloped side min slope", step=0.0001, group="Pattern")')
        I.f("r2Min", p["min_r2"], "Min R2 of both lines")
        I.b("triAsc", p["tri_shapes"] in ("ascending", "both"), "Ascending triangles (long)")
        I.b("triDesc", p["tri_shapes"] in ("descending", "both"), "Descending triangles (short)")
    elif setup == "fade":
        I.f("kAtr", p["k_atr"], "Bar range (x ATR)"); I.f("closePct", p["close_pct"], "Close in the outer part of the range")
        I.s("fadeHours", hrs(p["hours"]), "Signal hours (New York)")
    elif setup == "night_open":
        assert p["skip_dow"] is None and side in (0, 1), name
        I.s("openAt", p["at"], "Night-session open (New York)")
    elif setup == "donch":
        I.i("donN", p["n"], "Channel bars"); hours = hrs(p["hours"])
    elif setup == "squeeze":
        I.i("sqLen", p["len"], "Bollinger / Keltner length"); I.f("sqK", p["kck"], "Keltner width (x ATR)")
        I.i("sqMin", p["min_sq"], "Min squeeze bars"); hours = hrs(p["hours"])
    elif setup == "dip":
        I.i("dipN", p["n"], "New high / low over N bars"); I.i("dipLook", p["look"], "...within the last L bars")
        I.f("dipK", p["k"], "Pullback from the high (x ATR)"); hours = hrs(p["hours"])
    elif setup == "ema_cross":
        I.i("ecFast", p["fast"], "Fast EMA"); I.i("ecSlow", p["slow"], "Slow EMA"); hours = hrs(p["hours"])
    elif setup == "rsi_pb":
        I.i("rsN", p["n"], "RSI length"); I.f("rsLvl", p["lvl"], "RSI level (longs below, shorts above 100 - it)")
        I.i("rsTrend", p["trend"], "Trend EMA"); hours = hrs(p["hours"])
    elif setup == "inside_brk":
        I.i("ibNr", p["nr"], "Inside bar must also be the narrowest of N bars (0 = off)"); hours = hrs(p["hours"])
    elif setup == "orb":
        op = cp.DAY_OPEN.get(inst, 570)
        I.s("orOpenS", f"{op // 60:02d}:{op % 60:02d}", "Range start (New York)"); I.i("orMin", p["or_min"], "Range minutes")
        I.b("orFirst", p["first_only"], "Only the first side that breaks")
        det = "\norOpen = f_hm(orOpenS)" + det
        e = op + int(p["or_min"])
        hours = f"{e // 60:02d}:{e % 60:02d}-{p['end']}"
    elif setup == "pdhl":
        I.i("pdDays", p["days"], "Sessions back"); hours = hrs(p["hours"])
    else:
        raise SystemExit(f"{name}: no Pine detector for {setup}")
    I.i("atrLen", p.get("atr_len", 14), "ATR length")

    I.grp("Filters")
    if setup != "night_open":
        I.b("useL", side >= 0, "Longs"); I.b("useS", side <= 0, "Shorts")
        filt.insert(0, ("useL", "useS"))
        I.s("tradeHours", hours or p.get("trade_hours") or "", "Entry hours, New York (empty = all)")
    if pat not in cp.PATTERNS:
        for k in ("vol_max", "tvol_min", "tvol_max", "vud_min", "vud_max", "max_stop_atr", "risk_min_pts", "flat_time"):
            assert p[k] is None, (name, k)
        if p["min_risk_atr"]:
            I.f("minRisk", p["min_risk_atr"], "Min pattern stop + 0.1 ATR (x ATR)")
            filt.append(("(sigL - stpL) / atrv + 0.1 >= minRisk", "(stpS - sigS) / atrv + 0.1 >= minRisk"))
        if p["vol_min"] is not None:
            I.f("volMin", p["vol_min"], "Min volume (x average of the bars before)"); I.i("volLen", p["vol_len"], "Volume average bars")
            htf.append("\nrelVol = volume / ta.sma(volume, volLen)[1]\n"); filt.append(("relVol >= volMin",) * 2)
        if p["atr_reg_min"] is not None or p["atr_reg_max"] is not None:
            I.i("regBars", p["atr_reg_bars"], "Volatility regime: ATR average bars")
            htf.append("\natrReg = atrv / ta.sma(atrv, regBars)\n")
            if p["atr_reg_min"] is not None:
                I.f("regMin", p["atr_reg_min"], "ATR / average ATR at least"); filt.append(("atrReg >= regMin",) * 2)
            if p["atr_reg_max"] is not None:
                I.f("regMax", p["atr_reg_max"], "ATR / average ATR at most"); filt.append(("atrReg <= regMax",) * 2)
        amin, amax = p.get("adx_min"), p.get("adx_max")
        if amin or amax:
            htf.append("\n[diP_, diM_, adxC] = ta.dmi(14, 14)\n")
            if amin:
                I.f("adxMin", amin, "Chart ADX(14) at least"); filt.append(("adxC >= adxMin",) * 2)
            if amax:
                I.f("adxMax", amax, "Chart ADX(14) at most"); filt.append(("adxC <= adxMax",) * 2)
        lib = False
        if p["trend_ema"]:
            lib = True
            I.i("trendTf", p["trend_tf"], "Trend candle (minutes)"); I.i("trendEma", p["trend_ema"], "Trend EMA")
            I.i("trendSlope", p["trend_slope"] or 0, "EMA rising vs N candles ago (0 = off)")
            htf.append(mg.trend_block()); filt.append(("trend == 1", "trend == -1"))
        if p["st_tf"]:
            lib = True
            I.i("stTf", p["st_tf"], "Supertrend candle (minutes)"); I.i("stLen", p["st_atr"], "Supertrend ATR"); I.f("stMult", p["st_mult"], "Supertrend factor")
            htf.append(mg.st_block()); filt.append(("stDir != -1", "stDir != 1"))
        if p["htf_adx_tf"]:
            lib = True
            I.i("hAdxTf", p["htf_adx_tf"], "Higher-TF ADX candle (minutes)"); I.i("hAdxLen", p["htf_adx_len"], "Higher-TF ADX length")
            I.f("hAdxMin", p["htf_adx_min"] or 0, "Higher-TF ADX at least"); I.f("hAdxMax", p["htf_adx_max"] or 0, "Higher-TF ADX at most (0 = off)")
            htf.append(mg.adx_block()); filt.append(("htfAdx >= hAdxMin and (hAdxMax == 0 or htfAdx <= hAdxMax)",) * 2)
        if p.get("fast_slope_atr") is not None:
            lib = True
            I.i("fastTf", p["fast_tf"], "Fast trend candle (minutes)"); I.i("fastEma", p["fast_ema"], "Fast trend EMA")
            I.i("fastBars", p["fast_slope_bars"], "Slope over N candles"); I.f("fastMin", p["fast_slope_atr"], "Min slope in trade direction (x ATR)")
            htf.append(mg.fast_block(int(p["fast_tf"]) < tf)); filt.append(("fastSlope >= fastMin", "-fastSlope >= fastMin"))
        if p.get("pole_min_datr"):
            I.f("poleDAtr", p["pole_min_datr"], "Pole height (x daily ATR)")
            src = Path(mg.__file__).read_text()
            a = src.index("// average true range of the 14 completed sessions")
            htf.append("\n" + src[a:src.index("''')", a)])
            filt.append(("poleL / dAtr >= poleDAtr", "poleS / dAtr >= poleDAtr"))
        if lib:
            htf.insert(0, mg.HTF_LIB)
    xcode, xconds = xf_parts(xs, I)
    for c in xconds:
        filt.append((c, c))

    I.grp("Exit")
    I.f("slAtr", ex["sl_atr"], "Stop (x ATR)"); I.f("capPct", ex["cap_pct"], "Stop cap (% of price)")
    I.i("minStopTk", ex["min_stop_ticks"], "Skip trades with a stop under N ticks"); I.f("tp1R", ex["tp1"], "TP1 (R)")
    I.f("fracPct", 100 * ex["frac"], "TP1 size (%)"); I.f("lockR", ex["lock"], "Stop after TP1 (entry + x R)")
    I.f("trailAtr", ex["trail_v"], "Trail after TP1 (x ATR)"); I.i("maxHoldMin", ex["max_hold_min"], "Max hold (minutes of bars)")
    I.grp("Sizing / display")
    ru = y["risk_usd"]
    I.f("riskUsd", ru[0] if isinstance(ru, list) else ru, "Risk per trade ($)"); I.b("showLabels", True, "Result labels")

    kind2 = setup in KIND2
    sym = f"{EXCH[inst]}:{inst}1!"
    out = ["//@version=6", f"// {name} -- TradingView version of yaml\\{inst}\\final_c0\\{path.name}",
           f"// Chart: {sym}, {tf} minutes. Made by final_c0/make_pine_c0.py: change the yaml and run it again.", "//"]
    out += ["// " + ln for ln in head if not ln.startswith("Run (from")]
    out += ["//", f"// Costs: ${fee:.2f} per contract per fill = 1 tick slippage, no commission (booked as commission so limit exits pay it too).",
            "// Bars: the backtest builds bars on the clock hour (e.g. 60m = 04:00-05:00); TradingView starts them at the session",
            "//   open, so on ICE markets (04:15 / 04:45 / 03:30 opens) bars of 10m+ can differ and trades will not match one for one.",
            "// Contracts are whole numbers: to compare with the report use the table (results in R) with a large 'Risk per trade'.",
            f'strategy("{name}", overlay=true, process_orders_on_close={mg.num(kind2)}, pyramiding=0, initial_capital=100000,',
            f"     currency=currency.USD, commission_type=strategy.commission.cash_per_contract, commission_value={fee}, slippage=0,",
            "     margin_long=0, margin_short=0, max_labels_count=500, max_bars_back=1000)",
            f"feeUsd      = {fee}                                           // = commission_value, for the results in R",
            "// ---------------------------------------------------------------- inputs"] + I.lines
    helpers = soft_help(inst) if inst in SOFT_SES else mg.HELP
    body = helpers + "".join(htf) + xcode
    entry_open = mg.ENTRY_OPEN
    if setup != "night_open":
        body += "\n// ---------------------------------------------------------------- pattern" + det
        fl = " and\n     ".join(a for a, _ in filt); fs = " and\n     ".join(b for _, b in filt)
        body += f"\n// filters\nokL = {fl}\nokS = {fs}\nsigL := okL ? sigL : na\nsigS := okS ? sigS : na\n"
    elif xconds:
        entry_open = entry_open.replace("if warm and lastBar and", "xfOk = " + " and ".join(xconds) + "\nif warm and lastBar and xfOk and")
    entry1 = mg.ENTRY1
    if setup == "orb":
        a1, a2 = "high >= sigL[1]\n    usedL := ancL[1]\n", "low <= sigS[1]\n    usedS := ancS[1]\n"
        assert a1 in entry1 and a2 in entry1
        entry1 = entry1.replace(a1, a1 + "    if orFirst\n        usedS := ancS[1]\n") \
                       .replace(a2, a2 + "    if orFirst\n        usedL := ancL[1]\n")
    body += mg.STATE + mg.ORDER + (entry_open if setup == "night_open" else mg.ENTRY2 if kind2 else entry1)
    lev = "" if setup == "night_open" or kind2 else (
        'plot(sigL, "Buy stop level", color=color.new(color.blue, 40), style=plot.style_circles)\n'
        'plot(sigS, "Sell stop level", color=color.new(color.orange, 40), style=plot.style_circles)\n')
    body += mg.TAIL.replace("@LEVELS@", lev).replace("@TF@", str(tf))
    dst = OUT / inst / f"{name}.pine"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(out) + "\n" + body, encoding="utf-8")
    return dst


if __name__ == "__main__":
    want = sys.argv[1] if len(sys.argv) > 1 else ""
    n = 0
    for inst in ("ZS", "SB", "ZC", "KC", "CC"):
        for f in sorted((YROOT / inst / "final_c0").glob("*.yaml")):
            y = yaml.safe_load(f.read_text())
            if want in f.stem and "pattern" in y:
                print(build(f)); n += 1
    print(n, "pine files")
