"""Broker stops (live only): each open leg's stop rests at IBKR as a stop order, against a fake hub.

The fake hub keeps a real net position per contract, so every test can also check the one thing that
matters most: the account is never closed twice and never flipped.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk import brokerstops as BS  # noqa: E402
from desk import deployment as DEP  # noqa: E402
from desk import engine as ENG  # noqa: E402
from desk import markets  # noqa: E402
from desk.hub import Hub as RealHub  # noqa: E402
from desk.logic.base import ExitRules, Plan  # noqa: E402
from desk.store import read_jsonl  # noqa: E402
from desk.trade import Trade  # noqa: E402

OLD, NEW = 815824257, 900000001          # MESZ6, MESH7 (fake con_ids)
T0 = "2026-11-13T14:05:00+00:00"


class Hub:
    """Fills market orders at once at fill_px; stop orders rest until trigger() fills them."""

    def __init__(self):
        self.algo_id, self.account_id = "t", "DU_DEFAULT"
        self.calls = []                       # ("submit" | "stop" | "modify" | "cancel" | "positions", ...)
        self.status = {}
        self.fill_px = {OLD: 7000.0, NEW: 7050.0}
        self.pos = {}                         # con_id -> net contracts at "IBKR"
        self.confirm_cancel = True            # False: a cancel stays PENDING_CANCEL until confirm()
        self.reject_stops = False
        self.stops = {}

    # --- normal orders
    def order_key(self, ref, account=None):
        return f"t_{account or self.account_id}_{ref}"

    def order(self, key, contract, action, qty, exit_, account=None):
        return {"order_key": key, "account_id": account or self.account_id, "contract": contract,
                "action": action, "quantity": qty, "is_exit": exit_}

    def submit(self, key, contract, action, qty, exit_, account=None):
        return self.submit_batch(key, [self.order(key, contract, action, qty, exit_, account)])

    def submit_batch(self, bk, orders):
        for o in orders:
            self.calls.append(("submit", o["action"], o["quantity"], int(o["contract"]["con_id"])))
            cid = int(o["contract"]["con_id"])
            self.pos[cid] = self.pos.get(cid, 0) + (1 if o["action"] == "BUY" else -1) * o["quantity"]
            self.status[o["order_key"]] = {"status": "FILLED", "filled_qty": o["quantity"],
                                           "avg_fill_price": self.fill_px.get(cid, 7000.0)}
        return {"accepted": len(orders), "rejected": 0, "errors": {}}

    def order_status(self, key):
        return self.status.get(key, {"status": "NOT_FOUND"})

    def positions(self, symbol=None, account=None):
        self.calls.append(("positions",))
        return [{"con_id": c, "accounts": [{"account": account, "qty": float(q)}]} for c, q in self.pos.items()]

    # --- stop orders
    def stop_order(self, key, contract, action, qty, stop_price, account=None):
        self.calls.append(("stop", action, qty, stop_price, int(contract["con_id"]), account))
        if self.reject_stops:
            return {"accepted": 0, "rejected": 1, "errors": {key: "IBKR_REJECTED"}}
        self.stops[key] = {"action": action, "qty": qty, "px": stop_price, "con": int(contract["con_id"])}
        self.status[key] = {"status": "PLACED", "filled_qty": 0, "avg_fill_price": None}
        return {"accepted": 1, "rejected": 0, "errors": {}}

    def modify_stop(self, key, stop_price=None, qty=None):
        self.calls.append(("modify", key, stop_price, qty))
        if stop_price is not None:
            self.stops[key]["px"] = stop_price
        if qty is not None:
            self.stops[key]["qty"] = qty
        return {"status": "modify_sent"}

    def cancel(self, key):
        self.calls.append(("cancel", key))
        st = self.status.get(key)
        if st and st["status"] == "PLACED":
            st["status"] = "CANCELLED" if self.confirm_cancel else "PENDING_CANCEL"
        return True

    def confirm(self):
        for st in self.status.values():
            if st["status"] == "PENDING_CANCEL":
                st["status"] = "CANCELLED"

    def trigger(self, key, px):
        s, st = self.stops[key], self.status[key]
        st.update(status="FILLED", filled_qty=s["qty"], avg_fill_price=px, filled_at="2026-11-13T15:00:00+00:00")
        self.pos[s["con"]] = self.pos.get(s["con"], 0) + (1 if s["action"] == "BUY" else -1) * s["qty"]

    # --- helpers for the tests
    def working(self):
        return {k: s for k, s in self.stops.items() if self.status[k]["status"] == "PLACED"}

    def sent(self):
        return [c for c in self.calls if c[0] == "submit"]


class Logic:
    timeframe, max_day_trades = 5, 0

    def exit_rules(self):
        return ExitRules(be_after_tp1=True)


class RevLogic(Logic):
    """Stop-and-reverse: the same size the other way, stop 10 points."""

    def make_reverse(self, old):
        px = float(old.reverse_ready["px"])
        return Trade(side=-old.side, entry=px, stop0=px + 10 * old.side, q=list(old.q), tp_r=2.0,
                     entry_minute=old.reverse_ready["minute"])


class S:
    dry_run = False
    entry_wait_seconds = 60
    account_id = "DU_DEFAULT"
    entry_max_age_minutes = 0
    entry_max_chase_r = 0
    broker_stops = True
    broker_stop_wait_seconds = 20
    broker_stop_modify_seconds = 60
    broker_stop_retry_seconds = 60
    broker_stop_poll_seconds = 0
    reconcile_minutes = 5


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(DEP, "STATE", tmp_path)
    monkeypatch.setattr(DEP, "JOURNAL", tmp_path / "journal.jsonl")
    monkeypatch.setattr(DEP, "_POLL_SECS", 0.0)
    clock = Clock()
    monkeypatch.setattr(BS, "_now", clock)
    hub = Hub()
    events = []

    def make(logic=None, settings=None):
        card = {"id": "x", "name": "Test", "default_qty": [1, 2], "family": "S&P 500"}
        cfg = {"id": "x@mes", "strategy": "x", "market": "MES", "qty": [1, 2], "enabled": True, "account": "DU_B"}
        d = DEP.Deployment(cfg, card, logic or Logic(), markets.get("MES"), hub, settings or S())
        d.trade_px = d.signal_px = 7000.0
        d.notify = lambda text, level="info": events.append((level, text))
        return d
    return make, hub, clock, events


def open_trade(d, px=7000.0, stop=6990.0):
    p = Plan(side=1, kind="market", level=px, anchor="a", signal_time="2026-11-13T09:00:00-05:00",
             after="2026-11-13T09:05:00-05:00", final=True, session=1, stop=stop, tp_r=2.0)
    d._enter(p, px, pd.Timestamp(T0).isoformat(), (OLD, "202612"))
    d.sync()           # entry order
    d.sync()           # filled -> stop orders placed
    assert d.held == 3 and d.order is None


def stop_keys(d):
    return {leg: r["key"] for leg, r in d.bstops.legs.items()}


# ---------------------------------------------------------------------------------------------- placing
def test_entry_fill_places_one_stop_per_leg_in_the_trade_account(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    stops = [c for c in hub.calls if c[0] == "stop"]
    assert sorted(stops) == [("stop", "SELL", 1, 6990.0, OLD, "DU_B"), ("stop", "SELL", 2, 6990.0, OLD, "DU_B")]
    assert set(d.bstops.legs) == {"1", "2"} and all(r["state"] == "working" for r in d.bstops.legs.values())
    assert all("_DU_B_" in k for k in stop_keys(d).values())
    d.sync()
    assert len([c for c in hub.calls if c[0] == "stop"]) == 2         # never a second stop for a leg


def test_stop_price_is_level_plus_basis_rounded_away_from_the_market(env):
    make, hub, clock, events = env
    d = make()
    d.signal_px = 6995.0                       # bars on another month: the traded contract is 5 points higher
    open_trade(d, px=6995.0, stop=6985.1)      # an off-tick level (a cap / trail can produce one)
    assert d.meta["basis"] == 5.0
    assert {c[3] for c in hub.calls if c[0] == "stop"} == {6990.0}    # 6990.1 -> down to the tick
    d.trade.side = -1                          # a short's stop rounds UP
    assert d.bstops.broker_px(6985.1) == 6990.25


def test_dry_run_and_old_settings_never_place_stop_orders(env):
    make, hub, clock, events = env

    class Dry(S):
        dry_run = True

    class Old:                                 # a settings object from before broker stops
        dry_run, entry_wait_seconds, account_id, entry_max_age_minutes = False, 60, "DU_DEFAULT", 0
    for st in (Dry(), Old()):
        hub.calls.clear()
        (DEP.STATE / "deployments" / "x@mes.json").unlink(missing_ok=True)      # a fresh deployment
        d = make(settings=st)
        open_trade(d)
        assert not [c for c in hub.calls if c[0] in ("stop", "positions")] and not d.bstops.legs
        d._exits(d.trade.close_all("manual", 7001.0))
        d.sync(); d.sync()
        assert d.held == 0


def test_placement_failure_keeps_trading_on_the_desk_stop_and_retries(env):
    make, hub, clock, events = env
    hub.reject_stops = True
    d = make()
    open_trade(d)
    assert not d.bstops.legs and [lv for lv, _ in events] == ["error", "error"]
    d.sync()
    assert len([c for c in hub.calls if c[0] == "stop"]) == 2           # not retried at once
    clock.t += 61
    hub.reject_stops = False
    d.sync()
    assert set(d.bstops.legs) == {"1", "2"}                              # retried after a minute


def test_failed_placement_still_closes_on_the_desk_stop(env):
    make, hub, clock, events = env
    hub.reject_stops = True
    d = make()
    open_trade(d)
    d.on_price(6989.0, pd.Timestamp("2026-11-13T14:30:00Z"), (OLD, "202612"))
    assert hub.sent()[-1][1:3] == ("SELL", 3)                 # at once: no stop order to wait for
    d.sync()
    assert d.held == 0 and hub.pos[OLD] == 0


# ---------------------------------------------------------------------------------------------- moving
def test_break_even_after_tp1_moves_the_runner_stop_and_trailing_is_rate_limited(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)                                         # tp1 = 7020
    k1, k2 = stop_keys(d)["1"], stop_keys(d)["2"]
    d.on_minute(pd.Series({"t": pd.Timestamp("2026-11-13T14:10:00Z"), "open": 7010.0, "high": 7021.0,
                           "low": 7009.0, "close": 7015.0}), (OLD, "202612"))
    d.sync(); d.sync()                                    # cancel confirmed -> close sent -> filled
    # leg 1: target -> its stop cancelled FIRST, then the close; leg 2: stop moved to break-even
    i_cancel = hub.calls.index(("cancel", k1))
    i_close = next(i for i, c in enumerate(hub.calls) if c[0] == "submit" and c[1] == "SELL")
    assert i_cancel < i_close and hub.sent()[-1][1:3] == ("SELL", 1)
    assert ("modify", k2, 7000.0, None) in hub.calls and hub.stops[k2]["px"] == 7000.0
    assert d.held == 2 and set(d.bstops.legs) == {"2"}
    # the runner trails: within a minute nothing is sent, a sub-tick change never
    d.trade.stop[1] = 7003.0
    d.sync()
    assert hub.stops[k2]["px"] == 7000.0
    clock.t += 61
    d.trade.stop[1] = 7003.1                              # 7003.1 -> 7003.0 (down to the tick)
    d.sync()
    assert hub.stops[k2]["px"] == 7003.0
    n = len([c for c in hub.calls if c[0] == "modify"])
    clock.t += 61
    d.trade.stop[1] = 7003.2                              # still 7003.0 at the tick: no modify
    d.sync()
    assert len([c for c in hub.calls if c[0] == "modify"]) == n


# ---------------------------------------------------------------------------------------------- exits
def test_target_exit_waits_for_the_cancel_confirmation_then_checks_the_position(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    hub.confirm_cancel = False
    d._exits(d.trade.close_all("manual", 7005.0))
    d.sync()
    assert {c[1] for c in hub.calls if c[0] == "cancel"} == set(stop_keys(d).values())
    assert len(hub.sent()) == 1 and d.held == 3            # no close while the stops may still fill
    d.sync()
    assert len(hub.sent()) == 1
    hub.confirm()
    d.sync()                                               # confirmed -> positions checked -> close
    assert hub.calls[-2][0] == "positions" and hub.calls[-1] == ("submit", "SELL", 3, OLD)
    d.sync()
    assert d.held == 0 and hub.pos[OLD] == 0
    assert d.trade is None and not d.bstops.legs


def test_a_stop_that_fills_during_the_cancel_is_booked_and_not_closed_again(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    keys = stop_keys(d)
    hub.confirm_cancel = False
    d._exits(d.trade.close_all("time", 6995.0))
    d.sync()
    hub.trigger(keys["1"], 6989.75)                         # leg 1's stop filled before the cancel landed
    hub.trigger(keys["2"], 6989.75)
    d.sync()
    assert len(hub.sent()) == 1 and d.held == 0 and hub.pos[OLD] == 0    # nothing sent: nothing left
    row = read_jsonl(DEP.JOURNAL)[-1]
    assert [lg["fill"] for lg in row["legs"]] == [6989.75, 6989.75]
    assert {lg["reason"] for lg in row["legs"]} == {"stop"}


def test_desk_stop_hit_waits_for_the_broker_fill(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    keys = stop_keys(d)
    d.on_price(6989.0, pd.Timestamp("2026-11-13T14:30:00Z"), (OLD, "202612"))
    assert len(hub.sent()) == 1 and d.held == 3 and not [c for c in hub.calls if c[0] == "cancel"]
    clock.t += 3
    hub.trigger(keys["1"], 6989.5)
    hub.trigger(keys["2"], 6989.25)
    d.sync()
    assert len(hub.sent()) == 1 and d.held == 0 and hub.pos[OLD] == 0
    row = read_jsonl(DEP.JOURNAL)[-1]
    assert sorted(lg["fill"] for lg in row["legs"]) == [6989.25, 6989.5]
    # P&L at the broker's fills: (6989.5 - 7000) x 1 + (6989.25 - 7000) x 2 = -32 pts x $5
    assert row["pnl"] == -160.0 and row["result"] == "Stop loss"


def test_desk_stop_hit_falls_back_to_a_market_close_when_the_broker_stop_does_not_fill(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    d.on_price(6989.0, pd.Timestamp("2026-11-13T14:30:00Z"), (OLD, "202612"))
    clock.t += 10
    d.sync()
    assert len(hub.sent()) == 1 and not [c for c in hub.calls if c[0] == "cancel"]
    clock.t += 11                                           # 21 s > broker_stop_wait_seconds
    hub.confirm_cancel = False
    d.sync()
    assert len([c for c in hub.calls if c[0] == "cancel"]) == 2 and len(hub.sent()) == 1
    hub.confirm()
    d.sync()
    assert hub.sent()[-1][1:3] == ("SELL", 3)
    d.sync()
    assert d.held == 0 and hub.pos[OLD] == 0


def test_broker_stop_fill_while_the_desk_was_down_is_booked_after_restart(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    keys = stop_keys(d)
    del d                                                   # the desk goes down ...
    hub.trigger(keys["1"], 6990.0)                          # ... and both stops fill at IBKR
    hub.trigger(keys["2"], 6989.75)
    d2 = make()                                             # restart: state from disk
    assert stop_keys(d2) == keys and d2.held == 3
    d2.sync()
    assert len(hub.sent()) == 1 and d2.held == 0 and hub.pos[OLD] == 0 and d2.trade is None
    row = read_jsonl(DEP.JOURNAL)[-1]
    assert row["result"] == "Stop loss" and sorted(lg["fill"] for lg in row["legs"]) == [6989.75, 6990.0]


def test_restart_reattaches_working_stops_without_duplicates(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    keys = stop_keys(d)
    d2 = make()
    d2.sync(); d2.sync()
    assert stop_keys(d2) == keys and len([c for c in hub.calls if c[0] == "stop"]) == 2
    d2.trade.stop[0] = d2.trade.stop[1] = 6995.0            # and they are still managed
    d2.sync()
    assert hub.stops[keys["1"]]["px"] == 6995.0 and hub.stops[keys["2"]]["px"] == 6995.0


def test_a_close_never_goes_beyond_what_ibkr_holds(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    hub.pos[OLD] = 0                                        # gone at IBKR (closed in TWS, say)
    d._exits(d.trade.close_all("manual", 7001.0))
    for _ in range(4):                                      # cancel the stops, then three looks at IBKR
        d.sync()
        d._retry_at = 0.0
    assert len(hub.sent()) == 1 and hub.pos[OLD] == 0       # no SELL into a flat account
    assert "IBKR holds only 0" in d.attention and events[-1][0] == "error"


def test_reverse_after_the_broker_stop_does_not_double_exit(env):
    make, hub, clock, events = env
    d = make(logic=RevLogic())
    open_trade(d)
    old = stop_keys(d)
    d.on_price(6989.0, pd.Timestamp("2026-11-13T14:30:00Z"), (OLD, "202612"))
    d.trade.reverse_ready = {"px": 6990.0, "minute": "2026-11-13T14:30:00+00:00"}
    d.signal_px = d.trade_px = 6990.0
    hub.fill_px[OLD] = 6990.0
    hub.trigger(old["1"], 6990.0)
    hub.trigger(old["2"], 6990.0)
    d.sync()                                                # books the stop, opens the reverse
    d.sync()                                                # reverse filled -> its own stops
    assert [c[1:3] for c in hub.sent()] == [("BUY", 3), ("SELL", 3)]      # entry, reverse - no extra close
    assert hub.pos[OLD] == -3 and d.held == -3 and d.trade.side == -1
    new = [c for c in hub.calls if c[0] == "stop"][2:]
    assert sorted((c[1], c[2], c[3]) for c in new) == [("BUY", 1, 7000.0), ("BUY", 2, 7000.0)]
    assert set(stop_keys(d).values()).isdisjoint(old.values())


# ---------------------------------------------------------------------------------------------- roll
def test_roll_cancels_the_old_month_stops_first_then_places_them_on_the_new_month(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    old = stop_keys(d)
    hub.confirm_cancel = False
    msg = d.start_roll(NEW, "202703", "test")
    assert "being cancelled" in msg and d.roll is None and len(hub.sent()) == 1
    assert {c[1] for c in hub.calls if c[0] == "cancel"} == set(old.values())
    d.sync()
    assert d.roll is None and set(d.bstops.legs) == {"1", "2"}       # not confirmed yet: no roll
    hub.confirm()
    d.sync()
    assert not d.bstops.legs                                          # cancelled, and none re-placed
    assert d.start_roll(NEW, "202703", "test") == ""
    d.sync()                                                          # roll filled
    assert d.roll is None and d.pos_con_id == NEW and hub.pos == {OLD: 0, NEW: 3}
    d.sync()
    new = [c for c in hub.calls if c[0] == "stop"][2:]
    # the new month is 50 points higher: basis + 50 -> stop 6990 + 50
    assert sorted((c[2], c[3], c[4]) for c in new) == [(1, 7040.0, NEW), (2, 7040.0, NEW)]


# ---------------------------------------------------------------------------------------------- reconcile
def test_reconcile_counts_a_broker_stop_fill_before_comparing(env, monkeypatch, tmp_path):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    for k in stop_keys(d).values():
        hub.trigger(k, 6990.0)                              # filled at IBKR, not polled by the desk yet
    monkeypatch.setattr(ENG, "OTHER_STATES", str(tmp_path / "none" / "*.json"))
    monkeypatch.setattr(ENG, "EVENTS", tmp_path / "events.jsonl")
    e = ENG.Engine.__new__(ENG.Engine)
    e.s, e.deps, e.hub = S(), {d.id: d}, hub
    e._outside, e._mismatch, e._next_reconcile = {}, {}, 0.0
    d.bstops._polled = clock.t                              # a normal poll would skip it now
    e._reconcile([d])
    assert d.held == 0 and not d.attention and not e._mismatch


# ---------------------------------------------------------------------------------------------- hub client
def test_hub_client_sends_stp_only_to_a_hub_that_can_hold_it(monkeypatch):
    h = RealHub("http://x", "", "pattern_desk", "DU1")
    h.features = set()                                      # an older hub
    res = h.stop_order("k", {"con_id": 1}, "SELL", 2, 6990.0)
    assert res["_status"] == 501
    sent = []
    monkeypatch.setattr(h, "submit_batch", lambda bk, orders: sent.append(orders) or {"accepted": 1})
    h.features = {"stop_orders"}
    h.stop_order("k", {"con_id": 1}, "SELL", 2, 6990.0, account="DU2")
    (o,), = sent
    assert o["order_type"] == "STP" and o["stop_price"] == 6990.0 and o["is_exit"] is True
    assert o["account_id"] == "DU2" and "chase_bid_secs" not in o


def test_a_lost_answer_is_resolved_by_key_never_by_a_second_stop(env, monkeypatch):
    make, hub, clock, events = env
    real = hub.stop_order
    monkeypatch.setattr(hub, "stop_order", lambda *a, **k: real(*a, **k) and None)   # placed, answer lost
    d = make()
    open_trade(d)
    assert all(r["state"] == "new" for r in d.bstops.legs.values())
    d.sync()
    assert all(r["state"] == "working" for r in d.bstops.legs.values())
    assert len([c for c in hub.calls if c[0] == "stop"]) == 2


def test_a_part_filled_stop_shrinks_its_leg_and_sends_nothing(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    k2 = stop_keys(d)["2"]
    hub.status[k2].update(status="PARTIAL", filled_qty=1, avg_fill_price=6990.0)
    hub.pos[OLD] -= 1
    d.sync()
    assert d.held == 2 and d.trade.q == [1, 1] and d.trade.open == [True, True]
    assert len(hub.sent()) == 1 and d.target() == d.held


def test_closed_by_hand_cancels_the_resting_stops(env):
    """The operator closed the position in TWS and pressed 'Closed by hand': the stops resting at IBKR must go,
    or a later stop fill would open a new position nobody manages."""
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    assert len(hub.working()) == 2
    sent_before = len(hub.sent())
    # what Engine.resolve_attention(how="closed_by_hand") does to the deployment
    d.trade.close_all("manual", float("nan"), pd.Timestamp(T0).isoformat())
    d.held, d.order, d.pending_exits = 0, None, []
    d._finish_if_done()
    d.trade, d.meta = None, {}
    d.sync()
    d.sync()
    assert hub.working() == {} and d.bstops.legs == {}
    assert len(hub.sent()) == sent_before                            # and no closing order was sent


# ---------------------------------------------------------------------------------------------- hub reconnect
def _lose_after_reconnect(hub, d, filled_at_ibkr: bool):
    """TWS restarted overnight: the hub no longer finds the stop orders and reports them CANCELLED 0/N.
    filled_at_ibkr: they really filled before the restart (the position is gone at IBKR)."""
    for k, s in list(hub.stops.items()):
        hub.status[k] = {"status": "CANCELLED", "filled_qty": 0, "avg_fill_price": None,
                         "error_msg": "Not found on IBKR after reconnect"}
        if filled_at_ibkr:
            hub.pos[s["con"]] = hub.pos.get(s["con"], 0) + (1 if s["action"] == "BUY" else -1) * s["qty"]


def test_stops_lost_by_the_hub_but_filled_at_ibkr_are_booked_at_the_stop_price(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)                                          # +3, stops at 6990
    _lose_after_reconnect(hub, d, filled_at_ibkr=True)
    d.sync()
    assert d.held == 3 and d.bstops._lost                  # not booked on one look
    assert not hub.sent()[1:]                              # and no close / new stop sent meanwhile
    clock.t += 11
    d.sync()
    assert d.held == 0 and not d.bstops._lost and d.trade is None
    assert hub.pos[OLD] == 0 and len(hub.sent()) == 1      # only the entry: nothing closed twice
    assert any(lv == "warn" and "AT THE STOP PRICE" in t for lv, t in events)
    j = read_jsonl(DEP.JOURNAL)
    assert j and j[-1]["pnl"] < 0                          # a loss, not "$0.00 closed by hand"


def test_stops_lost_by_the_hub_with_the_position_still_there_are_placed_again(env):
    make, hub, clock, events = env
    d = make()
    open_trade(d)
    _lose_after_reconnect(hub, d, filled_at_ibkr=False)
    d.sync()
    assert d.held == 3 and not d.bstops._lost and not d.bstops.legs
    assert any(lv == "error" and "ended at IBKR" in t for lv, t in events)
    clock.t += 61
    d.sync()
    assert set(d.bstops.legs) == {"1", "2"}                # protected again
