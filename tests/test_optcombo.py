"""
SPX Options page (desk/optcombo), offline: a fake hub with an option market (Black-Scholes) and a fake clock.

    python -m pytest tests/test_optcombo.py -q
"""
from __future__ import annotations

import datetime as dt
import math
import sys
import time
from pathlib import Path
from statistics import NormalDist
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk.optcombo import desk as D  # noqa: E402
from desk.premium.desk import at  # noqa: E402

N = NormalDist()
TUE = dt.date(2026, 12, 15)
EXP = ["20261214", "20261215", "20261216", "20261217", "20261218", "20261221"]


class Market:
    """SPX options: con_id <-> contract, Black-Scholes prices with a small spread"""
    def __init__(self, rig):
        self.rig, self.ids, self.spot, self.vol, self.scale, self.w, self.nobid, self.dead = rig, {}, 7000.0, 0.15, {}, 0.1, set(), set()

    def con(self, c):
        return self.ids.setdefault((c["expiry"], c["right"], float(c["strike"])), 1000 + len(self.ids))

    def of(self, cid):
        return next(k for k, v in self.ids.items() if v == cid)

    def fair(self, cid):
        e, r, k = self.of(cid)
        T = max(60.0, (at(dt.datetime.strptime(e, "%Y%m%d").date(), "16:00") - self.rig.now).total_seconds()) / (365 * 86400)
        s = self.vol * math.sqrt(T); d1 = math.log(self.spot / k) / s + s / 2
        c = self.spot * N.cdf(d1) - k * N.cdf(d1 - s)
        return max(0.0, (c if r == "C" else c - self.spot + k)) * self.scale.get(cid, 1.0), N.cdf(d1) - (r == "P")

    def quote(self, cid):
        p, d = self.fair(cid); p = max(0.05, round(p / 0.05) * 0.05)
        return {"bid": 0.0 if cid in self.nobid else max(0.0, p - self.w / 2), "ask": p + self.w / 2, "delta": d, "delta_age": 1, "stale": cid in self.dead}


class Hub:
    def __init__(self, rig):
        self.rig, self.m, self.registered, self.up = rig, Market(rig), set(), True
        self.sent, self.status, self.pos, self.mode, self.last_error, self.closes = [], {}, {}, "fill", "", {}
        self.cancelled = []

    def order_key(self, ref, account=None): return f"t_{account}_{ref}"
    def order(self, key, contract, action, qty, exit_, account=None):
        return {"order_key": key, "contract": contract, "action": action, "quantity": qty, "is_exit": exit_, "order_type": "LMT", "account": account, "chase_bid_secs": 0, "chase_mid_secs": 0}
    @staticmethod
    def ok(r): return isinstance(r, dict) and "_status" not in r
    def health(self):
        return {"mds_connected": True, "oms_connected": True, "registered_algos": list(self.registered), "clock": {"ok": True}} if self.up else None
    def _call(self, method, path, timeout=10, json=None):
        if path == "/algo/register": self.registered.add(json["algo_id"])
        if path == "/algo/deregister": self.registered.discard(json["algo_id"])
        return {"expiries": EXP} if path == "/chain/expiries" else {}
    def qualify(self, c, attempts=1): return self.m.con(c)
    def prices(self, contracts): return {c["con_id"]: self.m.quote(c["con_id"]) for c in contracts}
    def history(self, symbol, ex, size, dur, sec_type="FUT", **k):
        return [{"time": d, "close": v} for d, v in self.closes.items()] if size == "1 day" else [{"time": "x", "close": self.m.spot + 3}]
    def positions(self, symbol, account=None, sec_type="OPT"):
        return [{"con_id": k, "accounts": [{"account": account, "qty": v}]} for k, v in self.pos.items() if v]

    def submit_batch(self, key, orders):
        o = orders[0]; self.sent.append(o)
        if self.mode == "down": return None
        if self.mode == "refuse": return {"accepted": 0, "errors": {key: "IBKR rejected: margin"}}
        if any(x["status"] == "PLACED" and x["o"]["contract"]["con_id"] == o["contract"]["con_id"] and x["o"]["action"] != o["action"] for x in self.status.values()):
            self.both_sides = getattr(self, "both_sides", 0) + 1          # IBKR, error 201: open orders on both sides of the same option
            return {"accepted": 0, "errors": {key: "IBKR rejected: both sides"}}
        self.status[key] = {"status": "PLACED", "filled_qty": 0, "o": o}
        if self.mode != "work": self.do(key, o["quantity"] if self.mode == "fill" else int(self.mode), "FILLED" if self.mode == "fill" else "CANCELLED")
        return {"accepted": 1}

    def do(self, key, n, status="FILLED", code=""):
        o = self.status[key]["o"]; q = self.m.quote(o["contract"]["con_id"]); cid = o["contract"]["con_id"]
        self.pos[cid] = self.pos.get(cid, 0) + (n if o["action"] == "BUY" else -n)
        self.status[key] = {"status": status, "filled_qty": n, "avg_fill_price": (q["bid"] + q["ask"]) / 2 if n else None, "failure_code": code, "o": o}

    def order_status(self, key): return self.status.get(key, {"status": "NOT_FOUND"})
    def cancel(self, key):
        self.cancelled.append(key)
        if self.status[key]["status"] == "PLACED": self.do(key, 0, "CANCELLED")


