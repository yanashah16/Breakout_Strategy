"""The 1-minute price series of one Grains-page market, long enough for the one-year filters of the backtests.

Newest first: the hub's live stream, the traded month's 1-minute history (5 D), the desk's own cache, 5-minute (30 D) and
30-minute (up to 120 D) history, and the research data (data/grains_base, written by tools/deploy_grains.py). Each older
layer is moved by the median difference of the opens both have, so there is no jump where they meet (= back-adjusted,
like the backtests); close_raw keeps the price that was really traded, which the "% of price" rules need.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import numpy as np
import pandas as pd

from desk.bars import BarBook, frame
from desk.settings import DATA

log = logging.getLogger("desk.grains")
PX = ["open", "high", "low", "close"]
COLS = ["t", *PX, "volume", "close_raw"]


def with_raw(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    if "close_raw" not in d:
        d["close_raw"] = d["close"]
    d["t"] = pd.to_datetime(d["t"], utc=True).astype("datetime64[ns, UTC]")
    return d[COLS]


def join(older: pd.DataFrame, newer: pd.DataFrame, need: int = 10) -> Optional[pd.DataFrame]:
    """older rows before newer, moved to newer's price level; None = no common minutes to compare"""
    if older.empty:
        return newer
    a = older.set_index("t").open; b = newer.set_index("t").open; both = a.index.intersection(b.index)
    if len(both) < need:
        return None
    off = float(np.median((b.loc[both] - a.loc[both]).to_numpy()))
    o = older[older.t < newer.t.iloc[0]].copy()
    o[PX] = o[PX] + off
    return pd.concat([o, newer], ignore_index=True)


class GrainBook(BarBook):
    DAYS = 430

    def __init__(self, sym: str, exchange: str, expiry: str, tick: float):
        super().__init__(sym, exchange, self.DAYS, 3.0)
        self.expiry, self.tick = expiry, tick
        self.path = DATA / "bars" / f"grains_series_{sym}.parquet"
        self.base = DATA / "grains_base" / f"{sym}.parquet"
        self.hist = pd.DataFrame(columns=COLS)
        self.problem = ""
        self._saved = time.monotonic()

    # ------------------------------------------------------------------ warm-up
    def _month(self, hub, size: str, dur: str) -> pd.DataFrame:
        for k in range(3):
            res = hub.month_history(self.symbol, self.exchange, size, dur, self.expiry)
            if res and res.get("bars") and str(res.get("expiry")) == self.expiry:
                return with_raw(frame(res["bars"]))
            if k < 2:
                time.sleep(self.RETRY_WAIT * (k + 1))
        log.warning(f"[{self.symbol} {self.expiry}] {size} {dur} history not received")
        return with_raw(frame([]))

    def _read(self, path) -> pd.DataFrame:
        try:
            return with_raw(pd.read_parquet(path)) if path.exists() else with_raw(frame([]))
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[{self.symbol}] {path.name} unreadable ({exc}) - ignored")
            return with_raw(frame([]))

    def warmup(self, hub) -> bool:
        self.problem = ""
        hub.subscribe_bars(self.symbol, self.exchange)
        live = frame([])
        for _ in range(10):
            d = hub.bars(self.symbol)
            if d and d.get("bars"):
                live = frame(d["bars"]); self.current_price = d.get("current_price")
                break
            time.sleep(2)
        cut = pd.Timestamp.now(tz="UTC").floor("min")
        live = live[live.t < cut]
        old = [x for x in (self._read(self.path), self._read(self.base)) if len(x)]
        # the stream's own day of minutes reaches back to the stored data: no history request at all
        near = len(live) and any(int(x.t.searchsorted(live.t.iloc[-1])) - int(x.t.searchsorted(live.t.iloc[0])) >= 30 for x in old)
        m1 = with_raw(frame([])) if near else self._month(hub, "1 min", "5 D")
        if live.empty and m1.empty:
            self.problem = "no price data from IBKR (market data subscription for this exchange?)" if hub.health() else "the Trading Hub does not answer"
            return False
        S = with_raw(live) if len(live) else m1
        first_live = S.t.iloc[0]
        S = self._add(S, m1) if len(live) else S
        for size, dur, days in (("5 mins", "30 D", 30), ("30 mins", None, 120)):
            if any(len(x) and x.t.iloc[-1] > S.t.iloc[0] + pd.Timedelta(hours=2) for x in old):
                break                                          # what is stored already reaches this far
            gap = max(((cut - x.t.iloc[-1]).days for x in old), default=days)
            S = self._add(S, self._month(hub, size, dur or f"{min(days, gap + 10)} D"))
        for x in old:
            S = self._add(S, x)
        span = (S.t.iloc[-1] - S.t.iloc[0]).days
        if span < 380:
            end = max((x.t.iloc[-1] for x in old), default=None)
            self.problem = (f"only {span} days of history (380 needed): the stored data ends {end:%Y-%m-%d}, IBKR did not fill the gap - "
                            f"trying again" if end is not None else "no research data (run tools/deploy_grains.py)")
            log.error(f"[{self.symbol}] {self.problem}")
            return False
        base = self._read(self.base)
        if len(base) and not 0.4 < float(S.close_raw.iloc[-1]) / float(base.close_raw.iloc[-1]) < 2.5:
            self.problem = (f"IBKR quotes {S.close_raw.iloc[-1]:g}, the research data {base.close_raw.iloc[-1]:g}: different price units - "
                            f"not traded")
            log.error(f"[{self.symbol}] {self.problem}")
            return False
        self.hist = S[S.t < first_live].reset_index(drop=True)
        self.df = S[S.t >= first_live][["t", *PX, "volume"]].reset_index(drop=True)
        self.exact_from = first_live
        self.ready = True
        self._save_cache(force=True)
        log.info(f"[{self.symbol}] {len(S):,} rows from {S.t.iloc[0]:%Y-%m-%d}, last {S.t.iloc[-1]:%Y-%m-%d %H:%M} UTC")
        return True

    def _add(self, S: pd.DataFrame, older: pd.DataFrame) -> pd.DataFrame:
        if older.empty or older.t.iloc[0] >= S.t.iloc[0]:
            return S
        J = join(older, S)
        if J is None:
            log.warning(f"[{self.symbol}] a history layer ending {older.t.iloc[-1]:%Y-%m-%d %H:%M} has no minutes in common with the newer data")
            return S
        return J

    # ------------------------------------------------------------------ the whole series
    def window(self, upto=None) -> pd.DataFrame:
        h = self.hist.copy()
        jump = sum(j for _, j in self.adjust)
        if jump:
            h[PX] = h[PX] + jump
        d = self.adjusted(self.df).copy(); d["close_raw"] = self.df["close"].to_numpy()
        w = pd.concat([h, with_raw(d)], ignore_index=True)
        return w if upto is None else w[w.t < upto].reset_index(drop=True)

    def last_rows(self, n: int) -> pd.DataFrame:
        d = self.df.tail(n); a = self.adjusted(d).copy(); a["close_raw"] = d["close"].to_numpy()
        return with_raw(a).reset_index(drop=True)

    def _save_cache(self, force: bool = False):
        if not self.ready or (not force and time.monotonic() - self._saved < 600):
            return
        self._saved = time.monotonic(); self._dirty = 0
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            w = self.window(); tmp = self.path.with_suffix(".tmp")
            w[w.t >= w.t.iloc[-1] - pd.Timedelta(days=self.DAYS)].to_parquet(tmp, index=False); tmp.replace(self.path)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[{self.symbol}] price cache not saved: {exc}")
