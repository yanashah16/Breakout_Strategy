"""Bull / bear flag breakout (ZS_60m_flag): port of the Pine f_flag() + its filters (ATR regime, chart ADX,
fast-candle EMA slope from request.security_lower_tf, pole vs daily ATR). Entries = stop orders for the
next bar (GrainTemplate.stop_entry)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from grain_tpl import GrainTemplate
from tvbars import chart_bars, rma, sma

NAN = float("nan")
_M1 = {}


class Rma:
    """The Pine `type Rma` + `method feed`."""
    def __init__(self, n: int):
        self.n, self.cnt, self.sum, self.v = n, 0, 0.0, NAN

    def feed(self, x: float) -> float:
        self.cnt += 1
        if self.cnt < self.n:
            self.sum += x
        elif self.cnt == self.n:
            self.v = (self.sum + x) / self.n
        else:
            self.v = (self.v * (self.n - 1) + x) / self.n
        return self.v


def ta_adx(h, l, c, di_len=14, adx_len=14) -> np.ndarray:
    """ta.dmi(di_len, adx_len)[2] (the TradingView reference implementation)."""
    n = len(c)
    up = np.r_[np.nan, np.diff(h)]
    dn = -np.r_[np.nan, np.diff(l)]
    with np.errstate(invalid="ignore", divide="ignore"):
        pdm = np.where(np.isnan(up), np.nan, np.where((up > dn) & (up > 0), up, 0.0))
        mdm = np.where(np.isnan(dn), np.nan, np.where((dn > up) & (dn > 0), dn, 0.0))
        pc = np.r_[np.nan, c[:-1]]
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))   # ta.tr: na on the first bar
        tr[0] = np.nan
        trur = rma(tr, di_len)
        plus = pd.Series(100 * rma(pdm, di_len) / trur).ffill().to_numpy()   # fixnan
        minus = pd.Series(100 * rma(mdm, di_len) / trur).ffill().to_numpy()
        s = plus + minus
        dx = np.abs(plus - minus) / np.where(s == 0, 1.0, s)
    return 100 * rma(dx, adx_len)


def fast_slope(bars: pd.DataFrame, fb: pd.DataFrame, fastEma: int, fastBars: int) -> np.ndarray:
    """The Pine request.security_lower_tf block: every chart bar feeds its fast (lower-TF) candles in order;
    fastSlope = (EMA - EMA fastBars candles ago) / Rma-ATR(14) of the fast candles, kept (var) between bars."""
    t = pd.to_datetime(bars["t"]).to_numpy(); e = pd.to_datetime(bars["end"]).to_numpy()
    ft = pd.to_datetime(fb["t"]).to_numpy()
    j = np.searchsorted(t, ft, side="right") - 1                    # chart bar holding each fast candle
    ok = (j >= 0) & (ft < e[np.maximum(j, 0)])
    fh, fl, fc = (fb[k].to_numpy(float) for k in "hlc")
    out = np.full(len(t), np.nan)
    fsN, fsSum, fsE, fsPc = 0, 0.0, NAN, NAN
    fsA = Rma(14); hist = []
    val = NAN
    q = 0; nf = len(ft)
    for i in range(len(t)):
        while q < nf and (not ok[q] or j[q] < i):
            q += 1
        while q < nf and ok[q] and j[q] == i:
            h_, l_, c_ = fh[q], fl[q], fc[q]
            fsN += 1
            a_ = fsA.feed(h_ - l_ if math.isnan(fsPc) else max(h_ - l_, max(abs(h_ - fsPc), abs(l_ - fsPc))))
            fsPc = c_
            if fsN < fastEma:
                fsSum += c_
            elif fsN == fastEma:
                fsE = (fsSum + c_) / fastEma
            else:
                fsE = 2.0 / (fastEma + 1) * c_ + (1 - 2.0 / (fastEma + 1)) * fsE
            hist.append(fsE)
            if len(hist) > fastBars + 1:
                hist.pop(0)
            val = (fsE - hist[0]) / a_ if (fsN > fastBars + fastEma and a_ > 0) else NAN
            q += 1
        out[i] = val
    return out


def daily_atr(bars: pd.DataFrame, h, l, c) -> np.ndarray:
    """Average true range of the 14 completed sessions before this one (a session starts 18:00 New York)."""
    t = pd.to_datetime(bars["t"])
    dom = (t + pd.Timedelta(hours=6)).dt.day.to_numpy()
    out = np.full(len(c), np.nan)
    dH = dL = dPc = NAN
    dTr = []; dAtr = NAN
    for i in range(len(c)):
        newSes = i > 0 and dom[i] != dom[i - 1]
        if newSes or math.isnan(dH):
            if not math.isnan(dH) and not math.isnan(dPc):
                dTr.append(max(dH - dL, max(abs(dH - dPc), abs(dL - dPc))))
                if len(dTr) > 14:
                    dTr.pop(0)
                if len(dTr) == 14:
                    dAtr = sum(dTr) / 14
            if not math.isnan(dH):
                dPc = c[i - 1]
            dH, dL = h[i], l[i]
        else:
            dH = max(dH, h[i]); dL = min(dL, l[i])
        out[i] = dAtr
    return out


def f_flag(h, l, c, A, P, mintick):
    """LONG flag; shorts = mirrored prices. Returns lvl, stp, pole, anc per bar (NaN / -1 = none)."""
    poleBars = int(P["poleBars"]); poleAtr = P["poleAtr"]; poleMinB = int(P["poleMinB"])
    flagMin = int(P["flagMin"]); flagMax = int(P["flagMax"]); maxRetr = P["maxRetr"]
    flagPct = P["flagPct"]; flagSlope = P["flagSlope"]
    n = len(c)
    lvl = np.full(n, np.nan); stp = np.full(n, np.nan); pol = np.full(n, np.nan); anc = np.full(n, -1, int)
    for i in range(n):
        if not (i > flagMax + poleBars + 1 and not np.isnan(A[i]) and A[i] > 0):
            continue
        p = flagMax
        for k in range(flagMax, -1, -1):
            if h[i - k] >= h[i - p]:
                p = k
        if p >= flagMin and p > 0:
            lo = l[i - p - poleBars]; b = p + poleBars
            for k in range(p + poleBars, p - 1, -1):
                if l[i - k] < lo:
                    lo = l[i - k]; b = k
            top = h[i - p]; pole = top - lo
            fh = h[i - p + 1]; fl = l[i - p + 1]
            for k in range(p - 1, -1, -1):
                fh = max(fh, h[i - k]); fl = min(fl, l[i - k])
            ok = pole >= poleAtr * A[i - p] and top - fl <= maxRetr * pole and fh - fl <= flagPct * pole and fh < top
            if ok and c[i] <= c[i - p + 1] + flagSlope * A[i] and b - p >= poleMinB:
                lvl[i] = fh + mintick; stp[i] = fl; pol[i] = pole; anc[i] = i - p
    return lvl, stp, pol, anc


class Flag(GrainTemplate):
    stop_entry = True

    def __init__(self, name: str, bars: pd.DataFrame, m1: pd.DataFrame | None = None, **kw):
        """m1 = the 1-minute data the chart bars were built from (for the fast lower-TF candles);
        default load_m1('ZS')."""
        if m1 is None:
            if "ZS" not in _M1:
                from tvbars import load_m1
                _M1["ZS"] = load_m1("ZS")
            m1 = _M1["ZS"]
        self.m1 = m1
        super().__init__(name, bars, **kw)

    def detect(self):
        P, A = self.P, self.atrv
        self.sigL, self.stpL, self.poleL, self.ancL = f_flag(self.h, self.l, self.c, A, P, self.tick)
        sS, tS, self.poleS, self.ancS = f_flag(-self.l, -self.h, -self.c, A, P, self.tick)
        self.sigS, self.stpS = -sS, -tS

    def filters(self):
        P, A = self.P, self.atrv
        self.atrReg = A / sma(A, int(P["regBars"]))
        self.adxC = ta_adx(self.h, self.l, self.c, 14, 14)
        fb = chart_bars(self.m1, int(P["fastTf"]))
        fb = fb[(fb.t >= self.b.t.iloc[0]) & (fb.t < self.b.end.iloc[-1])].reset_index(drop=True)
        self.fastSlope = fast_slope(self.b, fb, int(P["fastEma"]), int(P["fastBars"]))
        self.dAtr = daily_atr(self.b, self.h, self.l, self.c)
        with np.errstate(invalid="ignore", divide="ignore"):
            common = (self.atrReg <= P["regMax"]) & (self.adxC >= P["adxMin"])
            okL = P["useL"] & ((self.sigL - self.stpL) / A + 0.1 >= P["minRisk"]) & common & \
                (self.fastSlope >= P["fastMin"]) & (self.poleL / self.dAtr >= P["poleDAtr"])
            okS = P["useS"] & ((self.stpS - self.sigS) / A + 0.1 >= P["minRisk"]) & common & \
                (-self.fastSlope >= P["fastMin"]) & (self.poleS / self.dAtr >= P["poleDAtr"])
        self.sigL = np.where(okL, self.sigL, np.nan)
        self.sigS = np.where(okS, self.sigS, np.nan)