class Signals:
    """instead of the futures strategies"""
    names, missing = {"a": "Signal A", "b": "Signal B"}, []
    def __init__(self, *a, **k): self.now, self.needed = {}, set()
    def get(self, m): return self.now.get(m)
    def want(self, need): self.needed = need
    def tick(self): pass
    def problem(self, m): return ""
    def start(self): pass
    stop = start


DEFS = [dict(id="sell", name="Sell", market="ES", kind="sell", members=["a", "b"], ref={}), dict(id="buy", name="Buy", market="ES", kind="buy", members=["a"], ref={})]


class Rig:
    def __init__(self, tmp, mp, start="10:00", dry=False):
        mp.setattr(D, "DIR", tmp); mp.setattr(D, "SignalBook", lambda *a, **k: self.sig); mp.setattr(D.Picker, "start", lambda p: p._run() or p)
        (tmp / "defs.json").write_text(__import__("json").dumps(DEFS)); mp.setattr(D, "LIST", tmp / "defs.json")
        mp.setattr(D, "BROKER_AGE", -1.0)
        self.events, self.sig, self.tmp = [], Signals(), tmp
        s = SimpleNamespace(hub_url="", hub_api_key="", algo_id="pd", account_id="DU1", dry_run=dry, reconcile_minutes=5)
        self.engine = SimpleNamespace(s=s, event=lambda t, l="info": self.events.append((l, t)), _check_account=lambda a: a)
        self.now = at(TUE, start); self.hub = Hub(self); self.boot()

    def boot(self):
        self.d = D.OptComboDesk(self.engine, self.hub); self.d.clock = lambda: self.now; self.d.make_hub = lambda: self.hub

    def run(self, secs=8):
        for _ in range(secs):
            self.now += dt.timedelta(seconds=1); self.d._health_next = 0
            if self.now.second % 15 == 0: self.d.pickers.clear()                     # (a strike search is used 45 real seconds)
            self.d.cycle()
    def to(self, hm, day=None, secs=8):
        self.now = at(day or self.now.date(), hm); self.run(secs)
    def signal(self, m, side, n="1"): self.sig.now[m] = {"id": f"{m}{n}{side}", "side": side, "opened": self.now.isoformat()}
    def end(self, m): self.sig.now.pop(m, None)
    def on(self, cid="sell", **cfg):
        if cfg: self.d.edit(cid, cfg)
        self.d.set_enabled(cid, True)
    @property
    def u(self): return self.d.units[0]
    @property
    def said(self): return " | ".join(t for _, t in self.events)
    def orders(self, n=0):
        """'BUY 1 6900P 16' of the orders sent"""
        out = []
        for o in self.hub.sent[n:]:
            c = o["contract"]; out.append((o["action"], o["quantity"], c["right"], c["strike"], c["expiry"][-2:]))
        return out
    def flat(self): return not any(self.hub.pos.values())


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return lambda **k: Rig(tmp_path, monkeypatch, **k)


