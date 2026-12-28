"""
One sub-strategy, live. Its backtest (evalcore.py, in a worker process) says at every chart-bar close - and every minute
while a grains-engine trade is open - what it holds and which orders it has working; the live position follows:

  * on_snapshot  the held trade: size, stop and targets as the backtest manages it; its end -> market order.
                 A trade the backtest just entered -> market order (entries at the bar close, as it fills them).
  * on_price     working stop / limit entries and targets watched on the live price -> market order when touched.
  * stop loss    rests at IBKR as a STP order; if IBKR has none (refused, not placed yet) the desk watches it itself.

Not joined: a trade the backtest opened before the switch-on, one that is not fresh (desk was off), or one whose price
has run more than CHASE R away. A trade that ended live is never entered again.

All levels are prices of the signal series. The broker (desk.py over the Trading Hub; tests: a simulator) converts them
to the traded contract month and returns fills in real prices, which is what the P&L is made of.
"""
from __future__ import annotations

import copy
import datetime as dt
import logging
from typing import Optional

from desk.grains.sessions import is_open, next_minute

log = logging.getLogger("desk.grains")

DEFAULTS = dict(pos=0, avg=None, key=None, side=0, started=None, stop=None, exits=[], entries=[], next=None, book=None, live_t=None,
                enabled_at=None, note="", done=[], ghost=None, fills=[], expiry=None, asof=None, real=0.0, book_pos=0, today=None)
MINUTE = dt.timedelta(minutes=1)


def when(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s)


class Broker:
    """what a runner needs (signed quantities: + buy, - sell; levels = signal-series prices)"""

    def market(self, r: "Runner", qty: int, why: str) -> Optional[tuple]:     # -> (filled signed qty, real avg price) or None
        raise NotImplementedError

    def set_stop(self, r: "Runner", qty: int, level: Optional[float]):         # the resting stop; level None = cancel
        raise NotImplementedError

    def stop_filled(self, r: "Runner") -> Optional[tuple]:                     # -> (filled signed qty, real avg price) or None
        raise NotImplementedError

    def has_stop(self, r: "Runner") -> bool:
        raise NotImplementedError

    def price(self, r: "Runner") -> Optional[float]:                           # live price on the signal series
        raise NotImplementedError


