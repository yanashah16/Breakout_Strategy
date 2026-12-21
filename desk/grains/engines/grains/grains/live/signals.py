"""Entry tables for xeng: the ZS strategy families' entry rules on any timeframe, with entry settings.
Every family returns E = dict of arrays (i, exp, dir, typ, lvl, a0, a1, sd, opp); see xeng.py.
Signals use only finished bars; orders go live at the first minute after the signal bar."""
import sys; sys.path[:0] = ['.', 'strategies']
import numpy as np
import pandas as pd
from tvbars import atr as ta_atr, ema, sma

BASE = {"trendline": "ZC_60m_trendline", "multitouch": "ZS_60m_multitouch", "zoneline_retest": "ZS_15m_zoneline_retest",
        "zoneline_bounce": "ZS_30m_zoneline_bounce", "candle_dip": "ZS_15m_candle_dip"}


def daily_atr(bars, m1d):
    """ATR(14) of the previous finished trading day (20:00 -> 14:20) for every chart bar."""
    t = pd.to_datetime(bars["t"])
    dkey = (t + pd.Timedelta(hours=4)).dt.normalize().to_numpy()
    dday = (pd.to_datetime(m1d["t"]) + pd.Timedelta(hours=4)).dt.normalize().to_numpy()
    dA = ta_atr(*(m1d[k].to_numpy(float) for k in "hlc"), 14)
    pos = np.searchsorted(dday, dkey)
    ok = (pos < len(dday)) & (dday[np.minimum(pos, len(dday) - 1)] == dkey) & (pos >= 1)
    return np.where(ok, dA[np.maximum(pos - 1, 0)], np.nan)


def session_ok(bars, sess):
    t = pd.to_datetime(bars["t"]); m = (t.dt.hour * 60 + t.dt.minute).to_numpy()
    night = (m >= 1200) | (m < 525)
    return np.ones(len(m), bool) if sess == 0 else (night if sess == 1 else ~night)


def hot_entry(bars):
    """the entry candle (signal candle) or the one before has >= 1.5x the average volume of the 6 candles before it."""
    v = bars.v.to_numpy(float)
    avg6 = np.r_[np.full(6, np.nan), np.convolve(v, np.ones(6) / 6, "valid")[:-1]]
    with np.errstate(invalid="ignore"):
        h = v >= 1.5 * avg6
    return h | np.r_[False, h[:-1]]


def build(bars, dA, sd_, lvl=None, typ=0, wait=0, sd=None):
    """bars + per-bar side (+1/-1/0) -> E. lvl/typ for limit (1) / stop (2) orders valid `wait` bars."""
    n = len(bars)
    en = bars.m1_end.to_numpy(np.int64)
    A = ta_atr(*(bars[k].to_numpy(float) for k in "hlc"), 14)
    idx = np.flatnonzero((sd_ != 0) & (A > 0))
    idx = idx[idx < n - 1]
    d = sd_[idx].astype(np.int64)
    # next opposite signal (minute index), -1 = none
    opp = np.full(len(idx), -1, np.int64)
    nxtL = nxtS = -1
    for k in range(len(idx) - 1, -1, -1):
        opp[k] = nxtS if d[k] > 0 else nxtL
        if d[k] > 0:
            nxtL = en[idx[k]]
        else:
            nxtS = en[idx[k]]
    E = dict(i=en[idx], exp=en[np.minimum(idx + max(wait, 1), n - 1)], dir=d,
             typ=np.full(len(idx), typ, np.int64),
             lvl=(lvl[idx] if lvl is not None else np.zeros(len(idx))).astype(float),
             a0=A[idx].astype(float), a1=dA[idx].astype(float),
             sd=(sd[idx] if sd is not None else np.full(len(idx), -1.0)).astype(float), opp=opp,
             hot=hot_entry(bars)[idx].astype(np.int64))
    return {k: np.ascontiguousarray(v) for k, v in E.items()}


# ------------------------------------------------------------------ oscillator / breakout families (daily port, any TF)
def ta_rsi(c, n):
    from daily import ta_rsi as r
    return r(c, n)


def ta_adx(h, l, c, n=14):
    from daily import ta_adx as a
    return a(h, l, c, n)


def xover(a, b):
    a1 = np.r_[np.nan, a[:-1]]; b1 = np.r_[np.nan, b[:-1]]
    with np.errstate(invalid="ignore"):
        return (a > b) & (a1 <= b1)


