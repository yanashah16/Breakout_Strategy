"""Entry tables for xeng3: the ZS families (signals.py) + new ones, any timeframe, with common filters.
Signals use finished bars only; orders go live at the first minute after the signal bar.

Common filters (entry settings): rsiF  0 off / 1 trend (long RSI14 > 50, short < 50) / 2 counter (long < 50, short > 50)
/ 3 not stretched (long < 70, short > 30) / 4 pullback (long < 40, short > 60);  ivr (volatility rank proxy: 20-day
historical volatility ranked over 252 days, 0-100, as IV rank; no options IV data for grains) 0 off / 1 < 30 /
2 30-70 / 3 > 70 / 4 < 50 / 5 > 50;  wb (weekly open bias) 0 off / 1 with it / 2 against it.

New families: wopen (weekly-open bias breakout, the user's Pine), orb (opening range of a session), pdhl (previous day
high / low break or fade), ibnr (inside bar / narrow range bracket), emax (EMA cross), stflip (Supertrend flip),
bbmr (Bollinger + short RSI mean reversion), squeeze (BB inside Keltner, release), drive (session opening drive).
"""
import sys; sys.path[:0] = ['.', 'strategies']
import numpy as np
import pandas as pd
from tvbars import atr as ta_atr, ema, sma, rma
import signals as S1


class TFData:
    """per timeframe: bars + the series every family / filter needs."""
    def __init__(self, bars, D):
        self.b = bars; self.D = D
        self.o, self.h, self.l, self.c, self.v = (bars[k].to_numpy(float) for k in "ohlcv")
        self.n = len(self.c)
        self.en = bars.m1_end.to_numpy(np.int64)
        self.A = ta_atr(self.h, self.l, self.c, 14)
        self.dA = S1.daily_atr(bars, D)
        self.rsi = S1.ta_rsi(self.c, 14)
        t = pd.to_datetime(bars["t"]); self.t = t
        self.mod = (t.dt.hour * 60 + t.dt.minute).to_numpy()
        self.night = (self.mod >= 1200) | (self.mod < 525)
        tday = (t + pd.Timedelta(hours=4)).dt.normalize()
        self.tday = tday.to_numpy()
        wk = (tday - pd.to_timedelta(tday.dt.weekday, unit="D")).to_numpy()
        self.wk = wk
        first = np.r_[True, wk[1:] != wk[:-1]]
        wo = np.where(first, self.o, np.nan); wo = pd.Series(wo).ffill().to_numpy()
        self.wkOpen = wo
        # previous week's open
        wid = np.cumsum(first) - 1; opens = self.o[first]
        self.wkOpenPrev = np.where(wid >= 1, opens[np.maximum(wid - 1, 0)], np.nan)
        # volatility rank proxy (daily): HV20 ranked over 252 sessions, previous finished day
        dc = D.c.to_numpy(float)
        # v2: the daily return on the REAL price (change of the back-adjusted close / previous real close), as Pine
        rc = D["c_raw"].to_numpy(float) if "c_raw" in D else dc
        r = np.r_[np.nan, np.diff(dc) / np.abs(rc[:-1])]
        hv = pd.Series(r).rolling(20).std().to_numpy() * np.sqrt(252)
        lo = pd.Series(hv).rolling(252, min_periods=120).min().to_numpy(); hi = pd.Series(hv).rolling(252, min_periods=120).max().to_numpy()
        with np.errstate(invalid="ignore", divide="ignore"):
            rank = 100 * (hv - lo) / (hi - lo)
        self.ivr = self.daily_map(rank)
        self.hot = S1.hot_entry(bars)
        # session: first bar of each session, last bar of each trading day
        sess_change = np.r_[True, self.night[1:] != self.night[:-1]]
        self.sess_first = sess_change
        self.day_last = np.r_[self.tday[1:] != self.tday[:-1], True]

    def daily_map(self, arr):
        dkey = self.tday
        dday = (pd.to_datetime(self.D["t"]) + pd.Timedelta(hours=4)).dt.normalize().to_numpy()
        pos = np.searchsorted(dday, dkey)
        ok = (pos < len(dday)) & (dday[np.minimum(pos, len(dday) - 1)] == dkey) & (pos >= 1)
        return np.where(ok, arr[np.maximum(pos - 1, 0)], np.nan)


