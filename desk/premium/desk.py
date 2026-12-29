"""
PremiumDesk - the "Premium Breakout" page: long SPX options, one or more independent instances.

One instance, every trading day (New York time, every number can be changed on the page):
  09:35  note the price (mid) of one call and one put: the strikes nearest a delta, or the strikes typed on the page
  then   the first of the two that reaches 1.5 x its 09:35 price is bought. No new entry after 10:30.
  stop   price at half the entry price -> sold, regular hours only. The OTHER side may then still be bought that day
         (each side at most once, one position at a time).
  exit   next trading day 09:35 (0 DTE: five minutes before the close of the same day)

Backtest: ndx_spx_0dte_backtest/premium_breakout_backtest.py (variant "base"), entries up to 10:30.
Difference to it: the backtest looks at one price a minute, the desk every second, and a trigger / stop price has to
hold for CONFIRM seconds.

Trading Hub:
  * own client and own algo id ("<algo_id>_premium"). Every 10 s /health is read; if the hub's list of registered
    algos does not have us (hub restarted) we register again.
  * prices are asked every second with the full contract: that keeps the feed alive (the hub drops a feed nobody
    read for 3 minutes) and re-creates it after a hub restart.
  * a stop is watched HERE, not at IBKR: while Pattern Desk is closed nothing protects the position.

Files: state/premium/config.json (instances), state/premium/<id>.json (watch / position / order), journal.jsonl
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import traceback
import uuid
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from desk.hub import Hub
from desk.premium.strikes import Finder, num, option, quote
from desk.settings import STATE
from desk.stocks import hours
from desk.store import append_jsonl, read_json, read_jsonl, write_json

log = logging.getLogger("desk.premium")
NY = ZoneInfo("America/New_York")
DIR = STATE / "premium"
MULT = 100
MAX_QTY = 50                      # contracts per trade, whatever the page says
CONFIRM = 4.0                     # seconds a trigger / stop price must hold
REF_GRACE = 120.0                 # seconds after the reference time in which the prices can still be noted
PREP = 210.0                      # seconds before it: start looking for the strikes
PX_MAX_AGE = 10.0                 # seconds since the hub's last answer: older = no price
MID_SECS = 10                     # entries and timed exits: first at the mid price, then cross the spread
DEFAULTS = {"name": "Premium Breakout 1", "enabled": False, "dte": 1, "qty": 1, "mode": "delta", "delta": 50,
            "ce": None, "pe": None, "fixed_day": None, "account": None, "trigger": 1.5, "stop_pct": 50.0,
            "ref_time": "09:35", "last_entry": "10:30", "exit_time": "09:35"}
REASON = {"stop": "Stop loss", "time": "Time exit", "manual": "Closed by you"}
SIDE = {"C": "CE", "P": "PE"}


def at(day: dt.date, hm: str) -> dt.datetime:
    h, m = hm.split(":")
    return dt.datetime.combine(day, dt.time(int(h), int(m)))


def next_day(d: dt.date) -> dt.date:
    d += dt.timedelta(days=1)
    while not hours.is_trading_day(d):
        d += dt.timedelta(days=1)
    return d


def five_before_close(day: dt.date) -> dt.datetime:
    return at(day, "00:00") + dt.timedelta(minutes=hours.close_minute(day) - 5)


def label(p: dict) -> str:
    return f"SPX {p['strike']:g} {SIDE[p['right']]} {dt.datetime.strptime(p['expiry'], '%Y%m%d'):%d %b}"


def check(cfg: dict) -> dict:
    """Validated copy of an instance's settings; ValueError = plain text for the page."""
    c = {**DEFAULTS, **{k: v for k, v in cfg.items() if k in DEFAULTS or k == "id"}}
    c["name"] = str(c["name"] or "").strip()[:40] or "Premium Breakout"
    try:
        c["dte"], c["qty"], c["delta"] = int(c["dte"]), int(c["qty"]), int(c["delta"])
        c["trigger"], c["stop_pct"] = float(c["trigger"]), float(c["stop_pct"])
        for k in ("ce", "pe"):
            c[k] = float(c[k]) if c[k] not in (None, "", 0) else None
    except (TypeError, ValueError):
        raise ValueError("Enter numbers only.")
    if not 0 <= c["dte"] <= 20:
        raise ValueError("DTE must be between 0 and 20.")
    if not 1 <= c["qty"] <= MAX_QTY:
        raise ValueError(f"Quantity must be between 1 and {MAX_QTY}.")
    if c["mode"] not in ("delta", "fixed"):
        raise ValueError("Pick the strikes by delta or type them.")
    if not 5 <= c["delta"] <= 70:
        raise ValueError("Delta must be between 5 and 70.")
    if c["mode"] == "fixed":
        if not (c["ce"] or c["pe"]):
            raise ValueError("Type the CE strike, the PE strike, or both.")
        for k in ("ce", "pe"):
            if c[k] and (c[k] % 5 or not 500 <= c[k] <= 30000):
                raise ValueError(f"{c[k]:g} is not an SPX strike (multiples of 5).")
    if not 1.05 <= c["trigger"] <= 5:
        raise ValueError("The trigger must be between 1.05 and 5 times the noted price.")
    if not 5 <= c["stop_pct"] <= 95:
        raise ValueError("The stop loss must be between 5% and 95%.")
    for k, lo, hi, what in (("ref_time", "09:32", "15:45", "The time to note the prices"),
                            ("last_entry", "09:33", "15:55", "The last entry time"),
                            ("exit_time", "09:32", "15:55", "The exit time")):
        try:
            c[k] = f"{dt.datetime.strptime(str(c[k])[:5], '%H:%M'):%H:%M}"
        except ValueError:
            raise ValueError(f"{what} must look like 09:35.")
        if not lo <= c[k] <= hi:
            raise ValueError(f"{what} must be between {lo} and {hi} New York time.")
    if c["last_entry"] <= c["ref_time"]:
        raise ValueError("The last entry time must be after the time the prices are noted.")
    c["account"] = str(c["account"]).strip() if c["account"] else None
    c["enabled"] = bool(c["enabled"])
    return c


