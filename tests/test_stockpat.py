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

    def room(self, notional):
        cap = self.cfg["max_exposure_usd"]
        return cap <= 0 or self.used + notional <= cap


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
    d._plan = plan(400.0, 398.0)
    q = d.risk_qty(d.leg_qty(False), 2.0)
    assert sum(q) == 500                                  # $1,000 / $2 per share
    w = d.logic.leg_qty(False)
    if w[0] and w[1]:
        assert abs(q[0] / sum(q) - w[0] / sum(w)) < 0.01


def test_flatzone_sizing_and_volume_boost():
    d = dep(first("tsla", "flatzone"), Desk())
    d._plan = plan(400.0, 397.0)                          # breakout close 400, stop 397: $3 risk per share
    assert sum(d.risk_qty(d.leg_qty(False), 3.5)) == 333  # research: risk_usd / (close - stop), not the fill
    d._plan = plan(400.0, 397.0, boost=True)
    assert sum(d.risk_qty(d.leg_qty(True), 3.5)) == 666   # x vol_mult (2)


def test_caps():
    d = dep(first("tsla", "patterns"), Desk(cap=50_000))
    d._plan = plan(400.0, 398.0)
    assert sum(d.risk_qty(d.leg_qty(False), 2.0)) == math.floor(50_000 / 400)
    d = dep(first("tsla", "patterns"), Desk(exp=100_000, used=90_000))
    d._plan = plan(400.0, 398.0)
    assert sum(d.risk_qty(d.leg_qty(False), 2.0)) == 0   # would take the open value over the limit
