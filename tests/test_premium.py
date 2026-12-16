"""
Premium Breakout (desk/premium), offline: a fake hub and a fake clock.

    python -m pytest tests/test_premium.py -q

The replay test feeds the backtest's own 1-minute quotes (ndx_spx_0dte_backtest/results/premium_breakout/cache) through
the live code and compares every trade with premium_breakout_backtest.simulate().
"""
from __future__ import annotations

import datetime as dt
import math
import sys
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk.premium import desk as D  # noqa: E402
from desk.premium.strikes import Finder, quote  # noqa: E402

BT = ROOT.parent / "ndx_spx_0dte_backtest"
DAY = dt.date(2026, 12, 15)                         # Tuesday
EXP = ["20261215", "20261216", "20261217", "20261218", "20261221"]
CALL, PUT = 111, 222


class FakeHub:
    def __init__(self):
        self.px, self.registered, self.up, self.sent, self.status = {}, set(), True, [], {}
        self.pos = {}                               # con_id -> broker quantity
        self.fill, self.calls, self.last_error = True, [], ""

    def order_key(self, ref, account=None):
        return f"t_{account}_{ref}"

    def order(self, key, contract, action, qty, exit_, account=None):
        return {"order_key": key, "contract": contract, "action": action, "quantity": qty, "is_exit": exit_}

    @staticmethod
    def ok(r):
        return isinstance(r, dict) and "_status" not in r

    def health(self):
        return {"mds_connected": True, "oms_connected": True, "registered_algos": list(self.registered),
                "clock": {"ok": True}} if self.up else None

    def _call(self, method, path, timeout=10, json=None):
        self.calls.append(path)
        if path == "/algo/register":
            self.registered.add(json["algo_id"])
        if path == "/algo/deregister":
            self.registered.discard(json["algo_id"])
        return {"expiries": EXP} if path == "/chain/expiries" else {}

    def qualify(self, c, attempts=1):
        return {"C": CALL, "P": PUT}[c["right"]]

    def prices(self, contracts):
        return {c["con_id"]: self.px[c["con_id"]] for c in contracts if c["con_id"] in self.px}

    def positions(self, symbol, account=None, sec_type="OPT"):
        return [{"con_id": k, "accounts": [{"account": account, "qty": v}]} for k, v in self.pos.items()]

    def submit_batch(self, key, orders):
        o = orders[0]
        self.sent.append(o)
        if self.fill == "down":
            return None
        if self.fill:
            q = self.px[o["contract"]["con_id"]]
            sign = 1 if o["action"] == "BUY" else -1
            cid = o["contract"]["con_id"]
            self.pos[cid] = self.pos.get(cid, 0) + sign * o["quantity"]
            self.status[key] = {"status": "FILLED", "filled_qty": o["quantity"], "avg_fill_price": (q["bid"] + q["ask"]) / 2}
        else:
            self.status[key] = {"status": "PLACED", "filled_qty": 0}
        return {"accepted": 1}

    def order_status(self, key):
        return self.status.get(key, {"status": "NOT_FOUND"})

    def cancel(self, key):
        self.status[key] = {"status": "CANCELLED", "filled_qty": 0}


class Rig:
    def __init__(self, tmp, monkeypatch, cfg=None, start="09:30"):
        monkeypatch.setattr(D, "DIR", tmp)
        monkeypatch.setattr(D.Finder, "start", lambda f: f.found.update(C={7000.0: CALL}, P={6990.0: PUT}) or f)
        self.events = []
        s = SimpleNamespace(hub_url="", hub_api_key="", algo_id="pattern_desk", account_id="DU1", dry_run=False,
                            entry_wait_seconds=60, reconcile_minutes=5)
        self.engine = SimpleNamespace(s=s, event=lambda t, l="info": self.events.append((l, t)), _check_account=lambda a: a)
        self.hub = FakeHub()
        self.now = D.at(DAY, start)
        self.boot()
        self.d.bots["pb1"].cfg.update({"enabled": True, **(cfg or {})})
        self.quote(10, 10)

    def boot(self):
        self.d = D.PremiumDesk(self.engine, self.hub)
        self.d.clock = lambda: self.now
        self.d.make_hub = lambda: self.hub

    @property
    def b(self):
        return self.d.bots["pb1"]

    def quote(self, c=None, p=None, w=0.2, **kw):
        for cid, v, dl in ((CALL, c, .5), (PUT, p, -.5)):
            if v is not None:
                self.hub.px[cid] = {"bid": v - w / 2, "ask": v + w / 2, "delta": dl, "delta_age": 1, "stale": False, **kw}

    def run(self, secs=6):
        for _ in range(secs):
            self.now += dt.timedelta(seconds=1)
            self.d._health_next = self.d._reconcile_next = 0
            self.d.cycle()

    def to(self, hm, day=None):
        self.now = D.at(day or self.now.date(), hm)
        self.run(1)

    def noted(self):
        self.to("09:32")
        self.to("09:35")
        assert self.b.watch["sides"]["C"]["ref"] == 10 and self.b.watch["expiry"] == "20261216"
        return self


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return lambda **kw: Rig(tmp_path, monkeypatch, **kw)


