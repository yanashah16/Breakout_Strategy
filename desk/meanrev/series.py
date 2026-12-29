"""The 1-minute series of one Mean Reversion market = the Grains page's GrainBook with two differences:
  * a micro (MES) uses the bars of its big contract (ES), as its backtest does: the stream the futures page reads too
  * years of history (daily EMA 200 / 400): data older than FINE days is kept as 30-minute rows, which build every
    60-minute, 4-hour and daily bar exactly
IBKR is asked for: one live stream per market (the hub shares it with every other page), and history only for the days
the stored files do not reach.

Where the years of history come from, best first (the warm-up never needs a file that is not in the repository):
  data/bars/meanrev_bars_<SYM>.parquet     the desk's own copy, grows while it runs
  data/meanrev_base/<SYM>.parquet          research data, only on the computer that ran tools/deploy_meanrev.py
  desk/meanrev/seed/<SYM>.parquet          the same data as 30-minute rows, part of the repository
  IBKR: 1 / 5 / 30-minute bars (5 / 30 / 120 days), and daily bars for everything older that is still missing
Missing hours (the hub or the computer was off) are asked for again, while loading and while running."""
from __future__ import annotations

import logging
import time
from pathlib import Path

import numpy as np
import pandas as pd

from desk import markets as mkts
from desk.bars import NY, frame
from desk.grains import series as S
from desk.grains.sessions import GLOBEX, OPEN, is_open

log = logging.getLogger("desk.meanrev")
FINE = 130
SEED = Path(__file__).resolve().parent / "seed"
NEED = 380                         # days of history without which nothing is traded (daily EMA 200 / 400)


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


def session_of(t: pd.Series, sym: str) -> pd.Series:
    """trading day of each row (naive date): Globex starts at 18:00, the CBOT night at 20:00 the evening before"""
    ny = t.dt.tz_convert(NY).dt.tz_localize(None)
    return (ny + pd.Timedelta(hours=6 if sym in GLOBEX else 4 if OPEN[sym] == 1200 else 0)).dt.normalize()


def open_hours(sym: str, a: pd.Timestamp, b: pd.Timestamp) -> float:
    """trading hours between two moments (holidays count as trading days)"""
    ts = pd.date_range(a, b, freq="30min", inclusive="neither").tz_convert(NY).tz_localize(None)
    return sum(is_open(sym, t.to_pydatetime()) for t in ts[:4000]) / 2


def holes(df: pd.DataFrame, sym: str, days: int = 100) -> list:
    """[(last row before, first row after)] where more trading hours have no bar than on any holiday: Christmas on Globex is
    28 h, on the CBOT two nights and a day (32 h), on ICE a single day session"""
    if df.empty:
        return []
    most = 29.0 if sym in GLOBEX else 32.5 if OPEN[sym] == 1200 else 14.0
    d = df.t[df.t >= df.t.iloc[-1] - pd.Timedelta(days=days)]
    k = np.flatnonzero((d.diff() > pd.Timedelta(hours=most)).to_numpy())
    return [(d.iloc[i - 1], d.iloc[i]) for i in k if open_hours(sym, d.iloc[i - 1], d.iloc[i]) > most]


def level(older: pd.DataFrame, newer: pd.DataFrame, need: int = 10, last: bool = False):
    """price move that puts `older` on newer's level where they meet (the first / last common minutes), None = nothing in common"""
    a = older.set_index("t").open; b = newer.set_index("t").open; both = a.index.intersection(b.index).sort_values(); both = both[-300:] if last else both[:300]
    return float(np.median((b.loc[both] - a.loc[both]).to_numpy())) if len(both) >= need else None


def moved(df: pd.DataFrame, by: float) -> pd.DataFrame:
    d = df.copy(); d[S.PX] = d[S.PX] + by
    return d


