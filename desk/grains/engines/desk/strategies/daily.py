"""ZS daily swing (grains/ZS_daily_swing.pine; research grains/zs_daily.py): 1 RSI21 x 50, 2 Stoch(5,3) cross, 3 Donchian 10.
Line-by-line port of the Pine on daily bars (20:00 -> 14:20 New York); orders fill at the next session's open."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from vbook import VBook, Bar, NAN
from tvbars import rma, atr as ta_atr, ema, sma

SETS = {1: dict(risk=1550, slA=1.0, tpA=6.0, trA=6.0, beA=1.0, hold=10, flip=True, bmult=1),
        2: dict(risk=1670, slA=1.0, tpA=2.0, trA=4.0, beA=1.0, hold=5, flip=False, bmult=1),
        3: dict(risk=362, slA=6.0, tpA=4.0, trA=6.0, beA=0.0, hold=10, flip=False, bmult=3)}
NAMES = {1: "ZS_1D_rsi21", 2: "ZS_1D_stoch", 3: "ZS_1D_donchian"}


def ta_rsi(c, n):
    d = np.diff(c, prepend=np.nan)
    up = rma(np.where(np.isnan(d), np.nan, np.maximum(d, 0)), n)
    dn = rma(np.where(np.isnan(d), np.nan, np.maximum(-d, 0)), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.where(dn == 0, 100.0, np.where(up == 0, 0.0, 100 - 100 / (1 + up / dn)))
    return np.where(np.isnan(up) | np.isnan(dn), np.nan, r)


def ta_adx(h, l, c, n=14):
    up = np.diff(h, prepend=np.nan); dn = -np.diff(l, prepend=np.nan)
    pdm = np.where((up > dn) & (up > 0), up, 0.0); mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pdm[0] = mdm[0] = np.nan
    trr = ta_atr(h, l, c, n)
    with np.errstate(divide="ignore", invalid="ignore"):
        p = 100 * rma(pdm, n) / trr; m = 100 * rma(mdm, n) / trr
        s = p + m
        return rma(100 * np.abs(p - m) / np.where(s == 0, 1, s), n)


def cross_over(a, b):
    return (a > b) & (np.r_[np.nan, a[:-1]] <= np.r_[np.nan, b[:-1]])


class Daily:
    def __init__(self, name, bars: pd.DataFrame, tick=0.25, pv=50.0, params=None):
        self.s = int((params or {}).get("which", {v: k for k, v in NAMES.items()}.get(name, 1)))
        self.P = {**SETS[self.s], **(params or {})}
        self.name = NAMES[self.s]
        self.b = bars.reset_index(drop=True); self.tick, self.pv = tick, pv
        o, h, l, c, v = (self.b[k].to_numpy(float) for k in "ohlcv")
        self.o, self.h, self.l, self.c, self.v = o, h, l, c, v
        self.tms = pd.to_datetime(self.b["t"]).to_numpy(); self.n = len(c)
        self.atr = ta_atr(h, l, c, 14); adx = ta_adx(h, l, c, 14)
        hlc3 = (h + l + c) / 3
        with np.errstate(invalid="ignore"):
            if self.s == 1:
                r = ta_rsi(c, 21); e5 = ema(c, 5)
                self.L = cross_over(r, np.full(self.n, 50.0)) & (c > e5) & (adx < 27.5)
                self.S = cross_over(np.full(self.n, 50.0), r) & (c < e5) & (adx < 27.5)
            elif self.s == 2:
                hh = pd.Series(h).rolling(5).max().to_numpy(); ll = pd.Series(l).rolling(5).min().to_numpy()
                k = sma(100 * (c - ll) / (hh - ll), 3); dK = sma(k, 3); k1 = np.r_[np.nan, k[:-1]]
                self.L = cross_over(k, dK) & (k1 < 30) & (adx < 22.5) & (c > hlc3)
                self.S = cross_over(dK, k) & (k1 > 70) & (adx < 22.5) & (c < hlc3)
            else:
                hh = np.r_[np.nan, pd.Series(h).rolling(10).max().to_numpy()[:-1]]
                ll = np.r_[np.nan, pd.Series(l).rolling(10).min().to_numpy()[:-1]]
                e20 = ema(c, 20); c1 = np.r_[np.nan, c[:-1]]; hh1 = np.r_[np.nan, hh[:-1]]; ll1 = np.r_[np.nan, ll[:-1]]
                self.L = (c > hh) & (c1 <= hh1) & (c > hlc3) & (c > e20)
                self.S = (c < ll) & (c1 >= ll1) & (c < hlc3) & (c < e20)
            vs = np.r_[np.nan, sma(v, 10)[:-1]]
            self.hot = v >= 1.5 * vs
        self.bk = VBook(self.name, poc=False, fee=2.5, slip_ticks=1, pyr=2, tick=tick, pv=pv)   # Pine pyramiding=2: the volume add-on
        self.trades = []
        self.dir = 0; self.a = self.dist = self.stp = self.best = self.e0 = NAN; self.u = 0; self.eBar = None; self.added = True

    def run(self, upto=None):
        for i in range(self.n if upto is None else upto):
            self.step(i)
        return self

    def step(self, i):
        P, bk = self.P, self.bk
        n0 = bk.n_closed()
        bk.process(Bar(i, self.tms[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i]))
        for ct in bk.closed[n0:]:
            self.trades.append(dict(dir=1 if ct.size > 0 else -1, entry_t=self.tms[ct.ebar], exit_t=self.tms[ct.xbar], qty=abs(ct.size),
                                    usd=ct.size * (ct.xp - ct.ep) * self.pv - 2 * abs(ct.size) * bk.fee, why=ct.why))
        pos = bk.pos(); L, S, hot = bool(self.L[i]), bool(self.S[i]), bool(self.hot[i])
        if pos == 0 and self.dir != 0 and self.eBar is not None and i >= self.eBar:
            self.dir = 0
        exitNow = False
        if pos != 0 and self.dir != 0:
            d = self.dir
            if np.isnan(self.e0):
                self.e0 = bk.first_px(); self.stp = self.e0 - d * self.dist; self.best = self.e0
            self.best = max(self.best, self.h[i]) if d > 0 else min(self.best, self.l[i])
            if P["trA"] > 0:
                ns = self.best - d * P["trA"] * self.a
                if d * (ns - self.stp) > 0:
                    self.stp = ns
            if P["beA"] > 0 and d * (self.best - self.e0) >= P["beA"] * self.a and d * (self.e0 - self.stp) > 0:
                self.stp = self.e0
            tgt = self.e0 + d * P["tpA"] * self.a if P["tpA"] > 0 else NAN
            ids = ("L", "L2") if d > 0 else ("S", "S2")
            bk.exit("x" + ids[0], ids[0], stp=self.stp, lim=tgt); bk.exit("x" + ids[1], ids[1], stp=self.stp, lim=tgt)
            if not self.added:
                if hot:
                    bk.entry(ids[1], d, self.u * (P["bmult"] - 1)); self.added = True
                elif i - self.eBar >= 1:
                    self.added = True
            if P["hold"] > 0 and i - self.eBar + 1 >= P["hold"]:
                exitNow = True
            if P["flip"] and (S if d > 0 else L):
                exitNow = True
            if exitNow:
                bk.close_all(why="time/flip"); self.dir = 0
        if self.dir == 0 and not np.isnan(self.atr[i]) and i > 60 and (L or S) and (pos == 0 or exitNow):
            d = 1 if L else -1
            self.a = self.atr[i]; self.dist = max(P["slA"] * self.a, 1.0)
            self.u = int(max(1, min(20, math.floor(P["risk"] / (self.dist * self.pv) + 0.5))))
            q = self.u * (P["bmult"] if P["bmult"] > 1 and hot else 1)
            self.added = P["bmult"] <= 1 or hot
            self.dir = d; self.e0 = NAN; self.eBar = i + 1
            tgtT = P["tpA"] * self.a / self.tick if P["tpA"] > 0 else NAN
            ids = ("L", "L2") if d > 0 else ("S", "S2")
            bk.entry(ids[0], d, q)
            bk.exit("x" + ids[0], ids[0], lossT=self.dist / self.tick, profT=tgtT)
            bk.exit("x" + ids[1], ids[1], lossT=self.dist / self.tick, profT=tgtT)

    def table(self):
        return pd.DataFrame(self.trades)

    def stats(self):
        T = self.table(); u = T.usd.to_numpy(); e = np.cumsum(u); dd = np.max(np.maximum.accumulate(np.r_[0, e])[1:] - e)
        return dict(trades=len(T), net=round(e[-1]), dd=round(dd), nd=round(e[-1] / dd, 2))