def test_everything_starts_off(rig):
    r = rig(); r.signal("a", 1); r.run()
    assert not r.d.units and not r.hub.sent and not r.sig.needed and not any(c["enabled"] for c in r.d.cfg.values())
    assert [x["status"]["text"] for x in r.d.snapshot()["rows"]] == ["Off", "Off"]


@pytest.mark.parametrize("side,right", [(1, "P"), (-1, "C")])
def test_sell(rig, side, right):
    r = rig(); r.on(qty=2); r.run(2); r.signal("a", side); r.run()
    h, m = r.orders()
    assert h[:3] == ("BUY", 2, right) and m[:3] == ("SELL", 2, right) and h[4] == m[4] == "16"          # the hedge first, 1 DTE
    assert abs(m[3] - 7000) <= 10 and (h[3] < m[3] if side > 0 else h[3] > m[3])
    con = {k[2]: v for k, v in r.hub.m.ids.items()}
    assert .04 <= abs(r.hub.m.quote(con[h[3]])["delta"]) <= .065
    o = r.hub.sent[0]; assert o["order_type"] == "LMT" and (o["chase_bid_secs"], o["chase_mid_secs"]) == (10, 20) and not o["is_exit"]
    r.run(60); assert len(r.hub.sent) == 2                                                                  # nothing more happens
    r.end("a"); r.run()
    c1, c2 = r.orders(2)
    assert c1[:4] == ("BUY", 2, right, m[3]) and c2[:4] == ("SELL", 2, right, h[3])                         # the short first
    assert r.hub.sent[2]["is_exit"] and r.hub.sent[3]["chase_bid_secs"] == r.hub.sent[3]["chase_mid_secs"] == 0   # hedge at once
    assert r.flat() and not r.d.units and len(r.d.history()) == 1 and r.d.history()[0]["contracts"] == 8


@pytest.mark.parametrize("side,right", [(1, "C"), (-1, "P")])
def test_buy(rig, side, right):
    r = rig(); r.on("buy"); r.signal("a", side); r.run()
    assert [o[:3] for o in r.orders()] == [("BUY", 1, right)]
    p0 = r.u.st["main"]["entry"]; r.hub.m.spot += 20 * side; r.run(2); r.end("a"); r.run()
    assert r.flat() and r.orders()[1][:3] == ("SELL", 1, right)
    assert r.d.history()[0]["pnl"] > 500 and p0 > 5


def test_open_futures_trade_is_not_joined(rig):
    r = rig(); r.signal("a", 1); r.on(); r.run()
    assert not r.d.units
    r.signal("a", -1, "2"); r.run()
    assert len(r.d.units) == 1
    r.end("a"); r.run(); r.run(20)
    assert r.flat() and not r.d.units
    r.boot(); r.sig.now["b"] = {"id": "old", "side": 1, "opened": (r.now - dt.timedelta(hours=2)).isoformat()}; r.run()     # found after a restart: too old
    assert not r.d.units and "not joined" in r.said


def test_each_strategy_is_independent(rig):
    r = rig(); r.on("sell"); r.on("buy"); r.signal("a", 1); r.signal("b", -1); r.run(14)
    assert len(r.d.units) == 3 and len(r.hub.sent) == 5
    r.d.set_enabled("buy", False, "close_now"); r.run()
    assert [u.st["combo"] for u in r.d.units] == ["sell", "sell"]
    r.d.set_enabled("sell", False); r.run(30)
    assert len(r.d.units) == 2 and r.sig.needed == {"a", "b"}                      # they finish with their signal
    r.signal("a", 1, "2"); r.end("b"); r.run(14)
    assert r.flat() and not r.d.units and not r.sig.needed