def side_ok(T, p):
    """allowed long / short per bar from the common filters."""
    okL = np.ones(T.n, bool); okS = np.ones(T.n, bool)
    with np.errstate(invalid="ignore"):
        r = T.rsi; f = int(p.get("rsiF", 0))
        if f == 1:
            okL &= r > 50; okS &= r < 50
        elif f == 2:
            okL &= r < 50; okS &= r > 50
        elif f == 3:
            okL &= r < 70; okS &= r > 30
        elif f == 4:
            okL &= r < 40; okS &= r > 60
        v = T.ivr; g = int(p.get("ivr", 0))
        m = {0: np.ones(T.n, bool), 1: v < 30, 2: (v >= 30) & (v <= 70), 3: v > 70, 4: v < 50, 5: v >= 50}[g]
        okL &= m; okS &= m
        w = int(p.get("wb", 0))
        if w:
            b = np.sign(T.c - T.wkOpen)
            okL &= (b > 0) if w == 1 else (b < 0)
            okS &= (b < 0) if w == 1 else (b > 0)
    sess = int(p.get("sess", 0))
    if sess:
        s = T.night if sess == 1 else ~T.night
        okL &= s; okS &= s
    okL[:60] = False; okS[:60] = False
    return okL, okS


def build(T, sig, typ=0, lvl=None, lvl2=None, wait=1, sd=None, exp_bar=None):
    """sig: per bar +1 / -1 (directional) or 2 (bracket); levels per bar; wait in bars or exp_bar per bar."""
    n = T.n
    idx = np.flatnonzero((sig != 0) & (T.A > 0))
    idx = idx[idx < n - 1]
    d = np.where(sig[idx] == 2, 0, sig[idx]).astype(np.int64)
    opp = np.full(len(idx), -1, np.int64)
    nxtL = nxtS = -1
    for k in range(len(idx) - 1, -1, -1):
        opp[k] = nxtS if d[k] > 0 else (nxtL if d[k] < 0 else -1)
        if d[k] > 0:
            nxtL = T.en[idx[k]]
        elif d[k] < 0:
            nxtS = T.en[idx[k]]
    eb = np.minimum(idx + max(int(wait), 1), n - 1) if exp_bar is None else np.minimum(exp_bar[idx], n - 1)
    ty = np.full(len(idx), typ, np.int64) if np.isscalar(typ) else typ[idx].astype(np.int64)
    z = np.zeros(len(idx))
    E = dict(i=T.en[idx], exp=T.en[eb], dir=d, typ=ty,
             lvl=(lvl[idx] if lvl is not None else z).astype(float), lvl2=(lvl2[idx] if lvl2 is not None else z).astype(float),
             a0=T.A[idx].astype(float), a1=T.dA[idx].astype(float),
             sd=(np.nan_to_num(sd[idx], nan=-1.0) if sd is not None else np.full(len(idx), -1.0)).astype(float),
             opp=opp, hot=T.hot[idx].astype(np.int64))
    return {k: np.ascontiguousarray(v) for k, v in E.items()}


def directional(T, L, S, p, **kw):
    okL, okS = side_ok(T, p)
    sig = np.where(L & okL, 1, np.where(S & okS, -1, 0))
    return build(T, sig, **kw)


def bracket(T, at, hiL, loS, p, kind=3, **kw):
    """two-sided orders at bars `at`: bracket where both sides pass the filters, else the one allowed side."""
    okL, okS = side_ok(T, p)
    bL = at & okL; bS = at & okS
    sig = np.where(bL & bS, 2, np.where(bL, 1, np.where(bS, -1, 0)))
    if kind == 3:        # stop entries: long at the high, short at the low
        typ = np.where(sig == 2, 3, 2)
        lvl = np.where(sig == -1, loS, hiL); lvl2 = loS
    else:                # limit fades: short at the high, long at the low
        typ = np.where(sig == 2, 4, 1)
        lvl = np.where(sig == 1, loS, hiL); lvl2 = loS
    return build(T, sig, typ=typ, lvl=lvl, lvl2=lvl2, **kw)