class Runner:
    CHASE = 0.5                # R: an entry whose price ran further than this is skipped
    LATE = 3                   # minutes: a bar-close entry decided later than this is skipped

    def __init__(self, sub: dict, group: dict, broker: Broker, state: dict, pv: float = 1.0, on_fill=None):
        self.sub, self.group, self.id = sub, group, sub["id"]
        self.inst, self.tf = group["inst"], int(sub.get("tf") or group["tf"])
        self.broker, self.on_fill, self.pv, self.enabled = broker, on_fill, pv, False
        self.st = state
        for k, v in DEFAULTS.items():
            self.st.setdefault(k, copy.copy(v))

    # ------------------------------------------------------------------ orders
    def _booked(self, q: int, px: Optional[float], why: str, now: dt.datetime):
        """a real fill -> position, average price, realised P&L"""
        st = self.st; old = int(st["pos"]); new = old + q; real = 0.0
        if px is not None:
            if old == 0 or (old > 0) == (q > 0):
                st["avg"] = px if old == 0 or st["avg"] is None else (st["avg"] * abs(old) + px * abs(q)) / abs(new)
            else:
                real = (px - (st["avg"] if st["avg"] is not None else px)) * min(abs(q), abs(old)) * (1 if old > 0 else -1) * self.pv
                if (new > 0) != (old > 0):
                    st["avg"] = px if new else None
        st["pos"] = new; st["real"] = float(st["real"] or 0.0) + real
        f = dict(t=now.isoformat(timespec="seconds"), qty=q, px=px, why=why, pos=new, real=round(real, 2), key=st["key"], expiry=st["expiry"])
        st["fills"] = (st["fills"] + [f])[-20:]
        log.info(f"[{self.id}] {why}: {q:+d} @ {px} -> holding {new:+d}")
        if self.on_fill:
            self.on_fill(self, f)
        if new == 0:
            self._ended()

    def _skip(self, key, why: str = ""):
        if key:
            self.st["done"] = (self.st["done"] + [key])[-20:]
        if why:
            self.st["note"] = why

    def _ended(self):
        st = self.st
        self._skip(st["key"])
        if not st["key"] and st["started"]:            # its backtest trade is not known yet: recognise it when it shows up
            st["ghost"] = dict(side=st["side"], t=st["started"])
        st.update(key=None, side=0, started=None, stop=None, exits=[], avg=None)
        self.broker.set_stop(self, 0, None)
        st["expiry"] = None

    def _capped(self, target: int) -> int:
        """never more contracts than its backtest ever held, whatever the size calculation or the risk setting says"""
        cap = int(self.sub.get("max_qty") or 0)
        return max(-cap, min(cap, int(target))) if cap else int(target)

    def _go(self, target: int, why: str, now: dt.datetime) -> bool:
        q = self._capped(target) - int(self.st["pos"])
        if q == 0:
            return True
        got = self.broker.market(self, q, why)
        if not got or not got[0]:
            self.st["note"] = f"{why}: order not filled"
            return False
        self.st["note"] = ""
        self._booked(int(got[0]), got[1], why, now)
        return int(got[0]) == q

    def _sync_stop(self):
        p = int(self.st["pos"])
        if p:
            self.broker.set_stop(self, -p, self.st["stop"])

    def _enter(self, side: int, qty: int, key, stop, exits, why: str, now: dt.datetime) -> bool:
        st = self.st; px = self.broker.price(self); day = now.date().isoformat()
        n = st["today"][1] if st["today"] and st["today"][0] == day else 0
        if n >= int(self.sub.get("max_day") or 10):
            self._skip(key, f"no more entries today: {n} already, more than its backtest ever made - check it")
            return False
        if stop is not None and px is not None and (px <= stop if side > 0 else px >= stop):
            self._skip(key, f"{why}: skipped, the price is already past its stop")
            return False
        st["today"] = [day, n + 1]
        st.update(key=key, side=side, started=now.isoformat(timespec="seconds"), stop=stop, exits=[dict(e) for e in exits or []], book_pos=side * qty)
        self._go(side * qty, why, now)             # capped at max_qty
        if st["pos"] == 0:                             # nothing filled: not in it, and this one is not tried again
            self._skip(key)
            st.update(key=None, side=0, started=None, stop=None, exits=[], expiry=None)
            return False
        st["entries"], st["next"] = [], None
        self._sync_stop()
        return True

    # ------------------------------------------------------------------ live price
    def on_price(self, hi: float, lo: float, now: dt.datetime):
        st = self.st
        got = self.broker.stop_filled(self)
        if got:
            st["live_t"] = now.isoformat()
            self._booked(int(got[0]), got[1], "stop loss (IBKR)", now)
            self._sync_stop()
        if not is_open(self.inst, now):
            return
        nx = st["next"]
        if nx and now >= when(nx["after"]):
            self._at_open(nx, now)
        if st["pos"]:
            self._levels(hi, lo, now)
        elif self.enabled:
            self._entries(hi, lo, now)

    def _at_open(self, nx: dict, now: dt.datetime):
        st = self.st; tgt = int(nx["target"]); st["next"] = None
        if st["pos"] and (tgt == 0 or (tgt > 0) != (st["pos"] > 0)):
            st["live_t"] = now.isoformat()
            if not self._go(0, "exit at the open", now):
                st["next"] = nx                        # still holding: try again on the next cycle
                return
        late = now > when(nx["after"]) + self.LATE * MINUTE
        if tgt and self.enabled and not late and not (nx.get("key") and nx["key"] in st["done"]):
            st["live_t"] = now.isoformat()
            if st["pos"] == 0:
                self._enter(1 if tgt > 0 else -1, abs(tgt), nx.get("key"), nx.get("stop"), nx.get("exits"), "entry at the open", now)
            elif abs(tgt) > abs(st["pos"]):
                st["book_pos"] = tgt
                self._go(tgt, "add at the open", now); self._sync_stop()

    def _levels(self, hi: float, lo: float, now: dt.datetime):
        st = self.st; d = 1 if st["pos"] > 0 else -1; s = st["stop"]
        if s is not None and not self.broker.has_stop(self) and (lo <= s if d > 0 else hi >= s):
            st["live_t"] = now.isoformat()
            self._go(0, "stop loss (desk)", now)
            return
        for e in sorted(st["exits"], key=lambda e: e["px"] * d):
            if st["pos"] and (hi >= e["px"] if d > 0 else lo <= e["px"]):
                st["live_t"] = now.isoformat()
                if self._go(st["pos"] - d * min(int(e["qty"]), abs(st["pos"])), f"target {e['px']:g}", now) and st["pos"]:
                    st["exits"] = [x for x in st["exits"] if x is not e]
                    self._sync_stop()

    def _entries(self, hi: float, lo: float, now: dt.datetime):
        st = self.st
        for e in st["entries"]:
            if (e.get("key") and e["key"] in st["done"]) or e.get("add") or not (hi >= e["px"] if e["touch"] == "up" else lo <= e["px"]):
                continue
            px = self.broker.price(self)
            if e["stop"] and px is not None and e.get("dist") and (px - e["px"]) * e["side"] > self.CHASE * e["dist"]:
                self._skip(e.get("key"), "entry skipped: the price ran away from its level")
                continue
            st["live_t"] = now.isoformat()
            self._enter(e["side"], int(e["qty"]), e.get("key"), e.get("sl"), e.get("exits"), f"{'stop' if e['stop'] else 'limit'} entry {e['px']:g}", now)
            st["entries"] = []                         # one order of the pair filled (or failed): the other is off
            return

    # ------------------------------------------------------------------ what the backtest says (data up to asof)
    def on_snapshot(self, r: dict, asof: dt.datetime, now: dt.datetime):
        st = self.st
        if r.get("skip") or (st["asof"] and asof < when(st["asof"])):
            return
        if "error" in r:
            st["note"] = "backtest error - see the log"
            log.error(f"[{self.id}] evaluation failed:\n{r['error']}")
            return
        if st["live_t"] and asof <= when(st["live_t"]):
            return                                     # traded on the live price after this data ended: the next one knows it
        st["asof"] = asof.isoformat()
        b, full, open_ = r["book"], r["entries"] is not None, is_open(self.inst, now)
        if full:
            st["book"], st["entries"], st["next"] = b, [], None
            g = st["ghost"]
            if g and b and b["side"] == g["side"] and when(b["started"]) >= when(g["t"]) - (self.tf + 1) * MINUTE:
                self._skip(b["key"])
            st["ghost"] = None
        if st["pos"]:
            self._follow(r, b, open_, now)
        if full and st["pos"] == 0 and self.enabled and st["enabled_at"]:
            if b is None:
                st["entries"] = [e for e in r["entries"] if not (e.get("key") and e["key"] in st["done"])]
            elif b["pos"] and b["fresh"] and b["key"] not in st["done"] and when(b["started"]) >= when(st["enabled_at"]) - MINUTE:
                self._join(b, asof, open_, now)
        nx = r["next"] if full else None
        if nx and nx["target"] and b and st["pos"] == 0 and (nx["target"] > 0) == (b["side"] > 0):
            nx = None                                  # it adds to a trade this desk is not in (2026-12-21: bought 4 + 2 for an add of 2)
        if nx and (st["pos"] or self.enabled):
            st["next"] = dict(r["next"], after=next_minute(self.inst, asof).isoformat())

    def _follow(self, r: dict, b: Optional[dict], open_: bool, now: dt.datetime):
        st = self.st; h = r["held"]
        if r.get("replay") or st["key"] is None:       # replayed ports have no answer per trade: their book is it
            h = b if b and b["side"] == st["side"] else "closed"
            if h is b and st["key"] is None:
                st["key"] = b["key"]
        if h == "closed":
            if open_:
                if not self._go(0, "exit (backtest closed the trade)", now) and st["pos"]:
                    st["next"] = dict(target=0, after=now.isoformat())        # not filled: again on the next cycle
            else:
                st["next"] = dict(target=0, after=next_minute(self.inst, now).isoformat())
        elif isinstance(h, dict):
            want, had = int(h["pos"]), int(st["book_pos"] or 0)
            less = want == 0 or abs(want) < abs(st["pos"])
            more = self.enabled and abs(want) > abs(st["pos"]) and abs(want) > abs(had)       # the backtest added (never re-buy a target)
            if open_ and (less or more):
                self._go(want, "size as the backtest", now)
            st["book_pos"] = want
            if st["pos"]:
                st["stop"] = h["stop"] if h["stop"] is not None else st["stop"]
                left = abs(st["pos"]) < abs(want)      # a target already hit live, not yet in the backtest's data
                st["exits"] = st["exits"] if left else [dict(e) for e in h["exits"]]
                self._sync_stop()
        # "gone": it keeps the stop and targets it has

    def _join(self, b: dict, asof: dt.datetime, open_: bool, now: dt.datetime):
        st = self.st; px = self.broker.price(self)
        if px is not None and b["dist"] and (px - b["ep"]) * b["side"] > self.CHASE * b["dist"]:
            self._skip(b["key"], "entry skipped: the price ran away")
        elif not open_:                                # that bar ended the session: the first price after the pause
            st["next"] = dict(target=b["pos"], stop=b["stop"], exits=b["exits"], key=b["key"], after=next_minute(self.inst, now).isoformat())
        elif now - asof <= self.LATE * MINUTE:
            self._enter(b["side"], abs(b["pos"]), b["key"], b["stop"], b["exits"], "entry (bar close)", now)

    # ------------------------------------------------------------------ the signal series moved to another contract month
    def shift(self, jump: float):
        st = self.st
        if st["stop"] is not None:
            st["stop"] += jump
        for e in st["exits"]:
            e["px"] += jump
        st["entries"], st["next"], st["book"] = [], None, None      # armed again at the next bar close
        self._sync_stop()