@pytest.mark.parametrize("cid", ["sell", "buy"])
def test_decay_opens_a_new_strike(rig, cid):
    r = rig(); r.on(cid); r.signal("a", 1); r.run(); n = len(r.hub.sent)
    m = r.u.st["main"]; r.hub.m.scale[m["con_id"]] = 0.17; r.run(20)
    assert len(r.hub.sent) == n
    r.hub.m.scale[m["con_id"]] = 0.13; r.hub.m.spot += 40 if cid == "sell" else -40; r.run(2); assert len(r.hub.sent) == n    # the price must hold for 4 seconds
    r.run(14)
    new = r.u.st["main"]
    assert new["con_id"] != m["con_id"] and new["expiry"] == "20261216" and r.u.st["segs"] == 2 and new["qty"] == (-1 if cid == "sell" else 1)
    assert sum(abs(v) for v in r.hub.pos.values()) == (2 if cid == "sell" else 1) + len(r.d.left)
    r.end("a"); r.run(); assert not r.d.units


def test_expiry_day_rolls_to_the_next_1dte(rig):
    r = rig(start="15:30"); r.on(decay_pct=0); r.signal("a", 1); r.run(); n = len(r.hub.sent)
    assert r.u.st["main"]["expiry"] == "20261216"
    r.to("15:46"); assert len(r.hub.sent) == n                                     # tomorrow's option: nothing to do today
    wed = TUE + dt.timedelta(days=1)
    r.to("15:44", wed); assert len(r.hub.sent) == n
    r.to("15:45", wed, 20)
    assert r.u.st["main"]["expiry"] == "20261217" and r.u.st["segs"] == 2


def test_evening_signal_belongs_to_the_next_day(rig):
    r = rig(start="20:30"); r.on(); r.signal("a", 1); r.run()
    assert r.u.st["main"]["expiry"] == "20261217"
    r.end("a"); r.run(); assert r.flat()


def test_waits_for_the_options_market(rig):
    r = rig(start="18:30"); r.on(); r.signal("a", 1); r.run()
    assert not r.hub.sent and "open" in r.u.note
    r.to("20:15"); assert len(r.hub.sent) == 2
    r.end("a"); r.to("09:27", TUE + dt.timedelta(days=1)); assert len(r.hub.sent) == 2 and not r.flat()
    r.to("09:30"); assert r.flat()


def test_day_session_only(rig):
    r = rig(start="20:30"); r.on(night=False); r.signal("a", 1); r.run(); assert not r.hub.sent
    r.to("09:30", TUE + dt.timedelta(days=1)); assert len(r.hub.sent) == 2


def test_signal_ends_before_anything_was_opened(rig):
    r = rig(start="18:30"); r.on(); r.signal("a", 1); r.run(); r.end("a"); r.run()
    assert not r.d.units and not r.hub.sent and not r.d.history()


def test_decayed_hedge_is_left_to_expire(rig):
    r = rig(); r.on(); r.signal("a", 1); r.run(); h = r.u.st["hedge"]
    r.hub.m.scale[h["con_id"]] = 0.02; r.run(2); r.end("a"); r.run()
    assert len(r.hub.sent) == 3 and not r.d.units and r.hub.pos[h["con_id"]] == 1 and r.d.left[0]["con_id"] == h["con_id"]
    assert r.d.held("DU1", h["con_id"]) == 1
    r.boot(); assert r.d.left                                                       # kept over a restart
    r.hub.closes["2026-12-16"] = 7010.0; r.to("17:30", TUE + dt.timedelta(days=1), 2)
    assert not r.d.left and len(r.d.history()) == 1                                 # expired worthless: no extra line


def test_left_hedge_that_ends_in_the_money(rig):
    r = rig(); r.on(); r.signal("a", 1); r.run(); h = r.u.st["hedge"]
    r.hub.m.nobid.add(h["con_id"]); r.hub.m.scale[h["con_id"]] = 0.02; r.end("a"); r.run()
    r.hub.closes["2026-12-16"] = h["strike"] - 30; r.to("17:30", TUE + dt.timedelta(days=1), 2)
    assert r.d.history()[0]["pnl"] == 3000


def test_hedge_without_a_buyer(rig):
    """the hub answers NO_BID although the price is above the 10 %: left to expire too"""
    r = rig(); r.on(); r.signal("a", 1); r.run(); r.end("a"); r.hub.mode = "work"; r.run(2)
    k = r.hub.sent[-1]["order_key"]; r.hub.do(k, 1); r.run(2)
    k = r.hub.sent[-1]["order_key"]; assert r.hub.sent[-1]["action"] == "SELL"
    r.hub.do(k, 0, "CANCELLED", "NO_BID"); r.run(2)
    assert not r.d.units and len(r.d.left) == 1