def test_breakout_then_exit_next_morning(rig):
    r = rig(cfg={"qty": 3}).noted()
    r.quote(c=14.9); r.run()
    assert not r.hub.sent
    r.quote(c=15.1); r.run(2); assert not r.hub.sent            # must hold a few seconds
    r.run()
    assert r.b.pos["qty"] == 3 and r.b.pos["entry"] == pytest.approx(15.1)
    assert r.hub.sent[0]["contract"]["trading_class"] == "SPXW" and r.hub.sent[0]["contract"]["expiry"] == "20261216"
    r.quote(c=5); r.to("16:30"); r.run(); r.to("23:00"); r.run()
    assert r.b.pos, "no stop outside regular hours"
    r.quote(c=20); r.to("09:34", DAY + dt.timedelta(days=1)); r.run(); assert r.b.pos
    r.to("09:35"); r.run(3)
    assert r.b.pos is None and r.hub.sent[-1]["action"] == "SELL" and r.hub.sent[-1]["is_exit"]
    h = r.d.history()[0]
    assert h["result"] == "Time exit" and h["pnl"] == pytest.approx((20 - 15.1) * 300)
    assert r.b.watch["day"] == "2026-12-16" and r.b.watch["sides"], "the new day's prices are noted too"


def test_stop_then_other_side_once_each(rig):
    r = rig().noted()
    r.quote(c=15.1); r.run()
    r.quote(c=7.5); r.run(8)
    assert r.b.pos is None and r.d.history()[0]["result"] == "Stop loss"
    assert r.hub.sent[-1]["chase_mid_secs"] == 0, "a stop crosses the spread at once"
    r.quote(c=30); r.run(8); assert r.b.pos is None             # each side once
    r.quote(p=16); r.run(8); assert r.b.pos["right"] == "P"
    r.quote(p=7); r.run(10)
    assert r.b.pos is None and r.b.watch["done"] and len(r.hub.sent) == 4


def test_no_entry_after_1030_and_off(rig):
    r = rig().noted()
    r.to("10:30"); r.run(2); r.quote(c=16); r.run(8)
    assert not r.hub.sent and "No breakout" in r.b.watch["done"]


def test_bad_prices_do_nothing(rig):
    r = rig().noted()
    r.quote(c=16, stale=True); r.run(8); assert not r.hub.sent
    r.quote(c=16, w=9); r.run(8); assert not r.hub.sent
    r.hub.px.pop(CALL); r.run(20); assert r.d.q(CALL) is None


def test_hub_restart_registers_again(rig):
    r = rig().noted()
    assert "pattern_desk_premium" in r.hub.registered
    r.hub.up = False; r.run(2); assert not r.d.linked
    r.hub.up, r.hub.registered = True, set(); r.quote(c=15.1); r.run(8)
    assert "pattern_desk_premium" in r.hub.registered and r.b.pos
    r.d.set_enabled("pb1", False, "close_now"); r.run(4)
    assert r.b.pos is None and "pattern_desk_premium" not in r.hub.registered


