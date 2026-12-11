"""
StockBook: the 1-minute candles of one stock - the ONLY market data the stock pattern strategies use.

Every chart timeframe (1, 2, 3, 5, 10, 15 minutes) and every higher-timeframe filter (15 / 30 / 60 / 120-minute EMAs,
Supertrend, ADX, daily range, same-time-of-day volume) is built from these 1-minute candles by the research code
itself, exactly as in the backtest (which ran on regular-hours 1-minute data, 09:30-16:00 New York).

IBKR calls, kept to a minimum:
  * the disk cache data/stock_bars/<SYM>.parquet holds every 1-minute candle seen (exact, regular hours). A restart
    only asks IBKR for the gap since the last cached minute: one /history call of up to 10 days.
  * the first start (no cache) pages back in 10-day steps until `days` calendar days are covered (the 120-minute
    EMA 100 needs ~2-3 months to settle to the backtest's value). ~7 calls per stock, paced (IBKR allows 60 history
    requests per 10 minutes) - once, ever: after that the cache has it.
  * live: one 1-minute bar stream per stock (hub /bars, which also carries the live price used for stops and stop
    entries). No quote, 5-minute, 30-minute or daily requests.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import List, Optional, Tuple

import pandas as pd

from desk.bars import COLS, frame
from desk.settings import DATA
from desk.stocks import hours

log = logging.getLogger("desk.stockpat")
NY = "America/New_York"
OPEN_MIN, CLOSE_MIN = 570, 960          # 09:30, 16:00 New York


def rth(df: pd.DataFrame) -> pd.DataFrame:
    """Regular-hours rows (bar open 09:30-15:59 New York) - the backtest's data has nothing else."""
    if df.empty:
        return df
    t = df.t.dt.tz_convert(NY)
    m = t.dt.hour * 60 + t.dt.minute
    return df[(m >= OPEN_MIN) & (m < CLOSE_MIN)].reset_index(drop=True)


def ib_end(t: pd.Timestamp) -> str:
    """UTC 'YYYYMMDD-HH:MM:SS' (IBKR endDateTime)."""
    return t.tz_convert("UTC").strftime("%Y%m%d-%H:%M:%S")


class Pacer:
    """IBKR history pacing, shared by all stocks: at most one request every `gap` seconds (60 per 10 minutes is
    IBKR's limit; 11 s keeps well under it and leaves room for the futures desk's own warm-ups)."""

    def __init__(self, gap: float = 11.0):
        self.gap = gap
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self):
        with self.lock:
            d = self.last + self.gap - time.monotonic()
            if d > 0:
                time.sleep(d)
            self.last = time.monotonic()


PACER = Pacer()


