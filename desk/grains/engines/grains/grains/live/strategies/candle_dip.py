"""ZS_15m_candle_dip: line-by-line port of the Pine script (ZIP/ZS_15m_candle_dip.pine).

Buy the dip after a new high (bearish candle pattern above the session VWAP) with a limit order 0.5 ATR under the
close, valid 4 candles; shorts mirrored. Double size on a volume spike, up to 3 adds on later spikes, half off at
2R then breakeven, runner + adds 3R, time exit at 14:00 New York two sessions later.

Script settings kept: process_orders_on_close = false (market orders fill at the next open), pyramiding 10,
close_entries_rule ANY (exits close their own entry), $2.50 per contract per fill, slippage 1 tick (market + stop).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vbook import VBook, Bar, NAN, isnan          # noqa: E402
from tvbars import atr as ta_atr, sma, chart_bars  # noqa: E402
from grain_tpl import pine_inputs, ZIP            # noqa: E402


class TVBook(VBook):
    """VBook + one TradingView detail this script needs: a strategy.exit is cancelled once its entry has been
    closed (VBook only drops them for exits of that same entry; after close_all 'Exit add1' of the last trade
    would otherwise fire on the next trade's Add1 before the script re-sends it)."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.seen = set()

    def _open_lot(self, id_, sq, px):
        super()._open_lot(id_, sq, px)
        self.seen.add(id_)

    def _close_qty(self, q, px, id_, why):
        r = super()._close_qty(q, px, id_, why)
        pend_e = {o.id for o in self.ords if not o.isExit}
        self.ords = [o for o in self.ords if not (o.isExit and o.frm and o.frm in self.seen
                                                   and self.pos_of(o.frm) == 0 and o.frm not in pend_e)]
        return r


def _sh(x, k):
    """x[k] for a float series (na before the first bar)."""
    out = np.full(len(x), np.nan)
    if k < len(x):
        out[k:] = x[:len(x) - k]
    return out


def _shb(x, k):
    """x[k] for a bool series (false before the first bar)."""
    out = np.zeros(len(x), bool)
    if k < len(x):
        out[k:] = x[:len(x) - k]
    return out


def f_pat(o, h, l, c, atrv, P):
    """Pine f_pat(): id 1..10 of the bullish pattern on each bar, 0 = none (feed upside-down prices for bearish)."""
    with np.errstate(invalid="ignore"):
        a1 = _sh(atrv, 1)
        a = np.where(np.isnan(a1), atrv, a1)
        tol = 0.05 * a
        body = np.abs(c - o)
        rng = h - l
        upW = h - np.maximum(o, c)
        loW = np.minimum(o, c) - l
        bull = c > o
        bear = c < o
        big = (body >= 0.5 * a) & (body >= 0.5 * rng)
        doji = (body <= 0.1 * rng) & (rng >= 0.6 * a)
        so = bull & (body >= 0.4 * a) & (upW <= 0.3 * rng)
        bear1, bear2 = _shb(bear, 1), _shb(bear, 2)
        big1, big2, big4 = _shb(big, 1), _shb(big, 2), _shb(big, 4)
        so1, so2 = _shb(so, 1), _shb(so, 2)
        bull4 = _shb(bull, 4)
        o1, o2 = _sh(o, 1), _sh(o, 2)
        c1, c2, c4 = _sh(c, 1), _sh(c, 2), _sh(c, 4)
        h1, h2, h3, h4 = (_sh(h, k) for k in (1, 2, 3, 4))
        l1, l2, l3, l4 = (_sh(l, k) for k in (1, 2, 3, 4))
        b1, b2, b3, b4 = (_sh(body, k) for k in (1, 2, 3, 4))
        rng1 = _sh(rng, 1)
        engulf = bear1 & (b1 >= 0.1 * a) & bull & big & (o <= c1 + tol) & (c > o1) & (body > b1)
        hammer = ~doji & (rng >= 0.8 * a) & (loW >= 2 * body) & (upW <= 0.15 * rng)
        star = bear2 & big2 & (b1 <= 0.35 * b2) & (np.maximum(o1, c1) <= c2 + 0.35 * b2) & bull & (body >= 0.4 * a) & (c > (o2 + c2) / 2)
        pierce = bear1 & big1 & bull & (body >= 0.4 * a) & (o <= c1 + tol) & (c > (o1 + c1) / 2) & (c <= o1)
        sold = so & so1 & so2 & (c > c1) & (c1 > c2) & (o >= o1) & (o <= c1 + tol) & (o1 >= o2) & (o1 <= c2 + tol)
        tweezer = bear1 & bull & (np.abs(l - l1) <= tol) & (rng >= 0.6 * a) & (rng1 >= 0.6 * a) & (b1 >= 0.3 * a) & (c > (h1 + l1) / 2)
        inside = (np.maximum(np.maximum(h1, h2), h3) <= h4 + tol) & (np.minimum(np.minimum(l1, l2), l3) >= l4 - tol) \
            & (np.maximum(np.maximum(b1, b2), b3) <= 0.5 * b4) & (c1 < c4)
        methods = bull4 & big4 & inside & bull & big & (c > h4)
        dragon = doji & (upW <= 0.1 * rng)
        invHam = ~doji & (rng >= 0.8 * a) & (upW >= 2 * body) & (loW <= 0.15 * rng)
        harami = bear1 & big1 & bull & (body <= 0.5 * b1) & (o >= c1 - tol) & (c <= o1)
        dragon1, invHam1, harami1 = _shb(dragon, 1), _shb(invHam, 1), _shb(harami, 1)
        conds = [(star & P["p3"], 3), (sold & P["p5"], 5), (engulf & P["p1"], 1), (pierce & P["p4"], 4),
                 (methods & P["p7"], 7), (hammer & P["p2"], 2), (tweezer & P["p6"], 6),
                 (dragon1 & (c > h1) & P["p8"], 8), (invHam1 & (c > h1) & P["p9"], 9),
                 (harami1 & (c > np.maximum(h1, o2)) & P["p10"], 10)]
    out = np.zeros(len(c), int)
    for cond, k in reversed(conds):          # the first true one in the Pine ternary chain wins
        out = np.where(cond, k, out)
    return out


def trades_from_fills(fills, pv, fee, tms):
    """One row per flat -> flat position cycle (adds included); $ P&L incl. commission and slippage."""
    rows, pos, cur = [], 0.0, None
    for f in fills:
        if cur is None:
            cur = dict(entry_bar=f["bar"], entry_t=f["t"], dir=f["side"], qty=0.0, entries=0, usd=0.0)
        cur["usd"] += -f["side"] * f["qty"] * f["px"] * pv - fee * f["qty"]
        if f["why"] == "entry":
            cur["qty"] += f["qty"]; cur["entries"] += 1
        pos += f["side"] * f["qty"]
        if abs(pos) < 1e-9:
            cur.update(exit_bar=f["bar"], exit_t=f["t"])
            rows.append(cur); cur = None; pos = 0.0
    return pd.DataFrame(rows)


def stats_of(T: pd.DataFrame) -> dict:
    if T.empty:
        return dict(trades=0)
    u = T.usd.to_numpy(); e = np.cumsum(u); dd = float(np.max(np.maximum.accumulate(np.r_[0, e])[1:] - e))
    out = dict(trades=len(T), win=round(float((u > 0).mean()) * 100, 1), net=round(float(e[-1])), dd=round(dd),
               nd=round(float(e[-1]) / dd, 2) if dd > 0 else None)
    if "entries" in T:
        out["entries"] = int(T.entries.sum())
    return out


class CandleDip:
    FEE, SLIP, PYR = 2.5, 1, 10

    def __init__(self, name: str, bars: pd.DataFrame, tick: float = 0.25, pv: float = 50.0, params: dict | None = None,
                 m1: pd.DataFrame | None = None, daily: pd.DataFrame | None = None):
        """bars = 15-minute chart bars (tvbars.chart_bars); daily bars for the request.security('D') ATR are
        built from m1 (or passed as `daily` = chart_bars(m1, 1440))."""
        self.name = name
        self.P = {**pine_inputs(ZIP / f"{name}.pine"), **(params or {})}
        self.b = bars.reset_index(drop=True)
        self.tick, self.pv = tick, pv
        if daily is None:
            if m1 is None:
                raise ValueError("pass m1 (1-minute frame) or daily bars")
            daily = chart_bars(m1, 1440)
        self.daily = daily.reset_index(drop=True)
        self.bk = TVBook(name, poc=False, fee=self.FEE, slip_ticks=self.SLIP, pyr=self.PYR, tick=tick, pv=pv)
        self._prep()

    # ------------------------------------------------------------------ series (the Pine 'context' section)
    def _prep(self):
        P = self.P
        o, h, l, c, v = (self.b[k].to_numpy(float) for k in "ohlcv")
        self.o, self.h, self.l, self.c, self.v = o, h, l, c, v
        n = self.n = len(c)
        t = pd.to_datetime(self.b["t"])
        self.tms = t.to_numpy()
        tfs = np.diff(self.tms).astype("timedelta64[m]").astype(int)
        self.tfMin = int(pd.Series(tfs[tfs > 0]).mode().iloc[0])
        self.nyMin = (t.dt.hour * 60 + t.dt.minute).to_numpy()
        self.nyEnd = (self.nyMin + self.tfMin) % 1440          # time_close (bar open + timeframe)
        self.atrv = ta_atr(h, l, c, 14)
        # relVol: EMA of the volume of the same time slot
        slot = {}
        rv = np.zeros(n)
        for i in range(n):
            old = slot.get(self.nyMin[i])
            vi = 0.0 if np.isnan(v[i]) else v[i]
            rv[i] = vi / old if (old is not None and old > 0) else 0.0
            slot[self.nyMin[i]] = vi if old is None else old + (vi - old) * 2 / 21
        self.relVol = np.maximum(rv, np.r_[0.0, rv[:-1]])
        with np.errstate(invalid="ignore"):
            self.spike = v >= P["spkX"] * _sh(sma(v, 5), 1)
        # trading day (TradingView 'D' bar: 20:00 New York of the evening before -> 14:20)
        dkey = (t + pd.Timedelta(hours=4)).dt.normalize().to_numpy()
        dt_ = pd.to_datetime(self.daily["t"])
        dday = (dt_ + pd.Timedelta(hours=4)).dt.normalize().to_numpy()
        dA = ta_atr(*(self.daily[k].to_numpy(float) for k in "hlc"), 14)
        pos = np.searchsorted(dday, dkey)                      # daily bar index of each chart bar
        ok = (pos < len(dday)) & (dday[np.minimum(pos, len(dday) - 1)] == dkey)
        self.dAtr = np.where(ok & (pos >= 1), dA[np.maximum(pos - 1, 0)], np.nan)   # ta.atr(14)[1], lookahead_on
        self.newDay = np.r_[True, dkey[1:] != dkey[:-1]]       # timeframe.change("D") (first bar: true)
        self.sess = np.cumsum(self.newDay)
        # session VWAP of hlc3
        hlc3 = (h + l + c) / 3
        vw = np.full(n, np.nan); sp = sv = 0.0
        for i in range(n):
            if self.newDay[i]:
                sp = sv = 0.0
            sp += hlc3[i] * v[i]; sv += v[i]
            vw[i] = sp / sv if sv != 0 else np.nan
        self.vw = vw
        self.bullId = f_pat(o, h, l, c, self.atrv, P)
        self.bearId = f_pat(-o, -l, -h, -c, self.atrv, P)
        hi2 = np.maximum(h, np.where(np.isnan(_sh(h, 1)), h, _sh(h, 1)))
        lo2 = np.minimum(l, np.where(np.isnan(_sh(l, 1)), l, _sh(l, 1)))
        look = int(P["look"])
        hhN = _sh(pd.Series(h).rolling(look, min_periods=look).max().to_numpy(), 2)
        llN = _sh(pd.Series(l).rolling(look, min_periods=look).min().to_numpy(), 2)
        with np.errstate(invalid="ignore"):
            ready = (np.arange(n) > 300) & (self.relVol >= P["volMin"]) & (self.dAtr > 0)
            self.longSig = ready & (self.bearId > 0) & (hi2 >= hhN) & ((not P["useVwap"]) | (c > vw))
            self.shortSig = ready & (self.bullId > 0) & (lo2 <= llN) & ((not P["useVwap"]) | (c < vw)) & ~self.longSig

    # ------------------------------------------------------------------ the bar loop (the Pine 'orders' section)
    def f_exits(self, id_: str):
        bk = self.bk
        if self.P["split"]:
            bk.exit("First " + id_, id_, pct=50, profT=self.t1T, lossT=self.slT)
            bk.exit("Runner " + id_, id_, pct=50, profT=self.tpT, lossT=self.slT)
        else:
            bk.exit("Runner " + id_, id_, profT=self.tpT, lossT=self.slT)

    def run(self, upto: int | None = None):
        self.sigBar = None; self.eSess = None; self.eBar = None; self.ePx = NAN; self.nAdd = 0; self.be = False
        self.pend = 0; self.slT = 0; self.tpT = 0; self.t1T = 0
        self.prevPos = 0.0; self.prevNct = 0
        for i in range(self.n if upto is None else upto):
            self.step(i)
        return self

    def step(self, i: int):
        P, bk, tick = self.P, self.bk, self.tick
        bk.process(Bar(i, self.tms[i], self.o[i], self.h[i], self.l[i], self.c[i], self.v[i]))
        pos, nct = bk.pos(), bk.n_closed()
        nyEnd = self.nyEnd[i]
        lateNext = 810 <= nyEnd < 1080
        if pos != 0:
            if self.prevPos == 0 or (bk.lots[0].bar == i and bk.lots[0].id != "Add1"):
                self.eSess = self.sess[i]; self.eBar = i; self.ePx = bk.lots[0].px; self.nAdd = 0; self.be = False
            self.pend = 0
            sd = 1 if pos > 0 else -1
            md = int(P["maxDays"])
            timeUp = self.sess[i] > self.eSess + md or (self.sess[i] == self.eSess + md and 840 <= nyEnd < 1080)
            if timeUp:
                bk.close_all(why="Time")
            else:
                if P["split"] and P["toBe"] and not self.be and nct > 0 and bk.closed[-1].ebar == self.eBar:
                    self.be = True
                    id_ = "Long" if sd > 0 else "Short"
                    bk.exit("Runner " + id_, id_, stp=self.ePx, lim=self.ePx + sd * self.tpT * tick)
                stp = self.ePx if self.be else self.ePx - sd * self.slT * tick
                tga = self.ePx + sd * math.ceil(P["addR"] * self.slT - 1e-9) * tick
                c = self.c[i]
                if self.spike[i] and self.nAdd < P["maxAdd"] and self.eBar < i <= self.eBar + P["addWin"] \
                        and (c - stp) * sd > 0 and (tga - c) * sd > 2 * tick:
                    self.nAdd += 1
                    bk.entry("Add" + str(self.nAdd), sd, P["unit"])
                for k in range(1, self.nAdd + 1):
                    bk.exit("Exit add" + str(k), "Add" + str(k), stp=stp, lim=tga)
        else:
            if self.pend != 0 and (i - self.sigBar >= P["waitB"] or lateNext or nct > self.prevNct):
                bk.cancel_all()
                self.pend = 0
            if self.pend == 0 and not lateNext:
                d = self.dAtr[i]
                if np.isnan(d):
                    self.slT = self.tpT = self.t1T = NAN       # int(na) -> na; no signal without dAtr anyway
                else:
                    self.slT = max(3, int(math.ceil(P["slD"] * d / tick - 1e-9)))
                    self.tpT = int(math.ceil(P["tpR"] * self.slT - 1e-9))
                    self.t1T = int(math.ceil(P["t1R"] * self.slT - 1e-9))
                a = self.atrv[i]
                off = math.ceil(P["offAtr"] * a / tick - 1e-9) * tick if not np.isnan(a) else NAN
                q = 2 * P["unit"] if P["useDbl"] and self.spike[i] else P["unit"]
                if self.longSig[i] and P["doLong"]:
                    bk.entry("Long", 1, q, lim=self.c[i] - off)
                    self.f_exits("Long")
                    self.pend = 1; self.sigBar = i
                elif self.shortSig[i] and P["doShort"]:
                    bk.entry("Short", -1, q, lim=self.c[i] + off)
                    self.f_exits("Short")
                    self.pend = -1; self.sigBar = i
        bk.close_fill()                                    # no-op: process_orders_on_close is false
        self.prevPos, self.prevNct = bk.pos(), bk.n_closed()

    # ------------------------------------------------------------------ results
    def table(self) -> pd.DataFrame:
        return trades_from_fills(self.bk.fills, self.pv, self.FEE, self.tms)

    def closed_table(self) -> pd.DataFrame:
        """TradingView's 'List of trades': one row per closed entry part."""
        return pd.DataFrame([dict(entry_t=self.tms[x.ebar], exit_t=self.tms[x.xbar], id=x.eid, why=x.why, size=x.size,
                                  ep=x.ep, xp=x.xp, pts=x.size * (x.xp - x.ep),
                                  usd=x.size * (x.xp - x.ep) * self.pv - 2 * abs(x.size) * self.FEE)
                             for x in self.bk.closed])

    def stats(self) -> dict:
        return stats_of(self.table())


if __name__ == "__main__":
    import time
    from tvbars import load_m1
    t0 = time.time()
    m1 = load_m1("ZS")
    s = CandleDip("ZS_15m_candle_dip", chart_bars(m1, 15), m1=m1).run()
    print(s.stats(), f"{time.time() - t0:.0f}s")