class Bot:
    """One instance: its settings (cfg) and its saved state (watch, pos, order, attention)."""

    def __init__(self, desk: "PremiumDesk", cfg: dict):
        self.desk, self.cfg, self.id = desk, cfg, cfg["id"]
        self.path = DIR / f"{self.id}.json"
        s = read_json(self.path) or {}
        self.watch: Optional[dict] = s.get("watch")   # today's strikes and their noted prices
        self.pos: Optional[dict] = s.get("pos")
        self.order: Optional[dict] = s.get("order")   # the one order being worked
        self.attention: str = s.get("attention") or ""
        self.note = ""                                # why nothing happens right now
        self.error = ""
        self.finder: Optional[Finder] = None
        self.hit: Dict[str, dt.datetime] = {}
        self.retry_at: Optional[dt.datetime] = None
        self.short_checks = 0
        self.blind_since: Optional[dt.datetime] = None
        self.blind_told = False

    def save(self):
        write_json(self.path, {"watch": self.watch, "pos": self.pos, "order": self.order, "attention": self.attention})

    @property
    def busy(self) -> bool:
        return bool(self.pos or self.order)

    @property
    def account(self) -> str:
        return self.cfg.get("account") or self.desk.default_account

    def say(self, text: str, level: str = "info"):
        self.desk.event(f"{self.cfg['name']}: {text}", level)

    def contracts(self, now: dt.datetime) -> List[dict]:
        """Every contract whose live price this instance needs now."""
        out = []
        held = self.pos or (self.order or {}).get("plan")
        if held:
            out.append(self._contract(held))
        w = self.watch
        if self.cfg["enabled"] and w and w["day"] == now.date().isoformat() and not w["done"]:
            out += [option(w["expiry"], r, s["strike"], s["con_id"]) for r, s in w["sides"].items()]
        if self.finder:
            for r in "CP":
                out += [option(self.finder.expiry, r, k, c) for k, c in list(self.finder.found[r].items())]
        return out

    @staticmethod
    def _contract(p: dict) -> dict:
        return option(p["expiry"], p["right"], p["strike"], p["con_id"])

    # ---------------------------------------------------------------- one step (every second)
    def step(self, now: dt.datetime):
        if self.order:
            self._poll(now)
        if self.attention:
            return                                    # a person has to look first: no new orders
        if self.pos and not self.order:
            self._manage(now)
        self._watching(now)

    def _held_for(self, now: dt.datetime, key: str, cond: bool) -> bool:
        """True once cond has been true on every look for CONFIRM seconds."""
        if not cond:
            self.hit.pop(key, None)
            return False
        return (now - self.hit.setdefault(key, now)).total_seconds() >= CONFIRM

    # ---------------------------------------------------------------- the day's two strikes
    def stop_finder(self):
        if self.finder:
            self.finder.stop()
            self.finder = None

    def _watching(self, now: dt.datetime):
        c, day = self.cfg, now.date()
        if not c["enabled"] or not hours.is_trading_day(day):
            self.stop_finder()
            self.note = ""
            return
        w = self.watch
        if w is None or w["day"] != day.isoformat():
            self._note_prices(now)
            return
        if w["done"] or self.busy:
            return
        last = min(at(day, c["last_entry"]), five_before_close(day))
        left = {r: s for r, s in w["sides"].items() if not s["used"]}
        if now > last or not left:
            w["done"] = "Finished for today" if w["trades"] or not left else f"No breakout before {last:%H:%M}"
            self.save()
            return
        ready = []
        for r, s in left.items():
            q = self.desk.q(s["con_id"])
            if self._held_for(now, "in" + r, bool(q and q["ok"] and q["mid"] >= c["trigger"] * s["ref"] - 1e-6)):
                ready.append((q["mid"] / s["ref"], r))
        if not ready or (self.retry_at and now < self.retry_at):
            return
        self.note = "This computer's clock is wrong: no new trades" if self.desk.clock_bad else ""
        if not self.desk.clock_bad:
            self._enter(now, max(ready)[1])

    def _note_prices(self, now: dt.datetime):
        """Before and at the reference time: find the strikes, then note their prices."""
        c, day = self.cfg, now.date()
        ref, fixed = at(day, c["ref_time"]), c["mode"] == "fixed"
        late = (now - ref).total_seconds() > REF_GRACE
        if fixed and (c["fixed_day"] or "") < day.isoformat():
            self.stop_finder()
            self.note = "Type the strikes for the next trading day"
            return
        if late and not self.finder:
            self.note = f"Too late for today (prices are noted at {c['ref_time']}), starts next trading day"
            return
        if now < max(ref - dt.timedelta(seconds=PREP), at(day, "09:31")) or (fixed and c["fixed_day"] != day.isoformat()):
            self.note = ""
            return
        expiry = self.desk.expiry_for(day, c["dte"])
        if not expiry:
            self.note = "No expiry list from the hub yet"
            return
        f = self.finder
        if f is None:
            f = self.finder = Finder(self.desk.make_hub(), expiry, c["dte"], c["delta"] / 100)
            if not fixed:
                f.start()
        want = [r for r, k in (("C", c["ce"]), ("P", c["pe"])) if k] if fixed else ["C", "P"]
        if fixed:                                     # nothing to search: look the typed strikes up, one per step
            for r in want:
                k = c["ce"] if r == "C" else c["pe"]
                if f.found[r]:
                    continue
                cid = f.con_id(r, k)
                if cid:
                    f.found[r] = {k: cid}
                elif (r, k) in f.known:
                    f.error = f"IBKR has no {label({'strike': k, 'right': r, 'expiry': expiry})}"
                break
        self.note = f.error or "Looking up the strikes"
        if now < ref:
            return
        sides = {r: s for r in want if (s := self._pick(r, f, fixed))}
        if len(sides) == len(want):
            self.watch = {"day": day.isoformat(), "expiry": expiry, "dte": c["dte"], "sides": sides, "trades": 0,
                          "ref_at": now.isoformat(timespec="seconds"), "done": ""}
            self.say("prices noted: " + ", ".join(
                f"{label({**s, 'right': r, 'expiry': expiry})} at {s['ref']:.2f} (buys at {s['ref'] * c['trigger']:.2f})"
                for r, s in sides.items()))
        elif late:
            why = f.error or "no good price for " + " and ".join(SIDE[r] for r in want if r not in sides)
            self.watch = {"day": day.isoformat(), "expiry": expiry, "dte": c["dte"], "sides": {}, "trades": 0,
                          "ref_at": now.isoformat(timespec="seconds"), "done": f"Skipped today: {why}"}
            self.say(f"no trade today, {why}", "warn")
        else:
            return
        self.hit.clear()
        self.stop_finder()
        self.note = ""
        self.save()

    def _pick(self, right: str, f: Finder, fixed: bool) -> Optional[dict]:
        """The strike nearest the delta (at most 5 away, as in the backtest), or the typed one, with a good price."""
        best = None
        for k, cid in list(f.found[right].items()):
            q = self.desk.q(cid)
            if not (q and q["ok"] and (fixed or q["delta_ok"])):
                continue
            off = 0.0 if fixed else abs(abs(q["delta"]) * 100 - self.cfg["delta"])
            if off <= 5 and (best is None or off < best[0]):
                best = (off, {"strike": k, "con_id": cid, "ref": round(q["mid"], 4), "used": False, "tries": 0,
                              "delta": round(abs(q["delta"]) * 100, 1) if q["delta_ok"] else None})
        return best[1] if best else None

    # ---------------------------------------------------------------- position
    def _enter(self, now: dt.datetime, right: str):
        c, w, s = self.cfg, self.watch, self.watch["sides"][right]
        exit_at = five_before_close(now.date()) if w["dte"] == 0 else at(next_day(now.date()), c["exit_time"])
        before = self.desk.broker_qty(self.account, s["con_id"])
        if before is not None:                        # what others hold of this option already
            before -= self.desk.ours(self.account, s["con_id"])
        self._send(now, "BUY", min(c["qty"], MAX_QTY), MID_SECS, {
            "right": right, "strike": s["strike"], "expiry": w["expiry"], "con_id": s["con_id"], "ref": s["ref"],
            "dte": w["dte"], "qty": 0, "entry": None, "stop_pct": c["stop_pct"], "exit_at": exit_at.isoformat(),
            "account": self.account, "opened": None, "sold": 0, "cash": 0.0, "outside": before, "close": None})

    def _manage(self, now: dt.datetime):
        p = self.pos
        if now.date() > dt.datetime.strptime(p["expiry"], "%Y%m%d").date():
            self._alarm(f"{label(p)} expired while Pattern Desk was not watching. Check the result in TWS, then "
                        f"press 'I closed it by hand'.")
            return
        q = self.desk.q(p["con_id"])
        good, open_ = bool(q and q["ok"]), hours.minutes_open(now, before=-1)
        if good or not open_:
            self.blind_since, self.blind_told = None, False
        else:
            self.blind_since = self.blind_since or now
            if not self.blind_told and (now - self.blind_since).total_seconds() > 60:
                self.blind_told = True
                self.say(f"OPEN TRADE WITHOUT A GOOD PRICE for a minute ({label(p)}): the stop loss cannot work", "error")
        if not p["close"]:
            if open_ and now >= dt.datetime.fromisoformat(p["exit_at"]):
                p["close"] = "time"
            elif self._held_for(now, "stop", open_ and good and q["mid"] <= self.stop_px(p) + 1e-6):
                p["close"] = "stop"
            if not p["close"]:
                return
            self.save()
            self.say(f"{REASON[p['close']]}: selling {p['qty']} {label(p)}")
        if self.retry_at and now < self.retry_at:
            return
        broker = self.desk.broker_qty(p["account"], p["con_id"])
        if broker is not None and not self.desk.covered(p["account"], p["con_id"], broker):
            self.short_checks += 1                    # sold by hand? selling again would open a naked short
            self.retry_at = now + dt.timedelta(seconds=5)
            if self.short_checks >= 3:
                self.not_there(broker)
            return
        self.short_checks = 0
        self._send(now, "SELL", p["qty"], MID_SECS if p["close"] == "time" else 0)

    def not_there(self, broker: int):
        p = self.pos
        self._alarm(f"IBKR shows {broker:+d} of {label(p)} in {p['account']}, but this strategy holds {p['qty']}. "
                    f"Nothing is sold (also no stop loss) until you check the position in TWS.")

    def _alarm(self, text: str):
        self.attention = text
        self.save()
        self.say(text, "error")

    @staticmethod
    def stop_px(p: dict) -> float:
        return p["entry"] * (1 - p["stop_pct"] / 100)

    # ---------------------------------------------------------------- orders
    def _send(self, now: dt.datetime, action: str, qty: int, mid_secs: int, plan: Optional[dict] = None):
        """plan = the position a BUY will become."""
        acct = (plan or self.pos)["account"]
        key = self.desk.hub.order_key(f"{self.id}_{'open' if plan else 'close'}_{uuid.uuid4().hex[:8]}", acct)
        # saved BEFORE it is sent: after a crash this key is looked up at the hub, a second order is never sent
        self.order = {"key": key, "action": action, "qty": qty, "sent": now.isoformat(), "plan": plan,
                      "mid_secs": mid_secs, "acked": False, "cancelled": False}
        self.retry_at = None
        self.save()
        self._submit(now)

    def _submit(self, now: dt.datetime):
        o, hub = self.order, self.desk.hub
        what = o["plan"] or self.pos
        if self.desk.s.dry_run:                       # practice: filled at the mid price
            q = self.desk.q(what["con_id"]) or {}
            self._done(now, o["qty"] if q.get("mid") else 0, q.get("mid"), "no price")
            return
        body = hub.order(o["key"], self._contract(what), o["action"], o["qty"], o["action"] == "SELL", what["account"])
        body["chase_mid_secs"] = o["mid_secs"]
        res = hub.submit_batch(o["key"], [body])
        if res is None or res.get("_status", 0) >= 500:
            return                                    # no answer: _poll finds out, the same key is used again
        err = str((res.get("errors") or {}).get(o["key"], ""))
        if res.get("accepted") or "already submitted" in err:
            o["acked"] = True
            self.save()
            log.info(f"[{self.id}] {o['action']} {o['qty']} {label(what)} sent to {what['account']}")
        else:
            self._done(now, 0, None, err or str(res.get("_text") or res))

    def _poll(self, now: dt.datetime):
        o = self.order
        if self.desk.s.dry_run:
            self._submit(now)
            return
        st = self.desk.hub.order_status(o["key"])
        if not st:
            return
        status = str(st.get("status", "")).upper()
        age = (now - dt.datetime.fromisoformat(o["sent"])).total_seconds()
        if status == "NOT_FOUND":
            if not o["acked"]:
                if o["plan"] and (o["cancelled"] or age > 20):     # the buy never reached the hub: too late now
                    self._done(now, 0, None, "the hub did not take the order")
                else:
                    self._submit(now)
                return
            self.order = None
            if o["plan"]:                             # it may have filled: assume so until a person has looked
                self.pos = {**o["plan"], "qty": o["qty"], "entry": self._mid(o["plan"]),
                            "opened": now.isoformat(timespec="seconds")}
                self._use_side(o["plan"]["right"])
            self._alarm("The hub lost an order of this strategy. Check the position in TWS, then press one of the "
                        "two buttons.")
            return
        o["acked"] = True
        if status in ("FILLED", "CANCELLED"):
            self._done(now, int(st.get("filled_qty") or 0), num(st.get("avg_fill_price")),
                       str(st.get("error_msg") or st.get("failure_code") or status.lower()))
        elif o["plan"] and not o["cancelled"] and age > self.desk.s.entry_wait_seconds:
            self.cancel_entry()

    def cancel_entry(self):
        o = self.order
        if o and o["plan"] and not o["cancelled"]:
            o["cancelled"] = True
            self.save()
            if not self.desk.s.dry_run:
                self.desk.hub.cancel(o["key"])

    def _mid(self, p: dict) -> float:
        return (self.desk.q(p["con_id"]) or {}).get("mid") or p["ref"]

    def _use_side(self, right: str):
        if self.watch and right in self.watch["sides"]:
            self.watch["sides"][right]["used"] = True
            self.watch["trades"] += 1

    def _done(self, now: dt.datetime, filled: int, px: Optional[float], why: str):
        """The order is finished: book what filled."""
        o, self.order = self.order, None
        self.hit.clear()
        p = o["plan"] or self.pos
        if o["plan"] and filled:
            p.update(qty=filled, entry=px if px is not None else self._mid(p), opened=now.isoformat(timespec="seconds"))
            if o.get("then_close"):
                p["close"] = "manual"
            self.pos = p
            self._use_side(p["right"])
            self.say(f"bought {filled} {label(p)} at {p['entry']:.2f} (stop loss {self.stop_px(p):.2f})")
        elif o["plan"]:
            self.retry_at = now + dt.timedelta(seconds=10)
            s = ((self.watch or {}).get("sides") or {}).get(p["right"])
            if s:
                s["tries"] += 1
                s["used"] = s["tries"] >= 2           # two failed orders: leave this side alone today
            self.say(f"could not buy {label(p)}: {why}", "warn")
        else:
            if filled:
                p["sold"] += filled
                p["cash"] += filled * (px if px is not None else self._mid(p))
                p["qty"] -= filled
            if p["qty"] > 0:
                self.retry_at = now + dt.timedelta(seconds=5 if hours.minutes_open(now) else 60)
                self.say(f"sold {filled} of {o['qty']}, trying again ({why})", "warn")
            else:
                self._journal(now)
                self.pos = None
        self.save()

    def _journal(self, now: dt.datetime):
        p = self.pos
        out = p["cash"] / p["sold"]
        pnl = (out - p["entry"]) * p["sold"] * MULT
        append_jsonl(self.desk.journal, {
            "id": self.id, "name": self.cfg["name"], "opened": p["opened"], "closed": now.isoformat(timespec="seconds"),
            "what": label(p), "right": p["right"], "strike": p["strike"], "expiry": p["expiry"], "dte": p["dte"],
            "qty": p["sold"], "ref": p["ref"], "entry": p["entry"], "exit": round(out, 4),
            "result": REASON.get(p["close"], "Closed"), "pnl": round(pnl, 2), "account": p["account"],
            "dry_run": self.desk.s.dry_run})
        self.say(f"sold {p['sold']} {label(p)} at {out:.2f}, P&L ${pnl:,.0f}")

    # ---------------------------------------------------------------- what the page shows
    def status(self, now: dt.datetime) -> dict:
        p, w = self.pos, self.watch
        if self.attention:
            return {"tone": "warn", "text": "Needs attention"}
        if self.order:
            return {"tone": "trade", "text": "Buying…" if self.order["plan"] else "Selling…"}
        if p:
            return {"tone": "trade", "text": f"In a trade: {p['qty']} × {p['strike']:g} {SIDE[p['right']]}"}
        if not self.cfg["enabled"]:
            return {"tone": "off", "text": "Off"}
        if not self.desk.linked:
            return {"tone": "warn", "text": "Waiting for the hub / IBKR"}
        if self.note:
            return {"tone": "idle" if self.note.startswith("Looking") else "warn", "text": self.note}
        if w and w["day"] == now.date().isoformat():
            if not w["done"]:
                return {"tone": "armed", "text": "Watching for the breakout"}
            return {"tone": "warn" if w["done"].startswith("Skipped") else "idle", "text": w["done"]}
        return {"tone": "idle", "text": f"Waiting for {self.cfg['ref_time']} New York time"}

    def view(self, now: dt.datetime) -> dict:
        c, d, today = self.cfg, self.desk, now.date()
        w = self.watch if self.watch and self.watch["day"] == today.isoformat() else None
        plan_day = today
        if w or not hours.is_trading_day(today) or (now - at(today, c["ref_time"])).total_seconds() > REF_GRACE:
            plan_day = next_day(today)
        sides = []
        for r, s in (w["sides"] if w else {}).items():
            q = d.q(s["con_id"]) or {}
            sides.append({"side": SIDE[r], "strike": s["strike"], "delta": s["delta"], "ref": s["ref"],
                          "trigger": round(s["ref"] * c["trigger"], 2), "now": q.get("mid"), "bid": q.get("bid"),
                          "ask": q.get("ask"), "fresh": bool(q.get("ok")), "used": s["used"]})
        pos = None
        if self.pos:
            p, q = self.pos, d.q(self.pos["con_id"]) or {}
            mid = q.get("mid")
            pos = {"what": label(p), "side": SIDE[p["right"]], "qty": p["qty"], "entry": p["entry"],
                   "stop": round(self.stop_px(p), 2), "now": mid, "bid": q.get("bid"), "ask": q.get("ask"),
                   "fresh": bool(q.get("ok")), "opened": p["opened"], "exit_at": p["exit_at"], "account": p["account"],
                   "closing": bool(p["close"]),
                   "pnl": None if mid is None else
                   round((mid * p["qty"] + p["cash"] - p["entry"] * (p["qty"] + p["sold"])) * MULT, 2)}
        return {**c, "account_used": self.account, "status": self.status(now), "attention": self.attention,
                "error": self.error, "sides": sides, "watching": bool(w and not w["done"]), "pos": pos,
                "busy": self.busy, "next_day": plan_day.isoformat(), "next_expiry": d.expiry_for(plan_day, c["dte"]),
                "expiry": w["expiry"] if w else None}


