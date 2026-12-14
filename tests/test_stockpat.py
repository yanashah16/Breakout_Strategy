"""
Stock Patterns: the 1-minute book (IBKR calls, cache, paging) and the share sizing, offline.

    python -m pytest tests/test_stockpat.py -q

The fake hub serves the research's regular-hours NVDA 1-minute candles (nq_wae_backtest/data) as if they were IBKR's.
"""
from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk import logic as L  # noqa: E402
from desk.logic.base import Plan  # noqa: E402
from desk.stockpat import book as BK  # noqa: E402
from desk.stockpat import catalog as cat  # noqa: E402
from desk.stockpat import deploy as SD  # noqa: E402

DATA = ROOT.parent / "nq_wae_backtest" / "data" / "NVDA_1min.parquet"
NY = "America/New_York"
pytestmark = pytest.mark.skipif(not DATA.exists(), reason="research data not on this computer")


def NOW(df):
    """the fake IBKR's clock: just after its last candle"""
    return df.t.iloc[-1] + pd.Timedelta(hours=1)


class NoWait:
    def wait(self):
        pass


def m1():
    df = pd.read_parquet(DATA, columns=["ts_utc", "open", "high", "low", "close", "volume"]).rename(columns={"ts_utc": "t"})
    return df[df.t >= pd.Timestamp("2026-05-01", tz="UTC")].reset_index(drop=True)


class FakeHub:
    """history_page = the last 10 sessions before `end` (or the newest 10); paging = False imitates an older hub."""

    def __init__(self, df, paging=True):
        self.df, self.paging, self.calls, self.last_error = df, paging, [], ""
        self.subscribed = []

    def history_page(self, sym, exchange, bar_size, duration, end=None, sec_type="STK", use_rth=True):
        self.calls.append(end)
        d = self.df
        if end and self.paging:
            d = d[d.t < pd.Timestamp(pd.to_datetime(end, format="%Y%m%d-%H:%M:%S"), tz="UTC")]
        days = sorted(set(d.t.dt.tz_convert(NY).dt.date))[-10:]
        d = d[d.t.dt.tz_convert(NY).dt.date.isin(days)]
        rows = [{"time": t.isoformat(), "open": o, "high": h, "low": l, "close": c, "volume": v}
                for t, o, h, l, c, v in d[["t", "open", "high", "low", "close", "volume"]].itertuples(index=False)]
        res = {"bars": rows}
        if self.paging:
            res["end"] = end
        return res

    def bars(self, sym):
        return self.stream

    def subscribe_bars(self, *a, **k):
        self.subscribed.append(a)


def test_first_start_pages_back_then_cache_is_used():
    df = m1()
    with tempfile.TemporaryDirectory() as td:
        hub = FakeHub(df)
        b = BK.StockBook("NVDA", days=100, min_days=85, cache_dir=Path(td))
        assert b.warmup(hub, NoWait(), now=NOW(df)), b.error
        span = (b.df.t.iloc[-1] - b.df.t.iloc[0]).days
        assert span >= 85 and len(hub.calls) <= 9, (span, len(hub.calls))
        assert b.df.t.is_monotonic_increasing and not b.df.t.duplicated().any()
        m = b.df.t.dt.tz_convert(NY)
        assert ((m.dt.hour * 60 + m.dt.minute >= 570) & (m.dt.hour * 60 + m.dt.minute < 960)).all()
        n1 = len(b.df)
        # restart: the cache covers everything -> one request (the gap to now)
        hub2 = FakeHub(df)
        b2 = BK.StockBook("NVDA", days=100, min_days=85, cache_dir=Path(td))
        assert b2.warmup(hub2, NoWait(), now=NOW(df))
        assert len(hub2.calls) == 1                       # restart = one IBKR request
        assert b2.df.t.iloc[-1] == b.df.t.iloc[-1] and abs(len(b2.df) - n1) <= 400   # same data (edge day trimmed)
        assert (b2.df.t.iloc[-1] - b2.df.t.iloc[0]).days >= 85


def test_old_hub_without_paging_is_refused():
    with tempfile.TemporaryDirectory() as td:
        b = BK.StockBook("NVDA", days=100, min_days=85, cache_dir=Path(td))
        assert not b.warmup(FakeHub(m1(), paging=False), NoWait(), now=NOW(m1()))
        assert "update the hub" in b.error


