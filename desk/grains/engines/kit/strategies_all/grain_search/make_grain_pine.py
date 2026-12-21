"""yaml\\<INST>\\grain\\*.yaml -> yaml\\<INST>\\grain\\pine\\*.pine  (TradingView strategies with the same rules as run.py).

    python grain_search/make_grain_pine.py            (from strategies_all; all 31 picks)
    python grain_search/make_grain_pine.py ZS_5m      (only names that contain this text)

The settings come from the yaml; only the filters a strategy really uses are written into its Pine.
Trade rules = realistic.py (fills: realistic). Costs: $2.50 commission + 0.5 tick per fill = $8.75 per contract per fill,
all booked as commission because Pine's slippage only takes whole ticks.
"""
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import run as r                          # noqa: E402
import custom_patterns as cp             # noqa: E402
pb = r.ss.pb
ROOT = HERE.parent / "yaml"
TICK_USD = 12.5


def num(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    return repr(v)


class Inputs:
    def __init__(self):
        self.lines = []

    def grp(self, name):
        self.g = name

    def i(self, var, val, title):
        self.lines.append(f'{var:<11} = input.int({int(val)}, "{title}", group="{self.g}")')

    def f(self, var, val, title):
        self.lines.append(f'{var:<11} = input.float({float(val)!r}, "{title}", group="{self.g}")')

    def b(self, var, val, title):
        self.lines.append(f'{var:<11} = input.bool({num(bool(val))}, "{title}", group="{self.g}")')

    def s(self, var, val, title):
        self.lines.append(f'{var:<11} = input.string("{val}", "{title}", group="{self.g}")')


# ------------------------------------------------------------------------------------------------ higher-timeframe blocks
HTF_LIB = '''
// ---------------------------------------------------------------- higher-timeframe candles, built from the chart bars on the UTC clock.
// Only COMPLETED candles are used (no look-ahead, no repainting).
type Rma
    int   n   = 14
    int   cnt = 0
    float sum = 0.0
    float v   = na
method feed(Rma s, float x) =>
    s.cnt := s.cnt + 1
    if s.cnt < s.n
        s.sum := s.sum + x
    else if s.cnt == s.n
        s.v := (s.sum + x) / s.n
    else
        s.v := (s.v * (s.n - 1) + x) / s.n
    s.v
'''


def feed(tag, tfvar, below_chart=False):
    if below_chart:            # candles smaller than the chart bar: all of them are complete at the bar's close
        return f'''
[{tag}H, {tag}L, {tag}C] = request.security_lower_tf(syminfo.tickerid, str.tostring({tfvar}), [high, low, close])
'''
    # inline on purpose: as a function call (result unused) TradingView never ran it, so no candle was ever built
    return f'''
var int   {tag}Cur = -1
var int   {tag}Fin = -1
var float {tag}Hi  = na
var float {tag}Lw  = na
var float {tag}Cl  = na
{tag}H = array.new_float()
{tag}L = array.new_float()
{tag}C = array.new_float()
{tag}Bk = int(math.floor(time / ({tfvar} * 60000)))
if {tag}Bk != {tag}Cur
    if {tag}Cur >= 0 and {tag}Fin != {tag}Cur
        array.push({tag}H, {tag}Hi)
        array.push({tag}L, {tag}Lw)
        array.push({tag}C, {tag}Cl)
        {tag}Fin := {tag}Cur
    {tag}Cur := {tag}Bk
    {tag}Hi := high
    {tag}Lw := low
else
    {tag}Hi := math.max({tag}Hi, high)
    {tag}Lw := math.min({tag}Lw, low)
{tag}Cl := close
if time + timeframe.in_seconds() * 1000 >= ({tag}Bk + 1) * {tfvar} * 60000 and {tag}Fin != {tag}Bk
    array.push({tag}H, {tag}Hi)
    array.push({tag}L, {tag}Lw)
    array.push({tag}C, {tag}Cl)
    {tag}Fin := {tag}Bk
'''


def trend_block():
    return "\n// trend: close of the last completed candle vs its EMA (+ EMA rising / falling)" + feed("tr", "trendTf") + '''var int   trN   = 0
var float trSum = 0.0
var float trE   = na
var int   trend = 0
var array<float> trHist = array.new_float()
if array.size(trC) > 0
    for q = 0 to array.size(trC) - 1
        c_ = array.get(trC, q)
        trN += 1
        if trN < trendEma
            trSum += c_
        else if trN == trendEma
            trE := (trSum + c_) / trendEma
        else
            trE := 2.0 / (trendEma + 1) * c_ + (1 - 2.0 / (trendEma + 1)) * trE
        array.push(trHist, trE)
        if array.size(trHist) > trendSlope + 1
            array.shift(trHist)
        e0 = array.get(trHist, 0)
        if trN <= trendSlope + trendEma
            trend := 0
        else
            trend := c_ > trE and (trendSlope == 0 or trE > e0) ? 1 : c_ < trE and (trendSlope == 0 or trE < e0) ? -1 : 0
'''


def adx_block():
    return "\n// ADX of the last completed candle" + feed("ad", "hAdxTf") + '''var Rma adTr = Rma.new(n = hAdxLen)
var Rma adP  = Rma.new(n = hAdxLen)
var Rma adM  = Rma.new(n = hAdxLen)
var Rma adX  = Rma.new(n = hAdxLen)
var float adPh = na
var float adPl = na
var float adPc = na
var float htfAdx = na
if array.size(adC) > 0
    for q = 0 to array.size(adC) - 1
        h_ = array.get(adH, q)
        l_ = array.get(adL, q)
        c_ = array.get(adC, q)
        if not na(adPc)
            up_ = h_ - adPh
            dn_ = adPl - l_
            t_ = adTr.feed(math.max(h_ - l_, math.max(math.abs(h_ - adPc), math.abs(l_ - adPc))))
            p_ = adP.feed(up_ > dn_ and up_ > 0 ? up_ : 0.0)
            m_ = adM.feed(dn_ > up_ and dn_ > 0 ? dn_ : 0.0)
            if not na(t_) and t_ > 0
                dp_ = 100 * p_ / t_
                dm_ = 100 * m_ / t_
                htfAdx := 100 * adX.feed(math.abs(dp_ - dm_) / (dp_ + dm_ == 0 ? 1.0 : dp_ + dm_))
        adPh := h_
        adPl := l_
        adPc := c_
'''


def st_block():
    return "\n// Supertrend of the last completed candle: +1 green, -1 red" + feed("st", "stTf") + '''var Rma stA = Rma.new(n = stLen)
var float stPc = na
var float stPa = na
var float stLo = 0.0
var float stUp = 0.0
var float stV  = na
var int   stDir = 0
if array.size(stC) > 0
    for q = 0 to array.size(stC) - 1
        h_ = array.get(stH, q)
        l_ = array.get(stL, q)
        c_ = array.get(stC, q)
        a_ = stA.feed(na(stPc) ? h_ - l_ : math.max(h_ - l_, math.max(math.abs(h_ - stPc), math.abs(l_ - stPc))))
        if not na(a_)
            lb_ = (h_ + l_) / 2 - stMult * a_
            ub_ = (h_ + l_) / 2 + stMult * a_
            if not (lb_ > stLo or stPc < stLo)
                lb_ := stLo
            if not (ub_ < stUp or stPc > stUp)
                ub_ := stUp
            wasDn = not na(stV) and stV == stUp
            stDir := na(stPa) ? -1 : wasDn ? (c_ > ub_ ? 1 : -1) : (c_ < lb_ ? -1 : 1)
            stV  := stDir == 1 ? lb_ : ub_
            stLo := lb_
            stUp := ub_
        stPa := a_
        stPc := c_
'''


def fast_block(below):
    return "\n// EMA slope of the fast candles in ATR" + feed("fs", "fastTf", below) + '''var int   fsN = 0
var float fsSum = 0.0
var float fsE = na
var float fsPc = na
var Rma   fsA = Rma.new(n = 14)
var array<float> fsHist = array.new_float()
var float fastSlope = na
if array.size(fsC) > 0
    for q = 0 to array.size(fsC) - 1
        h_ = array.get(fsH, q)
        l_ = array.get(fsL, q)
        c_ = array.get(fsC, q)
        fsN += 1
        a_ = fsA.feed(na(fsPc) ? h_ - l_ : math.max(h_ - l_, math.max(math.abs(h_ - fsPc), math.abs(l_ - fsPc))))
        fsPc := c_
        if fsN < fastEma
            fsSum += c_
        else if fsN == fastEma
            fsE := (fsSum + c_) / fastEma
        else
            fsE := 2.0 / (fastEma + 1) * c_ + (1 - 2.0 / (fastEma + 1)) * fsE
        array.push(fsHist, fsE)
        if array.size(fsHist) > fastBars + 1
            array.shift(fsHist)
        fastSlope := fsN > fastBars + fastEma and a_ > 0 ? (fsE - array.get(fsHist, 0)) / a_ : na
'''


# ------------------------------------------------------------------------------------------------ detectors
# every detector sets: sigL / sigS (entry level, na = none), stpL / stpS (pattern stop, for the min-risk filter), ancL / ancS (pattern id)
DET = {}
DET["flag"] = '''
// LONG logic; shorts call it with mirrored prices
f_flag(float h, float l, float c) =>
    float lvl = na
    float stp = na
    float pol = na
    int   anc = -1
    if bar_index > flagMax + poleBars + 1 and not na(atrv) and atrv > 0
        int p = flagMax
        for k = flagMax to 0
            if h[k] >= h[p]
                p := k
        if p >= flagMin and p > 0
            float lo = l[p + poleBars]
            int   b  = p + poleBars
            for k = p + poleBars to p
                if l[k] < lo
                    lo := l[k]
                    b := k
            float top = h[p]
            float pole = top - lo
            float fh = h[p - 1]
            float fl = l[p - 1]
            for k = p - 1 to 0
                fh := math.max(fh, h[k])
                fl := math.min(fl, l[k])
            bool ok = pole >= poleAtr * atrv[p] and top - fl <= maxRetr * pole and fh - fl <= flagPct * pole and fh < top
            if ok and c <= c[p - 1] + flagSlope * atrv and b - p >= poleMinB
                lvl := fh + syminfo.mintick
                stp := fl
                pol := pole
                anc := bar_index - p
    [lvl, stp, pol, anc]
[sigL, stpL, poleL, ancL] = f_flag(high, low, close)
[sS_, tS_, poleS, ancS] = f_flag(-low, -high, -close)
sigS = -sS_
stpS = -tS_
'''
DET["pullback"] = '''
emaF = ta.ema(close, emaFast)
emaS = ta.ema(close, emaSlow)
// LONG logic; shorts call it with mirrored prices
f_pull(float h, float l, float c, float ef, float es) =>
    float lvl = na
    float stp = na
    int   anc = -1
    int   need = math.max(swingBars, math.max(legBars, math.max(newHigh, emaSlopeB))) + swingBars + 2
    if bar_index > need and not na(atrv) and atrv > 0 and ef > es and c > es and (emaSlopeB == 0 or ef > ef[emaSlopeB])
        int j = swingBars - 1                                  // swing high = highest high of the last bars (latest if tied)
        for k = swingBars - 1 to 0
            if h[k] >= h[j]
                j := k
        bool ok = j >= minPullB and h[j] >= ef[j] + pushAtr * atrv[j]
        if ok and newHigh > 0
            for k = j + 1 to j + newHigh
                if h[k] > h[j]
                    ok := false
                    break
        if ok
            float lo = l[j]
            for k = j to 0
                lo := math.min(lo, l[k])
            if h[j] - lo < pullAtr * atrv
                ok := false
            if ok and legBars > 0 and (retrMin > 0 or retrMax > 0)
                float leg = l[j]
                for k = j to j + legBars
                    leg := math.min(leg, l[k])
                float rng = h[j] - leg
                float rt = rng > 0 ? (h[j] - lo) / rng : na
                if na(rt) or (retrMin > 0 and rt < retrMin) or (retrMax > 0 and rt > retrMax)
                    ok := false
            float lv = h + syminfo.mintick
            if ok and l <= ef + touchAtr * atrv and (maxRiskAtr == 0 or lv - lo <= maxRiskAtr * atrv)
                lvl := lv
                stp := lo
                anc := bar_index - j
    [lvl, stp, anc]
[sigL, stpL, ancL] = f_pull(high, low, close, emaF, emaS)
[sS_, tS_, ancS] = f_pull(-low, -high, -close, -emaF, -emaS)
sigS = -sS_
stpS = -tS_
'''
DET["trendline"] = '''
// LONG logic (falling line through the last two pivot highs, first close above it); shorts call it with mirrored prices
f_tline(float h, float l, float c) =>
    var int   p1 = -1
    var int   p2 = -1
    var float x1 = na
    var float x2 = na
    var bool  live = false
    float lvl = na
    float stp = na
    int   anc = -1
    if bar_index > pvLeft + pvRight + 1
        bool piv = true
        for k = 0 to pvLeft + pvRight
            if k != pvRight and h[k] >= h[pvRight]
                piv := false
                break
        if piv
            p1 := p2
            x1 := x2
            p2 := bar_index - pvRight
            x2 := h[pvRight]
            live := p1 >= 0 and p2 - p1 >= minSpan and p2 - p1 <= maxSpan and x2 < x1
            if live                                                  // no close above the line between the pivots or since
                for k = bar_index - p1 - 1 to 1
                    if bar_index - k != p2 and c[k] > x1 + (x2 - x1) / (p2 - p1) * (bar_index - k - p1)
                        live := false
                        break
        if live and bar_index - p2 > maxAge
            live := false
        if live and not na(atrv)
            float ln = x1 + (x2 - x1) / (p2 - p1) * (bar_index - p1)
            if c > ln + breakAtr * atrv
                float lo = l
                for k = bar_index - p1 to 0
                    lo := math.min(lo, l[k])
                lvl := c
                stp := lo
                anc := p1
            if c > ln                                                // any close above the line ends it
                live := false
    [lvl, stp, anc]
[sigL, stpL, ancL] = f_tline(high, low, close)
[sS_, tS_, ancS] = f_tline(-low, -high, -close)
sigS = -sS_
stpS = -tS_
'''
PAIRS = '''            int n = array.size(pB)
            int j = bar_index - pivotBars
            int bT = 0
            int bA = -1
            float bX = na
            float bM = na
            int bL = 0
            if n > 1@GUARD@
                for u = 1 to n - 1
                    int a = array.get(pB, u)
                    if j - a > @LOOK@
                        break
                    float xa = array.get(pX, u)
                    for v = 0 to u - 1
                        int b = array.get(pB, v)
                        if b - a < @SPAN@
                            continue
                        float m = (array.get(pX, v) - xa) / (b - a)
                        float sa = m / atrv[pivotBars]
                        if sa < slopeMin or sa > slopeMax
                            continue
                        int t = 0
                        int lc = -1000000000
                        for w = u to 0
                            int p = array.get(pB, w)
                            if math.abs(array.get(pX, w) - (xa + m * (p - a))) <= tolAtr * array.get(pA, w) and p - lc >= minGap
                                t += 1
                                lc := p
                        int lt = math.max(lc, a)
                        if t < minTouch or not (t > bT or (t == bT and @TIE@ > bL))
                            continue
                        bool ok = true
                        for k = bar_index - a to 0                   // no close beyond the line since its 1st pivot
                            if c[k] < xa + m * (bar_index - k - a) - tolAtr * atrv[k]
                                ok := false
                                break
                        if ok
                            bT := t
                            bA := a
                            bX := xa
                            bM := m
                            bL := lt
'''
PIVLOW = '''        bool piv = true
        for k = 0 to 2 * pivotBars
            if k != pivotBars and x[k] <= x[pivotBars]
                piv := false
                break
        if piv and promAtr > 0
            float m1 = h[pivotBars + 1]
            for k = pivotBars + 1 to 4 * pivotBars
                m1 := math.max(m1, h[k])
            float m2 = h
            for k = 0 to pivotBars
                m2 := math.max(m2, h[k])
            if math.min(m1, m2) - x[pivotBars] < promAtr * atrv[pivotBars]
                piv := false
        if piv
            array.unshift(pB, bar_index - pivotBars)
            array.unshift(pX, x[pivotBars])
            array.unshift(pA, atrv[pivotBars])
            if array.size(pB) > maxPiv
                array.pop(pB)
                array.pop(pX)
                array.pop(pA)
'''
DET["multitouch"] = '''
// rising support through pivot lows; a close below it = SHORT. Longs = the same on mirrored prices (falling resistance).
f_multi(float h, float x, float c) =>
    var array<int>   pB = array.new_int()
    var array<float> pX = array.new_float()
    var array<float> pA = array.new_float()
    var bool  active = false
    var int   la = -1
    var float lx = na
    var float ls = na
    var float hiT = na                                               // highest high since the line's last touch
    float lvl = na
    float stp = na
    hiT := math.max(nz(hiT, h), h)
    if bar_index > 5 * pivotBars + 3 and not na(atrv) and atrv > 0
''' + PIVLOW + PAIRS.replace("@GUARD@", "").replace("@LOOK@", "400").replace("@SPAN@", "minSpan").replace("@TIE@", "b") + '''            if bT >= minTouch
                active := true
                la := bA
                lx := bX
                ls := bM
                hiT := h
                for k = bar_index - bL to 0
                    hiT := math.max(hiT, h[k])
        if active and c < lx + ls * (bar_index - la) - breakAtr * atrv
            active := false
            lvl := c
            stp := hiT
    [lvl, stp]
[sigS, stpS] = f_multi(high, low, close)
[sL_, tL_] = f_multi(-low, -high, -close)
sigL = -sL_
stpL = -tL_
ancL = bar_index
ancS = bar_index
'''
DET["zoneline"] = '''
// rising support zone through significant pivot lows: bounce = LONG, break + failed retest = SHORT.
// Falling lines = the same on mirrored prices (bounce = short, retest = long).
f_zone(float o, float h, float x, float c) =>
    var array<int>   pB = array.new_int()
    var array<float> pX = array.new_float()
    var array<float> pA = array.new_float()
    var bool  active = false
    var int   la = -1
    var float lx = na
    var float ls = na
    var int   lastT = 0
    var float ph1 = na
    var float ph2 = na
    var int   state = 0
    var int   tb = 0
    var int   rbar = 0
    var float rhi = na
    var float rlo = na
    float eb = na
    float sb = na
    float er = na
    float sr = na
    if bar_index > 5 * pivotBars + 3 and not na(atrv) and atrv > 0
        bool ish = true
        for k = 0 to 2 * pivotBars
            if k != pivotBars and h[k] >= h[pivotBars]
                ish := false
                break
        if ish
            ph2 := ph1
            ph1 := h[pivotBars]
''' + PIVLOW + PAIRS.replace("@GUARD@", " and state == 0").replace("@LOOK@", "500").replace("@SPAN@", "minGap").replace("@TIE@", "lt") + '''            if bT >= minTouch
                active := true
                la := bA
                lx := bX
                ls := bM
                lastT := bL
        if la >= 0
            float ln = lx + ls * (bar_index - la)
            float z = tolAtr * atrv
            if state == 1                                            // line broken: wait for the return to the zone
                if bar_index - tb > retestBars or c > ln + z
                    state := 0
                else if h >= ln - z
                    state := 2
                    rbar := bar_index
                    rhi := h
                    rlo := x
            else if state == 2                                       // in the zone: a close below the retest bar's low enters
                if h > rhi
                    rhi := h
                    rlo := x
                if c > ln + z or bar_index - rbar > confirmB
                    state := 0
                else if c < rlo
                    er := c
                    sr := rhi
                    state := 0
            else if active
                if c < ln - z
                    active := false
                    if not needLH or ph1 < ph2
                        state := 1
                        tb := bar_index
                else if bar_index > lastT + 3 and x <= ln + z and c > ln and c > o
                    if (not needTrend or ph1 > ph2) and (apprMax <= 0 or c[apprBars] - x <= apprMax * atrv)
                        eb := c
                        sb := math.min(x, ln - z)
                        lastT := bar_index
    [eb, sb, er, sr]
[nEb, nSb, nEr, nSr] = f_zone(open, high, low, close)
[fEb, fSb, fEr, fSr] = f_zone(-open, -low, -high, -close)
@PICK@
ancL = bar_index
ancS = bar_index
'''
DET["triangle"] = '''
// descending triangle (mirrored prices: flat lows = flat "highs", falling highs = rising "lows") -> SELL STOP below the flat bottom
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
mh = -low
ml = -high
isPh = mh[pvWin] >= ta.highest(mh, 2 * pvWin + 1)                    // pivot at bar_index - pvWin
isPl = ml[pvWin] <= ta.lowest(ml, 2 * pvWin + 1)
float sigL = na
float stpL = na
float sigS = na
float stpS = na
int   ancL = -1
int   ancS = -1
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
            sigS := -(array.max(yh) + syminfo.mintick)
            stpS := -array.last(yl)
            ancS := first
'''
DET["fade"] = '''
// big bar that closes near its end -> enter against it at the close
rng_   = high - low
bigBar = rng_ >= kAtr * atrv[1] and rng_ > 0
inHrs  = f_inHours(hour(time, "America/New_York") * 60 + minute(time, "America/New_York"), fadeHours)
sigS   = bigBar and inHrs and (close - low) / rng_ >= 1 - closePct and close > open ? close : na
sigL   = bigBar and inHrs and (close - low) / rng_ <= closePct and close < open ? close : na
float stpL = na
float stpS = na
ancL   = bar_index
ancS   = bar_index
'''

HELP = '''
// ---------------------------------------------------------------- helpers
tick  = syminfo.mintick
// $ per 1.0 price move per contract. ZC / ZS are quoted in US cents (USX), so TradingView's point value is in cents.
pvUsd = syminfo.currency == "USX" ? syminfo.pointvalue / 100 : syminfo.pointvalue
atrv  = ta.atr(atrLen)
f_hm(string s) => int(str.tonumber(str.substring(s, 0, 2))) * 60 + int(str.tonumber(str.substring(s, 3, 5)))
f_inHours(int m, string w) =>                                        // w = "18:00-09:30" New York, "" = all hours
    bool ok = true
    if str.length(w) == 11
        int a = f_hm(str.substring(w, 0, 5))
        int b = f_hm(str.substring(w, 6, 11))
        ok := a <= b ? m >= a and m < b : m >= a or m < b
    ok
nyMin = hour(time, "America/New_York") * 60 + minute(time, "America/New_York")
tfMin = int(timeframe.in_seconds() / 60)
// open time of the NEXT bar: grains pause 08:45-09:30 and 14:20-20:00 New York
f_next(int m) =>
    int n = (m + tfMin) % 1440
    n >= 525 and n < 570 ? int(math.floor(570 / tfMin)) * tfMin : n >= 860 and n < 1200 ? 1200 : n
f_stopTk(float p, int d) => d == 1 ? math.floor(p / tick + 1e-9) * tick : math.ceil(p / tick - 1e-9) * tick
'''

STATE = '''
// ---------------------------------------------------------------- trade state
var int   dir     = 0
var int   eBar    = na
var float ePx     = na
var float risk    = na
var float sigAtr  = na
var float stopPx  = na
var float tpPx    = na
var float best    = na
var bool  tp1Done = false
var int   qtyAll  = 0
var int   tp1Qty  = 0
var int   lastExit = -1
var int   timeBar = na
var int   ctSeen  = 0
var int   ctBook  = 0
// the pending orders (long / short)
var float pDistL = na
var float pDistS = na
var float pAtr   = na
var int   pQL = 0
var int   pQS = 0
// results in R (this is what to compare with REPORT.md)
var int   nT = 0
var int   nW = 0
var float sumR = 0.0
var float peakR = 0.0
var float ddR = 0.0
maxBars = int(math.floor(maxHoldMin / tfMin))
f_tp1Qty(int q) => q >= 2 and fracPct < 100 ? math.min(q - 1, math.max(1, int(math.round(q * fracPct / 100)))) : q
// TradingView books trades on the first chart day without the cents -> $ rate (100 x too large): no entries in the first 5 days
var int t0 = time
warm = time - t0 > 5 * 86400000

// trade finished (also one that opened and closed between two script runs)
bool flatNow = strategy.position_size == 0 and (dir != 0 or strategy.closedtrades > ctSeen)
if flatNow
    d_  = dir != 0 ? dir : strategy.closedtrades.size(strategy.closedtrades - 1) > 0 ? 1 : -1
    rk_ = d_ == 1 ? pDistL * pQL : pDistS * pQS
    float pts = 0.0                                                  // from the prices, so no currency conversion is involved
    for k = ctBook to strategy.closedtrades - 1
        s_ = strategy.closedtrades.size(k)
        pts += s_ * (strategy.closedtrades.exit_price(k) - strategy.closedtrades.entry_price(k)) - 2 * math.abs(s_) * feeUsd / pvUsd
    ctBook := strategy.closedtrades
    rr  = pts / rk_
    nT += 1
    nW += rr > 0 ? 1 : 0
    sumR += rr
    peakR := math.max(peakR, sumR)
    ddR := math.max(ddR, peakR - sumR)
    lastExit := na(timeBar) ? bar_index : timeBar
    if showLabels
        label.new(lastExit, d_ == 1 ? high : low, (rr >= 0 ? "+" : "") + str.tostring(rr, "0.00") + "R",
             style=d_ == 1 ? label.style_label_down : label.style_label_up,
             color=rr >= 0 ? color.new(color.green, 10) : color.new(color.red, 10), textcolor=color.white, size=size.tiny)
    dir := 0
    tp1Done := false
    timeBar := na
ctSeen := strategy.closedtrades

// new position -> levels from the real fill, on ticks against the trade
if dir == 0 and strategy.position_size != 0
    dir     := strategy.position_size > 0 ? 1 : -1
    eBar    := strategy.opentrades.entry_bar_index(0)
    ePx     := strategy.position_avg_price
    risk    := dir == 1 ? pDistL : pDistS
    sigAtr  := pAtr
    qtyAll  := dir == 1 ? pQL : pQS
    tp1Qty  := f_tp1Qty(qtyAll)
    stopPx  := ePx - dir * math.ceil(risk / tick - 1e-9) * tick
    tpPx    := ePx + dir * math.ceil(tp1R * risk / tick - 1e-9) * tick
    best    := ePx
    tp1Done := false

// manage (python order: stop, TP1 -> lock, best price, trail; a moved stop is active from the next bar)
if dir != 0
    if not tp1Done and (dir == 1 ? high >= tpPx : low <= tpPx)
        tp1Done := true
        lk = f_stopTk(ePx + dir * lockR * risk, dir)
        stopPx := dir == 1 ? math.max(stopPx, lk) : math.min(stopPx, lk)
    best := dir == 1 ? math.max(best, high) : math.min(best, low)
    if tp1Done
        tl = f_stopTk(best - dir * trailAtr * sigAtr, dir)
        stopPx := dir == 1 ? math.max(stopPx, tl) : math.min(stopPx, tl)
    id = dir == 1 ? "Long" : "Short"
    if bar_index - eBar >= maxBars
        strategy.close_all(comment="Time", immediately=true)
        timeBar := bar_index
    else if not tp1Done and tp1Qty < qtyAll
        strategy.exit("TP1", id, qty=tp1Qty, limit=tpPx, stop=stopPx, comment_profit="TP1", comment_loss="SL")
        strategy.exit("Rest", id, qty=qtyAll - tp1Qty, stop=stopPx, comment_loss="SL")
    else if not tp1Done
        strategy.exit("Rest", id, qty=qtyAll, limit=tpPx, stop=stopPx, comment_profit="TP1", comment_loss="SL")
    else
        strategy.cancel("TP1")
        strategy.exit("Rest", id, stop=stopPx, comment_loss="Trail")
'''
ORDER = '''
// ---------------------------------------------------------------- entries
f_dist(float lv) => math.min(slAtr * atrv, capPct * lv / 100)
f_qty(float dist) => math.max(1, int(math.round(riskUsd / (dist * pvUsd))))
// exits are sent with the entry, so they already protect the first bar
f_exits(string id, int q, float dist) =>
    int slT = int(math.ceil(dist / tick - 1e-9))
    int tpT = int(math.ceil(tp1R * dist / tick - 1e-9))
    int t1  = f_tp1Qty(q)
    if t1 < q
        strategy.exit("TP1", id, qty=t1, profit=tpT, loss=slT, comment_profit="TP1", comment_loss="SL")
        strategy.exit("Rest", id, qty=q - t1, loss=slT, comment_loss="SL")
    else
        strategy.exit("Rest", id, qty=q, profit=tpT, loss=slT, comment_profit="TP1", comment_loss="SL")
'''
ENTRY1 = '''
// stop orders for the NEXT bar only; one trade per pattern (a touched level uses the pattern up, also while in a trade)
var int usedL = -1
var int usedS = -1
okBar  = f_inHours(nyMin, tradeHours)
okNext = f_inHours(f_next(nyMin), tradeHours)
if okBar and not na(sigL[1]) and ancL[1] != usedL and high >= sigL[1]
    usedL := ancL[1]
if okBar and not na(sigS[1]) and ancS[1] != usedS and low <= sigS[1]
    usedS := ancS[1]
strategy.cancel("Long")
strategy.cancel("Short")
canEnter = warm and okNext and dir == 0 and strategy.position_size == 0 and bar_index >= lastExit and atrv > 0
if canEnter
    pAtr := atrv
    if not na(sigL) and ancL != usedL and f_dist(sigL) >= minStopTk * tick
        pDistL := f_dist(sigL)
        pQL := f_qty(pDistL)
        strategy.entry("Long", strategy.long, qty=pQL, stop=sigL, oca_name="E", oca_type=strategy.oca.cancel)
        f_exits("Long", pQL, pDistL)
    if not na(sigS) and ancS != usedS and f_dist(sigS) >= minStopTk * tick
        pDistS := f_dist(sigS)
        pQS := f_qty(pDistS)
        strategy.entry("Short", strategy.short, qty=pQS, stop=sigS, oca_name="E", oca_type=strategy.oca.cancel)
        f_exits("Short", pQS, pDistS)
'''
ENTRY2 = '''
// market entry at the close of the signal bar; one trade per pattern
var int usedL = -1
var int usedS = -1
okBar = f_inHours(nyMin, tradeHours)
goL = okBar and not na(sigL) and ancL != usedL
goS = okBar and not na(sigS) and ancS != usedS
if goL
    usedL := ancL
if goS
    usedS := ancS
canEnter = warm and dir == 0 and strategy.position_size == 0 and bar_index > lastExit and atrv > 0 and f_dist(close) >= minStopTk * tick
if canEnter and (goL or goS)
    pAtr := atrv
    if goL
        pDistL := f_dist(close)
        pQL := f_qty(pDistL)
        strategy.entry("Long", strategy.long, qty=pQL)
        f_exits("Long", pQL, pDistL)
    else
        pDistS := f_dist(close)
        pQS := f_qty(pDistS)
        strategy.entry("Short", strategy.short, qty=pQS)
        f_exits("Short", pQS, pDistS)
'''
ENTRY_OPEN = '''
// market order sent on the last bar before the night session -> filled at the 20:00 New York opening price
lastBar = f_next(nyMin) == f_hm(openAt) or session.islastbar
if warm and lastBar and dir == 0 and strategy.position_size == 0 and bar_index >= lastExit and f_dist(close) >= minStopTk * tick
    pAtr := atrv
    pDistL := f_dist(close)
    pQL := f_qty(pDistL)
    strategy.entry("Long", strategy.long, qty=pQL)
    f_exits("Long", pQL, pDistL)
'''
TAIL = '''
// ---------------------------------------------------------------- plots + results in R
plot(dir != 0 ? stopPx : na, "Stop / trail", color=color.red, style=plot.style_linebr, linewidth=2)
plot(dir != 0 and not tp1Done ? tpPx : na, "TP1", color=color.green, style=plot.style_linebr)
@LEVELS@if barstate.islastconfirmedhistory or barstate.isrealtime
    var table tb = table.new(position.top_right, 2, 6, bgcolor=color.new(color.black, 20), border_width=1)
    table.cell(tb, 0, 0, "Trades", text_color=color.white)
    table.cell(tb, 1, 0, str.tostring(nT), text_color=color.white)
    table.cell(tb, 0, 1, "Win %", text_color=color.white)
    table.cell(tb, 1, 1, str.tostring(100.0 * nW / math.max(nT, 1), "0.0"), text_color=color.white)
    table.cell(tb, 0, 2, "Net R", text_color=color.white)
    table.cell(tb, 1, 2, str.tostring(sumR, "0.0"), text_color=color.white)
    table.cell(tb, 0, 3, "Max DD R", text_color=color.white)
    table.cell(tb, 1, 3, str.tostring(ddR, "0.0"), text_color=color.white)
    table.cell(tb, 0, 4, "Net / DD", text_color=color.white)
    table.cell(tb, 1, 4, ddR > 0 ? str.tostring(sumR / ddR, "0.00") : "-", text_color=color.white)
    table.cell(tb, 0, 5, "Timeframe", text_color=color.white)
    table.cell(tb, 1, 5, tfMin == @TF@ ? "OK" : "USE @TF@m", text_color=tfMin == @TF@ ? color.lime : color.red)
'''


def build(path):
    y = yaml.safe_load(path.read_text())
    head = [ln[2:] for ln in path.read_text().splitlines() if ln.startswith("# ")]
    name, tf, pat, ex, ps = y["name"], int(y["timeframe"]), y["pattern"], y["exit"], dict(y["pattern_settings"])
    side = int(ps.pop("side", 0) or 0)
    costs = y["costs"]
    fee = float(costs["commission"]) + float(costs["slippage_ticks"]) * TICK_USD
    I = Inputs()
    I.grp("Pattern")
    filt, htf = [], []                   # entry filter lines, higher-timeframe blocks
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
    if setup == "flag":
        I.i("poleBars", p["pole_bars"], "Pole bars"); I.f("poleAtr", p["pole_atr"], "Pole height (x ATR)")
        I.i("poleMinB", g("pole_min_bars"), "Pole min length (bars, 0 = off)")
        I.i("flagMin", p["flag_min_bars"], "Flag min bars"); I.i("flagMax", p["flag_max_bars"], "Flag max bars")
        I.f("maxRetr", p["max_retrace"], "Max retrace (of pole)"); I.f("flagPct", p["flag_max_pct"], "Max flag height (of pole)")
        I.f("flagSlope", p["flag_slope_atr"], "Flag slope allowance (x ATR)")
        assert not p["pole_max_bar"] and p["trend_slope_atr"] is None
    elif setup == "pullback":
        assert not p["pb_max"] and not p["sig_close"] and not p["min_trend_bars"] and not p["max_room_r"]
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
        assert not p["line_tol_atr"] and p["slope_min"] is None and p["slope_max"] is None
        I.i("pvLeft", p["pv_left"], "Pivot bars left"); I.i("pvRight", p["pv_right"], "Pivot bars right")
        I.i("minSpan", p["min_span"], "Min bars between pivots"); I.i("maxSpan", p["max_span"], "Max bars between pivots")
        I.i("maxAge", p["max_age"], "Line live for N bars"); I.f("breakAtr", p["break_atr"], "Break beyond the line (x ATR)")
    elif setup in ("multitouch", "zoneline"):
        assert p["line_on"] == "wick" and p["stop_mode"] == "swing"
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
        assert (p["tri_shapes"], p["tri_side"], p["tri_entry"]) == ("descending", "breakout", "stop") and not p["tri_sl_pct"]
        I.i("triLook", p["tri_lookback"], "Lookback (bars)"); I.i("pvWin", p["pv_window"], "Pivot bars each side")
        I.i("triPiv", p["tri_pivots"], "Pivots per side"); I.f("flatMax", p["max_high_slope"], "Flat side max slope")
        I.f("slopeMn", p["min_low_slope"], "Sloped side min slope"); I.f("r2Min", p["min_r2"], "Min R2 of both lines")
        I.lines[-3] = I.lines[-3].replace("slope\"", "slope\", step=0.0001"); I.lines[-2] = I.lines[-2].replace("slope\"", "slope\", step=0.0001")
    elif setup == "fade":
        I.f("kAtr", p["k_atr"], "Bar range (x ATR)"); I.f("closePct", p["close_pct"], "Close in the outer part of the range")
        I.s("fadeHours", "" if p["hours"] in (None, "all") else p["hours"], "Signal hours (New York)")
    elif setup == "night_open":
        assert p["skip_dow"] is None and side in (0, 1)
        I.s("openAt", p["at"], "Night-session open (New York)")
    I.i("atrLen", p.get("atr_len", 14), "ATR length")

    I.grp("Filters")
    if setup != "night_open":
        I.b("useL", side >= 0, "Longs"); I.b("useS", side <= 0, "Shorts")
        filt.insert(0, ("useL", "useS"))
        I.s("tradeHours", p.get("trade_hours") or "", "Entry hours, New York (empty = all)")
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
            htf.append(trend_block()); filt.append(("trend == 1", "trend == -1"))
        if p["st_tf"]:
            lib = True
            I.i("stTf", p["st_tf"], "Supertrend candle (minutes)"); I.i("stLen", p["st_atr"], "Supertrend ATR"); I.f("stMult", p["st_mult"], "Supertrend factor")
            htf.append(st_block()); filt.append(("stDir != -1", "stDir != 1"))
        if p["htf_adx_tf"]:
            lib = True
            I.i("hAdxTf", p["htf_adx_tf"], "Higher-TF ADX candle (minutes)"); I.i("hAdxLen", p["htf_adx_len"], "Higher-TF ADX length")
            I.f("hAdxMin", p["htf_adx_min"] or 0, "Higher-TF ADX at least"); I.f("hAdxMax", p["htf_adx_max"] or 0, "Higher-TF ADX at most (0 = off)")
            htf.append(adx_block()); filt.append(("htfAdx >= hAdxMin and (hAdxMax == 0 or htfAdx <= hAdxMax)",) * 2)
        if p.get("fast_slope_atr") is not None:
            lib = True
            I.i("fastTf", p["fast_tf"], "Fast trend candle (minutes)"); I.i("fastEma", p["fast_ema"], "Fast trend EMA")
            I.i("fastBars", p["fast_slope_bars"], "Slope over N candles"); I.f("fastMin", p["fast_slope_atr"], "Min slope in trade direction (x ATR)")
            htf.append(fast_block(int(p["fast_tf"]) < tf)); filt.append(("fastSlope >= fastMin", "-fastSlope >= fastMin"))
        if p.get("pole_min_datr"):
            I.f("poleDAtr", p["pole_min_datr"], "Pole height (x daily ATR)")
            htf.append('''
// average true range of the 14 completed sessions before this one (a session starts 18:00 New York)
newSes = ta.change(dayofmonth(time + 21600000, "America/New_York")) != 0
var float dH = na
var float dL = na
var float dPc = na
var array<float> dTr = array.new_float()
var float dAtr = na
if newSes or na(dH)
    if not na(dH) and not na(dPc)
        array.push(dTr, math.max(dH - dL, math.max(math.abs(dH - dPc), math.abs(dL - dPc))))
        if array.size(dTr) > 14
            array.shift(dTr)
        if array.size(dTr) == 14
            dAtr := array.avg(dTr)
    if not na(dH)
        dPc := close[1]
    dH := high
    dL := low
else
    dH := math.max(dH, high)
    dL := math.min(dL, low)
''')
            filt.append(("poleL / dAtr >= poleDAtr", "poleS / dAtr >= poleDAtr"))
        if lib:
            htf.insert(0, HTF_LIB)

    I.grp("Exit")
    I.f("slAtr", ex["sl_atr"], "Stop (x ATR)"); I.f("capPct", ex["cap_pct"], "Stop cap (% of price)")
    I.i("minStopTk", ex["min_stop_ticks"], "Skip trades with a stop under N ticks"); I.f("tp1R", ex["tp1"], "TP1 (R)")
    I.f("fracPct", 100 * ex["frac"], "TP1 size (%)"); I.f("lockR", ex["lock"], "Stop after TP1 (entry + x R)")
    I.f("trailAtr", ex["trail_v"], "Trail after TP1 (x ATR)"); I.i("maxHoldMin", ex["max_hold_min"], "Max hold (minutes of bars)")
    I.grp("Sizing / display")
    ru = y["risk_usd"]
    I.f("riskUsd", ru[0] if isinstance(ru, list) else ru, "Risk per trade ($)"); I.b("showLabels", True, "Result labels")

    kind2 = setup in ("trendline", "multitouch", "zoneline", "fade")
    out = ["//@version=6", f"// {name} -- TradingView version of yaml\\{y['instrument']}\\grain\\{path.name}",
           f"// Chart: CBOT:{y['instrument']}1!, {tf} minutes. Made by grain_search/make_grain_pine.py: change the yaml and run it again.", "//"]
    out += ["// " + ln for ln in head if not ln.startswith("Run (from")]
    out += ["//", f"// Costs: ${fee:.2f} per contract per fill = $2.50 commission + 0.5 tick slippage (Pine's own slippage only takes whole ticks).",
            "// Contracts are whole numbers: with a wide stop $1,000 buys 1-2 contracts and the TP1 split is coarse (1 contract leaves at TP1).",
            "//   To compare with the report use the table (results in R) with a large 'Risk per trade', e.g. 100000.",
            f'strategy("{name}", overlay=true, process_orders_on_close={num(kind2)}, pyramiding=0, initial_capital=100000,',
            f"     currency=currency.USD, commission_type=strategy.commission.cash_per_contract, commission_value={fee}, slippage=0,",
            "     margin_long=0, margin_short=0, max_labels_count=500, max_bars_back=1000)",
            f"feeUsd      = {fee}                                           // = commission_value, for the results in R",
            "// ---------------------------------------------------------------- inputs"] + I.lines
    body = HELP + "".join(htf)
    if setup != "night_open":
        body += "\n// ---------------------------------------------------------------- pattern" + det
        fl = " and\n     ".join(a for a, _ in filt); fs = " and\n     ".join(b for _, b in filt)
        body += f"\n// filters\nokL = {fl}\nokS = {fs}\nsigL := okL ? sigL : na\nsigS := okS ? sigS : na\n"
    body += STATE + ORDER + (ENTRY_OPEN if setup == "night_open" else ENTRY2 if kind2 else ENTRY1)
    lev = "" if setup == "night_open" or kind2 else (
        'plot(sigL, "Buy stop level", color=color.new(color.blue, 40), style=plot.style_circles)\n'
        'plot(sigS, "Sell stop level", color=color.new(color.orange, 40), style=plot.style_circles)\n')
    body += TAIL.replace("@LEVELS@", lev).replace("@TF@", str(tf))
    dst = path.parent / "pine" / f"{name}.pine"
    dst.parent.mkdir(exist_ok=True)
    dst.write_text("\n".join(out) + "\n" + body, encoding="utf-8")
    return dst


if __name__ == "__main__":
    want = sys.argv[1] if len(sys.argv) > 1 else ""
    n = 0
    for inst in ("ZC", "ZS"):
        for f in sorted((ROOT / inst / "grain").glob("*.yaml")):
            if want in f.stem and "pattern: night_open_limit" not in f.read_text():      # that pine file is written by hand
                print(build(f)); n += 1
    print(n, "pine files")
