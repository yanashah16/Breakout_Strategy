"""The price data of the Mean Reversion page: every way it can be missing, on a hub with IBKR's real limits.

    python -m pytest tests/test_meanrev_data.py -q
"""
from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from desk import markets as mkts  # noqa: E402
from desk.grains import series as GS  # noqa: E402
from desk.meanrev import desk as M  # noqa: E402
from desk.meanrev import series as MS  # noqa: E402

BASE, NY = ROOT / "data" / "meanrev_base", "America/New_York"
pytestmark = pytest.mark.skipif(not (BASE / "MES.parquet").exists(), reason="needs the research data")
SHIFT = 25.0                                            # "IBKR" quotes this far above the research series
COLS = ["open", "high", "low", "close"]


class IB:
    """/history as the hub answers it: at most 10 / 30 / 120 days, one month or the continuous contract"""

    def __init__(self, sym, now, off=()):
        d = pd.read_parquet(BASE / f"{sym}.parquet"); d[COLS] += SHIFT
        self.sym, self.d, self.now, self.off, self.asked, self.up, self.stream_days = sym, d, now, list(off), [], True, 1.0

    def _rows(self, d):
        return [dict(time=t.isoformat(), open=o, high=h, low=l, close=c, volume=v) for t, o, h, l, c, v in d[["t", *COLS, "volume"]].itertuples(index=False)]

    def _done(self, days):
        d = self.d
        return d[(d.t < self.now.floor("min")) & (d.t >= self.now - pd.Timedelta(days=days))]

    def subscribe_bars(self, *a, **k): return True
    def health(self): return {"ok": 1} if self.up else None

    def bars(self, s):
        return dict(bars=self._rows(self._done(self.stream_days)), current_price=float(self._done(9).close.iloc[-1])) if self.up else None

    def _hist(self, size, dur):
        self.asked.append((size, dur))
        if not self.up:
            return None
        n, unit = dur.split(); n = int(n)
        if size == "1 day":
            assert unit == "Y"
            d = self._done(366 * n); g = d.groupby(MS.session_of(d.t, self.sym))
            x = pd.DataFrame(dict(open=g.open.first(), high=g.high.max(), low=g.low.min(), close=g.close.last(), volume=g.volume.sum()))
            return [dict(time=f"{k:%Y-%m-%d}", **r) for k, r in zip(x.index, x.to_dict("records"))]
        assert unit == "D" and n <= {"1 min": 10, "5 mins": 30, "30 mins": 120}[size]
        d = self._done(n); m = {"1 min": 1, "5 mins": 5, "30 mins": 30}[size]
        g = d.groupby(d.t.dt.floor(f"{m}min"))
        return self._rows(pd.DataFrame(dict(open=g.open.first(), high=g.high.max(), low=g.low.min(), close=g.close.last(), volume=g.volume.sum())).reset_index())

    def history(self, symbol, exchange, size, dur, sec_type="FUT", use_rth=False, trading_class=None): return self._hist(size, dur)

    def month_history(self, symbol, exchange, size, dur, expiry, trading_class=None):
        """older than 25 days the month is hardly traded: few bars, each hours old and off by up to 3 %"""
        r = self._hist(size, dur); old = (self.now - pd.Timedelta(days=25)).isoformat()
        r = r and [x if x["time"] >= old else {**x, **{c: x[c] * (1 + 0.03 * ((i % 7) - 3) / 3) for c in COLS}} for i, x in enumerate(r) if x["time"] >= old or i % 9 == 0]
        return r and dict(bars=r, expiry=expiry)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(GS, "DATA", tmp_path)
    clock = {}
    fake = SimpleNamespace(**{k: getattr(pd, k) for k in dir(pd) if not k.startswith("__")})
    fake.Timestamp = type("T", (pd.Timestamp,), {"now": staticmethod(lambda tz=None: clock["hub"].now)})
    monkeypatch.setattr(MS, "pd", fake)

    def go(sym, now, base_end=None, seed=False, hub=None):
        """base_end: the stored data ends there; seed: only the file of the repository; neither: nothing stored"""
        monkeypatch.setattr(MS, "SEED", tmp_path / "seed")
        if base_end is not None:
            f = tmp_path / ("seed" if seed else "meanrev_base") / f"{sym}.parquet"; f.parent.mkdir(exist_ok=True)
            d = pd.read_parquet((ROOT / "desk/meanrev/seed" if seed else BASE) / f"{sym}.parquet"); d[d.t < pd.Timestamp(base_end, tz=NY)].to_parquet(f)
        clock["hub"] = hub = hub or IB(sym, pd.Timestamp(now, tz=NY).tz_convert("UTC"))
        b = MS.MeanRevBook(sym, "202612"); b.RETRY_WAIT = 0
        return b, hub
    return go


def compare(b, sym, since, exact=True):
    """the series against the research series, per 30 minutes"""
    W = b.window(); R = pd.read_parquet(BASE / f"{sym}.parquet")
    assert W.t.is_monotonic_increasing and W.t.is_unique
    x = (W.set_index("t").open - R.set_index("t").open).dropna(); x = x[x.index >= pd.Timestamp(since, tz=NY)]
    if exact:
        assert x.round(4).nunique() == 1, x.round(4).value_counts().head()
    return W, R


def day_close(W, sym):
    return W.groupby(MS.session_of(W.t, sym)).close.last()


@pytest.mark.parametrize("sym,now", [("MES", "2026-10-08 11:00"), ("ZS", "2026-12-16 11:00")])
def test_new_computer_with_the_repository_only(make, sym, now):
    b, hub = make(sym, now, base_end="2026-09-20", seed=True)
    assert b.warmup(hub), b.problem
    W, R = compare(b, sym, "2021-01-01")
    assert (W.t.iloc[-1] - W.t.iloc[0]).days > 1700 and not b.info["holes"]