def test_partial_hedge_limits_the_short(rig):
    r = rig(); r.on(qty=3); r.hub.mode = "1"; r.signal("a", 1); r.run(3)
    assert r.u.st["hedge"]["qty"] in (1, 2); r.hub.mode = "fill"; r.run(12)
    assert r.u.st["hedge"]["qty"] == 3 and r.u.st["main"]["qty"] == -3 and len({o["contract"]["con_id"] for o in r.hub.sent}) == 2
    r.hub.mode = "1"; r.end("a"); r.run(1)
    for _ in range(80):
        r.run(1)
        if r.d.units: assert r.d.units[0].qty("hedge") >= -r.d.units[0].qty("main")      # never a naked short
    assert r.flat() and not r.d.units


def test_entry_that_does_not_fill_is_looked_up_again(rig):
    r = rig(); r.on(); r.hub.mode = "work"; r.signal("a", 1); r.run(80); assert len(r.hub.sent) == 1
    r.hub.m.spot += 60; r.run(20); assert r.hub.cancelled and len(r.hub.sent) == 2
    a, b = (o["contract"]["strike"] for o in r.hub.sent); assert b > a
    r.end("a"); r.run(3); assert len(r.hub.cancelled) == 2 and not r.d.units


def test_no_crossing(rig):
    r = rig(); r.on(cross=False, own_secs=5, mid_secs=10); r.hub.mode = "work"; r.signal("a", 1); r.run(3)
    assert r.hub.sent[0]["chase_mid_secs"] >= 3600
    r.run(20); assert r.hub.cancelled
    with pytest.raises(ValueError): r.d.edit("sell", {"own_secs": 0, "mid_secs": 0})


def test_three_refusals(rig):
    r = rig(); r.on(); r.hub.mode = "refuse"; r.signal("a", 1); r.run(90)
    assert len(r.hub.sent) == 3 and not r.d.units and "three orders were refused" in r.said


def test_short_refused_sells_the_hedge(rig):
    r = rig(); r.on(); r.signal("a", 1); r.hub.mode = "work"; r.run(2); r.hub.do(r.hub.sent[0]["order_key"], 1); r.hub.mode = "refuse"
    for _ in range(100):
        r.run(1)
        if r.u.st["close"]: break
    r.hub.mode = "fill"; r.run(40)
    assert r.flat() and not r.d.units


def test_close_keeps_trying(rig):
    r = rig(); r.on("buy"); r.signal("a", 1); r.run(); r.end("a"); r.hub.mode = "refuse"; r.run(120)
    assert not r.flat() and r.d.units and any(l == "error" for l, _ in r.events)
    r.hub.mode = "fill"; r.run(70); assert r.flat() and not r.d.units


def test_restart_with_an_order_on_its_way(rig):
    r = rig(); r.on(); r.hub.mode = "work"; r.signal("a", 1); r.run(3); k = r.u.st["order"]["key"]
    r.boot(); r.hub.do(k, 1); r.hub.mode = "fill"; r.run()
    assert [o["order_key"] for o in r.hub.sent].count(k) == 1 and len(r.hub.sent) == 2 and r.u.st["main"]["qty"] == -1


def test_hub_gives_no_answer_no_double_order(rig):
    r = rig(); r.on(); r.hub.mode = "down"; r.signal("a", 1); r.run(3); r.hub.mode = "fill"; r.run()
    assert len({o["order_key"] for o in r.hub.sent}) == 2 and sorted(r.hub.pos.values()) == [-1, 1]


def test_order_lost_by_the_hub(rig):
    r = rig(); r.on("buy"); r.hub.mode = "work"; r.signal("a", 1); r.run(3); r.hub.status.clear(); r.run(3)
    assert r.u.st["attention"]; n = len(r.hub.sent); r.end("a"); r.run(10); assert len(r.hub.sent) == n
    r.d.resolve_attention(r.u.st["id"], "correct"); r.run(3); assert not r.d.units


