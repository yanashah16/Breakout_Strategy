"""desk/meanrev/evalcore.py: the live market object = the research one; the live simulation = the research simulate()."""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
BASE = ROOT / "data" / "meanrev_base"
pytestmark = pytest.mark.skipif(not (BASE / "SB.parquet").exists(), reason="run tools/deploy_meanrev.py first")


@pytest.fixture(scope="module")
def E():
    from desk.meanrev.evalcore import start
    keep = list(sys.path)
    yield start("meanrev")
    sys.path[:] = keep


@pytest.mark.parametrize("inst", ["MES", "ZS", "CC"])
def test_market_fields(E, inst):
    m = pd.read_parquet(BASE / f"{inst}.parquet"); t = m.t.iloc[-1].tz_convert("America/New_York").tz_localize(None).to_pydatetime() + dt.timedelta(minutes=1)
    for cut in (len(m) - 700, len(m)):                       # the second one extends the cached times
        a = E.market(inst, m.iloc[:cut], t)
        E.mr.load_1m = lambda i, adj=True: m.iloc[:cut].reset_index(drop=True)
        b = E.mr.Market(inst)
        for k in ("o", "h", "l", "c", "v", "day", "smin"):
            assert np.array_equal(getattr(a, k)[:-1], getattr(b, k)), k
        assert np.array_equal(a.ny.to_numpy()[:-1], b.ny.to_numpy()) and (a.open, a.tick, a.pv) == (b.open, b.tick, b.pv)


def test_unfinished_bar_is_not_used(E):
    """at 10:05 the 60-minute bar of 10:00 and today's daily bar are not complete: their values must not change with the last minutes"""
    m = pd.read_parquet(BASE / "MES.parquet"); ny = m.t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    d = ny.iloc[-1].normalize() - pd.Timedelta(days=0 if ny.iloc[-1].hour > 11 else 1); m = m[(ny < d + pd.Timedelta(hours=10, minutes=5)).to_numpy()].reset_index(drop=True)
    w = m.copy(); w.loc[w.index[-5:], ["high"]] += 500.0
    out = []
    for x in (m, w):
        mk = E.market("MES", x, (d + pd.Timedelta(hours=10, minutes=5)).to_pydatetime()); b = mk.bars(5)
        out.append([mk.htf(b, 60, "atr", 14)[b.n - 2], mk.htf(b, "D", "atr", 14)[b.n - 2]])
    assert out[0] == out[1]
