"""P2: ZS night long + day short on 5-minute bars (research: grains/zs_daily.py p2_trades, 1-minute stops).
Port of grains/combined/blocks/P2.pine: orders are decided at a bar close and fill at the next bar's open.
Night: buy the 20:00 open when yesterday's day session (09:30 -> 14:10) closed up, not on Monday evenings; out at 06:00.
Day: short the 09:30 open when the last price before the 08:45 pause is below yesterday's 14:10 and yesterday was down;
out at 14:00. Stop 0.75 (night) / 0.5 (day) x the 20-day average day range. Size = $1,000 / (range x $50), 1-10,
x2 when the 10-minute candle before the entry has 1.5x the volume of the same candle on the previous 10 days.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from vbook import VBook, Bar, NAN


def pine_round(x):
    import math
    return int(math.floor(abs(x) + 0.5)) * (1 if x >= 0 else -1)


class P2:
    name = "ZS_5m_P2"

    def __init__(self, name, bars: pd.DataFrame, tick=0.25, pv=50.0, params=None):
        self.P = {"risk": 1000.0, "maxQ": 10, "nSl": 0.75, "dSl": 0.5, "nX": 355, "dX": 835, **(params or {})}
        self.b = bars.reset_index(drop=True)
        self.tick, self.pv = tick, pv
        self.o, self.h, self.l, self.c, self.v = (self.b[k].to_numpy(float) for k in "ohlcv")
        t = pd.to_datetime(self.b["t"])
        self.tms = t.to_numpy(); self.m = (t.dt.hour * 60 + t.dt.minute).to_numpy(); self.wd = t.dt.dayofweek.to_numpy()
        self.n = len(self.c)
        self.bk = VBook("P2", poc=False, fee=2.5, slip_ticks=1, pyr=1, tick=tick, pv=pv)
        self.trades = []
        self._reset()

    def _reset(self):
        self.hi = self.lo = self.o930 = self.ref = self.dret = self.rng = NAN
        self.rs, self.vN, self.vD = [], [], []
        self.v1410 = self.v835 = 0.0
        self.cur = None

    @staticmethod
    def _hot(a, v):
        hot = len(a) >= 5 and v > 1.5 * (sum(a) / len(a))
        a.append(v)
        if len(a) > 10:
            a.pop(0)
        return hot

    def base(self):
        return min(self.P["maxQ"], max(1, pine_round(self.P["risk"] / (self.rng * self.pv))))   # 2026-12-18: was * 50 (ZS only)

    def run(self, upto=None):
        for i in range(self.n if upto is None else upto):
            self.step(i)
        return self

    def step(self, i):
        bk, m = self.bk, self.m[i]
        n0 = bk.n_closed()
        bk.process(Bar(i, self.tms[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i]))
        self._book(n0)
        if m == 570:
            self.o930, self.hi, self.lo = self.o[i], self.h[i], self.l[i]
        elif 570 < m < 850 and not np.isnan(self.hi):
            self.hi = max(self.hi, self.h[i]); self.lo = min(self.lo, self.l[i])
        if m == 850:
            self.ref = self.o[i]; self.v1410 = self.v[i]
            if not np.isnan(self.hi) and not np.isnan(self.o930):
                self.dret = self.o[i] - self.o930
                self.rs.append(self.hi - self.lo)
                if len(self.rs) > 20:
                    self.rs.pop(0)
                self.rng = sum(self.rs) / len(self.rs) if len(self.rs) >= 5 else NAN
            self.hi = NAN
        if m == 855:
            hot = self._hot(self.vN, self.v1410 + self.v[i])
            if not np.isnan(self.rng) and self.dret > 0 and self.wd[i] != 0 and bk.pos() == 0:
                bk.entry("N", 1, self.base() * (2 if hot else 1))
                bk.exit("Nx", "N", lossT=self.P["nSl"] * self.rng / self.tick)
        if m == self.P["nX"] and bk.pos() > 0:
            bk.close_all(why="06:00")
        if m == self.P["dX"] and bk.pos() < 0:
            bk.close_all(why="14:00")
        if m == 515:
            self.v835 = self.v[i]
        if m == 520:
            hot = self._hot(self.vD, self.v835 + self.v[i])
            if not np.isnan(self.rng) and not np.isnan(self.ref) and self.c[i] < self.ref and self.dret < 0 and bk.pos() == 0:
                bk.entry("D", -1, self.base() * (2 if hot else 1))
                bk.exit("Dx", "D", lossT=self.P["dSl"] * self.rng / self.tick)

    def _book(self, n0):
        for ct in self.bk.closed[n0:]:
            self.trades.append(dict(dir=1 if ct.size > 0 else -1, entry_t=self.tms[ct.ebar], exit_t=self.tms[ct.xbar], qty=abs(ct.size),
                                    usd=ct.size * (ct.xp - ct.ep) * self.pv - 2 * abs(ct.size) * self.bk.fee, why=ct.why))

    def table(self):
        return pd.DataFrame(self.trades)

    def stats(self):
        T = self.table()
        u = T.usd.to_numpy(); e = np.cumsum(u); dd = np.max(np.maximum.accumulate(np.r_[0, e])[1:] - e)
        return dict(trades=len(T), net=round(e[-1]), dd=round(dd), nd=round(e[-1] / dd, 2))