class PremiumDesk:
    TICK = 1.0                                        # seconds between two looks at the prices
    TITLE = "Premium Breakout"
    others: tuple = ()                                # desks that hold SPX options too: .held(account, con_id)

    def __init__(self, engine, hub=None):
        self.engine, self.s = engine, engine.s
        self.algo_id = f"{self.s.algo_id}_premium"
        self.hub = hub or self.make_hub()
        self.lock = threading.RLock()
        self.journal = DIR / "journal.jsonl"
        self.clock = lambda: dt.datetime.now(NY).replace(tzinfo=None)     # replaced by the tests
        self.px: Dict[int, tuple] = {}                                    # con_id -> (quote, when the hub answered)
        self.linked = self.registered = self.clock_bad = False
        self.hub_text = "Connecting…"
        self.expiries: List[str] = []
        self._expiries_next = self._health_next = self._reconcile_next = 0.0
        self._mismatch: Dict[tuple, int] = {}
        self.running = False
        self.last_cycle_wall = 0.0
        self.problems: List[str] = []
        rows = read_json(DIR / "config.json")
        self.bots: Dict[str, Bot] = {}
        for c in [{**DEFAULTS, "id": "pb1"}] if rows is None else rows:
            try:
                self.bots[c["id"]] = Bot(self, check(c))
            except (ValueError, KeyError) as exc:
                self.problems.append(f"instance {c.get('id')}: {exc}")
        if rows is None:
            self.save_cfg()

    # ================================================================ small helpers
    def make_hub(self) -> Hub:
        return Hub(self.s.hub_url, self.s.hub_api_key, f"{self.s.algo_id}_premium", self.default_account)

    @property
    def default_account(self) -> str:
        return self.engine.s.account_id

    def event(self, text: str, level: str = "info"):
        self.engine.event(text, level)

    def save_cfg(self):
        write_json(DIR / "config.json", [b.cfg for b in self.bots.values()])

    def q(self, con_id: int) -> Optional[dict]:
        """Latest quote of a contract, None when the hub has not answered for PX_MAX_AGE seconds."""
        got = self.px.get(int(con_id))
        if not got or abs((self.clock() - got[1]).total_seconds()) > PX_MAX_AGE:
            return None
        return got[0]

    def expiry_for(self, day: dt.date, n: int) -> Optional[str]:
        """The n-th listed expiry counted from `day` (0 = expires that day)."""
        d = f"{day:%Y%m%d}"
        left = [e for e in self.expiries if e >= d]
        return left[n] if left and left[0] == d and n < len(left) else None

    def ours(self, account: str, con_id: int) -> int:
        return sum(b.pos["qty"] for b in self.bots.values()
                   if b.pos and b.pos["con_id"] == con_id and b.pos["account"] == account)

    def broker_qty(self, account: str, con_id: int) -> Optional[int]:
        """What IBKR holds of this option in this account; None = the hub cannot say (never read as flat)."""
        if self.s.dry_run:
            return None
        rows = self.hub.positions("SPX", account=account, sec_type="OPT")
        if rows is None:
            return None
        n = sum(int(round(float(a["qty"]))) for p in rows if int(p.get("con_id") or 0) == con_id
                for a in p.get("accounts") or [] if a.get("account") == account)
        return n - sum(o.held(account, con_id) for o in self.others)      # (IBKR shows one net position for all pages)

    def covered(self, account: str, con_id: int, broker: int) -> bool:
        """Is what our instances bought still in IBKR's position? Contracts of another program that were there
        before our entry (also short ones, which IBKR nets with ours) are taken into account."""
        ours = self.ours(account, con_id)
        before = [b.pos["outside"] for b in self.bots.values()
                  if b.pos and b.pos["con_id"] == con_id and b.pos["account"] == account]
        return broker >= ours or any(x is not None and broker - x == ours for x in before)

    # ================================================================ controls (API)
    def add(self, cfg: dict) -> str:
        with self.lock:
            n = 1
            while f"pb{n}" in self.bots:
                n += 1
            c = check({**cfg, "id": f"pb{n}", "name": cfg.get("name") or f"Premium Breakout {n}", "enabled": False})
            self._account(c)
            self._fixed_day(c, None)
            self.bots[c["id"]] = Bot(self, c)
            self.save_cfg()
            self.event(f"{c['name']} added (switched off)")
            return c["id"]

    def edit(self, bid: str, cfg: dict) -> str:
        with self.lock:
            b = self.bots[bid]
            old = b.cfg
            c = check({**old, **cfg, "id": bid, "enabled": old["enabled"]})
            if c["account"] != old["account"]:
                self._account(c)
            if any(c[k] != old[k] for k in ("mode", "ce", "pe")) or (c["fixed_day"] or "") < f"{self.clock():%Y-%m-%d}":
                self._fixed_day(c, b)
            b.cfg = c
            b.stop_finder()                           # a running search starts again with the new settings
            self.save_cfg()
            w = b.watch
            if w and w["day"] == f"{self.clock():%Y-%m-%d}" and any(c[k] != old[k] for k in (
                    "dte", "mode", "delta", "ce", "pe", "ref_time")):
                return "Saved. Today's strikes are noted already: the new ones are used from the next trading day."
            return "Saved." + (" The open trade keeps its own quantity, stop loss and exit time." if b.busy else "")

    def _account(self, c: dict):
        if c["account"]:
            c["account"] = self.engine._check_account(c["account"])

    def _fixed_day(self, c: dict, b: Optional[Bot]):
        """Typed strikes are for ONE day (the market moves away from them): the next day not noted yet."""
        if c["mode"] != "fixed":
            c["fixed_day"] = None
            return
        now = self.clock()
        d = now.date()
        noted = bool(b and b.watch and b.watch["day"] == d.isoformat())
        if noted or not hours.is_trading_day(d) or (now - at(d, c["ref_time"])).total_seconds() > REF_GRACE:
            d = next_day(d)
        c["fixed_day"] = d.isoformat()

    def remove(self, bid: str):
        with self.lock:
            b = self.bots[bid]
            if b.busy or b.attention:
                raise ValueError("This one has an open trade. Close the trade first.")
            if b.cfg["enabled"]:
                raise ValueError("Switch it off first.")
            del self.bots[bid]
            b.path.unlink(missing_ok=True)
            self.save_cfg()
            self.event(f"{b.cfg['name']} removed")

    def set_enabled(self, bid: str, on: bool, mode: str = "after_trade"):
        with self.lock:
            b = self.bots[bid]
            b.cfg["enabled"] = bool(on)
            b.note = ""
            b.hit.clear()
            self.save_cfg()
            if not on:
                b.stop_finder()
                if b.order and b.order["plan"]:       # a buy is still working
                    b.order["then_close"] = mode == "close_now"
                    b.cancel_entry()
                    b.save()
                if mode == "close_now":
                    self._close(b)
            b.say("switched " + ("on" if on else "off"))

    def _close(self, b: Bot):
        if b.pos and not b.pos["close"]:
            b.pos["close"] = "manual"
            b.retry_at = None
            b.save()

    def close_trade(self, bid: str):
        with self.lock:
            b = self.bots[bid]
            if not b.pos:
                raise ValueError("There is no open trade.")
            self._close(b)
            b.say("closing the trade (button)")

    def close_all(self):
        with self.lock:
            for bid in self.bots:
                self.set_enabled(bid, False, "close_now")
            self.event("Premium Breakout: everything switched off, open trades are being closed", "warn")

    def resolve_attention(self, bid: str, how: str):
        with self.lock:
            b = self.bots[bid]
            if how == "closed_by_hand":
                b.pos = b.order = None
            b.attention, b.short_checks, b.retry_at = "", 0, None
            b.save()
            self._mismatch.clear()
            b.say(f"attention cleared ({how.replace('_', ' ')})")

    # ================================================================ loop
    def start(self):
        self.running = True
        threading.Thread(target=self._run, name="premium", daemon=True).start()

    def stop(self):
        self.running = False
        with self.lock:
            for b in self.bots.values():
                b.stop_finder()
            if self.registered and not any(b.order for b in self.bots.values()):
                self._deregister()                    # (an order still working keeps its price feed)

    def _deregister(self):
        self.hub._call("POST", "/algo/deregister", timeout=5, json={"algo_id": self.algo_id})
        self.registered = False

    def _run(self):
        while self.running:
            t0 = time.monotonic()
            try:
                with self.lock:
                    self.cycle()
            except Exception:  # noqa: BLE001
                log.error(f"{self.TITLE} cycle failed:\n" + traceback.format_exc())
            self.last_cycle_wall = time.time()
            time.sleep(max(0.2, self.TICK - (time.monotonic() - t0)))

    def cycle(self):
        act = [b for b in self.bots.values() if b.cfg["enabled"] or b.busy]
        self._link(bool(act))
        if not self.linked:
            for b in act:
                b.hit.clear()
            return
        self._expiry_list()
        self._prices(act, self.clock())
        for b in act:
            try:
                b.step(self.clock())
                b.error = ""
            except Exception as exc:  # noqa: BLE001
                b.error = f"{type(exc).__name__}: {exc}"
                log.error(f"[{b.id}] step failed:\n" + traceback.format_exc())
        if time.monotonic() >= self._reconcile_next:
            self._reconcile()

    def _link(self, needed: bool):
        """Hub up? IBKR linked? Clock right? Are we still on the hub's list of running algos?"""
        if time.monotonic() < self._health_next:
            return
        self._health_next = time.monotonic() + 10
        h = self.hub.health()
        if h is None:
            self.linked = self.registered = False
            self.hub_text = "Trading Hub not running"
            return
        self.linked = bool(h.get("mds_connected") and h.get("oms_connected") and h.get("data_connected", True))
        self.hub_text = "Connected" if self.linked else "IBKR not connected"
        self.clock_bad = (h.get("clock") or {}).get("ok") is False
        on_list = self.algo_id in (h.get("registered_algos") or [])
        if needed and not on_list:
            if self.registered:
                log.warning("the hub forgot us (it was restarted): registering again")
            on_list = self.hub.ok(self.hub._call("POST", "/algo/register", json={
                "algo_id": self.algo_id, "description": f"Pattern Desk - {self.TITLE}"}))
        self.registered = on_list
        if on_list and not needed:
            self._deregister()                        # all off and flat: free the price feeds

    def _expiry_list(self):
        if time.monotonic() < self._expiries_next:
            return
        res = self.hub._call("POST", "/chain/expiries", timeout=30,
                             json={"algo_id": self.algo_id, "symbol": "SPX", "instrument_class": "equity"})
        if self.hub.ok(res) and res.get("expiries"):
            self.expiries = sorted(res["expiries"])
            self._expiries_next = time.monotonic() + 1800
        else:
            self._expiries_next = time.monotonic() + 30

    def _prices(self, act: List[Bot], now: dt.datetime):
        want = {c["con_id"]: c for b in act for c in b.contracts(now)}
        if not want:
            self.px = {}
            return
        got = self.hub.prices(list(want.values()))
        t = self.clock()
        self.px = {k: v for k, v in self.px.items() if k in want}
        self.px.update({cid: (quote(p), t) for cid, p in got.items()})

    def _reconcile(self):
        """Every few minutes: does IBKR still hold what we bought?"""
        self._reconcile_next = time.monotonic() + 60 * self.s.reconcile_minutes
        if self.s.dry_run:
            return
        for key in {(b.pos["account"], b.pos["con_id"]) for b in self.bots.values() if b.pos}:
            bots = [b for b in self.bots.values() if b.pos and (b.pos["account"], b.pos["con_id"]) == key]
            if any(b.order for b in bots):
                self._reconcile_next = time.monotonic() + 15
                continue
            got = self.broker_qty(*key)
            if got is None or self.covered(*key, got):
                self._mismatch.pop(key, None)
                continue
            self._mismatch[key] = self._mismatch.get(key, 0) + 1
            if self._mismatch[key] < 2:
                self._reconcile_next = time.monotonic() + 20
                continue
            for b in bots:
                if not b.attention:
                    b.not_there(got)

    # ================================================================ views
    def snapshot(self) -> dict:
        with self.lock:
            now = self.clock()
            return {"rows": [b.view(now) for b in self.bots.values()], "now": f"{now:%a %d %b %H:%M:%S}",
                    "feeds": len(self.px),
                    "hub": {"linked": self.linked, "registered": self.registered, "text": self.hub_text},
                    "account": self.default_account, "dry_run": self.s.dry_run, "max_qty": MAX_QTY,
                    "problems": self.problems}

    def history(self, limit: int = 500) -> list:
        return list(reversed(read_jsonl(self.journal, limit)))
