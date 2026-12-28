"""Shared engine of the mean_reversion strategies: data, bars, indicators, simulator, single run, sweep, report.

No look-ahead / no repainting:
  * every signal is decided on a COMPLETED bar and fills at the OPEN of the next bar (+ slippage);
  * higher-timeframe values come only from higher-timeframe bars that are already complete at that moment;
  * the stop works inside the bar, on the 1-minute data (at the stop price, or at the 1m open when it gaps past it).
"""
import itertools
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from numba import njit

HERE = Path(__file__).resolve().parent
DATA = HERE.parent / "data"
RESULTS = HERE.parent / "results" / "mean_reversion"
NY = "America/New_York"
POINT = {"NQ": 20.0, "ES": 50.0, "MNQ": 2.0, "MES": 5.0, "ZS": 50.0, "CC": 10.0,
         "ZC": 50.0, "ZW": 50.0, "ZL": 600.0, "ZM": 100.0, "KC": 375.0, "SB": 1120.0,
         "MYM": 0.5, "M2K": 5.0, "NKD": 5.0, "MGC": 10.0, "SIL": 1000.0, "MCL": 100.0}      # $ per 1.00 of price
TICKS = {"CC": 1.0, "ZL": 0.01, "ZM": 0.1, "KC": 0.05, "SB": 0.01,
         "MYM": 1.0, "M2K": 0.1, "NKD": 5.0, "MGC": 0.1, "SIL": 0.005, "MCL": 0.01}                     # price step, all others 0.25
FILE = {"MNQ": "NQ", "MES": "ES", "MYM": "YM", "M2K": "RTY", "MGC": "GC", "SIL": "SI", "MCL": "CL"}
SESSION = {**{k: (20 * 60, 1100) for k in ("ZC", "ZS", "ZW", "ZL", "ZM")}, "CC": (4 * 60 + 45, 525),
           "KC": (4 * 60 + 15, 555), "SB": (3 * 60 + 30, 570)}     # New York open (minutes), length; others 18:00, 24 h
REASONS = ["Signal exit", "Stop loss", "Time exit", "Reverse", "Flat time", "Open at end", "Trailing stop", "Target"]
STATS = ["net_profit", "profit_factor", "max_drawdown", "net_to_dd", "trades", "win_rate", "avg_trade",
         "long_net", "short_net", "long_trades", "short_trades"]


# ----------------------------------------------------------------------------- data
def load_1m(instrument, adjust=True):
    """data/<ROOT>_1min.parquet (Databento, front contract). Rolls = where instrument_id changes; where the id is
    missing (ES 2022-04 -> 2025-06) = the 00:00 UTC bar with the largest jump in the 12 days before expiry.
    Back-adjusted by the price jump at each roll."""
    path = DATA / f"{FILE.get(instrument, instrument)}_1min.parquet"
    if instrument not in POINT or not path.exists():
        raise SystemExit(f"instrument must be one of {list(POINT)} and {path} must exist")
    df = pd.read_parquet(path, columns=["ts_utc", "open", "high", "low", "close", "volume", "instrument_id"])
    df = df.rename(columns={"ts_utc": "t"}).sort_values("t").drop_duplicates("t")
    # CC / KC / SB files: a minute that also holds trades without a price has 0 as low (and as open / close when that trade was
    # the first / last). The high is always right; repair what is missing from the known prices, drop minutes without any price.
    df = df[df.high > 0].copy()
    P = df[["open", "high", "low", "close"]].where(lambda x: x > 0)
    if P.isna().any(axis=None):
        P["open"] = P.open.fillna(P.close).fillna(P.high)
        P["close"] = P.close.fillna(P.open)
        P["low"] = P.low.fillna(P[["open", "close"]].min(axis=1))
        df[["open", "high", "low", "close"]] = P
    if instrument in SESSION:                                 # stray prints outside the exchange session
        a, length = SESSION[instrument]
        ny = df.t.dt.tz_convert(NY)
        df = df[(ny.dt.hour * 60 + ny.dt.minute - a) % 1440 < length]
    df = df.reset_index(drop=True)
    if not adjust:
        return df
    iid = df.instrument_id.astype(float)
    gap = (df.open - df.close.shift()).fillna(0).to_numpy()
    rows = set(np.flatnonzero((iid != iid.shift()) & iid.notna() & iid.shift().notna()).tolist())
    na = iid.isna().to_numpy()
    if na.any():
        mid = ((df.t.dt.hour == 0) & (df.t.dt.minute == 0)).to_numpy() & na
        for y in range(df.t.dt.year.min(), df.t.dt.year.max() + 1):
            for mth in (3, 6, 9, 12):
                d = pd.Timestamp(y, mth, 15, tz="UTC")
                exp = d + pd.Timedelta(days=(4 - d.weekday()) % 7)
                w = np.flatnonzero(mid & ((df.t >= exp - pd.Timedelta(days=12)) & (df.t <= exp)).to_numpy())
                if len(w):
                    rows.add(int(w[np.argmax(np.abs(gap[w]))]))
    shift = np.zeros(len(df))
    for r in rows:
        shift[:r] += gap[r]
    for col in ("open", "high", "low", "close"):
        df[col] = df[col] + shift
    return df