def test_poll_returns_new_regular_hours_minutes_and_price():
    df = m1()
    with tempfile.TemporaryDirectory() as td:
        hist, live = df.iloc[:-30], df.iloc[-30:]
        hub = FakeHub(hist)
        b = BK.StockBook("NVDA", days=100, min_days=60, cache_dir=Path(td))
        assert b.warmup(hub, NoWait(), now=NOW(hist))
        pre = live.iloc[:1].assign(t=live.t.iloc[0] - pd.Timedelta(hours=3))     # a pre-market minute: ignored
        s = pd.concat([pre, live])
        hub.stream = {"current_price": 123.45, "bars": [
            {"time": t.isoformat(), "open": o, "high": h, "low": l, "close": c, "volume": v}
            for t, o, h, l, c, v in s[["t", "open", "high", "low", "close", "volume"]].itertuples(index=False)]}
        now = live.t.iloc[-1] + pd.Timedelta(minutes=1, seconds=5)
        rows = b.poll(hub, now)
        assert [r.t for r in rows] == list(live.t)
        assert b.current_price == 123.45
        assert b.poll(hub, now) == []                    # nothing new the second time


# ------------------------------------------------------------------------------------------------ sizing
class Desk:
    def __init__(self, cap=0.0, exp=0.0, used=0.0):
        self.cfg = {"default_risk_usd": 1000.0, "max_position_usd": cap, "max_exposure_usd": exp}
        self.books, self.used = {}, used

    def room(self, notional, exclude=None):
        cap = self.cfg["max_exposure_usd"]
        return cap <= 0 or self.used + notional <= cap

    def exposure(self, exclude=None, symbol=None):
        return self.used


class Settings:
    dry_run = True
    entry_wait_seconds = 60


def dep(card_id, desk):
    cards, _ = cat.load()
    c = cards[card_id]
    with tempfile.TemporaryDirectory() as td:
        SD.DIR = Path(td)
        d = SD.StockDeployment({"id": c["id"], "strategy": c["id"], "market": c["stock"], "qty": c["default_qty"],
                                "enabled": True}, c, L.make(c), SD.StockMarket(c["stock"]), None, Settings())
    d.desk = desk
    return d


def plan(level, stop, boost=False):
    return Plan(side=1, kind="stop", level=level, anchor="a", signal_time="", after="", stop=stop, boost=boost)


def first(prefix, engine):
    cards, _ = cat.load()
    return next(k for k, c in sorted(cards.items()) if k.startswith(prefix) and c["engine"] == engine)


def test_flag_sizing_risks_the_amount():
    d = dep(first("tsla", "patterns"), Desk())
    d._plan = plan(40.0, 38.0)                            # $40 stock: 500 shares = $20,000, under the hard cap
    q = d.risk_qty(d.leg_qty(False), 2.0)
    assert sum(q) == 500                                  # $1,000 / $2 per share
    w = d.logic.leg_qty(False)
    if w[0] and w[1]:
        assert abs(q[0] / sum(q) - w[0] / sum(w)) < 0.01


def test_flatzone_sizing_and_volume_boost():
    d = dep(first("tsla", "flatzone"), Desk())
    d._plan = plan(40.0, 37.0)                            # breakout close 40, stop 37: $3 risk per share
    assert sum(d.risk_qty(d.leg_qty(False), 3.5)) == 333  # research: risk_usd / (close - stop), not the fill
    d._plan = plan(40.0, 37.0, boost=True)
    assert sum(d.risk_qty(d.leg_qty(True), 3.5)) == 666   # x vol_mult (2)


def test_caps():
    d = dep(first("tsla", "patterns"), Desk(cap=50_000))
    d._plan = plan(400.0, 398.0)
    assert sum(d.risk_qty(d.leg_qty(False), 2.0)) == math.floor(50_000 / 400)
    d = dep(first("tsla", "patterns"), Desk(exp=100_000, used=90_000))
    d._plan = plan(400.0, 398.0)
    assert sum(d.risk_qty(d.leg_qty(False), 2.0)) == 25  # cut to the $10,000 left in the total