# ------------------------------------------------------------------ families
def f_wopen(T, p):
    N = int(p["N"]); V = int(p["V"])
    wk = T.wkOpen if int(p.get("ref", 0)) == 0 else T.wkOpenPrev
    with np.errstate(invalid="ignore"):
        bias = np.sign(T.c - wk)
    bias = np.nan_to_num(bias)
    hiN = pd.Series(T.h).rolling(N).max().to_numpy(); loN = pd.Series(T.l).rolling(N).min().to_numpy()
    chg = np.r_[True, bias[1:] != bias[:-1]]
    run = np.cumsum(chg); start = np.flatnonzero(chg)[run - 1]
    place = (bias != 0) & (((np.arange(T.n) - start) % V) == 0) & ~np.isnan(hiN)
    nxt = np.r_[np.flatnonzero(chg)[1:], T.n]                   # bias flips cancel the order
    nextchg = nxt[run - 1]
    expb = np.minimum(np.arange(T.n) + V, nextchg)
    okL, okS = side_ok(T, p)
    sig = np.where(place & (bias > 0) & okL, 1, np.where(place & (bias < 0) & okS, -1, 0))
    lvl = np.where(sig > 0, hiN, loN)
    return build(T, sig, typ=2, lvl=lvl, exp_bar=expb)


def f_orb(T, p):
    s = int(p.get("orbSess", 0))                  # 0 both, 1 night, 2 day
    at = T.sess_first.copy()
    if s == 1:
        at &= T.night
    elif s == 2:
        at &= ~T.night
    buf = p.get("buf", 0.0) * T.A
    hi = T.h + buf; lo = T.l - buf
    return bracket(T, at, hi, lo, {**p, "sess": 0}, kind=3, wait=int(p["W"]), sd=hi - lo)


def f_pdhl(T, p):
    dh = pd.Series(T.h).groupby(T.tday).transform("cummax").to_numpy()
    dl = pd.Series(T.l).groupby(T.tday).transform("cummin").to_numpy()
    at = T.day_last.copy()
    buf = p.get("buf", 0.0) * T.dA
    hi = dh + buf; lo = dl - buf
    # valid through the next trading day: up to the next day's last bar
    nxt_last = np.r_[np.flatnonzero(T.day_last), T.n - 1]
    pos = np.searchsorted(np.flatnonzero(T.day_last), np.arange(T.n), side="right")
    expb = nxt_last[np.minimum(pos, len(nxt_last) - 1)]
    return bracket(T, at, hi, lo, p, kind=3 if p["mode"] == 0 else 4, exp_bar=expb, sd=None)


def f_ibnr(T, p):
    rg = T.h - T.l
    if p["kind"] == 0:
        at = np.r_[False, (T.h[1:] < T.h[:-1]) & (T.l[1:] > T.l[:-1])]
    else:
        N = int(p["kind"])
        at = rg <= pd.Series(rg).rolling(N).min().to_numpy()
    buf = p.get("buf", 0.0) * T.A
    return bracket(T, at, T.h + buf, T.l - buf, p, kind=3, wait=int(p["W"]), sd=rg + 2 * buf)


def f_emax(T, p):
    f = ema(T.c, int(p["fast"])); s = ema(T.c, int(p["slow"]))
    L = S1.xover(f, s); S_ = S1.xover(s, f)
    return directional(T, L, S_, p)


def supertrend(h, l, c, n, mult):
    a = ta_atr(h, l, c, n); hl2 = (h + l) / 2
    up = hl2 - mult * a; dn = hl2 + mult * a
    N = len(c); d = np.ones(N); fu = up.copy(); fd = dn.copy()
    for i in range(1, N):
        if np.isnan(a[i]):
            continue
        fu[i] = max(up[i], fu[i - 1]) if c[i - 1] > fu[i - 1] else up[i]
        fd[i] = min(dn[i], fd[i - 1]) if c[i - 1] < fd[i - 1] else dn[i]
        d[i] = 1 if c[i] > fd[i - 1] else (-1 if c[i] < fu[i - 1] else d[i - 1])
    return d


def f_stflip(T, p):
    d = supertrend(T.h, T.l, T.c, int(p["n"]), float(p["mult"]))
    d1 = np.r_[d[0], d[:-1]]
    return directional(T, (d > 0) & (d1 < 0), (d < 0) & (d1 > 0), p)