class Bars:
    """tf-minute bars aligned to the session open (18:00 New York, grains 20:00, CC 04:45, KC 04:15, SB 03:30), like TradingView (tf = "D" -> one bar per session)."""

    def __init__(self, mk, tf):
        m = 1440 if str(tf).upper() in ("D", "1D") else int(tf)
        key = mk.day * 1440 + mk.smin - mk.smin % m
        s = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
        self.start = np.r_[s, len(key)].astype(np.int64)      # 1m rows of bar i = start[i] .. start[i+1]-1
        self.o, self.v = mk.o[s], np.add.reduceat(mk.v, s)
        self.h, self.l = np.maximum.reduceat(mk.h, s), np.minimum.reduceat(mk.l, s)
        self.c = mk.c[self.start[1:] - 1]
        self.smin, self.day = mk.smin[s], mk.day[s]           # minutes since the open, session number
        self.tf, self.n, self.open, self.cache = m, len(s), mk.open, {}

    def get(self, name, *args):
        k = (name, *args)
        if k not in self.cache:
            self.cache[k] = INDICATORS[name](self, *args)
        return self.cache[k]


class Market:
    def __init__(self, instrument, adjust=True, start=None, end=None):
        df = load_1m(instrument, adjust)
        ny = df.t.dt.tz_convert(NY).dt.tz_localize(None)
        self.open, self.tick = SESSION.get(instrument, (18 * 60,))[0], TICKS.get(instrument, 0.25)
        s = ny + pd.Timedelta(minutes=1440 - self.open)
        self.day = ((s.dt.normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1)).to_numpy(np.int64)
        self.smin = (s.dt.hour * 60 + s.dt.minute).to_numpy(np.int64)
        self.o, self.h, self.l, self.c, self.v = (df[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "volume"))
        self.ny, self.instrument, self.pv, self._b = ny, instrument, POINT[instrument], {}
        ok = np.ones(len(ny), bool)
        if start:
            ok &= (ny >= pd.Timestamp(start)).to_numpy()
        if end:
            ok &= (ny < pd.Timestamp(end) + pd.Timedelta(days=1)).to_numpy()
        self.ok = ok

    def bars(self, tf):
        if tf not in self._b:
            self._b[tf] = Bars(self, tf)
        return self._b[tf]

    def htf(self, bars, tf, name, *args):
        """Indicator of timeframe tf on each bar of `bars`: value of the last tf bar already COMPLETE at that bar's close."""
        H = self.bars(tf)
        k = np.searchsorted(H.start[1:], bars.start[1:], side="right") - 1
        x = H.get(name, *args)
        return np.where(k >= 0, x[np.maximum(k, 0)], np.nan)


# ----------------------------------------------------------------------------- indicators (same formulas as Pine ta.*)
@njit(cache=True, nogil=True)
def rma(x, n):
    out = np.full(len(x), np.nan)
    s, k = 0.0, 0
    for i in range(len(x)):
        if np.isnan(x[i]):
            continue
        k += 1
        if k < n:
            s += x[i]
        elif k == n:
            out[i] = (s + x[i]) / n
        else:
            out[i] = (out[i - 1] * (n - 1) + x[i]) / n
    return out


@njit(cache=True, nogil=True)
def ema_(x, n):
    out = np.full(len(x), np.nan)
    a, s = 2.0 / (n + 1), 0.0
    for i in range(len(x)):
        if i < n - 1:
            s += x[i]
        elif i == n - 1:
            out[i] = (s + x[i]) / n
        else:
            out[i] = a * x[i] + (1 - a) * out[i - 1]
    return out


def true_range(b):
    pc = np.r_[b.c[0], b.c[:-1]]
    return np.maximum(b.h - b.l, np.maximum(np.abs(b.h - pc), np.abs(b.l - pc)))


