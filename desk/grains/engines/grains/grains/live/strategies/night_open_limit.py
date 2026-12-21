"""ZS_5m_night_open_limit: line-by-line port of the Pine script (ZIP/ZS_5m_night_open_limit.pine).

At the last bar before the 20:00 New York open (the bar closing at 14:20), if the close is below the average of the
last 20 such closes: buy limit 1 tick above it, cancelled 60 minutes after the open. Stop 5 x ATR(14), limit target
0.75R (ticks from the real fill), otherwise out at 03:05 New York (market at the next open).

Script settings kept: process_orders_on_close = false, pyramiding 0, $2.50 per contract per fill, slippage 1 tick
(market + stop), backtest_fill_limits_assumption = 1 (a limit fills only when price trades 1 tick through it,
at the limit price; a bar opening through it fills at the open).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from vbook import VBook, Bar, NAN, isnan          # noqa: E402
from tvbars import atr as ta_atr                  # noqa: E402
from grain_tpl import pine_inputs, pine_round, f_hm, ZIP   # noqa: E402
from candle_dip import trades_from_fills, stats_of         # noqa: E402


class FillLimBook(VBook):
    """VBook with TradingView's backtest_fill_limits_assumption (limits need `fl` ticks of price through them)."""

    def __init__(self, *a, fill_lim_ticks: int = 0, **k):
        super().__init__(*a, **k)
        self.fl = fill_lim_ticks * self.tick

    def process(self, bar: Bar):
        self.bar = bar
        for o in [o for o in self.ords if o.isMkt]:
            self.ords.remove(o)
            if o.isExit:
                have = self.pos_of(o.frm)
                if have != 0:
                    o.side = -1 if have > 0 else 1
                    self._execute(o, bar.o + o.side * self.slip, o.id)
            else:
                self._execute(o, bar.o + o.side * self.slip, "entry")
        up_first = abs(bar.h - bar.o) < abs(bar.l - bar.o)
        path = [bar.o, bar.h if up_first else bar.l, bar.l if up_first else bar.h, bar.c]
        cur = bar.o
        for tgt in path[1:]:
            for _ in range(50):
                best = None
                for o in self.ords:
                    if o.isMkt:
                        continue
                    live, side, s, l = self.trig(o)
                    if not live:
                        continue
                    if not isnan(s):          # stop: as VBook
                        if side == 1:
                            hit = cur if cur >= s else (s if tgt >= s else None)
                        else:
                            hit = cur if cur <= s else (s if tgt <= s else None)
                        if hit is not None and (best is None or abs(hit - cur) < best[0]):
                            best = (abs(hit - cur), o, hit, hit + side * self.slip, "stop ")
                    if not isnan(l):          # limit: price must reach l - side * fl; fill at l (or the better open)
                        lv = l - side * self.fl
                        if side == 1:
                            hit = cur if cur <= lv else (lv if tgt <= lv else None)
                        else:
                            hit = cur if cur >= lv else (lv if tgt >= lv else None)
                        if hit is not None and (best is None or abs(hit - cur) < best[0]):
                            px = hit if hit == cur and (cur - l) * side < 0 else l
                            best = (abs(hit - cur), o, hit, px, "limit ")
                if best is None:
                    break
                _, o, hit, px, kind = best
                o.side = self.trig(o)[1]
                self.ords.remove(o)
                self._execute(o, px, kind + o.id)
                cur = hit                     # later orders of this bar are reached from the fill price on (as VBook)
            cur = tgt