def f_bbmr(T, p):
    n = int(p["n"]); k = float(p["k"])
    m = sma(T.c, n); sdv = pd.Series(T.c).rolling(n).std(ddof=0).to_numpy()
    r = S1.ta_rsi(T.c, int(p["rN"])); lv = float(p["lv"])
    tr = int(p["tr"])
    with np.errstate(invalid="ignore"):
        e = ema(T.c, tr) if tr > 0 else None
        L = (T.c < m - k * sdv) & (r < lv) & ((T.c > e) if tr > 0 else True)
        S_ = (T.c > m + k * sdv) & (r > 100 - lv) & ((T.c < e) if tr > 0 else True)
    L &= ~np.r_[False, L[:-1]]; S_ &= ~np.r_[False, S_[:-1]]
    return directional(T, L, S_, p)


def f_squeeze(T, p):
    n = 20; m = sma(T.c, n); sdv = pd.Series(T.c).rolling(n).std(ddof=0).to_numpy()
    kc = ema(T.c, n); ka = ta_atr(T.h, T.l, T.c, n) * float(p["kk"])
    with np.errstate(invalid="ignore"):
        sq = (m + 2 * sdv < kc + ka) & (m - 2 * sdv > kc - ka)
    run = pd.Series(sq.astype(int)).groupby((~sq).cumsum()).cumsum().to_numpy()
    prev_run = np.r_[0, run[:-1]]
    rel = (~sq) & (prev_run >= int(p["mb"]))
    with np.errstate(invalid="ignore"):
        L = rel & (T.c > m + 2 * sdv * float(p.get("bk", 0.0))) & (T.c > m)
        S_ = rel & (T.c < m - 2 * sdv * float(p.get("bk", 0.0))) & (T.c < m)
    return directional(T, L, S_, p)


def f_drive(T, p):
    k = int(p["k"]); thr = float(p["thr"])
    sid = np.cumsum(T.sess_first)
    pos_in = pd.Series(np.ones(T.n)).groupby(sid).cumsum().to_numpy() - 1      # bar number inside the session
    sopen = pd.Series(T.o).groupby(sid).transform("first").to_numpy()
    s = int(p.get("dSess", 0))
    at = pos_in == k
    if s == 1:
        at &= T.night
    elif s == 2:
        at &= ~T.night
    with np.errstate(invalid="ignore"):
        mv = (T.c - sopen) / T.dA
    dirn = 1 if int(p.get("mode", 0)) == 0 else -1               # 0 follow the drive, 1 fade it
    L = at & (dirn * mv > thr); S_ = at & (dirn * mv < -thr)
    return directional(T, L, S_, p)


def f_old(T, fam, p, m1d):
    """ZS families via signals.py, then the common filters on top."""
    E = S1.entries(fam, T.b, T.dA, {k: v for k, v in p.items() if k not in ("rsiF", "ivr", "wb")}, m1d)
    okL, okS = side_ok(T, {**p, "sess": 0})
    bar = np.searchsorted(T.en, E["i"])
    keep = np.where(E["dir"] > 0, okL[bar], okS[bar])
    out = {k: np.ascontiguousarray(v[keep]) for k, v in E.items()}
    out["lvl2"] = np.zeros(int(keep.sum())); out["hot"] = T.hot[bar[keep]].astype(np.int64)
    # the next opposite signal among the kept ones
    d = out["dir"]; opp = np.full(len(d), -1, np.int64); nl = ns = -1
    for k in range(len(d) - 1, -1, -1):
        opp[k] = ns if d[k] > 0 else nl
        if d[k] > 0:
            nl = out["i"][k]
        else:
            ns = out["i"][k]
    out["opp"] = opp
    return out


NEW = {"wopen": f_wopen, "orb": f_orb, "pdhl": f_pdhl, "ibnr": f_ibnr, "emax": f_emax, "stflip": f_stflip,
       "bbmr": f_bbmr, "squeeze": f_squeeze, "drive": f_drive}


def entries(fam, T, p, m1d):
    if fam in NEW:
        return NEW[fam](T, p)
    return f_old(T, fam, p, m1d)