class StockBook:
    SETTLE = 3.0                  # seconds into a minute before the previous minute is read
    RETRY_SECS = 15               # re-read a missing just-ended minute until this second
    DELAY_WARN_MIN = 5.0          # newest minute this far behind the clock = delayed data
    RESUB_SECS = 60.0
    STEP_DAYS = 10                # one history request (hub cap for 1-minute bars)

    def __init__(self, sym: str, days: int = 100, min_days: int = 85, cache_dir=None):
        self.sym = sym
        self.days = int(days)               # calendar days kept / fetched
        self.min_days = int(min_days)       # calendar days of history needed before trading
        self.df = frame([])                 # completed regular-hours minutes, UTC, oldest first
        self.ready = False
        self.error = ""
        self.progress = ""                  # warm-up progress for the page
        self.con_id: Optional[int] = None
        self.current_price: Optional[float] = None
        self.price_at = 0.0                 # monotonic time of the last live price
        self.last_fetch: Optional[dt.datetime] = None
        self.last_live = 0.0
        self._dirty = 0
        self._next_sub = 0.0
        self.calls = 0                      # history requests made (shown in the log)
        # IBKR has nothing older than the window: the stock is younger than `days` (the backtest traded such a
        # stock from its first days too, on what history there was)
        self.oldest = False
        self.path = (cache_dir or (DATA / "stock_bars")) / f"{sym}.parquet"

    def contract(self) -> dict:
        c = {"symbol": self.sym, "sec_type": "STK", "exchange": "SMART", "currency": "USD"}
        if self.con_id:
            c["con_id"] = int(self.con_id)
        return c

    # ------------------------------------------------------------------ warm-up
    def _page(self, hub, end: Optional[pd.Timestamp], pacer: Pacer) -> Tuple[Optional[pd.DataFrame], bool]:
        """One 10-day window of regular-hours 1-minute bars ending at `end` (None = now).
        -> (bars or None on no answer, hub_can_page)"""
        e = ib_end(end) if end is not None else None
        for k in range(3):
            pacer.wait()
            self.calls += 1
            res = hub.history_page(self.sym, "SMART", "1 min", f"{self.STEP_DAYS} D", end=e, sec_type="STK", use_rth=True)
            if res is not None:
                can_page = e is None or res.get("end") == e
                return rth(frame(res.get("bars") or [])), can_page
            log.warning(f"[{self.sym}] 1-minute history not received ({hub.last_error or 'no answer'}) - trying again")
        return None, True

    def warmup(self, hub, pacer: Pacer = PACER, now: Optional[pd.Timestamp] = None) -> bool:
        """Cache + the gap to now + (first start only) older pages until `days` are covered."""
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        want_from = now - pd.Timedelta(days=self.days)
        cache = self._load_cache()
        have = cache[cache.t >= want_from - pd.Timedelta(days=5)] if len(cache) else cache
        parts = [have]
        # 1. the newest window, then back until it meets the cache (a desk off for weeks: a few windows)
        self.oldest = False
        end, can_page, newest = None, True, True
        last_cached = have.t.iloc[-1] if len(have) else None
        while True:
            self.progress = f"loading 1-minute history ({self.calls + 1})"
            got, can_page = self._page(hub, end, pacer)
            if got is None:
                self.error = "no 1-minute history from IBKR (hub / data subscription?)"
                return False
            if not can_page and not newest:
                break
            newest = False
            parts.append(got)
            if got.empty:
                break
            first = got.t.iloc[0]
            if (last_cached is not None and first <= last_cached) or first <= want_from or not can_page:
                break
            end = first
        df = pd.concat(parts).sort_values("t").drop_duplicates("t", keep="last").reset_index(drop=True)
        # 2. first start: older pages until `days` are covered
        while can_page and len(df) and df.t.iloc[0] > want_from + pd.Timedelta(days=3):
            self.progress = f"loading 1-minute history ({self.calls + 1}, back to {df.t.iloc[0].tz_convert(NY):%d %b})"
            got, can_page = self._page(hub, df.t.iloc[0], pacer)
            if got is None:
                self.error = "no 1-minute history from IBKR (hub / data subscription?)"
                return False
            if not can_page:
                break
            got = got[got.t < df.t.iloc[0]]
            if got.empty:
                self.oldest = True          # nothing older (a stock listed recently, e.g. SNDK 2025-02)
                break
            df = pd.concat([got, df]).sort_values("t").drop_duplicates("t", keep="last").reset_index(drop=True)
        self.df = df
        self._trim()
        self._save_cache(force=True)
        span = (self.df.t.iloc[-1] - self.df.t.iloc[0]) if len(self.df) else pd.Timedelta(0)
        if not can_page and span < pd.Timedelta(days=self.min_days):
            self.error = ("the Trading Hub cannot page back through 1-minute history - update the hub "
                          f"(have {span.days} days, need {self.min_days})")
            log.error(f"[{self.sym}] {self.error}")
            return False
        if span < pd.Timedelta(days=self.min_days) and not self.oldest:
            self.error = f"only {span.days} days of 1-minute history (need {self.min_days})"
            log.error(f"[{self.sym}] {self.error}")
            return False
        self.ready = True
        self.error = ""
        self.progress = ""
        log.info(f"[{self.sym}] 1-minute history ready: {len(self.df):,} candles, "
                 f"{self.df.t.iloc[0].tz_convert(NY):%Y-%m-%d} .. {self.df.t.iloc[-1].tz_convert(NY):%Y-%m-%d %H:%M} "
                 f"({self.calls} IBKR history request{'s' if self.calls != 1 else ''})")
        return True

    # ------------------------------------------------------------------ live
    def due(self, now_et: dt.datetime) -> bool:
        m = now_et.replace(second=0, microsecond=0)
        return self.last_fetch != m and now_et.second >= self.SETTLE

    def poll(self, hub, now_utc: pd.Timestamp) -> List[pd.Series]:
        """Read the stock's 1-minute stream: the live price, and the NEW completed regular-hours minutes."""
        data = hub.bars(self.sym)
        if not data or not data.get("bars"):
            if time.monotonic() >= self._next_sub:          # never subscribed / dropped: (re)start it, once a minute
                self._next_sub = time.monotonic() + self.RESUB_SECS
                hub.subscribe_bars(self.sym, "SMART", sec_type="STK")
            return []
        if data.get("current_price"):
            self.current_price = float(data["current_price"])
            self.price_at = time.monotonic()
        live = rth(frame(data["bars"]))
        live = live[live.t <= now_utc - pd.Timedelta(seconds=60 + self.SETTLE)]
        self._check_delay(live, now_utc)
        want = now_utc.floor("min") - pd.Timedelta(minutes=1)
        self.last_fetch = now_utc.tz_convert(NY).tz_localize(None).to_pydatetime().replace(second=0, microsecond=0)
        if live.empty:
            return []
        last = self.df.t.iloc[-1] if len(self.df) else None
        new = live if last is None else live[live.t > last]
        if last is not None:                       # the stream can still correct the last minutes (late prints)
            upd = live[(live.t >= last - pd.Timedelta(minutes=3)) & (live.t <= last)]
            if len(upd):
                keep = self.df[~self.df.t.isin(upd.t)]
                self.df = pd.concat([keep, upd]).sort_values("t").reset_index(drop=True)
        if len(new):
            self.df = pd.concat([self.df, new]).sort_values("t").reset_index(drop=True)
            self._dirty += len(new)
            self.last_live = time.monotonic()
            self._trim()
            if self._dirty >= 10:
                self._save_cache()
        elif live.t.iloc[-1] < want and now_utc.second < self.RETRY_SECS:
            self.last_fetch = None                 # the just-ended minute is not in the stream yet: ask again soon
        return [r for _, r in new.iterrows()]

    def _check_delay(self, live: pd.DataFrame, now_utc: pd.Timestamp):
        """Regular hours: the newest completed minute should be the one that just ended. An account without live
        US-stock data gets them 15 minutes late - say so (entries are held while it lasts)."""
        ny_now = now_utc.tz_convert(NY)
        m = ny_now.hour * 60 + ny_now.minute
        if not OPEN_MIN + self.DELAY_WARN_MIN <= m < hours.close_minute(ny_now.date()):
            return
        lag = (now_utc - live.t.iloc[-1]) / pd.Timedelta(minutes=1) - 1 if len(live) else None
        if lag is not None and lag >= self.DELAY_WARN_MIN:
            msg = (f"data {lag:.0f} min behind - IBKR is sending delayed prices (no live US-stock data for the API "
                   f"on this account?). No new trades until it is live.")
            if not self.error.startswith("data "):
                log.warning(f"[{self.sym}] {msg}")
            self.error = msg
        elif self.error.startswith("data "):
            log.info(f"[{self.sym}] data is live again")
            self.error = ""

    @property
    def delayed(self) -> bool:
        return self.error.startswith("data ")

    def window(self, upto: Optional[pd.Timestamp] = None) -> pd.DataFrame:
        df = self.df if upto is None else self.df[self.df.t < upto]
        return df.reset_index(drop=True)

    # ------------------------------------------------------------------ cache
    def _trim(self):
        if len(self.df):
            start = self.df.t.iloc[-1] - pd.Timedelta(days=self.days + 5)
            self.df = self.df[self.df.t >= start].reset_index(drop=True)

    def _load_cache(self) -> pd.DataFrame:
        try:
            if self.path.exists():
                df = pd.read_parquet(self.path)
                df["t"] = pd.to_datetime(df["t"], utc=True)
                return rth(df[COLS].sort_values("t").drop_duplicates("t").reset_index(drop=True))
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[{self.sym}] bar cache unreadable ({exc}) - ignored")
        return frame([])

    def _save_cache(self, force: bool = False):
        if not force and self._dirty < 10:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            self.df.to_parquet(tmp, index=False)
            tmp.replace(self.path)
            self._dirty = 0
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[{self.sym}] bar cache not saved: {exc}")

    def close(self):
        self._save_cache(force=True)
