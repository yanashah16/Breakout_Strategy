"""Python twin of grains/combined/vbook.pine: one virtual account per strategy, filled like TradingView's
broker emulator on chart bars (no bar magnifier).

* market orders: at this bar's close when the strategy uses process_orders_on_close (poc), else at the next open
* stop / limit orders: along the bar path open -> high -> low -> close when the high is nearer the open,
  else open -> low -> high -> close; a level already passed at the open fills at the open
* exits (strategy.exit): qty / qty_percent of one entry, profit / loss in ticks from that entry's price,
  limit + stop bracket; dropped when their entry is flat
* fees per contract per fill, slippage (price units) on market and stop fills, FIFO closed trades
The same code runs the backtest (bars from history) and the live desk (bars from IBKR).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import List, Optional

NAN = float("nan")


def isnan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


@dataclass
class VOrd:
    id: str
    frm: str = ""
    side: int = 0
    qty: float = NAN
    pct: float = NAN
    lim: float = NAN
    stp: float = NAN
    profT: float = NAN
    lossT: float = NAN
    isExit: bool = False
    isMkt: bool = False
    oca: str = ""


@dataclass
class VLot:
    id: str
    qty: float
    px: float
    bar: int
    oq: float = 0.0          # the size this entry opened with (qty_percent exits are a share of it)


@dataclass
class Closed:
    size: float
    ep: float
    xp: float
    ebar: int
    xbar: int
    eid: str
    why: str


@dataclass
class Bar:
    i: int
    t: object          # bar open time (pandas Timestamp, New York)
    o: float
    h: float
    l: float
    c: float
    v: float


class VBook:
    def __init__(self, nm: str, poc: bool, fee: float, slip_ticks: float, pyr: int, tick: float, pv: float):
        self.nm, self.poc, self.fee, self.pyr, self.tick, self.pv = nm, poc, fee, pyr, tick, pv
        self.slip = slip_ticks * tick
        self.ords: List[VOrd] = []
        self.lots: List[VLot] = []
        self.closed: List[Closed] = []
        self.cash = 0.0
        self.rounds = 0
        self.bar: Optional[Bar] = None
        self.fills: List[dict] = []          # every fill: for the live mirror and the tests

    # ------------------------------------------------------------------ state
    def pos(self) -> float:
        return sum(l.qty for l in self.lots)

    def pos_of(self, id_: str) -> float:
        return sum(l.qty for l in self.lots if id_ == "" or l.id == id_)

    def avg(self) -> float:
        q = self.pos()
        return sum(l.qty * l.px for l in self.lots) / q if q else NAN

    def entry_px(self, id_: str) -> float:
        ls = [l for l in self.lots if id_ == "" or l.id == id_]
        q = sum(l.qty for l in ls)
        return sum(l.qty * l.px for l in ls) / q if q else NAN

    def first_bar(self):
        return self.lots[0].bar if self.lots else None

    def first_px(self):
        return self.lots[0].px if self.lots else NAN

    def first_id(self):
        return self.lots[0].id if self.lots else ""

    def n_closed(self) -> int:
        return len(self.closed)

    def equity(self, close: float) -> float:
        return self.cash + sum(l.qty * (close - l.px) * self.pv for l in self.lots)

    # ------------------------------------------------------------------ fills
    def _drop_exits_of(self, id_: str):
        self.ords = [o for o in self.ords if not (o.isExit and (o.frm == id_ or o.frm == "") and self.pos_of(o.frm) == 0)]

    def _close_qty(self, q: float, px: float, id_: str, why: str):
        left, k = q, 0
        while left > 1e-9 and k < len(self.lots):
            l = self.lots[k]
            if id_ == "" or l.id == id_:
                take = min(abs(l.qty), left)
                sz = math.copysign(take, l.qty)
                self.closed.append(Closed(sz, l.px, px, l.bar, self.bar.i, l.id, why))
                self.cash += sz * (px - l.px) * self.pv - take * self.fee
                self.fills.append(dict(bar=self.bar.i, t=self.bar.t, side=-int(math.copysign(1, sz)), qty=take, px=px, why=why, id=l.id))
                left -= take
                if take >= abs(l.qty) - 1e-9:
                    self.lots.pop(k)
                else:
                    l.qty -= sz
                    k += 1
            else:
                k += 1
        if not self.lots:
            self.rounds += 1
        return q - left

    def _open_lot(self, id_: str, sq: float, px: float):
        self.lots.append(VLot(id_, sq, px, self.bar.i, abs(sq)))
        self.cash -= abs(sq) * self.fee
        self.fills.append(dict(bar=self.bar.i, t=self.bar.t, side=int(math.copysign(1, sq)), qty=abs(sq), px=px, why="entry", id=id_))

    def _drop_oca(self, oca: str):
        if oca:
            self.ords = [o for o in self.ords if o.oca != oca]

    def _exit_qty(self, o: VOrd, have: float) -> float:
        """qty_percent of the entry's OPENED size, qty, or all; never more than is open (TradingView)."""
        have = abs(have)
        if not isnan(o.pct):
            base = sum(l.oq for l in self.lots if o.frm == "" or l.id == o.frm)
            q = max(1, math.floor(base * o.pct / 100 + 0.5))
        elif not isnan(o.qty):
            q = o.qty
        else:
            q = have
        return min(q, have)

    def _execute(self, o: VOrd, px: float, why: str):
        if o.isExit:
            have = self.pos_of(o.frm)
            if have != 0:
                self._close_qty(self._exit_qty(o, have), px, o.frm, why)
                if self.pos_of(o.frm) == 0:
                    self._drop_exits_of(o.frm)
        else:
            p = self.pos()
            if p != 0 and math.copysign(1, p) != o.side:
                self._close_qty(abs(p), px, "", "reverse")
                self._drop_exits_of("")
                self._open_lot(o.id, o.side * o.qty, px)
            elif p == 0:
                self._open_lot(o.id, o.side * o.qty, px)
            elif len(self.lots) < max(1, self.pyr):
                self._open_lot(o.id, o.side * o.qty, px)
        self._drop_oca(o.oca)

    def trig(self, o: VOrd):
        """(live, side, stop, limit) with exit levels resolved from their entry's price."""
        s, l, side = o.stp, o.lim, o.side
        if o.isExit:
            have = self.pos_of(o.frm)
            if have == 0:
                return False, side, s, l
            d = 1 if have > 0 else -1
            side = -d
            ep = self.entry_px(o.frm)
            if not isnan(o.lossT):
                s = ep - d * o.lossT * self.tick
            if not isnan(o.profT):
                l = ep + d * o.profT * self.tick
        return True, side, s, l

    def process(self, bar: Bar):
        """Fill everything that triggers on `bar` (call before the strategy logic of that bar)."""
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
                    for lvl, is_stop in ((s, True), (l, False)):
                        if isnan(lvl):
                            continue
                        if is_stop:
                            hit = (cur if cur >= lvl else (lvl if tgt >= lvl else None)) if side == 1 else \
                                  (cur if cur <= lvl else (lvl if tgt <= lvl else None))
                        else:
                            hit = (cur if cur <= lvl else (lvl if tgt <= lvl else None)) if side == 1 else \
                                  (cur if cur >= lvl else (lvl if tgt >= lvl else None))
                        if hit is not None and (best is None or abs(hit - cur) < best[0]):
                            best = (abs(hit - cur), o, hit, is_stop, side)
                if best is None:
                    break
                _, o, hit, is_stop, side = best
                self.ords.remove(o)
                o.side = side
                self._execute(o, hit + (side * self.slip if is_stop else 0.0), ("stop " if is_stop else "limit ") + o.id)
                cur = hit                     # later orders of this bar are reached from the fill price on
            cur = tgt

    # ------------------------------------------------------------------ the strategy.* calls
    def entry(self, id_: str, side: int, qty: float, lim: float = NAN, stp: float = NAN, oca: str = ""):
        self.ords = [o for o in self.ords if not (o.id == id_ and not o.isExit)]
        o = VOrd(id_, "", side, qty, NAN, lim, stp, NAN, NAN, False, isnan(lim) and isnan(stp), oca)
        if o.isMkt and self.poc:
            self._execute(o, self.bar.c + side * self.slip, "entry")
        else:
            self.ords.append(o)

    def exit(self, id_: str, frm: str, qty: float = NAN, pct: float = NAN, profT: float = NAN, lossT: float = NAN,
             lim: float = NAN, stp: float = NAN):
        self.ords = [o for o in self.ords if not (o.id == id_ and o.isExit)]
        if not (isnan(profT) and isnan(lossT) and isnan(lim) and isnan(stp)):
            self.ords.append(VOrd(id_, frm, 0, qty, pct, lim, stp, profT, lossT, True, False, ""))

    def cancel(self, id_: str):
        self.ords = [o for o in self.ords if o.id != id_]

    def cancel_all(self):
        self.ords = []                         # strategy.cancel_all cancels the exit orders too

    def close_fill(self):
        """process_orders_on_close: a stop / limit already passed at this close fills at the close (TradingView;
        call after the strategy logic of every bar)."""
        if not self.poc:
            return
        for _ in range(20):
            hit = None
            for o in self.ords:
                if o.isMkt:
                    continue
                live, side, s, l = self.trig(o)
                if not live:
                    continue
                c = self.bar.c
                if not isnan(s) and (c >= s if side == 1 else c <= s):
                    hit = (o, side, True); break
                if not isnan(l) and (c <= l if side == 1 else c >= l):
                    hit = (o, side, False); break
            if hit is None:
                return
            o, side, is_stop = hit
            self.ords.remove(o)
            o.side = side
            self._execute(o, self.bar.c + (side * self.slip if is_stop else 0.0), ("stop " if is_stop else "limit ") + o.id)

    def close_all(self, now: bool = False, why: str = "close"):
        p = self.pos()
        if p == 0:
            return
        if now or self.poc:
            self._close_qty(abs(p), self.bar.c - math.copysign(1, p) * self.slip, "", why)
            self.ords.clear()
        else:
            self.ords.append(VOrd(why, "", 0, NAN, NAN, NAN, NAN, NAN, NAN, True, True, ""))
