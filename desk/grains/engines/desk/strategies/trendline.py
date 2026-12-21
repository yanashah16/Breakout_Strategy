"""Trendline break (ZS_10m_trendline, ZS_15m_trendline, ZC_60m_trendline): port of the Pine f_tline() and the
per-file filters (10m: relative volume; ZC 60m: trend EMA + ADX of completed higher-timeframe candles)."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from grain_tpl import GrainTemplate
from tvbars import sma


def f_tline(h, l, c, A, P):
    """LONG logic: falling line through the last two pivot highs of h, first close above it -> (lvl, stp, anc).
    Shorts call it with mirrored prices (-low, -high, -close). Own `var` state per call."""
    pvL = int(P["pvLeft"]); pvR = int(P["pvRight"]); minSpan = int(P["minSpan"]); maxSpan = int(P["maxSpan"])
    maxAge = int(P["maxAge"]); brk = P["breakAtr"]
    n = len(c)
    lvl = np.full(n, np.nan); stp = np.full(n, np.nan); anc = np.full(n, -1, dtype=np.int64)
    p1, p2, x1, x2, live = -1, -1, np.nan, np.nan, False
    for i in range(n):
        if i > pvL + pvR + 1:
            hp = h[i - pvR]
            piv = True
            for k in range(0, pvL + pvR + 1):
                if k != pvR and h[i - k] >= hp:
                    piv = False
                    break
            if piv:
                p1, x1 = p2, x2
                p2, x2 = i - pvR, hp
                live = p1 >= 0 and minSpan <= p2 - p1 <= maxSpan and x2 < x1      # na compare -> False
                if live:                     # no close above the line between the pivots or since
                    sl = (x2 - x1) / (p2 - p1)
                    a = i - p1 - 1
                    rng = range(a, 0, -1) if a >= 1 else range(a, 2)   # Pine 'for k = a to 1'
                    for k in rng:
                        if i - k != p2 and c[i - k] > x1 + sl * (i - k - p1):
                            live = False
                            break
            if live and i - p2 > maxAge:
                live = False
            if live and not np.isnan(A[i]):
                ln = x1 + (x2 - x1) / (p2 - p1) * (i - p1)
                if c[i] > ln + brk * A[i]:
                    lvl[i] = c[i]
                    stp[i] = l[p1:i + 1].min()
                    anc[i] = p1
                if c[i] > ln:                # any close above the line ends it
                    live = False
    return lvl, stp, anc


class _Rma:
    """The Pine `type Rma` + method feed()."""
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


def htf_candles(t_ms: np.ndarray, h, l, c, tf_chart_min: int, htf: int):
    """Per chart bar the list of higher-timeframe candles (h, l, c) COMPLETED on that bar, exactly as the Pine
    builds them: UTC clock buckets of htf minutes, a candle is pushed when the next bucket starts or when this
    bar's end reaches the bucket's end (so a candle ending with this bar is used at this bar's close)."""
    out = []
    cur, fin, hi, lw, cl = -1, -1, np.nan, np.nan, np.nan
    span = htf * 60000
    for i in range(len(c)):
        got = []
        bk = int(math.floor(t_ms[i] / span))
        if bk != cur:
            if cur >= 0 and fin != cur:
                got.append((hi, lw, cl)); fin = cur
            cur, hi, lw = bk, h[i], l[i]
        else:
            hi, lw = max(hi, h[i]), min(lw, l[i])
        cl = c[i]
        if t_ms[i] + tf_chart_min * 60000 >= (bk + 1) * span and fin != bk:
            got.append((hi, lw, cl)); fin = bk
        out.append(got)
    return out


class Trendline(GrainTemplate):
    def detect(self):
        P, A = self.P, self.atrv
        self.sigL, self.stpL, self.ancL = f_tline(self.h, self.l, self.c, A, P)
        sS, tS, self.ancS = f_tline(-self.l, -self.h, -self.c, A, P)
        self.sigS, self.stpS = -sS, -tS

    def _utc_ms(self):
        t = pd.to_datetime(self.b["t"]).dt.tz_localize("America/New_York", ambiguous=False, nonexistent="shift_forward")
        return (t.dt.tz_convert("UTC").dt.tz_localize(None) - pd.Timestamp(0)) // pd.Timedelta(milliseconds=1)

    def _trend(self, t_ms):
        P = self.P
        tfE, nE, slope = int(P["trendTf"]), int(P["trendEma"]), int(P["trendSlope"])
        cand = htf_candles(t_ms, self.h, self.l, self.c, self.tfMin, tfE)
        trN, trSum, trE, trend, hist = 0, 0.0, np.nan, 0, []
        out = np.zeros(self.n, dtype=np.int64)
        for i, got in enumerate(cand):
            for (_, _, c_) in got:
                trN += 1
                if trN < nE:
                    trSum += c_
                elif trN == nE:
                    trE = (trSum + c_) / nE
                else:
                    trE = 2.0 / (nE + 1) * c_ + (1 - 2.0 / (nE + 1)) * trE
                hist.append(trE)
                if len(hist) > slope + 1:
                    hist.pop(0)
                e0 = hist[0]
                if trN <= slope + nE:
                    trend = 0
                else:
                    trend = 1 if (c_ > trE and (slope == 0 or trE > e0)) else (-1 if (c_ < trE and (slope == 0 or trE < e0)) else 0)
            out[i] = trend
        return out

    def _htf_adx(self, t_ms):
        P = self.P
        n = int(P["hAdxLen"])
        cand = htf_candles(t_ms, self.h, self.l, self.c, self.tfMin, int(P["hAdxTf"]))
        aT, aP, aM, aX = _Rma(n), _Rma(n), _Rma(n), _Rma(n)
        ph = pl = pc = np.nan
        adx = np.nan
        out = np.full(self.n, np.nan)
        for i, got in enumerate(cand):
            for (h_, l_, c_) in got:
                if not np.isnan(pc):
                    up_ = h_ - ph
                    dn_ = pl - l_
                    t_ = aT.feed(max(h_ - l_, max(abs(h_ - pc), abs(l_ - pc))))
                    p_ = aP.feed(up_ if (up_ > dn_ and up_ > 0) else 0.0)
                    m_ = aM.feed(dn_ if (dn_ > up_ and dn_ > 0) else 0.0)
                    if not np.isnan(t_) and t_ > 0:
                        dp_ = 100 * p_ / t_
                        dm_ = 100 * m_ / t_
                        adx = 100 * aX.feed(abs(dp_ - dm_) / (1.0 if dp_ + dm_ == 0 else dp_ + dm_))
                ph, pl, pc = h_, l_, c_
            out[i] = adx
        return out

    def filters(self):
        P, A = self.P, self.atrv
        with np.errstate(invalid="ignore", divide="ignore"):
            okL = P["useL"] & ((self.sigL - self.stpL) / A + 0.1 >= P["minRisk"])
            okS = P["useS"] & ((self.stpS - self.sigS) / A + 0.1 >= P["minRisk"])
            if "volMin" in P:
                relVol = self.v / np.r_[np.nan, sma(self.v, int(P["volLen"]))[:-1]]
                okL = okL & (relVol >= P["volMin"]); okS = okS & (relVol >= P["volMin"])
            if "trendTf" in P or "hAdxTf" in P:
                t_ms = self._utc_ms().to_numpy()
            if "trendTf" in P:
                self.trend = self._trend(t_ms)
                okL = okL & (self.trend == 1); okS = okS & (self.trend == -1)
            if "hAdxTf" in P:
                self.htfAdx = adx = self._htf_adx(t_ms)
                okA = (adx >= P["hAdxMin"]) & ((P["hAdxMax"] == 0) | (adx <= P["hAdxMax"]))
                okL = okL & okA; okS = okS & okA
        self.sigL = np.where(okL, self.sigL, np.nan)
        self.sigS = np.where(okS, self.sigS, np.nan)