class MeanRevBook(S.GrainBook):
    DAYS = 1900

    def __init__(self, sym: str, expiry: str):
        m = mkts.get(sym); sig = mkts.get(m.signal_symbol)
        super().__init__(sig.symbol, sig.exchange, expiry, m.tick)
        self.market, self.trading_class, self.ib = sym, sig.trading_class, sig.broker_symbol
        self.path = S.DATA / "bars" / f"meanrev_bars_{sym}.parquet"      # (the older meanrev_series files hold thin bars)
        self.base = S.DATA / "meanrev_base" / f"{sym}.parquet"
        if not self.base.exists():
            self.base = SEED / f"{sym}.parquet"
        self.gap: list = []                            # [(last row, first row after)] missing minutes seen while running
        self.known: list = []                          # gaps of the book this one replaces: they must be filled
        self.info: dict = {}                           # what the page shows about the data

    # ------------------------------------------------------------------ IBKR
    def _month(self, hub, size: str, dur: str) -> pd.DataFrame:
        """One IBKR layer on the level of the traded month. Months ago that month was hardly traded (2 to 30 half-hour bars a day
        instead of 46, prices hours old), so those sessions come from the continuous contract (seen 2026-12-29 on MNQ)."""
        got = super()._month(hub, size, dur)
        if size == "1 min" and len(got):
            return got
        rows = hub.history(self.symbol, self.exchange, size, dur, trading_class=self.trading_class)
        cont = S.with_raw(frame(rows)) if rows else got.iloc[0:0]
        if got.empty:
            return cont
        if cont.empty:                                 # no answer: only the days on which the month was really traded
            day = session_of(got.t, self.market); n = day.value_counts().sort_index()
            thin = n[(n < 0.4 * n.tail(15).median()) & (n.index < n.index[-1])]
            return got[day > thin.index[-1]].reset_index(drop=True) if len(thin) else got
        n, c = (session_of(x.t, self.market).value_counts() for x in (got, cont))
        thin = (n.reindex(c.index).fillna(0) < 0.8 * c)
        if not thin.any():
            return got
        good = got[session_of(got.t, self.market) > thin[thin].index.max()]
        off = level(cont, good) if len(good) else level(cont, got.tail(200))
        if off is None:
            return got
        return pd.concat([moved(cont[cont.t < good.t.iloc[0]] if len(good) else cont, off), good], ignore_index=True)

    def _daily(self, hub, newer: pd.DataFrame) -> pd.DataFrame:
        """IBKR's daily bars as one row per session (at its open), on the level of `newer`"""
        for dur in ("5 Y", "2 Y"):
            rows = hub.history(self.symbol, self.exchange, "1 day", dur, trading_class=self.trading_class)
            if rows:
                break
        else:
            return S.with_raw(frame([]))
        d = pd.DataFrame(rows)
        day = pd.to_datetime(d["time"].astype(str).str[:10]); start = day + pd.Timedelta(minutes=OPEN[self.market]) - pd.Timedelta(days=int(OPEN[self.market] >= 1080))
        d["time"] = [x.isoformat() for x in start.dt.tz_localize(NY)]
        d = S.with_raw(frame(d.to_dict("records")))
        off = self._session_level(d, newer)
        return d.iloc[0:0] if off is None else moved(d, off)

    def _session_level(self, older: pd.DataFrame, newer: pd.DataFrame, last: bool = False):
        """like level(), from the session opens: daily bars have no minutes in common with anything"""
        a, b = (x.groupby(session_of(x.t, self.market)).open.first() for x in (older, newer))
        both = a.index.intersection(b.index)[1:-1]                    # (the first session of `newer` may have begun before its first row)
        both = both[-10:] if last else both[:10]
        return float(np.median(b.loc[both] - a.loc[both])) if len(both) >= 3 else None

    # ------------------------------------------------------------------ warm-up
    def warmup(self, hub) -> bool:
        self.problem = ""
        hub.subscribe_bars(self.symbol, self.exchange)
        live = frame([])
        for _ in range(10):
            d = hub.bars(self.symbol)
            if d and d.get("bars"):
                live = frame(d["bars"]); self.current_price = d.get("current_price")
                break
            time.sleep(min(2, self.RETRY_WAIT))
        cut = pd.Timestamp.now(tz="UTC").floor("min")
        live = live[live.t < cut]
        old = [x for x in (self._read(self.path), self._read(self.base)) if len(x)]
        near = len(live) and any(int(x.t.searchsorted(live.t.iloc[-1])) - int(x.t.searchsorted(live.t.iloc[0])) >= 30 for x in old)
        m1 = S.with_raw(frame([])) if near else self._month(hub, "1 min", "5 D")
        if live.empty and m1.empty:
            self.problem = "no price data from IBKR (market data subscription for this exchange?)" if hub.health() else "the Trading Hub does not answer"
            return False
        W = S.with_raw(live) if len(live) else m1
        first_live = W.t.iloc[0]
        W = self._add(W, m1) if len(live) else W
        for size, dur, days in (("5 mins", "30 D", 30), ("30 mins", "120 D", 120)):
            if any(x.t.iloc[-1] > W.t.iloc[0] + pd.Timedelta(hours=2) for x in old):
                break                                          # what is stored already reaches this far
            W = self._add(W, self._month(hub, size, dur))
        for x in old:
            W = self._older(hub, W, x, first_live)
        if (W.t.iloc[-1] - W.t.iloc[0]).days < NEED:           # no stored data at all
            d = self._daily(hub, W); first = session_of(W.t.iloc[:1], self.market).iloc[0]
            d = d[session_of(d.t, self.market) <= first] if len(d) else d
            W = pd.concat([d, W[session_of(W.t, self.market) > first]], ignore_index=True) if len(d) else W
        for a, b in sorted(set(holes(W, self.market)) | {(a, W.t[W.t > a].iloc[0]) for a, b in self.known if (W.t > a).any()}):
            if b - a <= pd.Timedelta(minutes=30):
                continue                                       # filled already
            F = self._fill(hub, W, a, b)
            if F is None and self.known:
                self.problem = "missing price data was not received from IBKR - trying again"
                return False
            W = W if F is None else F
        span = (W.t.iloc[-1] - W.t.iloc[0]).days
        if span < NEED:
            self.problem = f"only {span} days of history ({NEED} needed), IBKR did not send the older bars - trying again"
            log.error(f"[{self.symbol}] {self.problem}")
            return False
        ref = old[-1] if old else None
        if ref is not None and not 0.4 < float(W.close_raw.iloc[-1]) / float(ref.close_raw.iloc[-1]) < 2.5:
            self.problem = f"IBKR quotes {W.close_raw.iloc[-1]:g}, the stored data {ref.close_raw.iloc[-1]:g}: different price units - not traded"
            log.error(f"[{self.symbol}] {self.problem}")
            return False
        self.hist = W[W.t < first_live].reset_index(drop=True)
        self.df = W[W.t >= first_live][["t", *S.PX, "volume"]].reset_index(drop=True)
        self.exact_from = first_live
        left = holes(W, self.market)
        self.info = dict(since=f"{W.t.iloc[0]:%Y-%m-%d}", loaded=f"{cut.tz_convert(NY):%Y-%m-%d %H:%M}",
                         holes=[f"{a.tz_convert(NY):%Y-%m-%d %H:%M} to {b.tz_convert(NY):%Y-%m-%d %H:%M}" for a, b in left])
        if left:
            log.warning(f"[{self.symbol}] IBKR has no bars for: {'; '.join(self.info['holes'])}")
        self.ready = True
        self._save_cache(force=True)
        log.info(f"[{self.symbol}] {len(W):,} rows from {W.t.iloc[0]:%Y-%m-%d}, last {W.t.iloc[-1]:%Y-%m-%d %H:%M} UTC")
        return True

    def _older(self, hub, W: pd.DataFrame, x: pd.DataFrame, first_live: pd.Timestamp) -> pd.DataFrame:
        """stored data before W; when it ends before W begins, IBKR's daily bars go in between"""
        if x.t.iloc[0] >= W.t.iloc[0]:
            return W
        off = level(x.tail(20000), W, last=True)
        if off is not None:                                    # as far as it goes the stored data is used, not IBKR's older bars
            end = min(x.t.iloc[-1], first_live)
            return pd.concat([moved(x[x.t < end], off), W[W.t >= end]], ignore_index=True)
        d = self._daily(hub, W)
        if d.empty:
            log.warning(f"[{self.symbol}] stored data ends {x.t.iloc[-1]:%Y-%m-%d}, newer data begins {W.t.iloc[0]:%Y-%m-%d}: no daily bars to join them")
            return W
        days, xs, ws = session_of(d.t, self.market), session_of(x.t, self.market), session_of(W.t, self.market)
        x, W = x[xs < xs.iloc[-1]], W[ws > ws.iloc[0]]                    # the two sessions at the edges may be incomplete
        off = self._session_level(x, d, last=True)
        if off is None:
            return pd.concat([d[days <= ws.iloc[0]], W], ignore_index=True)
        log.info(f"[{self.symbol}] {xs.iloc[-1]:%Y-%m-%d} to {ws.iloc[0]:%Y-%m-%d}: daily bars from IBKR (the stored data ends there)")
        return pd.concat([moved(x, off), d[(days >= xs.iloc[-1]) & (days <= ws.iloc[0])], W], ignore_index=True)

    def _fill(self, hub, W: pd.DataFrame, a: pd.Timestamp, b: pd.Timestamp):
        """the missing bars between rows a and b, from the finest IBKR history that reaches back to a; None = no answer"""
        age = (W.t.iloc[-1] - a).days; answered = False
        for size, dur, days in (("1 min", "5 D", 4), ("5 mins", "30 D", 29), ("30 mins", "120 D", 119)):
            if age >= days:
                continue
            x = self._month(hub, size, dur); answered |= len(x) > 0
            x = x[(x.t > a - pd.Timedelta(days=5)) & (x.t < b + pd.Timedelta(days=5))]
            off = level(x, W) if len(x) else None
            x = x[(x.t > a) & (x.t < b)]
            if off is None or x.empty:
                continue
            log.info(f"[{self.symbol}] {len(x)} missing {size} bars filled, {a:%Y-%m-%d %H:%M} to {b:%Y-%m-%d %H:%M} UTC")
            return pd.concat([W, moved(x, off)], ignore_index=True).sort_values("t").reset_index(drop=True)
        return W if answered or age >= 119 else None

    # ------------------------------------------------------------------ live
    def _update(self, hub, now_utc: pd.Timestamp) -> list:
        """The hub's stream holds about one day. If it begins after our last minute, minutes were lost: remember it, the desk
        loads the series again (MeanRevDesk._heal)."""
        last = self.df.t.iloc[-1] if len(self.df) else None
        new = super()._update(hub, now_utc)
        if new and last is not None and new[0].t - last > pd.Timedelta(minutes=30) and open_hours(self.market, last, new[0].t) >= 1:
            d = hub.bars(self.symbol) or {}
            first = frame(d.get("bars") or []).t
            if len(first) and first.iloc[0] > last:
                self.gap.append((last, new[0].t))
        return new

    def _read(self, path) -> pd.DataFrame:
        d = super()._read(path)
        if path != self.path or d.empty:
            return d
        return compact(d, OPEN[self.market])