def osc(bars, dA, p):
    o, h, l, c = (bars[k].to_numpy(float) for k in "ohlc")
    n = len(c); hlc3 = (h + l + c) / 3
    adx = ta_adx(h, l, c, 14)
    with np.errstate(invalid="ignore"):
        am = (adx < p.get("adxMax", 100)) | (p.get("adxMax", 100) >= 100)
        if p["kind"] == "rsi":
            r = ta_rsi(c, int(p["n"])); e = ema(c, int(p["ema"])); mid = np.full(n, float(p.get("mid", 50)))
            L = xover(r, mid) & (c > e) & am
            S = xover(mid, r) & (c < e) & am
        elif p["kind"] == "stoch":
            k_ = int(p["n"]); hh = pd.Series(h).rolling(k_).max().to_numpy(); ll = pd.Series(l).rolling(k_).min().to_numpy()
            k = sma(100 * (c - ll) / (hh - ll), int(p["sm"])); dK = sma(k, int(p["sm"])); k1 = np.r_[np.nan, k[:-1]]
            lo = float(p["os"])
            L = xover(k, dK) & (k1 < lo) & am & (c > hlc3)
            S = xover(dK, k) & (k1 > 100 - lo) & am & (c < hlc3)
        else:  # donchian breakout
            N = int(p["n"])
            hh = np.r_[np.nan, pd.Series(h).rolling(N).max().to_numpy()[:-1]]
            ll = np.r_[np.nan, pd.Series(l).rolling(N).min().to_numpy()[:-1]]
            e = ema(c, int(p["ema"])) if p["ema"] > 0 else np.where(np.isnan(c), np.nan, -np.inf)
            c1 = np.r_[np.nan, c[:-1]]; hh1 = np.r_[np.nan, hh[:-1]]; ll1 = np.r_[np.nan, ll[:-1]]
            L = (c > hh) & (c1 <= hh1) & (c > hlc3) & (c > e) & am
            S = (c < ll) & (c1 >= ll1) & (c < hlc3) & (c < (e if p["ema"] > 0 else np.inf)) & am
    ok = session_ok(bars, p.get("sess", 0)); ok[:60] = False
    sd_ = np.where(L & ok, 1, np.where(S & ok, -1, 0))
    return build(bars, dA, sd_)


# ------------------------------------------------------------------ pattern families (the zip ports' detectors)
def pattern(bars, dA, fam, p, m1=None):
    import importlib
    mod, cls = {"trendline": ("trendline", "Trendline"), "multitouch": ("multitouch", "Multitouch"),
                "zoneline_retest": ("zoneline", "Zoneline"), "zoneline_bounce": ("zoneline", "Zoneline")}[fam]
    C = getattr(importlib.import_module(mod), cls)
    q = {k: v for k, v in p.items() if k not in ("sess",)}
    q.update(useL=True, useS=True, tradeHours="")
    s = C(BASE[fam], bars, params=q)
    c = s.c
    sL = ~np.isnan(s.sigL); sS = ~np.isnan(s.sigS)
    # one trade per line (the template's anchor rule)
    usedL = usedS = -10
    keepL = np.zeros(len(c), bool); keepS = np.zeros(len(c), bool)
    for i in np.flatnonzero(sL | sS):
        if sL[i] and s.ancL[i] != usedL:
            keepL[i] = True; usedL = s.ancL[i]
        elif sS[i] and s.ancS[i] != usedS:
            keepS[i] = True; usedS = s.ancS[i]
    ok = session_ok(bars, p.get("sess", 0))
    sd_ = np.where(keepL & ok, 1, np.where(keepS & ok, -1, 0))
    with np.errstate(invalid="ignore"):
        sd = np.where(sd_ > 0, c - s.stpL, np.where(sd_ < 0, s.stpS - c, -1.0))
    return build(bars, dA, sd_, sd=np.nan_to_num(sd, nan=-1.0))


def candle_dip(bars, dA, p, m1d):
    from candle_dip import CandleDip
    q = {k: v for k, v in p.items() if k not in ("sess", "waitB", "offAtr")}
    s = CandleDip(BASE["candle_dip"], bars, params=q, daily=m1d)
    ok = session_ok(bars, p.get("sess", 0))
    sd_ = np.where(s.longSig & ok, 1, np.where(s.shortSig & ok, -1, 0))
    off = p.get("offAtr", 0.5) * s.atrv
    lvl = np.where(sd_ > 0, s.c - off, s.c + off)
    E = build(bars, s.dAtr, sd_, lvl=lvl, typ=1 if p.get("offAtr", 0.5) > 0 else 0, wait=int(p.get("waitB", 4)))
    return E


def entries(fam, bars, dA, p, m1d):
    if fam in ("rsi", "stoch", "donchian"):
        return osc(bars, dA, {**p, "kind": fam})
    if fam == "candle_dip":
        return candle_dip(bars, dA, p, m1d)
    return pattern(bars, dA, fam, p)