class NightOpenLimit:
    FEE, SLIP, FILL_LIM = 2.5, 1, 1

    def __init__(self, name: str, bars: pd.DataFrame, tick: float = 0.25, pv: float = 50.0, params: dict | None = None):
        """bars = 5-minute chart bars (tvbars.chart_bars)."""
        self.name = name
        self.P = {**pine_inputs(ZIP / f"{name}.pine"), **(params or {})}
        self.b = bars.reset_index(drop=True)
        self.tick, self.pv = tick, pv
        P = self.P
        self.o, self.h, self.l, self.c, self.v = (self.b[k].to_numpy(float) for k in "ohlcv")
        self.n = len(self.c)
        t = pd.to_datetime(self.b["t"])
        self.tms = t.to_numpy()
        tfs = np.diff(self.tms).astype("timedelta64[m]").astype(int)
        self.tfMin = int(pd.Series(tfs[tfs > 0]).mode().iloc[0])
        self.nyMin = (t.dt.hour * 60 + t.dt.minute).to_numpy()
        self.atrv = ta_atr(self.h, self.l, self.c, int(P["atrLen"]))
        self.openM, self.exitM = f_hm(P["openAt"]), f_hm(P["exitAt"])
        self.sinceOpen = (self.nyMin + self.tfMin - self.openM + 1440) % 1440
        self.holdMin = (self.exitM - self.openM + 1440) % 1440
        # session.islastbar of the day session (early closes): the next bar starts a new session (>= 20:00 or another day)
        nxt = np.r_[self.tms[1:], self.tms[-1] + np.timedelta64(1, "D")]
        nxt_m = np.r_[self.nyMin[1:], 1200]
        gap = (nxt - self.tms) > np.timedelta64(self.tfMin, "m")
        islast = gap & ((nxt_m >= 1200) | (nxt_m < 570) | ((nxt - self.tms) > np.timedelta64(6, "h")))
        dayS = (self.nyMin >= 570) & (self.nyMin < 860)
        self.lastBar = (self.nyMin + self.tfMin == 860) | (islast & dayS)
        self.bk = FillLimBook(name, poc=False, fee=self.FEE, slip_ticks=self.SLIP, pyr=0, tick=tick, pv=pv,
                              fill_lim_ticks=self.FILL_LIM)

    def run(self, upto: int | None = None):
        self.dist = NAN; self.qty = 0; self.lim = NAN; self.cls = []; self.avg = NAN
        self.limits = []          # (bar, limit) of every order placed
        for i in range(self.n if upto is None else upto):
            self.step(i)
        return self

    def step(self, i: int):
        P, bk, tick = self.P, self.bk, self.tick
        bk.process(Bar(i, self.tms[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i]))
        so = self.sinceOpen[i]
        inNight = 0 < so < 720
        if inNight and so >= P["waitMin"]:
            bk.cancel("Long")
            self.lim = NAN
        if bk.pos() > 0:
            self.lim = NAN
            if so >= self.holdMin:
                bk.close_all(why="Time")
        if self.lastBar[i]:
            c = self.c[i]
            self.cls.append(c)
            if len(self.cls) > max(P["smaDays"], 1):
                self.cls.pop(0)
            self.avg = float(np.mean(self.cls)) if P["smaDays"] > 0 and len(self.cls) == P["smaDays"] else NAN
            if bk.pos() == 0 and (P["smaDays"] == 0 or c < self.avg):
                a = self.atrv[i]
                self.dist = max(P["slAtr"] * a, P["minStopTk"] * tick)   # math.max(na, x) = na
                if not np.isnan(a):                                         # ATR still na: no order
                    self.qty = max(1, pine_round(P["riskUsd"] / (self.dist * self.pv)))
                    self.lim = c + P["limTk"] * tick
                    bk.entry("Long", 1, self.qty, lim=self.lim)
                    bk.exit("Exit", "Long", profT=math.ceil(P["tpR"] * self.dist / tick - 1e-9),
                            lossT=math.ceil(self.dist / tick - 1e-9))
                    self.limits.append((i, self.lim))
        bk.close_fill()                       # no-op: process_orders_on_close is false

    def table(self) -> pd.DataFrame:
        return trades_from_fills(self.bk.fills, self.pv, self.FEE, self.tms)

    def closed_table(self) -> pd.DataFrame:
        return pd.DataFrame([dict(entry_t=self.tms[x.ebar], exit_t=self.tms[x.xbar], why=x.why, size=x.size, ep=x.ep,
                                  xp=x.xp, pts=x.size * (x.xp - x.ep),
                                  usd=x.size * (x.xp - x.ep) * self.pv - 2 * abs(x.size) * self.FEE)
                             for x in self.bk.closed])

    def stats(self) -> dict:
        return stats_of(self.table())


if __name__ == "__main__":
    import time
    from tvbars import load_m1, chart_bars
    t0 = time.time()
    m1 = load_m1("ZS")
    s = NightOpenLimit("ZS_5m_night_open_limit", chart_bars(m1, 5)).run()
    print(s.stats(), f"{time.time() - t0:.0f}s")