def test_position_closed_by_hand(rig):
    r = rig(); r.on(); r.signal("a", 1); r.run(); n = len(r.hub.sent); r.hub.pos.clear(); r.end("a"); r.run(20)
    assert len(r.hub.sent) == n and r.u.st["attention"] and r.d.snapshot()["rows"][0]["status"]["tone"] == "warn"
    r.d.resolve_attention(r.u.st["id"], "closed_by_hand"); r.run(5)
    assert not r.d.units and len(r.hub.sent) == n and r.d.history()[0]["result"] == "Closed by hand"


def test_reconcile_finds_it_too(rig):
    r = rig(); r.on(); r.signal("a", 1); r.run(); r.d._reconcile(); assert not r.u.st["attention"]
    r.hub.pos.clear(); r.d._reconcile(); assert not r.u.st["attention"]
    r.d._reconcile(); assert r.u.st["attention"]


def test_same_option_in_two_strategies_and_foreign_contracts(rig):
    """long signal: Buy holds +1 call, a short signal in Sell holds -1 of the same call: IBKR shows 0"""
    r = rig(); r.on("sell"); r.on("buy"); r.signal("b", -1); r.run(); c = r.u.st["main"]["con_id"]
    r.hub.pos[c] += 5; r.d._reconcile(); r.d._reconcile(); r.d._reconcile()
    r.d.resolve_attention(r.u.st["id"], "correct") if r.u.st["attention"] else None
    r.signal("a", 1); r.run(14); same = [u for u in r.d.units if u.st["combo"] == "buy"][0].st["main"]["con_id"] == c
    assert same and r.hub.pos[c] == 5                                               # +5 foreign, -1 +1 (+0: signal a sells puts)
    r.end("a"); r.end("b"); r.run(20)
    assert r.hub.pos[c] == 5 and not r.d.units and not any(v for k, v in r.hub.pos.items() if k != c)


def test_premium_breakout_and_this_page_do_not_disturb_each_other(rig):
    from desk.premium.desk import PremiumDesk
    r = rig(); r.on("buy"); r.signal("a", 1); r.run(); c = r.u.st["main"]["con_id"]
    p = SimpleNamespace(s=r.engine.s, hub=r.hub, others=(r.d,)); r.hub.pos[c] += 2
    assert PremiumDesk.broker_qty(p, "DU1", c) == 2
    r.d.premium = SimpleNamespace(ours=lambda a, cid: 2 if cid == c else 0)
    assert r.d.broker("DU1", c) == (1, True) and r.d.fits("DU1", c)


def test_expired_while_the_desk_was_off(rig):
    r = rig(); r.on(); r.signal("a", 1); r.run(); m = r.u.st["main"]
    r.hub.pos.clear(); r.boot(); r.now = at(dt.date(2026, 12, 17), "10:00"); r.run(2)
    assert "SPX close" in r.u.note and len(r.hub.sent) == 2
    r.hub.closes["2026-12-16"] = m["strike"] - 10; r.d._closes_at = -1e9; r.run(14)
    assert "expired, worth 10.00" in r.said and r.u.st["main"]["expiry"] == "20261218" and r.u.st["segs"] == 2


def test_most_lots_at_once(rig):
    r = rig(); r.on(qty=2, max_lots=3); r.signal("a", 1); r.signal("b", 1); r.run(12)
    assert len(r.d.units) == 1 and "most at once: 3" in r.said


def test_member_switched_off(rig):
    r = rig(); r.on(off=["b"]); r.signal("b", 1); r.run(); assert not r.d.units and r.sig.needed == {"a"}
    r.d.edit("sell", {"off": []}); r.run(); assert not r.d.units                    # its running trade is not joined
    with pytest.raises(ValueError): r.d.edit("sell", {"off": ["a", "b"]})


def test_close_buttons(rig):
    r = rig(); r.on(); r.signal("a", 1); r.signal("b", 1); r.run(14); r.d.close_unit(r.u.st["id"]); r.run()
    assert len(r.d.units) == 1 and r.d.history()[0]["result"] == "Closed by you"
    r.d.close_combo("sell"); r.run(); assert r.flat() and r.d.cfg["sell"]["enabled"]
    r.signal("a", -1, "9"); r.run(); assert r.d.units
    r.d.close_all(); r.run(); assert r.flat() and not any(c["enabled"] for c in r.d.cfg.values())


