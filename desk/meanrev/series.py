"""The 1-minute series of one Mean Reversion market = the Grains page's GrainBook with two differences:
  * a micro (MES) uses the bars of its big contract (ES), as its backtest does: the stream the futures page reads too
  * years of history (daily EMA 200 / 400): data older than FINE days is kept as 30-minute rows, which build every
    60-minute, 4-hour and daily bar exactly
IBKR is asked for: one live stream per market (the hub shares it with every other page), and history only for the days
the stored files do not reach."""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from desk import markets as mkts
from desk.bars import frame
from desk.grains import series as S
from desk.grains.sessions import OPEN

log = logging.getLogger("desk.meanrev")
FINE = 130


def compact(df: pd.DataFrame, open_min: int, fine: int = FINE) -> pd.DataFrame:
    """rows older than `fine` days -> one row per 30 minutes, counted from the session open"""
    if df.empty:
        return df
    k = int(df.t.searchsorted(df.t.iloc[-1] - pd.Timedelta(days=fine)))
    if k < 2:
        return df
    a = df.iloc[:k]
    ny = a.t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    rel = (ny - pd.Timestamp("2000-01-01") - pd.Timedelta(minutes=open_min)) // pd.Timedelta(minutes=30)
    g = np.flatnonzero(np.r_[True, np.diff(rel.to_numpy()) != 0]); e = np.r_[g[1:], k] - 1
    v = {c: a[c].to_numpy() for c in a.columns if c != "t"}
    out = pd.DataFrame(dict(t=a.t.iloc[g].to_numpy(), open=v["open"][g], high=np.maximum.reduceat(v["high"], g), low=np.minimum.reduceat(v["low"], g),
                            close=v["close"][e], volume=np.add.reduceat(v["volume"], g), close_raw=v["close_raw"][e]))
    out["t"] = pd.to_datetime(out.t, utc=True).astype(df.t.dtype)
    return pd.concat([out, df.iloc[k:]], ignore_index=True)


class MeanRevBook(S.GrainBook):
    DAYS = 1900

    def __init__(self, sym: str, expiry: str):
        m = mkts.get(sym); sig = mkts.get(m.signal_symbol)
        super().__init__(sig.symbol, sig.exchange, expiry, m.tick)
        self.market, self.trading_class, self.ib = sym, sig.trading_class, sig.broker_symbol
        self.path = S.DATA / "bars" / f"meanrev_series_{sym}.parquet"
        self.base = S.DATA / "meanrev_base" / f"{sym}.parquet"

    def _month(self, hub, size: str, dur: str) -> pd.DataFrame:
        got = super()._month(hub, size, dur)
        if size != "30 mins":
            return got
        old = [x for x in (self._read(self.path), self._read(self.base)) if len(x)]
        if len(got) and (not old or any(len(set(x.t.tail(5000)) & set(got.t)) >= 10 for x in old)):
            return got
        rows = hub.history(self.symbol, self.exchange, size, dur, trading_class=self.trading_class)     # that month was hardly traded back then
        return S.with_raw(frame(rows)) if rows else got

    def _read(self, path) -> pd.DataFrame:
        d = super()._read(path)
        if path != self.path or d.empty:
            return d
        return compact(d, OPEN[self.market])