def test_desk_restart_mid_trade_and_mid_order(rig):
    r = rig().noted()
    r.hub.fill = False; r.quote(c=15.1); r.run(6)
    assert r.b.order and len(r.hub.sent) == 1
    r.d.save_cfg(); r.boot()
    key = r.b.order["key"]
    r.hub.status[key] = {"status": "FILLED", "filled_qty": 1, "avg_fill_price": 15.2}; r.hub.pos[CALL] = 1
    r.run(2)
    assert r.b.pos["entry"] == 15.2 and len(r.hub.sent) == 1


def test_hub_not_answering_uses_the_same_key(rig):
    r = rig().noted()
    r.hub.fill = "down"; r.quote(c=15.1); r.run(8)
    assert len({o["order_key"] for o in r.hub.sent}) == 1 < len(r.hub.sent)
    r.hub.fill = True; r.run(2)
    assert r.b.pos["qty"] == 1 and r.hub.pos[CALL] == 1


def test_unfilled_entry_is_cancelled(rig):
    r = rig().noted()
    r.hub.fill = False; r.quote(c=15.1); r.run(66); r.quote(c=12); r.run(5)
    assert r.b.pos is None and r.b.order is None and not r.b.watch["sides"]["C"]["used"]


def test_partial_fill(rig):
    r = rig(cfg={"qty": 5}).noted()
    r.hub.fill = False; r.quote(c=15.1); r.run(6)
    r.hub.status[r.b.order["key"]] = {"status": "CANCELLED", "filled_qty": 2, "avg_fill_price": 15}; r.hub.pos[CALL] = 2
    r.run(1)
    assert r.b.pos["qty"] == 2


def test_closed_by_hand_in_tws_never_sells_again(rig):
    r = rig().noted()
    r.quote(c=15.1); r.run()
    r.hub.pos[CALL] = 0
    r.quote(c=5); r.run(40)
    assert r.b.attention and [o["action"] for o in r.hub.sent] == ["BUY"]
    r.d.resolve_attention("pb1", "closed_by_hand"); assert r.b.pos is None


def test_other_program_short_the_same_option(rig):
    r = rig().noted()
    r.hub.pos[CALL] = -4; r.quote(c=15.1); r.run(40)
    assert r.b.pos and not r.b.attention
    r.quote(c=5); r.run(8)
    assert r.b.pos is None and r.hub.pos[CALL] == -4


def test_own_strikes_are_for_one_day(rig):
    r = rig()
    r.d.edit("pb1", {"mode": "fixed", "ce": 7005, "pe": None})
    assert r.b.cfg["fixed_day"] == "2026-12-15"
    r.to("09:32"); r.run(2); r.to("09:35"); r.run(2)
    assert list(r.b.watch["sides"]) == ["C"] and r.b.watch["sides"]["C"]["strike"] == 7005
    r.to("11:00"); r.to("09:35", DAY + dt.timedelta(days=1)); r.run(3)
    assert r.b.watch["day"] == "2026-12-15" and "Type the strikes" in r.b.note


def test_started_too_late_waits_for_tomorrow(rig):
    r = rig(start="09:50"); r.run(5)
    assert r.b.watch is None and "Too late" in r.b.note


def test_two_instances_same_option(rig):
    r = rig()
    i = r.d.add({"qty": 2}); r.d.set_enabled(i, True)
    r.noted(); r.quote(c=15.1); r.run()
    assert r.hub.pos[CALL] == 3
    r.d.close_trade(i); r.run(3)
    assert r.hub.pos[CALL] == 1 and r.b.pos and not r.b.attention
    with pytest.raises(ValueError):
        r.d.remove("pb1")


def test_settings_are_checked():
    for bad in ({"qty": 51}, {"qty": 0}, {"dte": 99}, {"mode": "fixed"}, {"mode": "fixed", "ce": 7003}, {"trigger": 1},
                {"last_entry": "09:30"}, {"ref_time": "abc"}, {"qty": "x"}):
        with pytest.raises(ValueError):
            D.check({"id": "a", **bad})