def test_hard_cap_whatever_the_page_says():
    """No page limit, a stop 1 cent away: the risk wants 100,000 shares - the hard cap allows $50,000 / 5,000 shares."""
    d = dep(first("tsla", "patterns"), Desk())
    d._plan = plan(400.0, 399.99)
    assert sum(d.risk_qty(d.leg_qty(False), 0.01)) == 125         # $50,000 / $400
    d._plan = plan(5.0, 4.99)
    assert sum(d.risk_qty(d.leg_qty(False), 0.01)) == 5_000       # $5 stock: 5,000 shares ($25,000)


def test_hub_refuses_big_stock_orders():
    from desk.hub import Hub
    h = Hub("http://127.0.0.1:9", "", "algo", "DU1")
    h.prices = lambda cs: {1: {"last": 400.0, "bid": 399.9, "ask": 400.1}}
    stk = {"symbol": "TSLA", "sec_type": "STK", "con_id": 1}
    assert "5,000 shares" in h.submit("k", stk, "BUY", 1_000_000, False)["errors"]["k"]
    assert "$50,000" in h.submit("k", stk, "BUY", 200, False)["errors"]["k"]            # 200 x $400.1 = $80k
    assert "5,000 shares" in h.submit("k", stk, "SELL", 6_000, True)["errors"]["k"]     # a close too
    h.prices = lambda cs: {}
    assert "no live price" in h.submit("k", stk, "BUY", 10, False)["errors"]["k"]
    h.prices = lambda cs: {1: {"last": 400.0}}
    sent = []
    h._call = lambda *a, **k: sent.append(k["json"]) or {"accepted": 1}
    assert h.submit("k", stk, "BUY", 100, False) == {"accepted": 1} and sent        # $40,000: goes out
    assert h.submit("k", {"symbol": "ES", "sec_type": "FUT"}, "BUY", 9_999, False) == {"accepted": 1}  # futures untouched


def test_exposure_counts_entries_not_filled_yet():
    """Several strategies entering on the same candle: the total limit must see the shares already being bought."""
    from types import SimpleNamespace
    from desk.stockpat.desk import StockPatternDesk

    sym = "TSLA"
    trade = SimpleNamespace(is_open=True, target_position=lambda: 25)
    pending = SimpleNamespace(held=0, trade=trade, target=lambda: 25, meta={"trigger": 400.0},
                              market=SimpleNamespace(symbol=sym))
    idle = SimpleNamespace(held=0, trade=None, target=lambda: 0, meta={}, market=SimpleNamespace(symbol=sym))
    fake = SimpleNamespace(deps={"a": pending, "b": idle}, books={}, cfg={"max_exposure_usd": 15_000.0})
    assert StockPatternDesk.exposure(fake) == 25 * 400.0              # order sent, nothing filled yet
    fake.exposure = lambda exclude=None: StockPatternDesk.exposure(fake, exclude)
    assert not StockPatternDesk.room(fake, 6_000.0)                   # 10,000 + 6,000 > 15,000
    assert StockPatternDesk.room(fake, 5_000.0)


def test_cap_uses_the_entry_price_when_it_gapped():
    d = dep(first("tsla", "patterns"), Desk(cap=10_000))
    d._plan, d._entry_px = plan(400.0, 398.0), 500.0                  # filled far above the signal level
    assert sum(d.risk_qty(d.leg_qty(False), 2.0)) == math.floor(10_000 / 500)


# ------------------------------------------------------------------------------------------------ the $ limits, strictly
def live_trade(d, side, level, stop, n):
    """an entry the strategy decided (as Deployment._enter leaves it): nothing sent yet"""
    from desk.trade import Trade
    d.trade = Trade(side=side, entry=level, stop0=stop, q=[n, 0] if n else [0, 0], tp_mode="r", tp_r=1.0, tp_dist=0.0,
                    tp_price=float("nan"), tp2_r=0.0, trail_r=0.0, entry_minute="2026-12-11T10:00:00")
    d.trade.q = [n, 0]
    d.trade.open = [True, False]
    d.meta = {"trigger": level, "qty": [n, 0], "exits": [], "fills": [], "entry_fill": None}
    d.pos_con_id = 1
    return d


def test_send_cuts_an_entry_that_grew_past_the_limit():
    """a reverse (never sized again) or a price that ran up: the order is cut to fit at the live price"""
    d = live_trade(dep(first("tsla", "patterns"), Desk(cap=10_000)), 1, 400.0, 398.0, 25)   # $10,000 at 400
    d.signal_px = 450.0
    assert d.opening_check(25) == math.floor(10_000 / 450)            # 22 shares, $9,900
    assert sum(d.trade.q) == 22


