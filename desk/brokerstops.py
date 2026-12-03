"""
Broker stops: every open leg's stop loss also rests at IBKR as a real stop order (live only).

The desk keeps running every stop rule itself - break-even, trailing, profit lock, cap - exactly as
before. This keeps a COPY of each open leg's stop at the broker, so the position stays protected while
the desk, the hub, TWS or the internet is down (2026-11-25: 5 gold shorts ran 2 h past their stop).

One STP order per open leg, not one per stop level: legs leave independently (TP1, EMA exit, max hold)
and their stops part ways (break-even / trailing moves the runner only, a flatzone lock moves leg 1), so
a per-leg order is cancelled, reduced or moved without ever splitting or merging orders, and a fill
maps to exactly one leg for the journal. The cost is 2-3 orders instead of 1 while the stops agree.

The rules that keep the account from being closed twice:
  * an exit for any other reason (target, time, EMA, manual, flat, reverse) first CANCELS that leg's stop
    and waits for the hub to confirm it (CANCELLED or FILLED), then the desk checks IBKR still holds the
    position, and only then the closing order goes out (Deployment.sync);
  * the desk's own "stop hit" sends no close while the leg's broker stop works: it waits for that stop's
    fill and books the exit at the broker's price. After broker_stop_wait_seconds without a fill the stop
    is cancelled (confirmed) and the rest closes with a normal order;
  * a broker stop that filled on its own (desk down, a gap) is booked on the next poll as that leg's stop
    exit: `held` drops, the leg closes, nothing is sent again.

Prices: the desk keeps levels on its signal series; the traded contract is `basis` (meta["basis"]) away.
Broker stop = level + basis, on the tick, rounded AWAY from the market (a long's stop down, a short's up).
"""
from __future__ import annotations

import logging
import math
import time
from typing import Dict, Optional

from desk.trade import REASON, STOP_REASON

log = logging.getLogger("desk.stops")
STOP_KINDS = ("stop", "be", "trail", "lock")      # exit reasons that are the stop itself
_CANCEL_RESEND_SECS = 30.0                        # a cancel the hub has not confirmed is sent again


def _now() -> float:
    return time.time()                            # (the tests replace it with their clock)


