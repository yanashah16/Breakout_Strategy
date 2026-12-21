"""Chart bars like TradingView's CBOT:ZS1! / ZC1! (and the TradingView ta.* helpers the ports need).

Grains trade two sessions (New York time): night 20:00 -> 08:45 and day 09:30 -> 14:20. TradingView puts
intraday bars on the clock grid (checked against TradingView's own 60m bars, same volumes): a 60m day bar
'09:00' holds 09:30-09:59, '14:00' holds 14:00-14:19, '08:00' holds 08:00-08:44. Daily bar = 20:00 -> 14:20.
Input: 1-minute bars with t (UTC, tz-aware), open, high, low, close, volume.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

NY = "America/New_York"


def chart_bars(m1: pd.DataFrame, tf: int) -> pd.DataFrame:
    """N-minute bars (tf) or daily bars (tf=1440). Index 0..n-1; columns t (bar open, New York, tz-naive),
    o h l c v, end (last minute + 1), m1_start / m1_end (row range in m1)."""
    ny = m1["t"].dt.tz_convert(NY).dt.tz_localize(None)
    mod = (ny.dt.hour * 60 + ny.dt.minute).to_numpy()
    night = (mod >= 1200) | (mod < 525)
    trade = night | ((mod >= 570) & (mod < 860))
    # session start (New York, tz-naive) of every minute
    day = ny.dt.normalize()
    s_night = np.where(mod >= 1200, day + pd.Timedelta(hours=20), day - pd.Timedelta(hours=4))   # 20:00 of the evening before
    s_day = day + pd.Timedelta(hours=9, minutes=30)
    sess = pd.to_datetime(np.where(night, s_night, s_day))
    if tf >= 1440:
        start = pd.to_datetime(np.where(mod >= 1200, day + pd.Timedelta(hours=20), day - pd.Timedelta(hours=4)))
    else:
        # TradingView: intraday bars on the clock grid (60m day bars 09:00-10:00 holding 09:30-09:59, ...)
        import os
        if os.environ.get("BARS_ANCHOR", "session") == "session":   # v2 default: TradingView session grid
            # TradingView's grid: bars counted from the 20:00 New York session open (differs from the clock for 45 / 90 / 180m)
            rel = (mod - 1200) % 1440
            start = day + pd.to_timedelta(np.where(mod >= 1200, 1200, -240) + rel // tf * tf, unit="m")
        else:
            start = day + pd.to_timedelta(mod // tf * tf, unit="m")
    key = pd.Series(start).to_numpy()
    keep = trade
    idx = np.flatnonzero(keep)
    k = key[idx]
    brk = np.r_[True, k[1:] != k[:-1]]
    st = idx[brk]
    grp = np.cumsum(brk) - 1
    o = m1["open"].to_numpy(float)[idx]; h = m1["high"].to_numpy(float)[idx]; l = m1["low"].to_numpy(float)[idx]
    c = m1["close"].to_numpy(float)[idx]; v = m1["volume"].to_numpy(float)[idx]
    first = np.flatnonzero(brk); last = np.r_[first[1:], len(idx)] - 1
    out = pd.DataFrame(dict(
        t=pd.to_datetime(k[first]),
        o=o[first], h=np.maximum.reduceat(h, first), l=np.minimum.reduceat(l, first), c=c[last],
        v=np.add.reduceat(v, first),
        m1_start=idx[first], m1_end=idx[last] + 1))
    out["end"] = pd.to_datetime(ny.to_numpy()[idx[last]]) + pd.Timedelta(minutes=1)
    if "close_raw" in m1:                       # the unadjusted (real contract) close: for "% of price" rules
        out["c_raw"] = m1["close_raw"].to_numpy(float)[idx][last]
    return out


# ------------------------------------------------------------------ TradingView ta.* (na until enough bars)
def rma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    s, cnt, acc = np.nan, 0, 0.0
    for i, v in enumerate(x):
        if np.isnan(v):
            out[i] = s
            continue
        if np.isnan(s):
            acc += v; cnt += 1
            if cnt == n:
                s = acc / n
        else:
            s = (s * (n - 1) + v) / n
        out[i] = s
    return out


def tr(h, l, c) -> np.ndarray:
    pc = np.r_[np.nan, c[:-1]]
    t = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    t[0] = h[0] - l[0]
    return t


def atr(h, l, c, n=14) -> np.ndarray:
    return rma(tr(h, l, c), n)


def sma(x, n) -> np.ndarray:
    return pd.Series(x).rolling(n, min_periods=n).mean().to_numpy()


def ema(x, n) -> np.ndarray:
    """ta.ema: seeded with the SMA of the first n values."""
    x = np.asarray(x, float)
    out = np.full(len(x), np.nan)
    a = 2 / (n + 1)
    s = np.nan
    for i in range(len(x)):
        if i == n - 1:
            s = np.nanmean(x[:n])
        elif i >= n:
            s = s + a * (x[i] - s)
        out[i] = s
    return out


def load_m1(inst: str, raw: bool = True) -> pd.DataFrame:
    """The research 1-minute history (back-adjusted continuous contract) + close_raw = the unadjusted close of the
    contract actually traded (TradingView and IBKR see that price; the "% of price" stop caps need it)."""
    import sys
    from pathlib import Path as _P; _R = _P(__file__).resolve().parents[2]   # engine/grains
    sys.path.insert(0, str(_R / "grains"))
    from grain_engine import load
    m = load(inst)
    if raw:
        sys.path.insert(0, str(_R / "box"))
        from box_backtest import load_big
        r = load_big(inst, False)[["t", "close"]].rename(columns={"close": "close_raw"})
        m = m.merge(r, on="t", how="left")
        m["close_raw"] = m["close_raw"].fillna(m["close"] + (m["close_raw"] - m["close"]).ffill().fillna(0))
    return m
