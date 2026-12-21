"""The trade template shared by the zip's pattern scripts (make_grain_pine.py): trendline, multitouch,
zoneline and flag. A line-by-line port of the Pine 'trade state' ... 'entries' sections; each strategy
only adds its pattern detector (sig / stop levels per bar) and its filters.

Pine semantics kept: process_orders_on_close=true (market entries fill at the signal bar's close),
$15 per contract per fill, slippage 0, exits sent with the entry (TP1 part + Rest), TP1 -> stop to
entry + lock R, then trail `trailAtr` x signal ATR behind the best price, time exit after maxHoldMin.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np
import pandas as pd

from vbook import VBook, Bar, NAN, isnan
from tvbars import atr as ta_atr

_HERE = Path(__file__).resolve().parent
# the strategies' Pine scripts (input defaults): vendored next to the engine in the desk, else the extracted zip
ZIP = _HERE / "pine" if (_HERE / "pine").exists() else Path(r"C:/Users/bossa/AppData/Local/Temp/claude/s/830117920273/scratchpad/zipx")


def pine_inputs(path: Path) -> dict:
    """{name: default} of every `name = input.*(default, ...)` line of a Pine script."""
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"(\w+)\s*=\s*input\.(int|float|bool|string)\(\s*([^,)]*)", line)
        if m:
            k, typ, v = m.group(1), m.group(2), m.group(3).strip()
            out[k] = {"int": lambda s: int(float(s)), "float": float, "bool": lambda s: s == "true",
                      "string": lambda s: s.strip('"')}[typ](v)
    return out


def pine_round(x: float) -> int:
    """Pine math.round: half away from zero."""
    return int(math.floor(abs(x) + 0.5)) * (1 if x >= 0 else -1)


def f_hm(s: str) -> int:
    return int(s[0:2]) * 60 + int(s[3:5])


def in_hours(m: int, w: str) -> bool:
    if len(w) != 11:
        return True
    a, b = f_hm(w[0:5]), f_hm(w[6:11])
    return (a <= m < b) if a <= b else (m >= a or m < b)


class GrainTemplate:
    """Subclasses set: self.sigL / stpL / sigS / stpS / ancL / ancS (arrays, NaN = no signal) in detect(),
    and the filters in filters(); everything else is the template."""
    stop_entry = False            # flag: stop orders for the next bar instead of a market entry at the close

    def __init__(self, name: str, bars: pd.DataFrame, tick: float = 0.25, pv: float = 50.0, params: dict | None = None):
        self.name = name
        self.P = {**pine_inputs(ZIP / f"{name}.pine"), **(params or {})}
        self.b = bars.reset_index(drop=True)
        self.tick, self.pv = tick, pv
        P = self.P
        self.o, self.h, self.l, self.c, self.v = (self.b[k].to_numpy(float) for k in "ohlcv")
        self.n = len(self.c)
        self.atrv = ta_atr(self.h, self.l, self.c, int(P.get("atrLen", 14)))
        self.raw_off = (self.b["c_raw"].to_numpy(float) - self.c) if "c_raw" in self.b else np.zeros(len(self.c))
        t = pd.to_datetime(self.b["t"])
        self.nyMin = (t.dt.hour * 60 + t.dt.minute).to_numpy()
        self.tms = t.to_numpy()
        tfs = np.diff(t.to_numpy()).astype("timedelta64[m]").astype(int)
        self.tfMin = int(pd.Series(tfs[tfs > 0]).mode().iloc[0])
        nan = np.full(self.n, np.nan)
        self.sigL, self.stpL, self.sigS, self.stpS = nan.copy(), nan.copy(), nan.copy(), nan.copy()
        self.ancL = np.arange(self.n); self.ancS = np.arange(self.n)
        self.detect()
        self.filters()
        self.bk = VBook(name, poc=True, fee=15.0, slip_ticks=0, pyr=0, tick=tick, pv=pv)
        self.trades = []            # one row per finished trade (R as the Pine table counts it)

    # ------------------------------------------------------------------ to override
    def detect(self):
        raise NotImplementedError

    def filters(self):
        pass

    # ------------------------------------------------------------------ helpers
    def f_next(self, m: int) -> int:
        n = (m + self.tfMin) % 1440
        return (570 // self.tfMin) * self.tfMin if 525 <= n < 570 else (1200 if 860 <= n < 1200 else n)

    def f_stopTk(self, p: float, d: int) -> float:
        return math.floor(p / self.tick + 1e-9) * self.tick if d == 1 else math.ceil(p / self.tick - 1e-9) * self.tick

    def f_tp1Qty(self, q: int) -> int:
        fr = self.P["fracPct"]
        return min(q - 1, max(1, pine_round(q * fr / 100))) if q >= 2 and fr < 100 else q

    def f_dist(self, lv: float, i: int) -> float:
        # the % cap is on the REAL price (TradingView / IBKR); history is back-adjusted -> add the bar's offset
        return min(self.P["slAtr"] * self.atrv[i], self.P["capPct"] * (lv + self.raw_off[i]) / 100)

    def f_qty(self, dist: float) -> int:
        return max(1, pine_round(self.P["riskUsd"] / (dist * self.pv)))

    def f_exits(self, id_: str, q: int, dist: float):
        slT = math.ceil(dist / self.tick - 1e-9)
        tpT = math.ceil(self.P["tp1R"] * dist / self.tick - 1e-9)
        t1 = self.f_tp1Qty(q)
        if t1 < q:
            self.bk.exit("TP1", id_, qty=t1, profT=tpT, lossT=slT)
            self.bk.exit("Rest", id_, qty=q - t1, lossT=slT)
        else:
            self.bk.exit("Rest", id_, qty=q, profT=tpT, lossT=slT)

    # ------------------------------------------------------------------ the bar loop
    def run(self, upto: int | None = None):
        P = self.P
        self.dir = 0; self.eBar = None; self.ePx = NAN; self.risk = NAN; self.sigAtr = NAN; self.stopPx = NAN
        self.tpPx = NAN; self.best = NAN; self.tp1Done = False; self.qtyAll = 0; self.tp1Qty = 0
        self.lastExit = -1; self.timeBar = None; self.ctSeen = 0; self.ctBook = 0
        self.pDistL = self.pDistS = self.pAtr = NAN; self.pQL = self.pQS = 0
        self.usedL = self.usedS = -1
        self.maxBars = int(P["maxHoldMin"] // self.tfMin)
        t0 = self.tms[0]
        for i in range(self.n if upto is None else upto):
            self.step(i, (self.tms[i] - t0) > np.timedelta64(5, "D"))
            self.bk.close_fill()
        return self

    def step(self, i: int, warm: bool):
        P, bk = self.P, self.bk
        bar = Bar(i, self.tms[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i])
        bk.process(bar)
        # trade finished (also one that opened and closed between two bars)
        if bk.pos() == 0 and (self.dir != 0 or bk.n_closed() > self.ctSeen):
            d_ = self.dir if self.dir != 0 else (1 if bk.closed[-1].size > 0 else -1)
            rk_ = self.pDistL * self.pQL if d_ == 1 else self.pDistS * self.pQS
            pts = 0.0
            for k in range(self.ctBook, bk.n_closed()):
                ct = bk.closed[k]
                pts += ct.size * (ct.xp - ct.ep) - 2 * abs(ct.size) * 15.0 / self.pv
            usd = sum(ct.size * (ct.xp - ct.ep) * self.pv - 2 * abs(ct.size) * 15.0 for ct in bk.closed[self.ctBook:])
            ebar = bk.closed[self.ctBook].ebar
            self.ctBook = bk.n_closed()
            self.lastExit = i if self.timeBar is None else self.timeBar
            self.trades.append(dict(dir=d_, entry_bar=ebar, entry_t=self.tms[ebar], exit_bar=self.lastExit,
                                    exit_t=self.tms[self.lastExit], R=pts / rk_, usd=usd,
                                    qty=self.pQL if d_ == 1 else self.pQS))
            self.dir = 0; self.tp1Done = False; self.timeBar = None
        self.ctSeen = bk.n_closed()
        # new position -> levels from the real fill
        if self.dir == 0 and bk.pos() != 0:
            self.dir = 1 if bk.pos() > 0 else -1
            self.eBar = bk.first_bar()
            self.ePx = bk.avg()
            self.risk = self.pDistL if self.dir == 1 else self.pDistS
            self.sigAtr = self.pAtr
            self.qtyAll = self.pQL if self.dir == 1 else self.pQS
            self.tp1Qty = self.f_tp1Qty(self.qtyAll)
            self.stopPx = self.ePx - self.dir * math.ceil(self.risk / self.tick - 1e-9) * self.tick
            self.tpPx = self.ePx + self.dir * math.ceil(P["tp1R"] * self.risk / self.tick - 1e-9) * self.tick
            self.best = self.ePx
            self.tp1Done = False
        # manage
        d = self.dir
        if d != 0:
            if not self.tp1Done and (self.h[i] >= self.tpPx if d == 1 else self.l[i] <= self.tpPx):
                self.tp1Done = True
                lk = self.f_stopTk(self.ePx + d * P["lockR"] * self.risk, d)
                self.stopPx = max(self.stopPx, lk) if d == 1 else min(self.stopPx, lk)
            self.best = max(self.best, self.h[i]) if d == 1 else min(self.best, self.l[i])
            if self.tp1Done:
                tl = self.f_stopTk(self.best - d * P["trailAtr"] * self.sigAtr, d)
                self.stopPx = max(self.stopPx, tl) if d == 1 else min(self.stopPx, tl)
            id_ = "Long" if d == 1 else "Short"
            if i - self.eBar >= self.maxBars:
                bk.close_all(now=True, why="time")
                self.timeBar = i
            elif not self.tp1Done and self.tp1Qty < self.qtyAll:
                bk.exit("TP1", id_, qty=self.tp1Qty, lim=self.tpPx, stp=self.stopPx)
                bk.exit("Rest", id_, qty=self.qtyAll - self.tp1Qty, stp=self.stopPx)
            elif not self.tp1Done:
                bk.exit("Rest", id_, qty=self.qtyAll, lim=self.tpPx, stp=self.stopPx)
            else:
                bk.cancel("TP1")
                bk.exit("Rest", id_, stp=self.stopPx)
        # entries
        okBar = in_hours(self.nyMin[i], P.get("tradeHours", ""))
        atr_i = self.atrv[i]
        if not self.stop_entry:
            goL = okBar and not isnan(self.sigL[i]) and self.ancL[i] != self.usedL
            goS = okBar and not isnan(self.sigS[i]) and self.ancS[i] != self.usedS
            if goL:
                self.usedL = self.ancL[i]
            if goS:
                self.usedS = self.ancS[i]
            can = warm and self.dir == 0 and bk.pos() == 0 and i > self.lastExit and atr_i > 0 \
                and self.f_dist(self.c[i], i) >= P["minStopTk"] * self.tick
            if can and (goL or goS):
                self.pAtr = atr_i
                if goL:
                    self.pDistL = self.f_dist(self.c[i], i); self.pQL = self.f_qty(self.pDistL)
                    bk.entry("Long", 1, self.pQL); self.f_exits("Long", self.pQL, self.pDistL)
                else:
                    self.pDistS = self.f_dist(self.c[i], i); self.pQS = self.f_qty(self.pDistS)
                    bk.entry("Short", -1, self.pQS); self.f_exits("Short", self.pQS, self.pDistS)
        else:
            okNext = in_hours(self.f_next(self.nyMin[i]), P.get("tradeHours", ""))
            if i > 0 and okBar and not isnan(self.sigL[i - 1]) and self.ancL[i - 1] != self.usedL and self.h[i] >= self.sigL[i - 1]:
                self.usedL = self.ancL[i - 1]
            if i > 0 and okBar and not isnan(self.sigS[i - 1]) and self.ancS[i - 1] != self.usedS and self.l[i] <= self.sigS[i - 1]:
                self.usedS = self.ancS[i - 1]
            bk.cancel("Long"); bk.cancel("Short")
            can = warm and okNext and self.dir == 0 and bk.pos() == 0 and i >= self.lastExit and atr_i > 0
            if can:
                self.pAtr = atr_i
                if not isnan(self.sigL[i]) and self.ancL[i] != self.usedL and self.f_dist(self.sigL[i], i) >= P["minStopTk"] * self.tick:
                    self.pDistL = self.f_dist(self.sigL[i], i); self.pQL = self.f_qty(self.pDistL)
                    bk.entry("Long", 1, self.pQL, stp=self.sigL[i], oca="E"); self.f_exits("Long", self.pQL, self.pDistL)
                if not isnan(self.sigS[i]) and self.ancS[i] != self.usedS and self.f_dist(self.sigS[i], i) >= P["minStopTk"] * self.tick:
                    self.pDistS = self.f_dist(self.sigS[i], i); self.pQS = self.f_qty(self.pDistS)
                    bk.entry("Short", -1, self.pQS, stp=self.sigS[i], oca="E"); self.f_exits("Short", self.pQS, self.pDistS)

    # ------------------------------------------------------------------ results
    def table(self) -> pd.DataFrame:
        return pd.DataFrame(self.trades)

    def stats(self) -> dict:
        T = self.table()
        if T.empty:
            return dict(trades=0)
        r = T.R.to_numpy(); e = np.cumsum(r); dd = np.max(np.maximum.accumulate(np.r_[0, e])[1:] - e)
        u = T.usd.to_numpy(); eu = np.cumsum(u); ddu = np.max(np.maximum.accumulate(np.r_[0, eu])[1:] - eu)
        return dict(trades=len(T), win=round((r > 0).mean() * 100, 1), netR=round(e[-1], 1), ddR=round(dd, 1),
                    ndR=round(e[-1] / dd, 2) if dd > 0 else None, net=round(eu[-1]), dd=round(ddu), nd=round(eu[-1] / ddu, 2) if ddu else None)