def test_practice_mode(rig):
    r = rig(dry=True); r.on(); r.signal("a", 1); r.run(12)
    assert r.u.st["main"]["qty"] == -1 and not r.hub.sent
    r.engine.s.dry_run = False; r.boot(); r.run()
    assert not r.d.units and r.d.problems and not r.hub.sent                        # live mode never closes a practice trade with real orders


@pytest.mark.parametrize("bad", [{"qty": 0}, {"qty": 21}, {"qty": "x"}, {"qty": 1.5}, {"delta": 5}, {"hedge_delta": 60}, {"roll_time": "16:30"}, {"decay_pct": 120}, {"qty": float("nan")}])
def test_bad_settings(rig, bad):
    r = rig()
    with pytest.raises(ValueError): r.d.edit("sell", bad)


def test_hours():
    f = lambda d, hm, night=True, e=None: D.market_open(at(dt.date.fromisoformat(d), hm), night, e)
    assert f("2026-12-15", "09:30") and f("2026-12-15", "03:00") and f("2026-12-15", "16:30") and not f("2026-12-15", "18:00") and f("2026-12-15", "20:15")
    assert not f("2026-12-15", "09:27") and not f("2026-12-15", "03:00", False) and not f("2026-12-15", "16:05", True, "20261215")
    assert not f("2026-12-18", "21:00") and f("2026-12-20", "20:30") and not f("2026-12-19", "12:00") and not f("2026-12-24", "14:00") and not f("2026-12-25", "10:00")
    assert D.session_day(at(dt.date(2026, 12, 18), "17:00")) == dt.date(2026, 12, 21) and D.session_day(at(TUE, "15:59")) == TUE


def test_real_list():
    import json
    d = json.loads((ROOT / "desk/optcombo/strategies.json").read_text())
    assert [(x["id"], len(x["members"])) for x in d] == [("es-sell-5", 5), ("es-buy-3", 3), ("es-buy-5", 5), ("nq-sell-22", 22), ("nq-buy-22", 22), ("nq-sell-9", 9), ("nq-buy-7", 7)]


def test_never_orders_on_both_sides_of_one_option(rig):
    """seen at IBKR 2026-12-29: one strategy buys the put another one sells at the same moment (error 201)"""
    r = rig(); r.on("sell"); r.on("buy"); r.signal("a", 1); r.signal("b", -1); r.run(14)
    puts = [u for u in r.d.units if u.right == "P" or u.st["hedge"]]; assert len(r.d.units) == 3 and puts
    r.hub.mode = "work"; r.end("a"); r.end("b"); r.run(3)
    for _ in range(12):
        for k in [k for k, x in r.hub.status.items() if x["status"] == "PLACED"]: r.hub.do(k, r.hub.status[k]["o"]["quantity"])
        r.run(3)
    assert r.flat() and not r.d.units and not getattr(r.hub, "both_sides", 0)


def test_a_close_goes_before_an_opening_order(rig):
    r = rig(); r.on("buy"); r.signal("a", 1); r.run()                                   # long a call
    r.hub.mode = "work"; r.on("sell"); r.signal("b", -1); r.run(3)                       # will sell the same call: first its hedge
    k = r.hub.sent[-1]["order_key"]; r.hub.do(k, 1); r.run(4); o = r.hub.sent[-1]; assert o["action"] == "SELL" and o["contract"]["right"] == "C"
    s = next(u for u in r.d.units if u.st["combo"] == "sell"); b = next(u for u in r.d.units if u.st["combo"] == "buy")
    b.st["side"] = 1; b.st["order"] = None; assert s._other_side(r.now, "main", "SELL", True) is False
    assert b._other_side(r.now, "main", "BUY", False) is True and s.st["order"]["cancelled"] and o["order_key"] in r.hub.cancelled


def test_strike_guess_uses_both_sides():
    from desk.premium.strikes import next_guess
    g = next_guess({7395.0: .515, 7435.0: .219, 7455.0: .116, 7540.0: .014, 7555.0: .011}, .05); assert 7475 < g < 7510