def test_send_skips_when_nothing_fits_the_total():
    d = live_trade(dep(first("tsla", "patterns"), Desk(cap=10_000, exp=50_000, used=49_900)), 1, 400.0, 398.0, 25)
    assert d.opening_check(25) == 0
    assert d.trade is None                                            # dropped, nothing sent


def test_short_entries_are_limited_too():
    d = live_trade(dep(first("tsla", "patterns"), Desk(cap=10_000)), -1, 400.0, 402.0, 40)
    assert d.opening_check(-40) == -25


def test_fill_far_over_the_limit_sells_the_extra():
    d = live_trade(dep(first("tsla", "patterns"), Desk(cap=10_000)), 1, 400.0, 398.0, 25)
    d.order = {"qty": 25, "opening": True, "action": "BUY", "exits": []}
    d._filled(25, 480.0, "FILLED")                                    # gapped: 25 x 480 = $12,000 (+20%)
    keep = math.floor(10_000 / 480)
    assert sum(d.trade.q) == keep and d.held == 25
    assert d.pending_exits[-1]["qty"] == 25 - keep and d.target() == keep   # the next sync sells the extra


def test_fill_within_tolerance_is_kept():
    d = live_trade(dep(first("tsla", "patterns"), Desk(cap=10_000)), 1, 400.0, 398.0, 25)
    d.order = {"qty": 25, "opening": True, "action": "BUY", "exits": []}
    d._filled(25, 445.0, "FILLED")                                    # $11,125: +11%, inside 15%
    assert sum(d.trade.q) == 25 and not d.pending_exits


def test_many_strategies_on_one_candle_stay_inside_the_total():
    """the Friday case: every strategy enters together - the total of all of them stays inside the limit"""
    from types import SimpleNamespace
    from desk.stockpat.desk import StockPatternDesk
    cards, _ = cat.load()
    ids = [k for k in sorted(cards) if cards[k]["engine"] == "patterns"][:20]
    desk = SimpleNamespace(cfg={"default_risk_usd": 1000.0, "max_position_usd": 10_000.0,
                                "max_exposure_usd": 10_000.0}, books={})
    deps = {i: dep(i, desk) for i in ids}
    desk.deps = deps
    desk.exposure = lambda exclude=None, symbol=None: StockPatternDesk.exposure(desk, exclude, symbol)
    desk.room = lambda n, exclude=None: StockPatternDesk.room(desk, n, exclude)
    for d in deps.values():
        d._plan = plan(100.0, 99.0)                                   # $1,000 risk / $1 = 1,000 shares wanted
        q = d.risk_qty(d.leg_qty(False), 1.0)
        d._plan = None
        if sum(q):
            live_trade(d, 1, 100.0, 99.0, sum(q))
            assert d.opening_check(sum(q)) == sum(q)
    assert StockPatternDesk.exposure(desk) <= 10_000.0


def test_one_stock_never_takes_more_than_its_share_of_the_total():
    """all strategies of ONE stock together: at most max_stock_pct (50%) of the total limit"""
    from types import SimpleNamespace
    from desk.stockpat.desk import StockPatternDesk
    cards, _ = cat.load()
    ids = [k for k in sorted(cards) if cards[k]["stock"] == "SNDK" and cards[k]["engine"] == "patterns"][:8]
    desk = SimpleNamespace(cfg={"default_risk_usd": 1000.0, "max_position_usd": 10_000.0,
                                "max_exposure_usd": 40_000.0, "max_stock_pct": 50.0}, books={})
    deps = {i: dep(i, desk) for i in ids}
    desk.deps = deps
    desk.exposure = lambda exclude=None, symbol=None: StockPatternDesk.exposure(desk, exclude, symbol)
    desk.room = lambda n, exclude=None: StockPatternDesk.room(desk, n, exclude)
    for d in deps.values():
        d._plan = plan(100.0, 99.0)
        q = d.risk_qty(d.leg_qty(False), 1.0)
        d._plan = None
        if sum(q):
            live_trade(d, 1, 100.0, 99.0, sum(q))
            d.opening_check(sum(q))
    assert StockPatternDesk.exposure(desk, symbol="SNDK") <= 20_000.0      # 50% of 40,000
    assert StockPatternDesk.exposure(desk, symbol="SNDK") >= 19_000.0      # and it is used up to there
