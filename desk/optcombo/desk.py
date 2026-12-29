"""
OptComboDesk - the "SPX Options" page: seven strategies that trade ES / NQ futures signals as 1 DTE SPX options.

One futures signal of a member strategy = one independent option trade (Unit), from the futures entry to the futures exit:
  sell   bullish: BUY a ~5 delta put (the hedge), then SELL the ~50 delta put.  Bearish: the same with calls.
  buy    bullish: BUY the ~50 delta call.  Bearish: the ~50 delta put.
While the futures trade is open:
  * the 50 delta option has lost 85 % of its opening price -> close it, open a new 50 delta one
  * the option's expiry day, 15:45 New York (early-close days: 15 minutes before the close) -> close it, open the next 1 DTE
Backtest: numba_backtest/{es,nq}_signals_spx (May 2022 - Dec 2026).

Orders: all are LIMIT orders, worked by the Trading Hub: first at the own side of the quote, then at the mid price, then at the
other side (every wait can be changed on the page). The hedge of a finished trade is sold at once at the bid (the hub has no
order type "market"; this fills like one) - or, once it has lost 90 % of its price, not sold at all: it expires.
Order of the legs: the hedge is bought before the short is opened and sold only after the short is closed, so the short is
never naked.

IBKR holds one net position per contract and account for all pages; before a closing order goes out the desk checks that the
position is still there (fits()).

Files: state/optcombo/config.json (settings), units.json (open trades), left.json (hedges left to expire), journal.jsonl, fills.jsonl
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from desk.optcombo.signals import DIR, SignalBook
from desk.premium.desk import MULT, NY, PremiumDesk, at, label
from desk.premium.strikes import Finder, num, option, quote
from desk.stocks import hours
from desk.store import append_jsonl, read_json, read_jsonl, write_json

log = logging.getLogger("desk.optcombo")
LIST = Path(__file__).resolve().parent / "strategies.json"
MAX_QTY = 20                      # lots per signal, whatever the page says
CONFIRM = 4.0                     # seconds the decay price must hold
JOIN_MINUTES = 30                 # a futures trade that is older than this when it is first seen is not joined
PICK_SECS = 45.0                  # a strike search is used this long
CROSS_WAIT = 60.0                 # an opening order that has not filled this long after the last step: new strike
BROKER_AGE = 3.0                  # seconds IBKR's positions are used again
DEFAULTS = {"enabled": False, "qty": 1, "account": None, "delta": 50, "hedge_delta": 5, "dte": 1, "decay_pct": 85, "hedge_skip_pct": 90,
            "roll_time": "15:45", "own_secs": 10, "mid_secs": 20, "cross": True, "night": True, "max_lots": 0, "off": []}
WHY = {"signal": "Futures trade closed", "manual": "Closed by you", "failed": "Could not be opened", "decay": "Premium decayed", "expiry": "Expiry day",
       "expired": "Expired", "byhand": "Closed by hand"}


def session_day(now: dt.datetime) -> dt.date:
    """The trading day an option trade opened now belongs to: from 16:00 on it is the next one (as in the backtest)."""
    d = now.date()
    if now.hour >= 16 or not hours.is_trading_day(d):
        d += dt.timedelta(days=1)
        while not hours.is_trading_day(d):
            d += dt.timedelta(days=1)
    return d


def market_open(now: dt.datetime, night: bool, expiry: Optional[str] = None) -> bool:
    """Can SPXW options trade now? Day 09:30-16:00; night: 20:15-09:25 before a trading day and 16:00-17:00 after a full day."""
    d, m = now.date(), now.hour * 60 + now.minute
    close = hours.close_minute(d)
    if close and 570 <= m < close:
        return True
    if not night or (expiry and expiry <= f"{d:%Y%m%d}" and m >= 570):
        return False
    if close and m < 565 or close == 960 and 960 <= m < 1020:
        return True
    return m >= 1215 and hours.is_trading_day(d + dt.timedelta(days=1))


def check(cfg: dict, old: Optional[dict] = None) -> dict:
    """Validated settings of one strategy; ValueError = plain text for the page."""
    c = {**DEFAULTS, **{k: v for k, v in {**(old or {}), **cfg}.items() if k in DEFAULTS}}
    try:
        for k in ("qty", "delta", "hedge_delta", "dte", "max_lots"):
            if float(c[k]) != int(float(c[k])):
                raise ValueError
            c[k] = int(float(c[k]))
        for k in ("decay_pct", "hedge_skip_pct", "own_secs", "mid_secs"):
            c[k] = float(c[k])
            if not math.isfinite(c[k]):
                raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Enter whole numbers only.") from None
    for k, lo, hi, what in (("qty", 1, MAX_QTY, "Quantity per signal"), ("delta", 20, 80, "Delta of the main option"), ("hedge_delta", 1, 30, "Delta of the hedge"),
                            ("dte", 0, 10, "DTE"), ("decay_pct", 0, 99, "The decay for a new strike"), ("hedge_skip_pct", 0, 100, "The decay to leave the hedge"),
                            ("own_secs", 0, 300, "Seconds at the own side"), ("mid_secs", 0, 600, "Seconds at the mid price"), ("max_lots", 0, 500, "Most lots at once")):
        if not lo <= c[k] <= hi:
            raise ValueError(f"{what} must be between {lo} and {hi}.")
    if c["hedge_delta"] >= c["delta"]:
        raise ValueError("The hedge must have a smaller delta than the option that is sold.")
    try:
        c["roll_time"] = f"{dt.datetime.strptime(str(c['roll_time'])[:5], '%H:%M'):%H:%M}"
    except ValueError:
        raise ValueError("The roll time must look like 15:45.") from None
    if not "09:45" <= c["roll_time"] <= "15:55":
        raise ValueError("The roll time must be between 09:45 and 15:55 New York time.")
    c["account"] = str(c["account"]).strip() if c["account"] else None
    for k in ("enabled", "cross", "night"):
        c[k] = bool(c[k])
    if not c["cross"] and not c["own_secs"] + c["mid_secs"]:
        raise ValueError("Give the limit order some seconds to fill, or let it cross the spread.")
    c["off"] = sorted({str(x) for x in c["off"] or []})
    return c


class Picker:
    """One strike search in the background: the strikes of one side around the wanted deltas (desk/premium/strikes.Finder)."""

    def __init__(self, hub, expiry: str, right: str, dte: int, targets, spot: Optional[float], known: dict):
        self.right, self.expiry, self.born, self.done_at = right, expiry, time.monotonic(), None
        self.finders = {}
        for t in targets:
            f = self.finders[t] = Finder(hub, expiry, dte, t)
            f.known, f._spot = known, spot
        self.error = ""

    def start(self) -> "Picker":
        threading.Thread(target=self._run, name="optcombo-strikes", daemon=True).start()
        return self

    def _run(self):
        try:
            spot = None
            for f in self.finders.values():
                f._spot = f._spot or spot
                spot = f.spot()
                if not spot:
                    self.error = "no SPX price from the hub yet"
                elif not f.search(self.right, spot):
                    self.error = "no option prices from IBKR yet"
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            log.error("strike search failed", exc_info=True)
        self.done_at = time.monotonic()

    def stop(self):
        for f in self.finders.values():
            f.stop()

    @property
    def old(self) -> bool:
        return self.done_at is not None and time.monotonic() - self.done_at > (5 if self.error else PICK_SECS)

    def strikes(self, target: float) -> Dict[float, int]:
        return dict(self.finders[target].found[self.right])

    def contracts(self) -> List[dict]:
        return [option(self.expiry, self.right, k, c) for t in self.finders for k, c in self.strikes(t).items()] if self.done_at else []


class Unit:
    """One futures signal traded with options. st = everything that is saved."""
    BLANK = {"main": None, "hedge": None, "order": None, "close": None, "stop": False, "attention": "", "cash": 0.0, "fees_qty": 0, "segs": 0,
             "fails": 0, "fills": 0, "first_fill": None, "want": None, "dry": False}

    def __init__(self, desk: "OptComboDesk", st: dict):
        self.desk, self.st = desk, {**self.BLANK, **st}
        self.note = self.error = ""
        self.retry_at: Optional[dt.datetime] = None
        self.hit: Optional[dt.datetime] = None
        self.short_checks = 0
        self.blind: Optional[dt.datetime] = None
        self.told = False

    # ---------------------------------------------------------------- small helpers
    @property
    def cfg(self) -> dict:
        return self.desk.cfg[self.st["combo"]]

    @property
    def sell(self) -> bool:
        return self.desk.defs[self.st["combo"]]["kind"] == "sell"

    @property
    def right(self) -> str:
        up = self.st["side"] > 0
        return ("P" if up else "C") if self.sell else ("C" if up else "P")

    @property
    def name(self) -> str:
        return f"{self.desk.defs[self.st['combo']]['name']} / {self.desk.signals.names.get(self.st['member'], self.st['member'])}"

    def qty(self, leg: str) -> int:
        """signed contracts held of a leg"""
        return int((self.st[leg] or {}).get("qty") or 0)

    def legs(self) -> List[dict]:
        return [x for x in (self.st["main"], self.st["hedge"]) if x]

    def say(self, text: str, level: str = "info"):
        self.desk.event(f"{self.name}: {text}", level)

    def alive(self) -> bool:
        p = self.desk.signals.get(self.st["member"])
        return bool(p and p["id"] == self.st["sig"])

    def later(self, now: dt.datetime, secs: float):
        self.retry_at = now + dt.timedelta(seconds=secs)

    def mid(self, leg: Optional[dict]) -> Optional[float]:
        return (self.desk.q(leg["con_id"]) or {}).get("mid") if leg else None

    def pnl(self) -> Optional[float]:
        """before commission; None while an option has no price"""
        v = self.st["cash"]
        for x in self.legs():
            if x["qty"]:
                m = self.mid(x)
                if m is None:
                    return None
                v += x["qty"] * m
        return v * MULT

    # ---------------------------------------------------------------- one step (every second)
    def step(self, now: dt.datetime):
        st = self.st
        if st["order"]:
            self._poll(now)
        if st["order"]:
            o = st["order"]
            if o["opening"] and not o["cancelled"] and (st["close"] or st["stop"] or not self.alive()):
                self._cancel()                        # the futures trade is over: do not open any more
            return
        if st["attention"]:
            self.note = "Needs attention"
            return
        if self._expired(now):
            return
        if not st["close"]:
            why = self._why_close(now)
            if why:
                st["close"] = why
                self.retry_at = None
                self.desk.save()
        if self.retry_at and now < self.retry_at:
            return
        if st["close"]:
            self._closing(now)
        elif self.qty("main") == 0 or (self.sell and abs(self.qty("main")) < self.qty("hedge")) or (not self.sell and self.qty("main") < st["qty"]):
            self._opening(now)
        else:
            self.note = ""

    def _why_close(self, now: dt.datetime) -> Optional[str]:
        st, c, m = self.st, self.cfg, self.st["main"]
        if st["stop"]:
            return "manual"
        if not self.alive():
            return "signal"
        leg = next((x for x in self.legs() if x["qty"]), None)
        if leg is None:
            return None
        day = now.date()
        roll = min(at(day, c["roll_time"]), at(day, "00:00") + dt.timedelta(minutes=max(0, hours.close_minute(day) - 15)))
        if leg["expiry"] == f"{day:%Y%m%d}" and now >= roll:
            return "expiry"
        q = self.desk.q(m["con_id"]) if m and m["qty"] else None
        open_ = market_open(now, c["night"], leg["expiry"])
        good = bool(q and q["ok"])
        self._watch_price(now, good or not open_)
        if c["decay_pct"] > 0 and good and open_ and q["mid"] <= (1 - c["decay_pct"] / 100) * m["entry"] + 1e-9:
            self.hit = self.hit or now
            if (now - self.hit).total_seconds() >= CONFIRM:
                return "decay"
        else:
            self.hit = None
        return None

    def _watch_price(self, now: dt.datetime, fine: bool):
        if fine:
            self.blind, self.told = None, False
            return
        self.blind = self.blind or now
        if not self.told and (now - self.blind).total_seconds() > 300:
            self.told = True
            self.say("no usable option price for 5 minutes: the decay rule cannot work", "warn")

    # ---------------------------------------------------------------- opening
    def _opening(self, now: dt.datetime):
        st, c = self.st, self.cfg
        held = next((x["expiry"] for x in self.legs() if x["qty"]), None)
        if not market_open(now, c["night"], held):
            self.note = "Waiting for the options market to open"
            return
        if self.desk.clock_bad:
            self.note = "This computer's clock is wrong: nothing is opened"
            return
        expiry = held or self.desk.expiry_after(session_day(now), c["dte"])
        if not expiry:
            self.note = "No expiry list from the hub yet"
            return
        day = now.date()
        if held is None and expiry == f"{day:%Y%m%d}" and now >= at(day, c["roll_time"]):
            self.note = "Too close to the expiry: waiting for the next one"
            return
        need = (not self.qty("main") and not st["main"]) or (self.sell and not self.qty("hedge") and not st["hedge"])
        if need and not self._pick(now, expiry):
            return
        self.note = ""
        if self.sell and self.qty("hedge") < st["qty"] and not self.qty("main"):
            self._send(now, "hedge", "BUY", st["qty"] - self.qty("hedge"), True)
        elif self.sell:
            self._send(now, "main", "SELL", self.qty("hedge") - abs(self.qty("main")), True)
        else:
            self._send(now, "main", "BUY", st["qty"] - self.qty("main"), True)

    def _pick(self, now: dt.datetime, expiry: str) -> bool:
        """the strikes nearest the wanted deltas (main at most 10 deltas away, hedge between 0.4 and 2 times its delta, as tested)"""
        st, c = self.st, self.cfg
        t, h = c["delta"] / 100, c["hedge_delta"] / 100
        p = self.desk.picker(expiry, self.right, c["dte"], (t, h) if self.sell else (t,))
        self.note = f"Looking for the strikes{': ' + p.error if p.error else ''}"
        if not p.done_at or p.error:
            return False

        def best(target, lo, hi, ok=lambda k: True):
            got = None
            for k, cid in p.strikes(target).items():
                q = self.desk.q(cid)
                if q and q["ok"] and q["delta_ok"] and lo - 1e-9 <= abs(q["delta"]) <= hi + 1e-9 and ok(k):
                    off = abs(abs(q["delta"]) - target)
                    if got is None or off < got[0]:
                        got = (off, k, cid, round(100 * abs(q["delta"]), 1))
            return got and {"right": self.right, "strike": got[1], "expiry": expiry, "con_id": got[2], "qty": 0, "entry": None, "delta": got[3], "paid": 0.0}

        beyond = (lambda a, b: a < b) if self.right == "P" else (lambda a, b: a > b)       # hedge strike further out than the main one
        hedge = st["hedge"] if self.qty("hedge") else None
        main = best(t, t - 0.10, t + 0.10, (lambda k: beyond(hedge["strike"], k)) if hedge else (lambda k: True))
        if main is None:
            self.note = f"No good price for a {c['delta']} delta option yet"
            return False
        if self.sell and hedge is None:
            hedge = best(h, 0.4 * h, 2 * h, lambda k: beyond(k, main["strike"]))
            if hedge is None:
                self.note = f"No good price for a {c['hedge_delta']} delta hedge yet"
                return False
        st["main"], st["hedge"] = main, hedge
        self.desk.save()
        return True

    # ---------------------------------------------------------------- closing
    def _closing(self, now: dt.datetime):
        st, c = self.st, self.cfg
        m, h = st["main"], st["hedge"]
        held = next((x["expiry"] for x in self.legs() if x["qty"]), None)
        if held is None:
            self._closed(now)
            return
        if not market_open(now, True, held):          # (a close does not wait for the day session)
            self.note = "Closing as soon as the options market opens"
            return
        self.note = ""
        if self.qty("main"):
            if self._there(now, m):
                self._send(now, "main", "BUY" if m["qty"] < 0 else "SELL", abs(m["qty"]), False)
            return
        q = self.desk.q(h["con_id"])
        gone = q and q["mid"] is not None and q["mid"] <= (1 - c["hedge_skip_pct"] / 100) * h["entry"] + 1e-9
        no_bid = q and q["ask"] and q["ask"] <= 0.25 and not (q["bid"] and q["bid"] > 0)
        if gone or no_bid:
            self._leave(now, q["mid"])
        elif self._there(now, h):
            self._send(now, "hedge", "SELL", h["qty"], False, market=True)

    def _leave(self, now: dt.datetime, mid: Optional[float]):
        """the hedge is worth next to nothing: no order, it expires"""
        h = self.st["hedge"]
        self.desk.left.append({**h, "account": self.st["account"], "combo": self.st["combo"], "member": self.st["member"], "since": now.isoformat(timespec="seconds")})
        self.say(f"hedge {label(h)} (bought at {h['entry']:.2f}, now {mid or 0:.2f}) is not sold: left to expire")
        self.st["hedge"] = None
        self.desk.save()
        self._closing(now)

    def _closed(self, now: dt.datetime):
        """all options of this round are gone: open the next round, or the trade is over"""
        st = self.st
        why = st["close"]
        st.update(main=None, hedge=None)
        self.hit = None
        if why in ("decay", "expiry", "expired") and self.alive() and not st["stop"]:
            st["close"] = None
            self.desk.save()
            return
        if why in ("decay", "expiry", "expired"):
            why = "manual" if st["stop"] else "signal"
        if st["fills"]:
            pnl = st["cash"] * MULT
            append_jsonl(self.desk.journal, {
                "id": st["id"], "combo": st["combo"], "name": self.desk.defs[st["combo"]]["name"], "member": st["member"],
                "signal": self.desk.signals.names.get(st["member"], st["member"]), "side": st["side"], "what": st["want"], "qty": st["qty"],
                "rounds": st["segs"], "opened": st["first_fill"], "closed": now.isoformat(timespec="seconds"), "result": WHY.get(why, why), "pnl": round(pnl, 2),
                "contracts": st["fees_qty"], "account": st["account"], "dry_run": self.desk.s.dry_run})
            self.say(f"trade finished ({WHY.get(why, why).lower()}), P&L ${pnl:,.0f} before commission")
        else:
            self.say(f"nothing was opened ({WHY.get(why, why).lower()})", "warn" if why == "failed" else "info")
        self.desk.drop(self)

    def _there(self, now: dt.datetime, leg: dict) -> bool:
        """is what we want to close still at IBKR? Three looks, then a person has to check (a blind order could open a new position)"""
        if self.desk.fits(self.st["account"], leg["con_id"]):
            self.short_checks = 0
            return True
        self.short_checks += 1
        self.later(now, 5)
        if self.short_checks >= 3:
            self.not_there(leg)
        return False

    def not_there(self, leg: dict):
        got, _ = self.desk.broker(self.st["account"], leg["con_id"])
        self.alarm(f"IBKR shows {got:+d} of {label(leg)} in {self.st['account']}, but the strategies of this page hold "
                   f"{self.desk.held(self.st['account'], leg['con_id']):+d}. No order goes out for this trade until you have checked the position in TWS.")

    def alarm(self, text: str):
        self.st["attention"] = text
        self.desk.save()
        self.say(text, "error")

    def _expired(self, now: dt.datetime) -> bool:
        """options that expired (the desk was off, or they could not be closed): booked at their value at the SPX close"""
        for leg in ("main", "hedge"):
            x = self.st[leg]
            if not x or not x["qty"]:
                continue
            day = dt.datetime.strptime(x["expiry"], "%Y%m%d").date()
            if now < at(day, "00:00") + dt.timedelta(minutes=hours.close_minute(day) or 960):
                continue
            spx = self.desk.spx_close(day, now)
            if spx is None:
                self.note = f"{label(x)} has expired, waiting for the SPX close"
                return True
            v = self.desk.worth(x, spx)
            self.say(f"{label(x)} expired, worth {v:.2f} (SPX closed at {spx:,.2f})", "warn")
            self._book(leg, -x["qty"], v, now, "expired")
            self.st["close"] = self.st["close"] or "expired"
            self.desk.save()
        return False

    # ---------------------------------------------------------------- orders
    def _send(self, now: dt.datetime, leg: str, action: str, qty: int, opening: bool, market: bool = False):
        st, c = self.st, self.cfg
        if qty <= 0 or self._other_side(now, leg, action, opening):
            return
        if opening:
            self.desk.baseline(st["account"], st[leg]["con_id"])
        own, mid = (0, 0) if market else (c["own_secs"], c["mid_secs"])
        wait = own + mid + (CROSS_WAIT if c["cross"] else 0)
        if opening and not c["cross"]:
            mid = 3600                                # stays at the mid price; cancelled after `wait` seconds, then a new strike
        key = self.desk.hub.order_key(f"{st['id']}_{leg}_{uuid.uuid4().hex[:8]}", st["account"])
        # saved BEFORE it is sent: after a crash this key is looked up at the hub, a second order is never sent
        st["order"] = {"key": key, "leg": leg, "action": action, "qty": int(qty), "opening": opening, "own": own, "mid": mid, "wait": wait,
                       "sent": now.isoformat(), "acked": False, "cancelled": False}
        self.retry_at = None
        self.desk.save()
        self._submit(now)

    def _other_side(self, now: dt.datetime, leg: str, action: str, opening: bool) -> bool:
        """IBKR refuses an order while one in the other direction works on the same option in the same account (error 201): wait
        for that one. A close goes first: an opening order in its way is cancelled and looks for its strike again."""
        cid = self.st[leg]["con_id"]
        for u in self.desk.units:
            o = u.st["order"]
            if u is self or not o or u.st["account"] != self.st["account"] or o["action"] == action or (u.st[o["leg"]] or {}).get("con_id") != cid:
                continue
            if o["opening"] and not opening and not o["cancelled"]:
                u._cancel()
            self.note = f"Waiting for the order of {u.name} on the same option"
            self.later(now, 1)
            return True
        return False

    def _submit(self, now: dt.datetime):
        o, hub = self.st["order"], self.desk.hub
        x = self.st[o["leg"]]
        if self.desk.s.dry_run:                       # practice: filled at the mid price
            m = self.mid(x)
            self._done(now, o["qty"] if m is not None else 0, m, "no price")
            return
        body = hub.order(o["key"], option(x["expiry"], x["right"], x["strike"], x["con_id"]), o["action"], o["qty"], not o["opening"], self.st["account"])
        body["chase_bid_secs"], body["chase_mid_secs"] = o["own"], o["mid"]
        res = hub.submit_batch(o["key"], [body])
        if res is None or res.get("_status", 0) >= 500:
            return                                    # no answer: _poll finds out, the same key is used again
        err = str((res.get("errors") or {}).get(o["key"], ""))
        if res.get("accepted") or "already submitted" in err:
            o["acked"] = True
            self.desk.save()
            log.info(f"[{self.st['id']}] {o['action']} {o['qty']} {label(x)} sent to {self.st['account']}")
        else:
            self._done(now, 0, None, err or str(res.get("_text") or res), refused=True)

    def _poll(self, now: dt.datetime):
        o = self.st["order"]
        if self.desk.s.dry_run:
            self._submit(now)
            return
        got = self.desk.hub.order_status(o["key"])
        if not got:
            return
        status = str(got.get("status", "")).upper()
        age = (now - dt.datetime.fromisoformat(o["sent"])).total_seconds()
        if status == "NOT_FOUND":
            if not o["acked"]:
                if o["opening"] and (o["cancelled"] or age > 20):      # it never reached the hub: too late for this price
                    self._done(now, 0, None, "the hub did not take the order")
                else:
                    self._submit(now)
                return
            x = self.st[o["leg"]]
            self.st["order"] = None
            self.alarm(f"The hub lost an order ({o['action']} {o['qty']} {label(x)}). Check in TWS whether it was filled. If it was NOT, press 'Position is "
                       f"correct'. If it was, close this trade's options in TWS and press 'I closed it by hand'.")
            return
        o["acked"] = True
        if status in ("FILLED", "CANCELLED"):
            code = str(got.get("failure_code") or "")
            self._done(now, int(got.get("filled_qty") or 0), num(got.get("avg_fill_price")), str(got.get("error_msg") or code or status.lower()),
                       refused=code.startswith("IBKR_REJECTED") or code in ("IBKR_NOT_ALLOWED", "INVALID_CONTRACT", "UNKNOWN_ACCOUNT"), code=code)
        elif o["opening"] and not o["cancelled"] and age > o["wait"]:
            self._cancel()

    def _cancel(self):
        o = self.st["order"]
        o["cancelled"] = True
        self.desk.save()
        if not self.desk.s.dry_run:
            self.desk.hub.cancel(o["key"])

    def _book(self, leg: str, q: int, px: float, now: dt.datetime, why: str):
        """q signed contracts of a leg traded at px"""
        st, x = self.st, self.st[leg]
        if x["qty"] * q >= 0:                         # opened
            n = abs(x["qty"]) + abs(q)
            x["entry"] = ((x["entry"] or 0.0) * abs(x["qty"]) + px * abs(q)) / n
        x["qty"] += q
        st["cash"] -= q * px
        if why != "expired":
            st["fees_qty"] += abs(q)
        st["fills"] += 1
        st["first_fill"] = st["first_fill"] or now.isoformat(timespec="seconds")
        self.desk.forget_broker()
        append_jsonl(self.desk.fills, {"t": now.isoformat(timespec="seconds"), "unit": st["id"], "combo": st["combo"], "member": st["member"], "leg": leg, "qty": q,
                                       "px": px, "what": label(x), "why": why, "account": st["account"], "dry_run": self.desk.s.dry_run})

    def _done(self, now: dt.datetime, filled: int, px: Optional[float], why: str, refused: bool = False, code: str = ""):
        """the order is finished: book what filled"""
        st = self.st
        o, st["order"] = st["order"], None
        x, leg = st[o["leg"]], o["leg"]
        if filled:
            p = px if px is not None else (self.mid(x) or x["entry"] or 0.0)
            before = x["qty"]
            self._book(leg, filled if o["action"] == "BUY" else -filled, p, now, st["close"] or "open")
            st["fails"] = 0
            if o["opening"] and leg == "main" and not before:
                st["segs"] += 1
                st["want"] = ("Short " if self.sell else "Long ") + {"C": "calls", "P": "puts"}[x["right"]]
            self.say(f"{'bought' if o['action'] == 'BUY' else 'sold'} {filled} {label(x)} at {p:.2f}" + ("" if o["opening"] else f" ({WHY.get(st['close'], '').lower()})"))
        if filled < o["qty"]:
            if o["opening"]:
                if not x["qty"]:
                    st[leg] = None                    # not opened: look for the strike again
                if refused:
                    st["fails"] += 1
                    self.say(f"{o['action'].lower()} order for {label(x)} refused: {why}", "warn")
                    self.later(now, 20)
                    if st["fails"] >= 3:
                        st["close"] = "failed"
                        self.say("three orders were refused: this signal is not traded, what was bought is closed again", "error")
                else:
                    self.later(now, 3)
                    log.info(f"[{st['id']}] {o['action']} {label(x)}: {filled} of {o['qty']} filled ({why}), looking again")
            elif leg == "hedge" and code in ("NO_BID", "NO_MARKET_PRICE") and x["qty"]:
                if code == "NO_BID":
                    self._leave(now, 0.0)
                    return
                self.later(now, 15)
            else:
                st["fails"] += 1
                self.later(now, min(60, 5 * st["fails"]))
                if st["fails"] in (1, 5) or st["fails"] % 20 == 0:
                    self.say(f"{label(x)} is not closed yet ({why}), trying again", "error" if st["fails"] >= 5 else "warn")
        self.desk.save()

    # ---------------------------------------------------------------- what the page shows
    def view(self, now: dt.datetime) -> dict:
        st, d = self.st, self.desk
        legs = []
        for k in ("main", "hedge"):
            x = st[k]
            if x and (x["qty"] or (st["order"] and st["order"]["leg"] == k)):
                q = d.q(x["con_id"]) or {}
                legs.append({"leg": k, "what": label(x), "qty": x["qty"], "entry": x["entry"], "now": q.get("mid"), "bid": q.get("bid"), "ask": q.get("ask"),
                             "fresh": bool(q.get("ok")), "delta": x["delta"]})
        o = st["order"]
        if st["attention"]:
            text, tone = "Needs attention", "warn"
        elif o:
            text = f"{'Buying' if o['action'] == 'BUY' else 'Selling'} the {'hedge' if o['leg'] == 'hedge' else 'option'}"
            tone = "trade"
        elif st["close"]:
            text, tone = self.note or "Closing", "trade"
        else:
            text, tone = (self.note, "idle") if self.note else ("In a trade", "trade")
        return {"id": st["id"], "member": st["member"], "signal": d.signals.names.get(st["member"], st["member"]), "side": st["side"], "opened": st["opened"],
                "qty": st["qty"], "account": st["account"], "legs": legs, "rounds": st["segs"], "pnl": self.pnl() if st["fills"] else None,
                "status": {"text": text, "tone": tone}, "attention": st["attention"], "error": self.error, "closing": bool(st["close"] or st["stop"])}


class OptComboDesk(PremiumDesk):
    """The hub link, expiry list, quotes and the loop thread are those of the Premium Breakout desk."""
    TITLE = "SPX Options"

    def __init__(self, engine, hub=None, premium=None, workers: bool = True):
        self.engine, self.s = engine, engine.s
        self.algo_id = f"{self.s.algo_id}_spxopt"
        self.hub = hub or self.make_hub()
        self.lock = threading.RLock()
        self.journal, self.fills = DIR / "journal.jsonl", DIR / "fills.jsonl"
        self.clock = lambda: dt.datetime.now(NY).replace(tzinfo=None)
        self.px: Dict[int, tuple] = {}
        self.linked = self.registered = self.clock_bad = False
        self.hub_text = "Connecting…"
        self.expiries: List[str] = []
        self._expiries_next = self._health_next = self._reconcile_next = 0.0
        self.running = False
        self.last_cycle_wall = 0.0
        self.problems: List[str] = []
        self.premium = premium
        self.defs: Dict[str, dict] = {d["id"]: d for d in json.loads(LIST.read_text(encoding="utf-8"))}
        saved = read_json(DIR / "config.json") or {}
        self.cfg: Dict[str, dict] = {}
        for k in self.defs:
            try:
                self.cfg[k] = check(saved.get(k) or {})
            except ValueError as exc:
                self.cfg[k] = dict(DEFAULTS, off=[])
                self.problems.append(f"{self.defs[k]['name']}: saved settings not usable ({exc}) - standard settings, switched off")
        st = read_json(DIR / "units.json") or {}
        self.seen: Dict[str, dict] = st.get("seen") or {}            # combo -> {member: the last signal it dealt with}
        self.outside: Dict[str, int] = st.get("outside") or {}       # "account|con_id" -> contracts others held before we traded it
        self.left: List[dict] = read_json(DIR / "left.json") or []   # hedges left to expire
        self.signals = SignalBook(engine, [m for d in self.defs.values() for m in d["members"]], workers)
        for m in self.signals.missing:
            self.problems.append(f"signal strategy {m} is not in the catalog: it is not traded")
        self.units: List[Unit] = []
        for u in st.get("units") or []:
            if bool(u.get("dry")) != bool(self.s.dry_run):           # a practice trade must never be closed with a real order (or the other way round)
                self.problems.append(f"{u.get('id')}: opened in {'practice' if u.get('dry') else 'live'} mode, the desk runs in the other one - not managed"
                                     + ("" if u.get("dry") else ", check it in TWS"))
            elif u.get("combo") not in self.defs:
                self.problems.append(f"{u.get('id')}: its strategy does not exist any more - check its options in TWS")
            else:
                self.units.append(Unit(self, u))
        self.pickers: Dict[tuple, Picker] = {}
        self._spot: Optional[float] = None
        self._spot_at = -1e9
        self.known: Dict[str, dict] = {}                             # expiry -> contracts IBKR has told us (saves a second each)
        self._closes: Dict[str, float] = {}
        self._closes_at = -1e9
        self._pos: Dict[str, tuple] = {}
        self._mismatch: Dict[tuple, int] = {}
        self._last = ""

    # ================================================================ small helpers
    def make_hub(self):
        from desk.hub import Hub
        return Hub(self.s.hub_url, self.s.hub_api_key, self.algo_id, self.default_account)

    def save_cfg(self):
        write_json(DIR / "config.json", self.cfg)

    def save(self):
        blob = {"units": [u.st for u in self.units], "seen": self.seen, "outside": self.outside}
        text = json.dumps([blob, self.left], default=str)
        if text != self._last:
            write_json(DIR / "units.json", blob)
            write_json(DIR / "left.json", self.left)
            self._last = text

    def drop(self, u: Unit):
        self.units = [x for x in self.units if x is not u]
        self.save()

    def expiry_after(self, day: dt.date, n: int) -> Optional[str]:
        """n DTE seen from trading day `day`: the n-th listed expiry after it (0 = that day)"""
        d = f"{day:%Y%m%d}"
        if n == 0:
            return d if d in self.expiries else None
        after = [e for e in self.expiries if e > d]
        return after[n - 1] if len(after) >= n else None

    def picker(self, expiry: str, right: str, dte: int, targets: tuple) -> Picker:
        key = (expiry, right, targets)
        p = self.pickers.get(key)
        if p is None or p.old:
            if time.monotonic() - self._spot_at > 1800:           # where the search starts; it corrects itself, but not from last week's price
                self._spot, self._spot_at = None, time.monotonic()
            p = self.pickers[key] = Picker(self.make_hub(), expiry, right, dte, targets, self._spot, self.known.setdefault(expiry, {})).start()
        return p

    def units_of(self, combo: str) -> List[Unit]:
        return [u for u in self.units if u.st["combo"] == combo]

    def _account(self, c: dict) -> str:
        return c["account"] or self.default_account

    # ---------------------------------------------------------------- what IBKR holds
    def held(self, account: str, con_id: int) -> int:
        """contracts this page holds of an option (the hedges left to expire included)"""
        if self.s.dry_run:
            return 0
        return (sum(x["qty"] for u in self.units if u.st["account"] == account for x in u.legs() if x["con_id"] == con_id)
                + sum(x["qty"] for x in self.left if x["account"] == account and x["con_id"] == con_id))

    def forget_broker(self):
        self._pos.clear()

    def broker(self, account: str, con_id: int) -> tuple:
        """(what IBKR holds of this option without the Premium Breakout page's, known?)"""
        if self.s.dry_run:
            return 0, False
        t, rows = self._pos.get(account, (-1e9, None))
        if time.monotonic() - t > BROKER_AGE:
            rows = self.hub.positions("SPX", account=account, sec_type="OPT")
            self._pos[account] = (time.monotonic(), rows)
        if rows is None:
            return 0, False
        n = sum(int(round(float(a["qty"]))) for p in rows if int(p.get("con_id") or 0) == con_id for a in p.get("accounts") or [] if a.get("account") == account)
        return n - (self.premium.ours(account, con_id) if self.premium else 0), True

    def baseline(self, account: str, con_id: int):
        """before our first order for an option: how many others hold already"""
        key = f"{account}|{con_id}"
        if self.held(account, con_id) or self._working(account, con_id) != (0, 0):
            return
        n, known = self.broker(account, con_id)
        self.outside[key] = n if known else 0

    def _working(self, account: str, con_id: int) -> tuple:
        """(sells, buys) of our orders now working for this option: what may or may not be in IBKR's number yet"""
        lo = hi = 0
        for u in self.units:
            o = u.st["order"]
            if o and u.st["account"] == account and u.st[o["leg"]] and u.st[o["leg"]]["con_id"] == con_id:
                if o["action"] == "BUY":
                    hi += o["qty"]
                else:
                    lo -= o["qty"]
        return lo, hi

    def fits(self, account: str, con_id: int) -> bool:
        """Is what this page holds still at IBKR? True too when the hub cannot say (then nothing better is known)."""
        got, known = self.broker(account, con_id)
        ours = self.held(account, con_id)
        if not known or ours == 0:
            return True
        lo, hi = self._working(account, con_id)
        out = self.outside.get(f"{account}|{con_id}", 0)
        return ours + lo <= got - out <= ours + hi or (ours + lo > 0 and got >= ours) or (ours + hi < 0 and got <= ours)

    # ---------------------------------------------------------------- expiry
    def spx_close(self, day: dt.date, now: dt.datetime) -> Optional[float]:
        """official close of the SPX index on `day`, None = not known yet"""
        k = day.isoformat()
        if k in self._closes:
            return self._closes[k]
        if now < at(day, "00:00") + dt.timedelta(minutes=(hours.close_minute(day) or 960) + 20) or time.monotonic() - self._closes_at < 300:
            return None
        self._closes_at = time.monotonic()
        for b in self.hub.history("SPX", "CBOE", "1 day", "1 M", sec_type="IND") or []:
            self._closes[str(b.get("time"))[:10]] = num(b.get("close"))
        return self._closes.get(k)

    @staticmethod
    def worth(x: dict, spx: float) -> float:
        return max(0.0, (spx - x["strike"]) * (1 if x["right"] == "C" else -1))

    def _left_expired(self, now: dt.datetime):
        for x in list(self.left):
            day = dt.datetime.strptime(x["expiry"], "%Y%m%d").date()
            if now < at(day, "17:00"):
                continue
            spx = self.spx_close(day, now)
            if spx is None:
                continue
            v = self.worth(x, spx)
            if v > 0:
                name = self.defs.get(x["combo"], {}).get("name", x["combo"])
                append_jsonl(self.journal, {"id": "left", "combo": x["combo"], "name": name, "member": x["member"], "signal": self.signals.names.get(x["member"], x["member"]),
                                            "side": 0, "what": "Hedge left to expire", "qty": x["qty"], "rounds": 0, "opened": x["since"], "closed": f"{day}T16:00:00",
                                            "result": f"Expired worth {v:.2f}", "pnl": round(v * x["qty"] * MULT, 2), "contracts": 0, "account": x["account"], "dry_run": self.s.dry_run})
                self.event(f"{name}: the hedge {label(x)} that was left to expire was worth {v:.2f}")
            self.left.remove(x)
        today = now.date() - dt.timedelta(days=1)
        live = {f"{u.st['account']}|{x['con_id']}" for u in self.units for x in u.legs()} | {f"{x['account']}|{x['con_id']}" for x in self.left}
        if self._outside_day != today:
            self._outside_day = today
            self.outside = {k: v for k, v in self.outside.items() if k in live}
        self.save()

    _outside_day = None

    # ================================================================ controls (API)
    def _get(self, cid: str) -> dict:
        return self.defs[cid]

    def edit(self, cid: str, cfg: dict) -> str:
        with self.lock:
            d, old = self._get(cid), self.cfg[cid]
            c = check({k: v for k, v in cfg.items() if k != "enabled"}, old)
            bad = [m for m in c["off"] if m not in d["members"]]
            if bad:
                raise ValueError(f"{', '.join(bad)} is not a signal of {d['name']}.")
            if len(c["off"]) == len(d["members"]):
                raise ValueError("At least one signal must stay on.")
            if c["account"] and c["account"] != old["account"]:
                c["account"] = self.engine._check_account(c["account"])
            for m in set(old["off"]) - set(c["off"]):                       # switched on again: not in the middle of a trade
                self._mark(cid, m)
            self.cfg[cid] = c
            self.save_cfg()
            self.save()
            return "Saved." + (" Open trades keep their quantity and account." if self.units_of(cid) and (c["qty"], c["account"]) != (old["qty"], old["account"]) else "")

    def _mark(self, cid: str, member: str):
        """the futures trade that is open now is not joined"""
        p = self.signals.get(member)
        self.seen.setdefault(cid, {})[member] = p["id"] if p else None

    def set_enabled(self, cid: str, on: bool, mode: str = "after_trade"):
        """off: 'after_trade' = open trades go on until their futures signal ends, 'close_now' = they are closed at once"""
        with self.lock:
            d = self._get(cid)
            if on and not self.cfg[cid]["enabled"]:
                for m in d["members"]:
                    self._mark(cid, m)
            self.cfg[cid]["enabled"] = bool(on)
            self.save_cfg()
            if not on and mode == "close_now":
                for u in self.units_of(cid):
                    self._stop_unit(u)
            self.save()
            n = len(self.units_of(cid))
            self.event(f"{d['name']}: switched {'on' if on else 'off'}" + ("" if on or not n else f" - {n} open trade(s) " + (
                "are being closed" if mode == "close_now" else "go on until their futures signal ends")))

    @staticmethod
    def _stop_unit(u: Unit):
        u.st["stop"] = True
        u.retry_at = None

    def close_unit(self, uid: str):
        with self.lock:
            u = next((u for u in self.units if u.st["id"] == uid), None)
            if u is None:
                raise ValueError("This trade is closed already.")
            self._stop_unit(u)
            self.save()
            u.say("closing the trade (button)")

    def close_combo(self, cid: str):
        with self.lock:
            self._get(cid)
            for u in self.units_of(cid):
                self._stop_unit(u)
            self.save()
            self.event(f"{self.defs[cid]['name']}: closing its open trades (button)")

    def close_all(self):
        with self.lock:
            for cid in self.defs:
                if self.cfg[cid]["enabled"] or self.units_of(cid):
                    self.set_enabled(cid, False, "close_now")
            self.event("SPX Options: everything switched off, open trades are being closed", "warn")

    def resolve_attention(self, uid: str, how: str):
        """correct = the options are there, carry on | closed_by_hand = forget this trade, no order"""
        with self.lock:
            u = next((u for u in self.units if u.st["id"] == uid), None)
            if u is None:
                raise ValueError("This trade is closed already.")
            u.st["attention"] = ""
            u.short_checks, u.retry_at = 0, None
            self._mismatch.clear()
            self.forget_broker()
            u.say(f"attention cleared ({how.replace('_', ' ')})")
            cons = [x["con_id"] for x in u.legs()]
            if how == "closed_by_hand":
                now = self.clock()
                for leg in ("main", "hedge"):
                    x = u.st[leg]
                    if x and x["qty"]:
                        m = u.mid(x)
                        u._book(leg, -x["qty"], m if m is not None else x["entry"], now, "byhand")
                u.st.update(order=None, close="byhand", stop=True)
                u._closed(now)
            for cid in cons:                          # what IBKR shows now is right: the rest belongs to others
                got, known = self.broker(u.st["account"], cid)
                if known:
                    self.outside[f"{u.st['account']}|{cid}"] = got - self.held(u.st["account"], cid)
            self.save()

    # ================================================================ loop
    def start(self):
        self.signals.start()
        self.running = True
        threading.Thread(target=self._run, name="optcombo", daemon=True).start()

    def stop(self):
        self.running = False
        with self.lock:
            for p in self.pickers.values():
                p.stop()
            self.save()
            if self.registered and not any(u.st["order"] for u in self.units):
                self._deregister()
        self.signals.stop()

    def cycle(self):
        now = self.clock()
        on = {cid for cid, c in self.cfg.items() if c["enabled"]}
        need = {m for cid in on for m in self.defs[cid]["members"] if m not in self.cfg[cid]["off"]} | {u.st["member"] for u in self.units}
        self.signals.want(need)
        self.signals.tick()
        self._new_units(now, on)
        self._link(bool(on or self.units))
        if not self.linked:
            return
        self._expiry_list()
        self._price(now)
        for u in list(self.units):
            try:
                u.step(now)
                u.error = ""
            except Exception as exc:  # noqa: BLE001
                u.error = f"{type(exc).__name__}: {exc}"
                log.error(f"[{u.st['id']}] step failed:\n" + traceback.format_exc())
        for k in [k for k, p in self.pickers.items() if p.old]:
            self._spot = next((f._spot for f in self.pickers[k].finders.values() if f._spot), self._spot)
            del self.pickers[k]
        self._left_expired(now)
        if time.monotonic() >= self._reconcile_next:
            self._reconcile()

    def _new_units(self, now: dt.datetime, on: set):
        for cid in sorted(on):
            c, d = self.cfg[cid], self.defs[cid]
            seen = self.seen.setdefault(cid, {})
            for m in d["members"]:
                p = self.signals.get(m)
                if m in c["off"] or p is None or seen.get(m) == p["id"]:
                    continue
                seen[m] = p["id"]
                name = self.signals.names.get(m, m)
                if self._age(p["opened"], now) > JOIN_MINUTES * 60:
                    self.event(f"{d['name']}: the {name} trade is older than {JOIN_MINUTES} minutes, not joined", "warn")
                    continue
                lots = sum(u.st["qty"] for u in self.units_of(cid))
                if c["max_lots"] and lots + c["qty"] > c["max_lots"]:
                    self.event(f"{d['name']}: {name} signal not traded, {lots} lots are open (most at once: {c['max_lots']})", "warn")
                    continue
                self.units.append(Unit(self, {"id": f"{cid}-{uuid.uuid4().hex[:6]}", "combo": cid, "member": m, "sig": p["id"], "side": p["side"], "qty": c["qty"],
                                              "opened": now.isoformat(timespec="seconds"), "account": self._account(c), "dry": bool(self.s.dry_run)}))
                self.event(f"{d['name']}: {name} is {'long' if p['side'] > 0 else 'short'} {d['market']}, opening {c['qty']} lot(s) of SPX options")
        self.save()

    @staticmethod
    def _age(opened, now: dt.datetime) -> float:
        """seconds since a signal's entry (UTC with offset from the futures desk, New York time from the mean reversion desk)"""
        try:
            t = dt.datetime.fromisoformat(str(opened))
        except ValueError:
            return 0.0
        return (now - (t.astimezone(NY).replace(tzinfo=None) if t.tzinfo else t)).total_seconds()

    def _price(self, now: dt.datetime):
        want = {}
        for u in self.units:
            for x in u.legs():
                want[x["con_id"]] = option(x["expiry"], x["right"], x["strike"], x["con_id"])
        for p in self.pickers.values():
            want.update({c["con_id"]: c for c in p.contracts()})
        if not want:
            self.px = {}
            return
        got = self.hub.prices(list(want.values()))
        t = self.clock()
        self.px = {k: v for k, v in self.px.items() if k in want}
        self.px.update({int(cid): (quote(p), t) for cid, p in got.items()})

    def _reconcile(self):
        """every few minutes: does IBKR still hold what this page opened?"""
        self._reconcile_next = time.monotonic() + 60 * self.s.reconcile_minutes
        if self.s.dry_run:
            return
        now = self.clock()
        for key in {(u.st["account"], x["con_id"]) for u in self.units for x in u.legs() if x["qty"]}:
            mine = [(u, x) for u in self.units if u.st["account"] == key[0] for x in u.legs() if x["con_id"] == key[1] and x["qty"]]
            if any(x["expiry"] <= f"{now:%Y%m%d}" and now.hour >= 16 for _, x in mine):
                continue                              # expired today: IBKR takes it away by itself
            if self._working(*key) != (0, 0):
                self._reconcile_next = min(self._reconcile_next, time.monotonic() + 15)
                continue
            if self.fits(*key):
                self._mismatch.pop(key, None)
                continue
            self._mismatch[key] = self._mismatch.get(key, 0) + 1
            if self._mismatch[key] < 2:
                self._reconcile_next = time.monotonic() + 20
                continue
            for u, x in mine:
                if not u.st["attention"]:
                    u.not_there(x)

    # ================================================================ views
    def _status(self, cid: str) -> dict:
        us = self.units_of(cid)
        if any(u.st["attention"] for u in us):
            return {"tone": "warn", "text": "Needs attention"}
        if us:
            return {"tone": "trade", "text": f"{len(us)} open trade{'s' if len(us) > 1 else ''}" + ("" if self.cfg[cid]["enabled"] else ", then off")}
        if not self.cfg[cid]["enabled"]:
            return {"tone": "off", "text": "Off"}
        if not self.linked:
            return {"tone": "warn", "text": "Waiting for the hub / IBKR"}
        bad = [m for m in self.defs[cid]["members"] if m not in self.cfg[cid]["off"] and self.signals.problem(m)]
        if bad:
            return {"tone": "warn", "text": f"{len(bad)} signal(s) without data"}
        return {"tone": "armed", "text": "Waiting for a signal"}

    def snapshot(self) -> dict:
        with self.lock:
            now = self.clock()
            rows = []
            for cid, d in self.defs.items():
                c = self.cfg[cid]
                mem = []
                for m in d["members"]:
                    p = self.signals.get(m)
                    mem.append({"id": m, "name": self.signals.names.get(m, m), "off": m in c["off"], "side": p["side"] if p else 0,
                                "problem": self.signals.problem(m) if c["enabled"] and m not in c["off"] else ""})
                rows.append({**c, "id": cid, "name": d["name"], "market": d["market"], "kind": d["kind"], "ref": d["ref"], "members": mem,
                             "account_used": self._account(c), "status": self._status(cid), "units": [u.view(now) for u in self.units_of(cid)]})
            return {"rows": rows, "now": f"{now:%a %d %b %H:%M:%S}", "feeds": len(self.px), "account": self.default_account, "dry_run": self.s.dry_run,
                    "hub": {"linked": self.linked, "registered": self.registered, "text": self.hub_text}, "max_qty": MAX_QTY, "problems": self.problems,
                    "left": [{"what": label(x), "qty": x["qty"], "entry": x["entry"], "name": self.defs.get(x["combo"], {}).get("name", x["combo"])} for x in self.left],
                    "defaults": DEFAULTS}

    def history(self, limit: int = 500) -> list:
        return list(reversed(read_jsonl(self.journal, limit)))