def test_finder_gets_the_delta():
    n, spot, sig = NormalDist(), 7012.3, 0.22 * math.sqrt(1.6 / 252)

    class H(FakeHub):
        def qualify(self, c, attempts=1):
            return int(c["strike"]) * 10 + (c["right"] == "P")

        def prices(self, cs):
            out = {}
            for c in cs:
                d = n.cdf(math.log(spot / c["strike"]) / sig)
                out[c["con_id"]] = {"bid": 9.9, "ask": 10.1, "delta": d if c["right"] == "C" else d - 1, "delta_age": 1}
            return out

        def history(self, *a, **k):
            return [{"close": spot * 1.012}]        # a stale start: the search must correct it
    for t in (.2, .3, .4, .5):
        f = Finder(H(), "20261216", 1, t)
        for r, s in (("C", 1), ("P", -1)):
            assert f.search(r, f.spot())
            exact = spot * math.exp(-s * n.inv_cdf(t) * sig)
            assert min(abs(k - exact) for k in f.found[r]) <= 2.5


def test_quote_filter():
    assert quote({"bid": None, "ask": 0.1})["ok"] and not quote({"bid": None, "ask": 20})["ok"]
    assert not quote({"bid": 5, "ask": 4})["ok"] and not quote({"bid": 1, "ask": None})["ok"]


@pytest.mark.skipif(not (BT / "results/premium_breakout/cache").exists(), reason="backtest data not on this computer")
@pytest.mark.parametrize("dte,delta", [(1, 50), (2, 30), (0, 50)])
def test_replay_equals_backtest(tmp_path, monkeypatch, dte, delta):
    sys.path.insert(0, str(BT))
    import premium_breakout_backtest as P
    files = sorted((BT / "results/premium_breakout/cache").glob("2026-*.parquet"))[-70:]
    n = 0
    for f in files:
        d = P.load(f)
        g = d[(d.dte == dte) & (d.tgt == delta)]
        sides = [P.Side(x, False, dte) for _, x in g.groupby("right")]
        if len(sides) < 2 or any(s.ts[0] != g.ts.min() for s in sides):
            continue
        day = dt.date.fromisoformat(str(g.day.iloc[0])[:10])
        if D.hours.close_minute(day) != 960 or dte and g[~g.today].empty:
            continue
        for s in sides:
            s.last_entry = 630
        want = [(t["right"], round(t["entry"], 3), round(t["exit"], 3)) for t in P.simulate(sides, trig=1.5 - 1e-7, sl=.5 - 1e-7)]   # exactly 1.5 x counts
        dd = tmp_path / f"{f.stem}"
        r = Rig(dd, monkeypatch, cfg={"dte": dte, "delta": delta})
        r.d.expiry_for = lambda *_: f.stem.replace("-", "")
        monkeypatch.setattr(D.Finder, "start", lambda x: x.found.update(
            **{s.r: {float(s.k): {"C": CALL, "P": PUT}[s.r]} for s in sides}) or x)
        cid = {"C": CALL, "P": PUT}
        nd, until = D.next_day(day), 955 if dte == 0 else 960
        r.now = D.at(day, "09:34"); r.d.cycle()
        times = [(day, m) for m in range(575, until + 1)] + ([(nd, m) for m in range(571, 576)] if dte else [])
        at = {s.r: {(("T" if t else "N"), m): i for i, (t, m) in enumerate(zip(s.today, s.min))} for s in sides}
        for dy, m in times:
            for s in sides:
                i = at[s.r].get(("T" if dy == day else "N", m))
                if i is None or not s.ok[i]:
                    r.hub.px.pop(cid[s.r], None)
                else:
                    r.hub.px[cid[s.r]] = {"bid": s.bid[i], "ask": s.ask[i], "delta": (1 if s.r == "C" else -1) * delta / 100,
                                          "delta_age": 1}
            first = dy == nd and m == 571                # the stop works from 09:31:00
            for sec in (0, 4, 5) if first else (-6, -1, 0, 1) if r.b.watch else (0,):     # the minute's price, held for CONFIRM seconds
                r.now = D.at(dy, "00:00") + dt.timedelta(minutes=m, seconds=sec)
                r.d._health_next = r.d._reconcile_next = 0
                r.d.cycle()
            if dy == day and r.b.watch and r.b.watch["done"] and not r.b.busy:
                break
        got = [(h["right"], round(h["entry"], 3), round(h["exit"], 3)) for h in reversed(r.d.history())]
        assert got == want, f.stem
        n += len(want)
    assert n > 10
    print(dte, delta, n, "trades equal")
