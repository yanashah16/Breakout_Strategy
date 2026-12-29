"""IBKR does not answer long history requests (as on 2026-12-29): the desk still loads complete, correct minutes, or says no."""
import datetime as dt
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from desk import bars as B, hub as H  # noqa: E402

NOW = pd.Timestamp.now(tz="UTC").floor("min")
T = pd.date_range(NOW - pd.Timedelta(days=100), NOW, freq="1min"); LOC = T.tz_convert("America/New_York")
T = T[(LOC.hour != 17) & ~((LOC.dayofweek == 5) | ((LOC.dayofweek == 4) & (LOC.hour >= 17)) | ((LOC.dayofweek == 6) & (LOC.hour < 18)))]
ALL = pd.DataFrame({"t": T, "open": 7000 + np.cumsum(np.random.default_rng(1).normal(0, 0.5, len(T))).round(2)})
for c in ("high", "low", "close"): ALL[c] = ALL.open
ALL["volume"] = 5.0


class Fake(H.Hub):
    def __init__(self, months=True):
        super().__init__("http://fake" + str(id(self)), "", "t", "DU0"); self.asked = []; self.months = months

    def _call(self, method, path, timeout=10, quiet404=False, **kw):
        b = kw["json"]; n = int(b["duration"].split()[0]); self.asked.append((b["bar_size"], n, b.get("expiry"), b.get("end")))
        assert not (b.get("end") and not b.get("expiry")), "a continuous contract must not be asked for with an end"
        if n > 5 or (b.get("expiry") and not self.months): return None
        end = pd.Timestamp(dt.datetime.strptime(b["end"], "%Y%m%d-%H:%M:%S"), tz="UTC") if b.get("end") else NOW
        x = ALL[ALL.t < end]; day = (x.t.dt.tz_convert("America/New_York") + pd.Timedelta(hours=6)).dt.date; x = x[day.isin(sorted(day.unique())[-n:])]
        if b["bar_size"] != "1 min": x = x.iloc[::int(b["bar_size"].split()[0])]
        rows = [dict(time=r.t.isoformat(), open=r.open + (3 if b.get("expiry") else 0), high=r.high + 3, low=r.low, close=r.close, volume=5) for r in x.itertuples()]
        return {"bars": rows, "expiry": b.get("expiry"), "end": b.get("end")}


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "DATA", tmp_path); (tmp_path / "bars").mkdir()
    b = B.BarBook("ES", "CME", 90, 3); b.RETRY_WAIT = 0
    ALL[(ALL.t > NOW - pd.Timedelta(days=60)) & (ALL.t < NOW - pd.Timedelta(days=12))].to_parquet(b.path, index=False)
    return b


def test_gap_is_loaded_in_parts(book):
    h = Fake(); assert book.warmup(h) and book.ready
    want = ALL[(ALL.t >= book.df.t.iloc[0]) & (ALL.t < NOW)]
    assert len(book.df) == len(want) and np.allclose(book.df.open, want.open), "every minute there, on the level of the continuous contract"


def test_never_ready_with_missing_days(book):
    assert not book.warmup(Fake(months=False)) and not book.ready


def test_busy_time_sends_no_long_request_again(book):
    h = Fake(); book.warmup(h); k = len(h.asked)
    r = h.month_history("ES", "CME", "5 mins", "30 D", "202703"); assert r and r["expiry"] == "202703" and all(n <= 5 for _, n, _, _ in h.asked[k:])
    t = [x["time"] for x in r["bars"]]; assert t == sorted(set(t)) and pd.Timestamp(t[0]) < NOW - pd.Timedelta(days=38)


def test_an_old_hole_does_not_stop_the_market(book):
    d = pd.read_parquet(book.path); a, b = NOW - pd.Timedelta(days=40), NOW - pd.Timedelta(days=35); d[(d.t < a) | (d.t > b)].to_parquet(book.path, index=False)
    assert book.warmup(Fake()) and book.ready