def rsi(b, n):
    d = np.r_[np.nan, np.diff(b.c)]
    u, w = rma(np.maximum(d, 0), n), rma(np.maximum(-d, 0), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(w == 0, np.where(np.isnan(u), np.nan, 100.0), 100 - 100 / (1 + u / w))


def sma(b, n):
    return pd.Series(b.c).rolling(n).mean().to_numpy()


def zscore(b, n):
    """How many standard deviations the close is from its n-bar average (Bollinger position)."""
    s = pd.Series(b.c).rolling(n)
    sd = s.std(ddof=0).to_numpy()
    return (b.c - s.mean().to_numpy()) / np.where(sd < 1e-9, np.nan, sd)


def ibs(b):
    r = b.h - b.l
    return np.where(r > 0, (b.c - b.l) / np.where(r > 0, r, 1), 0.5)


def adx(b, n):
    up, dn = np.r_[np.nan, np.diff(b.h)], np.r_[np.nan, -np.diff(b.l)]
    p = np.where(np.isnan(up), np.nan, np.where((up > dn) & (up > 0), up, 0.0))
    m = np.where(np.isnan(dn), np.nan, np.where((dn > up) & (dn > 0), dn, 0.0))
    tr = true_range(b)
    tr[0] = np.nan
    t = rma(tr, n)
    pdi, mdi = 100 * rma(p, n) / t, 100 * rma(m, n) / t
    s = pdi + mdi
    return 100 * rma(np.abs(pdi - mdi) / np.where(s == 0, 1, s), n)


@njit(cache=True, nogil=True)
def _supertrend(h, l, c, a, f):
    d = np.zeros(len(c))
    up = dn = np.nan
    cur = -1.0
    for i in range(len(c)):
        if np.isnan(a[i]):
            continue
        mid = (h[i] + l[i]) / 2
        u, w = mid + f * a[i], mid - f * a[i]
        if not np.isnan(up):
            pu, pw = up, dn
            if not (u < pu or c[i - 1] > pu):
                u = pu
            if not (w > pw or c[i - 1] < pw):
                w = pw
            if cur < 0:
                cur = 1.0 if c[i] > u else -1.0
            else:
                cur = -1.0 if c[i] < w else 1.0
        up, dn = u, w
        d[i] = cur
    return d


INDICATORS = {
    "close": lambda b: b.c,
    "rsi": rsi, "sma": sma, "z": zscore, "ibs": ibs, "adx": adx,
    "ema": lambda b, n: ema_(b.c, n),
    "atr": lambda b, n: rma(true_range(b), n),
    "st": lambda b, f, n: _supertrend(b.h, b.l, b.c, b.get("atr", n), f),       # +1 = up-trend, -1 = down-trend
}


# ----------------------------------------------------------------------------- simulator
@njit(cache=True, nogil=True)
def put(T, k, erow, xrow, side, entry, px, pnl, why):
    T[k, 0], T[k, 1], T[k, 2], T[k, 3], T[k, 4], T[k, 5], T[k, 6] = erow, xrow, side, entry, px, pnl, why


@njit(cache=True, nogil=True)
def simulate(start, mo, mh, ml, mc, eL, eS, xL, xS, flat, dist, max_hold, size, comm, pv, slip,
             day, unit, trail, trail_start, hold, hold_min, tdist, tick):
    """eL/eS = entry signals, xL/xS = exit signals, flat = force flat (all decided on the close of bar i, filled at the
    open of bar i+1). dist = stop distance in points at bar i (nan = no stop), max_hold = bars (0 = off),
    size = contracts for a signal on bar i.
    tdist = profit target distance in points at bar i (nan = none): a limit order, filled without slippage and only when price
    trades THROUGH it; when stop and target are both inside one 1m bar the stop counts.
    Runner (all off by default), measured in `unit` = daily ATR at the signal: once the best price is trail_start in
    profit the stop follows it at trail (0 = no trailing; a new stop works from the next 1m bar); at flat time a trade with
    at least hold_min open profit is kept for up to `hold` more sessions.
    Returns the trades (entry row, exit row, side, entry, exit, pnl, reason) and the max drawdown (1m, open profit incl.)."""
    n = len(start) - 1
    T = np.empty((int(eL.sum() + eS.sum()) + 1, 7))
    nt = 0
    side, entry, erow, stop, held = 0, 0.0, 0, np.nan, 0
    want, wdist, wqty, qty, why = 0, np.nan, 0.0, 0.0, -1            # orders waiting for the next open
    eq = peak = dd = 0.0
    cost = 0.0
    wunit, u, best, sess = 1.0, 1.0, 0.0, 0
    wt, goal = np.nan, np.nan
    for i in range(n):
        a = start[i]
        if why >= 0 and side != 0:
            px = mo[a] - side * slip
            pnl = side * (px - entry) * qty * pv - cost
            eq += pnl
            put(T, nt, erow, a, side, entry, px, pnl, why)
            nt += 1
            side = 0
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        why = -1
        if want != 0 and side == 0:
            side, erow, held = want, a, 0
            qty = wqty
            cost = 2 * qty * comm
            entry = mo[a] + side * slip
            stop = np.nan if np.isnan(wdist) else np.round((entry - side * wdist) / tick) * tick
            u, best, sess = wunit, entry, 0
            goal = np.round((entry + side * wt) / tick) * tick
        want = 0
        if side != 0:
            for j in range(a, start[i + 1]):
                if j > erow and day[j] != day[j - 1]:
                    sess += 1
                adv = ml[j] if side > 0 else mh[j]
                if not np.isnan(stop) and side * (adv - stop) <= 0:
                    raw = mo[j] if side * (mo[j] - stop) < 0 else stop
                    px = raw - side * slip
                    pnl = side * (px - entry) * qty * pv - cost
                    eq += pnl
                    put(T, nt, erow, j, side, entry, px, pnl, 1 if side * (stop - entry) < 0 else 6)
                    nt += 1
                    side = 0
                    peak = max(peak, eq)
                    dd = max(dd, peak - eq)
                    break
                if not np.isnan(goal) and side * ((mh[j] if side > 0 else ml[j]) - goal) > 0:
                    px = mo[j] if side * (mo[j] - goal) > 0 else goal
                    pnl = side * (px - entry) * qty * pv - cost
                    eq += pnl
                    put(T, nt, erow, j, side, entry, px, pnl, 7)
                    nt += 1
                    side = 0
                    peak = max(peak, eq)
                    dd = max(dd, peak - eq)
                    break
                dd = max(dd, peak - (eq + side * (adv - entry) * qty * pv - cost))
                peak = max(peak, eq + side * (mc[j] - entry) * qty * pv - cost)
                if trail > 0:
                    fav = mh[j] if side > 0 else ml[j]
                    if side * (fav - best) > 0:
                        best = fav
                    if side * (best - entry) >= trail_start * u:
                        new = np.round((best - side * trail * u) / tick) * tick
                        if np.isnan(stop) or side * (new - stop) > 0:
                            stop = new
            held += 1
        if i == n - 1:
            break
        # ---- decisions on the completed bar
        sig = 1 if eL[i] else (-1 if eS[i] else 0)
        if side != 0:
            if flat[i] and (sess >= hold or side * (mc[start[i + 1] - 1] - entry) < hold_min * u):
                why = 4
            elif (side > 0 and xL[i]) or (side < 0 and xS[i]):
                why = 0
            elif max_hold > 0 and held >= max_hold:
                why = 2
            elif sig == -side and not flat[i]:
                why = 3
        if sig != 0 and not flat[i] and (side == 0 or (why >= 0 and sig == -side)):
            want, wdist, wqty, wunit, wt = sig, dist[i], size[i], unit[i], tdist[i]
    if side != 0:
        k = len(mc) - 1
        pnl = side * (mc[k] - entry) * qty * pv - cost
        put(T, nt, erow, k, side, entry, mc[k], pnl, 5)
        nt += 1
    return T[:nt], dd


def stats(T, dd):
    p, s = T[:, 5], T[:, 2]
    gp, gl, net = p[p > 0].sum(), -p[p <= 0].sum(), p.sum()
    n = len(p)
    return dict(net_profit=net, profit_factor=gp / gl if gl else np.inf, max_drawdown=dd,
                net_to_dd=net / dd if dd else 0.0, trades=n, win_rate=100 * (p > 0).mean() if n else 0.0,
                avg_trade=net / n if n else 0.0, long_net=p[s > 0].sum(), short_net=p[s < 0].sum(),
                long_trades=int((s > 0).sum()), short_trades=int((s < 0).sum()))


def hours_mask(b, skip):
    """False for bars whose CLOSE time falls in one of the New York windows "HH:MM-HH:MM,..." (no entries there)."""
    ok = np.ones(b.n, bool)
    close = (b.smin + b.tf + b.open) % 1440
    for w in str(skip or "").replace(" ", "").split(","):
        if w:
            lo, hi = (int(x[:-3]) * 60 + int(x[-2:]) for x in w.split("-"))
            ok &= ~((close >= lo) & (close < hi)) if lo < hi else ~((close >= lo) | (close < hi))
    return ok


def dates_mask(mk, b, skip):
    """False for bars that START on a New York date in one of the windows "MM-DD:MM-DD,..." (no entries there)."""
    t = mk.ny.iloc[b.start[:-1]].dt
    md, ok = (t.month * 100 + t.day).to_numpy(), np.ones(b.n, bool)
    for w in str(skip or "").replace(" ", "").split(","):
        if w:
            lo, hi = (int(x[:2]) * 100 + int(x[3:]) for x in w.split(":"))
            ok &= ~((md >= lo) & (md <= hi))
    return ok


def off(v):
    return v is None or v is False or v == 0


def boost_mask(mk, b, p):
    """Bars whose signal is traded with boost_x times the normal size, as (long, short); all on the completed signal bar.
    boost_vol: its volume is at least this x the average of the boost_vol_len bars before it | boost_bb: its close is at least this many
    standard deviations beyond the boost_bb_len average, against the trade | boost_adx_min / boost_adx_max: ADX(14) of the boost_adx_tf
    timeframe (default 60 minutes) at least / at most.
    Several rules: boost_mode all = every one must be true, any = one is enough."""
    L, S = [], []
    with np.errstate(invalid="ignore", divide="ignore"):
        if not off(p.get("boost_vol")):
            v = b.v >= p["boost_vol"] * pd.Series(b.v).rolling(int(p.get("boost_vol_len") or 20)).mean().shift(1).to_numpy()
            L.append(v), S.append(v)
        if not off(p.get("boost_bb")):
            z = b.get("z", int(p.get("boost_bb_len") or 20))
            L.append(z <= -p["boost_bb"]), S.append(z >= p["boost_bb"])
        for key, sign in (("boost_adx_min", 1), ("boost_adx_max", -1)):
            if not off(p.get(key)):
                v = sign * mk.htf(b, int(p.get("boost_adx_tf") or 60), "adx", 14) >= sign * p[key]
                L.append(v), S.append(v)
    if not L:
        raise SystemExit("boost_x needs at least one of boost_vol, boost_bb, boost_adx_min, boost_adx_max")
    f = np.logical_or if p.get("boost_mode") == "any" else np.logical_and
    return f.reduce(L), f.reduce(S)


def run(mk, p, costs, signals):
    """One backtest. signals(mk, p) -> bars, entry long, entry short, exit long, exit short, stop distance (, target distance)."""
    b, eL, eS, xL, xS, dist, *more = signals(mk, p)
    tdist = more[0] if more else np.full(b.n, np.nan)
    ok = mk.ok[b.start[1:] - 1]
    if not off(p.get("skip_dates")):
        ok = ok & dates_mask(mk, b, p["skip_dates"])
    if off(p.get("add_len")):                                 # with a second entry rule each rule applies its own hours
        ok = ok & hours_mask(b, p.get("skip_hours"))
    if not off(p.get("stop_atr")):
        ok &= ~np.isnan(dist)                                 # ATR still warming up: never enter without the stop
    d = str(p.get("direction", "Both"))
    eL = eL & ok & (d != "Short only")
    eS = eS & ok & ~eL & (d != "Long only")
    flat = np.zeros(b.n, bool)
    if not off(p.get("flat_time")):
        f = (int(str(p["flat_time"])[:-3]) * 60 + int(str(p["flat_time"])[-2:]) - mk.open) % 1440
        flat = (b.smin + 2 * b.tf > f)                        # last bar that closes AT or BEFORE flat_time, so the exit fills by then
    pv = costs.get("point_value") or mk.pv
    size = np.full(b.n, float(p.get("qty") or 1))
    if not off(p.get("risk_usd")):                            # equal-risk size: whole contracts per risk_usd of daily range
        day_atr = mk.htf(b, "D", "atr", 14)
        size = np.maximum(1.0, np.round(p["risk_usd"] / (np.where(np.isnan(day_atr), np.inf, day_atr) * pv)))
        ok = ~np.isnan(day_atr)
        eL, eS = eL & ok, eS & ok
    if not off(p.get("boost_x")):                             # bigger size on the strongest signals
        bL, bS = boost_mask(mk, b, p)
        size = np.where((eL & bL) | (eS & bS), np.maximum(1.0, np.round(size * p["boost_x"])), size)
    unit = mk.htf(b, "D", "atr", 14)
    return simulate(b.start, mk.o, mk.h, mk.l, mk.c, eL, eS, xL, xS, flat, dist, int(p.get("max_hold_bars") or 0),
                    size, float(costs.get("commission", 2.5)), pv,
                    float(costs.get("slippage_ticks", 1)) * mk.tick, mk.day, unit, float(p.get("trail_atr") or 0),
                    float(p.get("trail_start_atr") or 0), int(p.get("hold_sessions") or 0), float(p.get("hold_min_atr") or 0),
                    tdist, mk.tick)


# ----------------------------------------------------------------------------- yaml, single run, sweep
def values(v):
    if isinstance(v, dict) and {"from", "to", "step"} <= set(v):
        return [round(float(x), 10) for x in np.arange(v["from"], v["to"] + v["step"] / 2, v["step"])]
    return v if isinstance(v, list) else [v]


def money(x):
    return f"-${-x:,.0f}" if x < 0 else f"${x:,.0f}"


def print_top(df, keys):
    show = keys + STATS[:7]
    for lab, d in (("< 1000 trades", df[df.trades < 1000]), (">= 1000 trades", df[df.trades >= 1000])):
        for by in ("net_profit", "net_to_dd"):
            top = d[d.net_profit > 0].sort_values(by, ascending=False).head(5)
            print(f"\n=== top 5 by {by}, {lab} ===")
            print(top[show].round(2).to_string(index=False) if len(top) else "  none profitable")


def main(signals, name, default_yaml):
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / default_yaml
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    st, costs, bt = cfg["strategy"], cfg.get("costs") or {}, cfg.get("backtest") or {}
    inst = cfg["data"]["instrument"]
    t0 = time.time()
    mk = Market(inst, cfg["data"].get("back_adjust", True), bt.get("start"), bt.get("end"))
    print(f"{name} | {inst} | {mk.ny.iloc[0]} -> {mk.ny.iloc[-1]} New York | loaded in {time.time() - t0:.0f}s")
    grid = {k: values(v) for k, v in st.items()}
    combos = [dict(zip(grid, c)) for c in itertools.product(*grid.values())]
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if len(combos) == 1:
        T, dd = run(mk, combos[0], costs, signals)
        if not len(T):
            raise SystemExit("no trades")
        for k, v in stats(T, dd).items():
            print(f"  {k:15s} {money(v) if k in ('net_profit', 'max_drawdown', 'avg_trade', 'long_net', 'short_net') else round(v, 2)}")
        ny = mk.ny.to_numpy()
        df = pd.DataFrame({"entry_time": ny[T[:, 0].astype(int)], "exit_time": ny[T[:, 1].astype(int)],
                           "side": np.where(T[:, 2] > 0, "Long", "Short"), "entry": T[:, 3], "exit": T[:, 4],
                           "pnl": T[:, 5].round(2), "reason": [REASONS[int(x)] for x in T[:, 6]]})
        yr = df.groupby(df.exit_time.dt.year).pnl
        print("\nby year:\n" + pd.DataFrame({"net": yr.sum().round(0), "trades": yr.size(),
                                            "win_%": yr.apply(lambda x: 100 * (x > 0).mean()).round(1)}).to_string())
        print("\nby exit:\n" + df.groupby("reason").pnl.agg(["size", "sum"]).round(0).to_string())
        out = RESULTS / f"{name}_{inst}_trades_{stamp}.csv"
        df.to_csv(out, index=False)
        print(f"\ntrades -> {out}")
        return

    print(f"sweep: {len(combos):,} combinations")
    workers = cfg.get("workers", "auto")
    workers = max(1, (os.cpu_count() or 4) - 2) if workers == "auto" else int(workers)

    def one(p):
        return {**p, **stats(*run(mk, p, costs, signals))}

    rows = [one(combos[0])]                                   # compiles numba once
    t0 = time.time()
    with ThreadPoolExecutor(workers) as ex:
        for k, r in enumerate(ex.map(one, combos[1:]), 2):
            rows.append(r)
            if k % max(1, len(combos) // 20) == 0:
                print(f"  {k:,}/{len(combos):,}  {time.time() - t0:.0f}s", flush=True)
    df = pd.DataFrame(rows).sort_values("net_profit", ascending=False)
    out = RESULTS / f"{name}_{inst}_sweep_{stamp}.csv"
    df.to_csv(out, index=False)
    print_top(df, [k for k, v in grid.items() if len(v) > 1])
    print(f"\nall rows -> {out}")