@pytest.mark.parametrize("sym,now", [("MES", "2026-10-08 11:00"), ("CC", "2026-12-16 11:00")])
def test_nothing_stored_at_all(make, sym, now):
    b, hub = make(sym, now)
    assert b.warmup(hub), b.problem
    W, R = compare(b, sym, "2021-01-01")
    a, r = day_close(W, sym), day_close(R, sym)
    j = a.index.intersection(r.index)[2:-1]
    assert len(j) > 1100 and np.allclose((a - r)[j], (a - r)[j].iloc[-1], atol=1e-6)           # every daily close is right
    assert ("1 day", "5 Y") in hub.asked


@pytest.mark.parametrize("seed", [False, True])
def test_stored_data_older_than_ibkr_reaches(make, seed):
    """the stored data ends 6 months ago (the desk was not used): daily bars bridge the gap, every daily close is right"""
    b, hub = make("MES", "2026-10-08 11:00", base_end="2026-04-03 12:00", seed=seed)
    assert b.warmup(hub), b.problem
    W, R = compare(b, "MES", "2021-01-01")
    a, r = day_close(W, "MES"), day_close(R, "MES"); j = a.index.intersection(r.index)[1:-1]
    assert len(j) >= len(r[r.index < "2026-10-07"]) - 2 and np.allclose((a - r)[j], (a - r)[j].iloc[-1], atol=1e-6)


def test_a_hole_in_the_own_copy_is_filled(make, tmp_path):
    """the desk's copy misses a week (it was off, then the file was written again)"""
    b, hub = make("MES", "2026-10-08 11:00", base_end="2026-09-01")
    assert b.warmup(hub)
    full = b.window(); a, z = (pd.Timestamp(x, tz=NY) for x in ("2026-09-21 10:00", "2026-09-28 15:00"))
    full[(full.t < a) | (full.t > z)].to_parquet(b.path, index=False)
    b, hub = make("MES", "2026-10-08 11:00", hub=hub)
    assert b.warmup(hub)
    W, _ = compare(b, "MES", "2021-01-01")
    assert ((W.t > a) & (W.t < z)).sum() > 1000 and not b.info["holes"]


def test_minutes_lost_while_running(make):
    """the internet is off for 40 hours: the market is loaded again and has every minute"""
    b, hub = make("MES", "2026-10-06 11:00", base_end="2026-09-20")
    assert b.warmup(hub)
    asked = len(hub.asked)
    hub.now += pd.Timedelta(minutes=1); assert len(b.update(hub, hub.now + pd.Timedelta(seconds=5))) == 1 and not b.gap
    hub.now += pd.Timedelta(hours=40)
    assert b.update(hub, hub.now + pd.Timedelta(seconds=5)) and len(b.gap) == 1 and len(hub.asked) == asked
    events = []
    D = SimpleNamespace(lock=__import__("threading").RLock(), books={"MES": b}, warming=[], _retry={}, problems={}, _seen_book={}, _sent={("meanrev", "MES"): 1},
                        event=lambda t, l="info": events.append(t))
    M.MeanRevDesk._heal(D); M.MeanRevDesk._heal(D)
    assert D.warming == ["MES"] and len(events) == 1 and not D._sent
    b._save_cache(force=True)                                        # (the copy with the hole)
    n, _ = make("MES", None, hub=hub); n.known = b.gap
    assert n.warmup(hub), n.problem
    W, R = compare(n, "MES", "2021-01-01")
    r = R[(R.t >= pd.Timestamp("2026-10-06", tz=NY)) & (R.t < hub.now.floor("min"))]
    assert len(W[W.t >= r.t.iloc[0]]) == len(r)                      # not one minute is missing


def test_quiet_night_and_weekend_are_no_holes(make):
    b, hub = make("MES", "2026-10-02 16:30", base_end="2026-09-20")
    assert b.warmup(hub)
    hub.now, hub.stream_days = pd.Timestamp("2026-10-04 18:03", tz=NY).tz_convert("UTC"), 0.01
    b.update(hub, hub.now + pd.Timedelta(seconds=5))
    assert len(b.gap) in (0, 1)
    assert MS.open_hours("MES", *(pd.Timestamp(x, tz=NY).tz_convert("UTC") for x in ("2026-10-02 16:59", "2026-10-04 18:00"))) == 0
    assert MS.open_hours("ZS", *(pd.Timestamp(x, tz=NY).tz_convert("UTC") for x in ("2026-12-11 14:19", "2026-12-13 20:00"))) == 0


@pytest.mark.parametrize("sym", ["MES", "MNQ", "M2K", "MYM", "NKD", "MGC", "MCL", "ZS", "ZC", "ZW", "ZL", "CC", "SB"])
def test_no_false_holes_in_two_years(sym):
    d = pd.read_parquet(BASE / f"{sym}.parquet")
    assert MS.holes(d, sym, days=700) == []


def test_hub_is_down(make):
    b, hub = make("MES", "2026-10-08 11:00", base_end="2026-09-20"); hub.up = False
    MS.time.sleep, keep = (lambda s: None), MS.time.sleep
    try:
        assert not b.warmup(hub) and "Trading Hub" in b.problem
    finally:
        MS.time.sleep = keep
    hub.up = True
    assert b.warmup(hub)


def test_every_market_has_its_file_in_the_repository():
    import json
    for g in json.loads(M.DEPLOYED.read_text(encoding="utf-8"))["groups"]:
        d = pd.read_parquet(ROOT / "desk/meanrev/seed" / f"{g['inst']}.parquet")
        assert (d.t.iloc[-1] - d.t.iloc[0]).days > 1700, g["inst"]
