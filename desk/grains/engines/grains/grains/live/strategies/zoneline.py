"""Zone line bounce / retest (ZS_30m_zoneline_bounce, ZS_60m_zoneline_bounce, ZS_15m_zoneline_retest):
port of the Pine f_zone() plus the per-file filters (ATR regime, min risk, higher-timeframe ADX).

Which signals trade is decided by the inputs the Pine file has: a file with the 'Retest' wiring is
recognised by its `sigS = nEr` line (retest: short = break of a rising zone + failed retest, long = mirrored);
otherwise bounce (long = bounce off a rising zone, short = mirrored). Override with params={'entryMode': ...}.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from grain_tpl import GrainTemplate, ZIP
from tvbars import sma


def f_zone(o, h, x, c, A, P):
    """Pine f_zone(o, h, x, c) -> (eb, sb, er, sr) arrays (NaN = na). One call site = one state."""
    pb = int(P["pivotBars"]); prom = P["promAtr"]; maxPiv = int(P["maxPiv"]); minTouch = int(P["minTouch"])
    minGap = int(P["minGap"]); tol = P["tolAtr"]; smin = P["slopeMin"]; smax = P["slopeMax"]
    needTrend = P["needTrend"]; apprBars = int(P["apprBars"]); apprMax = P["apprMax"]
    needLH = P["needLH"]; retestBars = int(P["retestBars"]); confirmB = int(P["confirmB"])
    n_ = len(c)
    eb = np.full(n_, np.nan); sb = np.full(n_, np.nan); er = np.full(n_, np.nan); sr = np.full(n_, np.nan)
    pB, pX, pA = [], [], []
    active, la, lx, ls, lastT = False, -1, np.nan, np.nan, 0
    ph1 = ph2 = np.nan
    state, tb, rbar, rhi, rlo = 0, 0, 0, np.nan, np.nan
    for i in range(n_):
        a_i = A[i]
        if not (i > 5 * pb + 3 and not np.isnan(a_i) and a_i > 0):
            continue
        ish = True
        for k in range(0, 2 * pb + 1):
            if k != pb and h[i - k] >= h[i - pb]:
                ish = False
                break
        if ish:
            ph2 = ph1
            ph1 = h[i - pb]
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
            if npv > 1 and state == 0:
                for u in range(1, npv):
                    a = pB[u]
                    if j - a > 500:
                        break
                    xa = pX[u]
                    for v in range(0, u):
                        b = pB[v]
                        if b - a < minGap:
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
                        if t < minTouch or not (t > bT or (t == bT and lt > bL)):
                            continue
                        # no close beyond the line since its 1st pivot (k = i-a .. 0 -> bars a .. i)
                        idx = np.arange(a, i + 1)
                        with np.errstate(invalid="ignore"):
                            bad = c[a:i + 1] < xa + m * (idx - a) - tol * A[a:i + 1]
                        if not bad.any():
                            bT, bA, bX, bM, bL = t, a, xa, m, lt
            if bT >= minTouch:
                active, la, lx, ls, lastT = True, bA, bX, bM, bL
        if la >= 0:
            ln = lx + ls * (i - la)
            z = tol * a_i
            if state == 1:                                   # broken: wait for the return to the zone
                if i - tb > retestBars or c[i] > ln + z:
                    state = 0
                elif h[i] >= ln - z:
                    state = 2; rbar = i; rhi = h[i]; rlo = x[i]
            elif state == 2:                                 # in the zone: a close below the retest bar's low
                if h[i] > rhi:
                    rhi = h[i]; rlo = x[i]
                if c[i] > ln + z or i - rbar > confirmB:
                    state = 0
                elif c[i] < rlo:
                    er[i] = c[i]; sr[i] = rhi; state = 0
            elif active:
                if c[i] < ln - z:
                    active = False
                    if not needLH or ph1 < ph2:              # na comparison -> False
                        state = 1; tb = i
                elif i > lastT + 3 and x[i] <= ln + z and c[i] > ln and c[i] > o[i]:
                    if (not needTrend or ph1 > ph2) and (apprMax <= 0 or c[i - apprBars] - x[i] <= apprMax * a_i):
                        eb[i] = c[i]; sb[i] = min(x[i], ln - z); lastT = i
    return eb, sb, er, sr


class _Rma:
    def __init__(self, n):
        self.n, self.cnt, self.sum, self.v = n, 0, 0.0, np.nan

    def feed(self, x):
        self.cnt += 1
        if self.cnt < self.n:
            self.sum += x
        elif self.cnt == self.n:
            self.v = (self.sum + x) / self.n
        else:
            self.v = (self.v * (self.n - 1) + x) / self.n
        return self.v


def htf_adx(t_ny: pd.Series, h, l, c, tfMin: int, htf: int, n: int) -> np.ndarray:
    """The Pine 'higher-timeframe candles' block: htf-minute candles on the UTC clock built from the chart
    bars, ADX of the last COMPLETED candle (a candle is complete on the bar whose end reaches the bucket end,
    else when the next bucket starts)."""
    tutc = pd.to_datetime(t_ny).dt.tz_localize("America/New_York").dt.tz_convert("UTC")
    ms =(tutc.dt.tz_localize(None).to_numpy().astype("datetime64[ms]").astype(np.int64))
    out = np.full(len(c), np.nan)
    adCur, adFin, adHi, adLw, adCl = -1, -1, np.nan, np.nan, np.nan
    adTr, adP, adM, adX = _Rma(n), _Rma(n), _Rma(n), _Rma(n)
    adPh = adPl = adPc = np.nan
    htf_ = np.nan
    W = htf * 60000
    for i in range(len(c)):
        fin = []
        bk = ms[i] // W
        if bk != adCur:
            if adCur >= 0 and adFin != adCur:
                fin.append((adHi, adLw, adCl)); adFin = adCur
            adCur = bk; adHi = h[i]; adLw = l[i]
        else:
            adHi = max(adHi, h[i]); adLw = min(adLw, l[i])
        adCl = c[i]
        if ms[i] + tfMin * 60000 >= (bk + 1) * W and adFin != bk:
            fin.append((adHi, adLw, adCl)); adFin = bk
        for h_, l_, c_ in fin:
            if not np.isnan(adPc):
                up_ = h_ - adPh; dn_ = adPl - l_
                t_ = adTr.feed(max(h_ - l_, max(abs(h_ - adPc), abs(l_ - adPc))))
                p_ = adP.feed(up_ if (up_ > dn_ and up_ > 0) else 0.0)
                m_ = adM.feed(dn_ if (dn_ > up_ and dn_ > 0) else 0.0)
                if not np.isnan(t_) and t_ > 0:
                    dp_ = 100 * p_ / t_; dm_ = 100 * m_ / t_
                    s_ = dp_ + dm_
                    htf_ = 100 * adX.feed(abs(dp_ - dm_) / (1.0 if s_ == 0 else s_))
            adPh, adPl, adPc = h_, l_, c_
        out[i] = htf_
    return out


class Zoneline(GrainTemplate):
    def detect(self):
        P, A = self.P, self.atrv
        if "entryMode" not in P:
            src = (ZIP / f"{self.name}.pine").read_text(encoding="utf-8")
            P["entryMode"] = "retest" if "sigS = nEr" in src else "bounce"
        nEb, nSb, nEr, nSr = f_zone(self.o, self.h, self.l, self.c, A, P)
        fEb, fSb, fEr, fSr = f_zone(-self.o, -self.l, -self.h, -self.c, A, P)
        if P["entryMode"] == "retest":
            self.sigL, self.stpL, self.sigS, self.stpS = -fEr, -fSr, nEr, nSr
        else:
            self.sigL, self.stpL, self.sigS, self.stpS = nEb, nSb, -fEb, -fSb

    def filters(self):
        P, A = self.P, self.atrv
        rL = (self.sigL - self.stpL) / A
        rS = (self.stpS - self.sigS) / A
        with np.errstate(invalid="ignore", divide="ignore"):
            okL = P["useL"] & (rL >= P["riskMin"]) & (rL <= P["riskMax"])
            okS = P["useS"] & (rS >= P["riskMin"]) & (rS <= P["riskMax"])
            if "regBars" in P:                                  # atrReg = atrv / ta.sma(atrv, regBars)
                reg = A / sma(A, int(P["regBars"]))
                okL &= reg >= P["regMin"]; okS &= reg >= P["regMin"]
            if "minRisk" in P:
                okL &= rL + 0.1 >= P["minRisk"]; okS &= rS + 0.1 >= P["minRisk"]
            if "hAdxTf" in P:
                self.htfAdx = htf_adx(self.b["t"], self.h, self.l, self.c, self.tfMin, int(P["hAdxTf"]), int(P["hAdxLen"]))
                ad = (self.htfAdx >= P["hAdxMin"]) & ((P["hAdxMax"] == 0) | (self.htfAdx <= P["hAdxMax"]))
                okL &= ad; okS &= ad
        self.sigL = np.where(okL, self.sigL, np.nan)
        self.sigS = np.where(okS, self.sigS, np.nan)