class BrokerStops:
    def __init__(self, d):
        self.d = d                                # the Deployment
        self.legs: Dict[str, dict] = {}           # leg ("1".."3") -> its stop order record (saved)
        self.seq = 0                              # order key counter (saved): a key is never reused
        self.paused_until = 0.0                   # contract roll: no new stops until then
        self._polled = 0.0
        self._retry_at: Dict[str, float] = {}
        self._lost: Dict[str, dict] = {}          # leg -> stop order the hub lost while IBKR lost the position

    # ------------------------------------------------------------------ settings
    def _secs(self, name: str, default: float) -> float:
        v = getattr(self.d.settings, name, None)
        return float(default if v is None else v)

    @property
    def on(self) -> bool:
        """Live trading with stop orders switched on (practice mode and replays: never)."""
        s = self.d.settings
        return (not s.dry_run) and bool(getattr(s, "broker_stops", False)) and hasattr(self.d.hub, "stop_order")

    @property
    def busy(self) -> bool:
        """A stop order is in a state the position count cannot rely on yet (just sent, being cancelled,
        or the desk's stop was hit and its fill is awaited)."""
        return bool(self._lost) or any(r["state"] != "working" or r.get("hit_at") for r in self.legs.values())

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {"legs": self.legs, "seq": self.seq}

    def load(self, d: Optional[dict]):
        d = d or {}
        self.legs = {str(k): v for k, v in (d.get("legs") or {}).items()}
        self.seq = int(d.get("seq") or 0)

    # ------------------------------------------------------------------ prices
    def broker_px(self, level) -> Optional[float]:
        """Stop level (signal series) -> stop price in the traded contract, rounded away from the market."""
        d = self.d
        if level is None or (isinstance(level, float) and math.isnan(level)) or not d.trade:
            return None
        tick = d.market.tick
        x = (float(level) + float(d.meta.get("basis") or 0.0)) / tick
        n = math.floor(x + 1e-6) if d.trade.side > 0 else math.ceil(x - 1e-6)
        return round(n * tick, 10)

    # ------------------------------------------------------------------ status
    def poll(self, force: bool = False):
        """Ask the hub about every stop order: book fills, drop the ones that ended."""
        if not self.legs and not self._lost:
            return
        d, now = self.d, _now()
        from desk.deployment import _POLL_SECS             # (patched to 0 by the tests)
        every = _POLL_SECS if self.busy else self._secs("broker_stop_poll_seconds", 5.0)
        if not force and now - self._polled < every:
            return
        self._polled = now
        changed = False
        for leg, r in list(self.legs.items()):
            st = d.hub.order_status(r["key"])
            if not st:
                continue                                   # no answer: ask again next time
            status = str(st.get("status", "")).upper()
            filled = int(st.get("filled_qty") or 0)
            if status != "NOT_FOUND" and not r.get("seen"):
                r["seen"] = True                           # the hub knows this key
                if r.get("trade_id") == d.meta.get("trade_id"):
                    d.meta["broker_stop"] = True
            if filled > int(r.get("booked") or 0):
                self._book(leg, r, filled - int(r.get("booked") or 0), st.get("avg_fill_price"),
                           st.get("filled_at"))
                r["booked"] = filled
                changed = True
            if status == "NOT_FOUND":
                del self.legs[leg]
                changed = True
                if not r.get("seen"):                      # never reached the hub: place it again later
                    self._retry_at[leg] = now + self._secs("broker_stop_retry_seconds", 60.0)
                    log.warning(f"[{d.id}] stop order for leg {leg} never reached the hub - placing it again")
                else:
                    d.attention = ("A stop order was lost by the hub. Check the position in TWS, then press "
                                   "'Positions are correct' on the Live page.")
                    self._tell(f"{d.id}: the hub lost stop order {r['key']} (leg {leg}) - needs attention", "error")
            elif status in ("FILLED", "CANCELLED"):
                del self.legs[leg]
                changed = True
                if (status == "CANCELLED" and r["state"] != "cancel" and filled < int(r["qty"])
                        and r.get("trade_id") == d.meta.get("trade_id") and d.trade is not None
                        and self._missing_at_broker() > 0):
                    # "cancelled" without being asked, and IBKR no longer holds the position: after a
                    # TWS restart the hub cannot see a stop that FILLED before it (2026-12-02: NKD and MES
                    # stops filled overnight, the hub said "Not found on IBKR after reconnect", the trades
                    # were then closed by hand at P&L $0). Check again in a few seconds, then book it.
                    self._lost[leg] = {"r": r, "at": now, "left": int(r["qty"]) - filled,
                                       "why": st.get("error_msg") or "cancelled"}
                    self._retry_at[leg] = now + 120.0      # no new stop for a position that may be gone
                    log.warning(f"[{d.id}] stop order leg {leg} ended at IBKR ({st.get('error_msg')}) and "
                                f"IBKR holds less than the desk - checking whether it filled")
                elif status == "CANCELLED" and r["state"] != "cancel" and filled < int(r["qty"]):
                    # ended without being asked: rejected at placement, or cancelled in TWS
                    self._retry_at[leg] = now + self._secs("broker_stop_retry_seconds", 60.0)
                    self._tell(f"{d.id}: stop order for leg {leg} ended at IBKR "
                               f"({st.get('error_msg') or 'cancelled'}) - the desk watches the stop itself "
                               f"and places the order again", "error")
                elif status == "CANCELLED":
                    log.info(f"[{d.id}] stop order leg {leg} cancelled (confirmed)")
            else:                                          # PENDING / PLACED / PARTIAL / PENDING_CANCEL
                if r["state"] == "new":
                    r["state"] = "working"
                    changed = True
                elif r["state"] == "cancel" and now - float(r.get("cancel_at") or 0) > _CANCEL_RESEND_SECS:
                    r["cancel_at"] = now
                    d.hub.cancel(r["key"])
        changed = self._settle_lost(now) or changed
        if changed:
            d._finish_if_done()
            d.save()

    LOST_CONFIRM_SECS = 10.0

    def _missing_at_broker(self) -> int:
        """Contracts the desk holds for this trade that IBKR does not (0 = all there, or cannot tell)."""
        d = self.d
        if not d.held or not d.pos_con_id:
            return 0
        pos = d.hub.positions(d.market.broker_symbol, account=d.trade_account)
        if pos is None:
            return 0                                       # cannot see the account: never guess
        broker = 0
        for p in pos:
            if int(p.get("con_id") or 0) == int(d.pos_con_id):
                a = [x for x in p.get("accounts") or [] if x.get("account") == d.trade_account]
                broker = int(round(float(a[0]["qty"]))) if a else 0
        side = 1 if d.held > 0 else -1
        try:
            others = int(d.others_held() or 0)
        except Exception:  # noqa: BLE001
            others = 0
        mine = max(0, side * (broker - others))
        return max(0, abs(d.held) - mine)

    def _settle_lost(self, now: float) -> bool:
        """Stop orders the hub lost (see poll): still missing at IBKR a few seconds later = they filled.
        Booked at the stop price (the real fill price is in TWS); the operator is told to check it."""
        d = self.d
        if not self._lost:
            return False
        changed = False
        for leg in sorted(self._lost):
            x = self._lost[leg]
            if now - x["at"] < self.LOST_CONFIRM_SECS:
                continue
            del self._lost[leg]
            changed = True
            r, missing = x["r"], self._missing_at_broker()
            n = min(int(x["left"]), missing)
            if n <= 0 or d.trade is None or r.get("trade_id") != d.meta.get("trade_id"):
                self._retry_at[leg] = now + self._secs("broker_stop_retry_seconds", 60.0)
                self._tell(f"{d.id}: stop order for leg {leg} ended at IBKR ({x['why']}) - the desk watches the "
                           f"stop itself and places the order again", "error")
                continue
            self._book(leg, r, n, r.get("px"), None)
            r["booked"] = int(r.get("booked") or 0) + n
            self._tell(f"{d.id}: stop order leg {leg} ({r['action']} {n} @ {r.get('px')}) is gone from IBKR and "
                       f"so is the position - booked as filled AT THE STOP PRICE. The real fill price is in TWS "
                       f"(Trades / Executions); check it.", "warn")
        return changed

    def _book(self, leg: str, r: dict, n: int, avg, when: Optional[str]):
        """n contracts of leg `leg` were closed by its broker stop."""
        d, tr = self.d, self.d.trade
        px = float(avg) if avg else None
        if tr is None or r.get("trade_id") != d.meta.get("trade_id"):
            # a stop of a trade the desk no longer has (closed by hand / forgotten): IBKR now holds a
            # position nobody manages
            d.attention = (f"A stop order of an earlier trade filled at IBKR ({r['action']} {n} @ {px}). "
                           f"Check the position in TWS, then press 'Positions are correct'.")
            self._tell(f"{d.id}: old stop order {r['key']} filled {r['action']} {n} @ {px} - needs attention",
                       "error")
            return
        d.held += (1 if r["action"] == "BUY" else -1) * n
        t = when or d.now().isoformat()
        d.meta.setdefault("fills", []).append({"time": t, "action": r["action"], "qty": n, "price": px,
                                               "opening": False, "broker_stop": True})
        k = int(leg) - 1
        kind = tr.kind[k] if k < len(tr.kind) else 0
        rec = {"leg": int(leg), "reason": STOP_REASON.get(kind, "stop"), "level": r.get("level"), "time": t,
               "qty": n, "fill": px, "adj": float(d.meta.get("roll_adj") or 0.0), "broker_stop": True}
        pend = next((e for e in d.pending_exits if int(e["leg"]) == int(leg)), None)
        if pend is not None:
            # the desk had closed the leg already (its own stop check, or an exit waiting for this cancel)
            if pend["reason"] in STOP_KINDS:
                rec.update(reason=pend["reason"], level=pend["level"])
            pend["qty"] = int(pend["qty"]) - n
            if pend["qty"] <= 0:
                d.pending_exits.remove(pend)
        elif k < len(tr.open) and tr.open[k]:
            # the broker stop came first (desk / hub was down, or a gap): the leg leaves as a stop exit
            if n >= tr.q[k]:
                tr.open[k] = False
                tr.exits.append({"leg": int(leg), "reason": rec["reason"], "level": rec["level"], "time": t})
                if hasattr(tr, "_ui"):
                    tr._ui()
            else:
                tr.q[k] -= n                               # part filled: the rest of the leg trades on
        else:
            log.error(f"[{d.id}] stop order leg {leg} filled {n} but the leg was already closed - check TWS")
        d.meta.setdefault("exits", []).append(rec)
        log.info(f"[{d.id}] IBKR stop filled: leg {leg} {r['action']} {n} @ {px} "
                 f"({REASON.get(rec['reason'], rec['reason'])}) -> holding {d.held:+d}")

    # ------------------------------------------------------------------ keep the orders in line with the trade
    def maintain(self):
        """Place a stop for every open leg that has none, move the ones whose stop moved, cancel the rest."""
        d, tr, now = self.d, self.d.trade, _now()
        tid = d.meta.get("trade_id")
        exiting = {int(e["leg"]) for e in d.pending_exits} | \
                  {int(e["leg"]) for e in ((d.order or {}).get("exits") or [])}
        want = {}
        if tr is not None and tr.is_open and d.held and d.meta.get("entry_fill") is not None and d.pos_con_id:
            for k, (is_open, q) in enumerate(zip(tr.open, tr.q)):
                if is_open and q > 0 and (k + 1) not in exiting:
                    px = self.broker_px(tr.stop[k])
                    if px is not None:
                        want[str(k + 1)] = (px, int(q), float(tr.stop[k]))
        changed = False
        for leg, r in list(self.legs.items()):
            if r["state"] == "cancel":
                continue
            if leg in want and r.get("trade_id") == tid and int(r["con_id"]) == int(d.pos_con_id or 0):
                continue
            if r.get("trade_id") == tid and int(leg) in exiting:
                continue                                   # the exit decides (Deployment.sync / ready_to_close)
            self._cancel(leg, r, "no longer needed")
            changed = True
        if changed:
            d.save()
        if d.order and d.order.get("opening"):
            return                                         # the entry is still filling: its size is not final
        for leg, (px, q, level) in want.items():
            r = self.legs.get(leg)
            if r is None:
                if d.attention or now < self.paused_until or now < self._retry_at.get(leg, 0.0):
                    continue
                resting = sum(int(x["qty"]) - int(x.get("booked") or 0) for x in self.legs.values())
                if resting + q > abs(d.held):
                    continue                               # never more stop than position: it could flip it
                self._place(leg, px, q, level)
            elif r["state"] == "working":
                self._modify(leg, r, px, q, level)

    def _place(self, leg: str, px: float, q: int, level: float):
        d, now = self.d, _now()
        self.seq += 1
        acct = d.trade_account
        key = d.hub.order_key(f"{d.id}_stop{leg}_{d.meta.get('trade_id')}_{self.seq}", acct)
        action = "SELL" if d.trade.side > 0 else "BUY"
        r = {"key": key, "trade_id": d.meta.get("trade_id"), "qty": q, "px": px, "level": level,
             "con_id": int(d.pos_con_id), "expiry": d.pos_expiry, "account": acct, "action": action,
             "state": "new", "booked": 0, "placed": now, "mod_at": 0.0}
        self.legs[leg] = r
        d.save()                                           # the key is on disk first: a restart never doubles it
        res = d.hub.stop_order(key, d.market.contract(d.pos_expiry, d.pos_con_id), action, q, px, account=acct)
        if res is None:
            log.warning(f"[{d.id}] stop order leg {leg}: no answer from the hub - checking the key")
            return                                         # poll() asks the hub about the key
        err = str((res.get("errors") or {}).get(key, ""))
        if "already submitted" not in err and (res.get("_status") or res.get("rejected") or not res.get("accepted")):
            del self.legs[leg]
            # an older hub cannot hold stop orders at all (501): say it, then ask again only hourly
            wait = 3600.0 if res.get("_status") == 501 else self._secs("broker_stop_retry_seconds", 60.0)
            self._retry_at[leg] = now + wait
            self._tell(f"{d.id}: stop order for leg {leg} ({action} {q} @ {px:g}) could not be placed: "
                       f"{err or res.get('_text') or res} - the desk watches the stop itself and tries again",
                       "error")
            d.save()
            return
        r["state"] = "working"
        d.meta["broker_stop"] = True                       # this trade has had a stop at IBKR (see _broker_checked)
        log.info(f"[{d.id}] stop order at IBKR: leg {leg} {action} {q} {d.meta.get('contract')} stop {px:g} "
                 f"(level {level:g})")
        d.save()

    def _modify(self, leg: str, r: dict, px: float, q: int, level: float):
        d, now = self.d, _now()
        total = q + int(r.get("booked") or 0)                 # the hub's quantity is the order's total
        moved = abs(px - float(r["px"])) >= d.market.tick - 1e-9
        if not moved and total == int(r["qty"]):
            return
        if now - float(r.get("mod_at") or 0.0) < self._secs("broker_stop_modify_seconds", 60.0):
            return                                         # rate limit: trailing must not spam IBKR
        r["mod_at"] = now
        res = d.hub.modify_stop(r["key"], stop_price=px if moved else None,
                                qty=total if total != int(r["qty"]) else None)
        if res is None or res.get("_status"):
            log.warning(f"[{d.id}] stop order leg {leg} not moved to {px:g} "
                        f"({'no answer' if res is None else res.get('_text')}) - tried again later")
            d.save()
            return
        log.info(f"[{d.id}] stop order leg {leg} moved {r['px']:g} -> {px:g}"
                 + (f", {r['qty']} -> {total} contracts" if total != int(r["qty"]) else ""))
        r.update(px=px, qty=total, level=level)
        d.save()

    def _cancel(self, leg: str, r: dict, why: str):
        r["state"], r["cancel_at"], r["why"] = "cancel", _now(), why
        r.pop("hit_at", None)
        log.info(f"[{self.d.id}] cancelling stop order leg {leg} ({why})")
        self.d.hub.cancel(r["key"])

    # ------------------------------------------------------------------ exits
    def ready_to_close(self) -> bool:
        """May the closing order for the pending exits go out? Only once no stop order of those legs can
        fill any more. Cancels them (other reasons) or waits for their fill (the desk's stop was hit)."""
        d, now = self.d, _now()
        tid = d.meta.get("trade_id")
        busy, changed = False, False
        for e in d.pending_exits:
            leg = str(e["leg"])
            r = self.legs.get(leg)
            if r is None:
                continue
            busy = True
            if r["state"] != "working":
                continue                                   # being placed / cancelled: the poll settles it
            if e["reason"] in STOP_KINDS:
                if not r.get("hit_at"):
                    r["hit_at"] = now
                    changed = True
                    log.info(f"[{d.id}] desk stop hit on leg {leg}: waiting for the IBKR stop order to fill "
                             f"(max {self._secs('broker_stop_wait_seconds', 20.0):g}s)")
                    continue
                if now - float(r["hit_at"]) < self._secs("broker_stop_wait_seconds", 20.0):
                    continue
                log.warning(f"[{d.id}] IBKR stop order leg {leg} not filled "
                            f"{now - float(r['hit_at']):.0f}s after the desk's stop - cancelling it, "
                            f"then closing at market")
                self._cancel(leg, r, "stop not filled")
            else:
                self._cancel(leg, r, f"exit: {REASON.get(e['reason'], e['reason'])}")
            changed = True
        # a stop of another trade / contract still being cancelled could still fill as well
        busy = busy or bool(self._lost) or any(r.get("trade_id") != tid or int(r["con_id"]) != int(d.pos_con_id or 0)
                           for r in self.legs.values())
        if changed:
            d.save()
        return not busy

    def clear_for_roll(self) -> bool:
        """Before a contract roll: cancel every stop order (the old month) and place none for a while.
        True = nothing is left, the roll may start."""
        if not self.legs:
            return True
        self.paused_until = _now() + 180.0
        for leg, r in self.legs.items():
            if r["state"] != "cancel":
                self._cancel(leg, r, "contract roll")
        self.d.save()
        return False

    # ------------------------------------------------------------------ messages
    def _tell(self, text: str, level: str = "info"):
        """A log line and, under the engine, an event on the Live page."""
        try:
            self.d.notify(text, level)
        except Exception:
            log.error(text)
