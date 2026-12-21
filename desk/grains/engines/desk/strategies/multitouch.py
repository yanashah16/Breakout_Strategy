"""Multi-touch line break (ZS_15m_multitouch, ZS_30m_multitouch, ZS_60m_multitouch): port of the Pine f_multi()."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from grain_tpl import GrainTemplate
from tvbars import sma, NY

NAN = float("nan")


class Rma:
    """The Pine `type Rma` + `method feed`: SMA seed over the first n values, then Wilder."""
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


def utc_ms(t) -> np.ndarray:
    """Pine `time` (bar open, ms since epoch UTC) from the New York tz-naive bar times."""
    tu = pd.Series(pd.to_datetime(t)).dt.tz_localize(NY, ambiguous=True, nonexistent="shift_forward").dt.tz_convert("UTC")
    return tu.dt.tz_localize(None).to_numpy().astype("datetime64[ms]").astype("int64")


def htf_adx(tms, h, l, c, tf: int, htf: int, n: int) -> np.ndarray:
    """Port of the Pine 'higher-timeframe candles, built from the chart bars on the UTC clock' ADX block
    (ZS_60m_multitouch): value per chart bar = ADX of the last COMPLETED htf candle (a candle that ends with
    this chart bar counts as completed on it)."""
    N = len(c)
    out = np.full(N, np.nan)
    adCur, adFin, adHi, adLw, adCl = -1, -1, NAN, NAN, NAN
    adTr, adP, adM, adX = Rma(n), Rma(n), Rma(n), Rma(n)
    adPh = adPl = adPc = NAN
    hta = NAN
    for i in range(N):
        cand = []
        adBk = int(math.floor(tms[i] / (htf * 60000)))
        if adBk != adCur:
            if adCur >= 0 and adFin != adCur:
                cand.append((adHi, adLw, adCl)); adFin = adCur
            adCur = adBk; adHi = h[i]; adLw = l[i]
        else:
            adHi = max(adHi, h[i]); adLw = min(adLw, l[i])
        adCl = c[i]
        if tms[i] + tf * 60000 >= (adBk + 1) * htf * 60000 and adFin != adBk:
            cand.append((adHi, adLw, adCl)); adFin = adBk
        for h_, l_, c_ in cand:
            if not math.isnan(adPc):
                up_ = h_ - adPh; dn_ = adPl - l_
                t_ = adTr.feed(max(h_ - l_, max(abs(h_ - adPc), abs(l_ - adPc))))
                p_ = adP.feed(up_ if (up_ > dn_ and up_ > 0) else 0.0)
                m_ = adM.feed(dn_ if (dn_ > up_ and dn_ > 0) else 0.0)
                if not math.isnan(t_) and t_ > 0:
                    dp_ = 100 * p_ / t_; dm_ = 100 * m_ / t_
                    hta = 100 * adX.feed(abs(dp_ - dm_) / (1.0 if dp_ + dm_ == 0 else dp_ + dm_))
            adPh, adPl, adPc = h_, l_, c_
        out[i] = hta
    return out


def f_multi(h, x, c, A, P):
    """Rising support through pivot lows of x; a close below it -> (lvl, stp). Mirrored inputs give longs."""
    pb = int(P["pivotBars"]); prom = P["promAtr"]; maxPiv = int(P["maxPiv"]); minTouch = int(P["minTouch"])
    minGap = int(P["minGap"]); tol = P["tolAtr"]; smin = P["slopeMin"]; smax = P["slopeMax"]
    minSpan = int(P["minSpan"]); brk = P["breakAtr"]
    n = len(c)
    lvl = np.full(n, np.nan); stp = np.full(n, np.nan)
    pB, pX, pA = [], [], []
    active, la, lx, ls, hiT = False, -1, np.nan, np.nan, np.nan
    for i in range(n):
        hiT = h[i] if np.isnan(hiT) else max(hiT, h[i])
        a_i = A[i]
        if i > 5 * pb + 3 and not np.isnan(a_i) and a_i > 0:
            piv = True
            for k in range(0, 2 * pb + 1):
                if k != pb and x[i - k] <= x[i - pb]:
                    piv = False
                    break
            if piv and prom > 0:
                m1 = h[i - pb - 1]
                for k in range(pb + 1, 4 * pb + 1):
                    m1 = max(m1, h[i - k])
                m2 = h[i]
                for k in range(0, pb + 1):
                    m2 = max(m2, h[i - k])
                if min(m1, m2) - x[i - pb] < prom * A[i - pb]:
                    piv = False
            if piv:
                pB.insert(0, i - pb); pX.insert(0, x[i - pb]); pA.insert(0, A[i - pb])
                if len(pB) > maxPiv:
                    pB.pop(); pX.pop(); pA.pop()
                npv = len(pB); j = i - pb
                bT, bA, bX, bM, bL = 0, -1, np.nan, np.nan, 0
                if npv > 1:
                    for u in range(1, npv):
                        a = pB[u]
                        if j - a > 400:
                            break
                        xa = pX[u]
                        for v in range(0, u):
                            b = pB[v]
                            if b - a < minSpan:
                                continue
                            m = (pX[v] - xa) / (b - a)
                            sa = m / A[i - pb]
                            if sa < smin or sa > smax:
                                continue
                            t = 0; lc = -1_000_000_000
                            for w in range(u, -1, -1):
                                p = pB[w]
                                if abs(pX[w] - (xa + m * (p - a))) <= tol * pA[w] and p - lc >= minGap:
                                    t += 1; lc = p
                            lt = max(lc, a)
                            if t < minTouch or not (t > bT or (t == bT and b > bL)):
                                continue
                            ok = True
                            for k in range(i - a, -1, -1):
                                if c[i - k] < xa + m * (i - k - a) - tol * A[i - k]:
                                    ok = False
                                    break
                            if ok:
                                bT, bA, bX, bM, bL = t, a, xa, m, lt
                if bT >= minTouch:
                    active, la, lx, ls = True, bA, bX, bM
                    hiT = h[i]
                    for k in range(i - bL, -1, -1):
                        hiT = max(hiT, h[i - k])
            if active and c[i] < lx + ls * (i - la) - brk * a_i:
                active = False
                lvl[i] = c[i]
                stp[i] = hiT
    return lvl, stp


class Multitouch(GrainTemplate):
    def detect(self):
        P, A = self.P, self.atrv
        self.sigS, self.stpS = f_multi(self.h, self.l, self.c, A, P)
        sL, tL = f_multi(-self.l, -self.h, -self.c, A, P)
        self.sigL, self.stpL = -sL, -tL

    def filters(self):
        """Input-driven: 30m = volume filter (volMin), 15m = none (entry hours via the template),
        60m = higher-TF ADX (hAdxTf / hAdxLen / hAdxMin / hAdxMax)."""
        P, A = self.P, self.atrv
        extra = np.ones(self.n, bool)
        with np.errstate(invalid="ignore", divide="ignore"):
            if "volMin" in P:          # relVol = volume / ta.sma(volume, volLen)[1]
                relVol = self.v / np.r_[np.nan, sma(self.v, int(P.get("volLen", 20)))[:-1]]
                extra &= relVol >= P["volMin"]
            if "hAdxTf" in P:          # htfAdx >= hAdxMin and (hAdxMax == 0 or htfAdx <= hAdxMax)
                self.htfAdx = htf_adx(utc_ms(self.b["t"]), self.h, self.l, self.c, self.tfMin,
                                      int(P["hAdxTf"]), int(P.get("hAdxLen", 14)))
                extra &= (self.htfAdx >= P["hAdxMin"]) & ((P.get("hAdxMax", 0.0) == 0) | (self.htfAdx <= P.get("hAdxMax", 0.0)))
            rL = (self.sigL - self.stpL) / A
            rS = (self.stpS - self.sigS) / A
            okL = P["useL"] & (rL >= P["riskMin"]) & (rL <= P["riskMax"]) & (rL + 0.1 >= P["minRisk"]) & extra
            okS = P["useS"] & (rS >= P["riskMin"]) & (rS <= P["riskMax"]) & (rS + 0.1 >= P["minRisk"]) & extra
        self.sigL = np.where(okL, self.sigL, np.nan)
        self.sigS = np.where(okS, self.sigS, np.nan)
