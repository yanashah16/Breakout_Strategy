# EXPERIMENT (1-minute entry, e1m=1) built by backtest/engines_1m/make_lines_po_1m.py from desk/logic/patterns/research/po_backtest.py. Do not edit: change the make script and rebuild.
"""Phase Oscillator 4-leg strategy with confirmed higher-timeframe Supertrend runners - backtest of the Pine
strategy "NQ15min4Contract Deploy V3" (po/po_strategy.pine), on ES / NQ / GC / CL 1-minute futures data.

    python po/po_backtest.py                        # settings from po/po_NQ_params.yaml
    python po/po_backtest.py po/po_ES_params.yaml
    python po/po_backtest.py po/po_NQ_params.yaml --check-lookahead

Any value under `strategy:` written as a list or {from, to, step} -> every combination is tested
(results/po_sweep_<inst>_<time>.csv; prints the top 5 by net profit and the top 5 by net / max drawdown).
One combination -> summary, trade list and trade analysis (results/po_<inst>_<time>_*).

The rules, as in the Pine script:
  * Phase Oscillator: po = EMA(smooth_len) of (close - EMA(ema_len)) / (atr_mult x ATR(atr_len)) x 100
    (0 while the ATR is still na). Signal level: extreme 100 | extended 61.8 | zero 0.
  * Entry: po crosses above +level -> 4 longs (C1-C4, `qty` each), below -level -> 4 shorts; only on bars
    opening inside entry_window (or 09:30-16:00 with full_session) and closing before flat_time (unless
    hold_overnight); only when flat, every Supertrend ready, and not on the bar an exit was booked.
  * C1 exits on the exit rule (opposite level | zero | zone) or at the session flat (bar closing at
    flat_time, or any bar outside RTH and the entry window while in a position) unless hold_overnight.
  * C2 / C3 / C4: once C1 is closed, each exits when the Supertrend(st_factor, st_atr_len) of tf2 / tf3 / tf4
    - the LAST COMPLETED higher-timeframe bar - turns against it, and has a stop at its entry price
    (break-even). runners_overnight false -> they also leave at the session flat.
  * Optional: hard_stop_pct (all legs, % from the entry), trail_pct (C1: activates at +trail_pct %, then
    trails by the same distance), target_pct (C1 take-profit limit, % from the entry), be_pct (once a bar
    has reached +be_pct % from the entry, every open leg's stop goes to the entry from the next bar on).
  * max_hold_hours (box2 addition): every leg still open after this many MARKET hours (chart bars x timeframe)
    is closed at the next bar's open, exit "Max hold" (null = no limit).
TradingView's broker emulator (process_orders_on_close = false, calc_on_order_fills = false):
  * decisions are made at the bar close and market orders fill at the NEXT bar's open (+ slippage);
  * stop orders fill inside the bar on the open -> nearer extreme -> farther extreme -> close path
    (bar_magnifier: true walks the 1-minute bars instead), at the stop or at the open when it gapped through;
  * on a bar where any order filled, the script makes no decision (its fill bookkeeping skips that bar);
  * commission per contract per fill, slippage in ticks on every market and stop fill.
Data: data/<ROOT>_1min.parquet (Databento). session: eth = the full CME day (18:00 -> 17:00 New York), rth = only
09:30-16:00 bars (TradingView's "Regular trading hours"). back_adjust: false = TradingView's default ES1! / NQ1!;
true = rolls back-adjusted (CL: its Databento front-month series jumps to the December contract for weeks), the %
settings (stops, target, trail, break-even) are then taken of the real, unadjusted price.
Bars are aligned to the session start (ETH 18:00, RTH 09:30) like TradingView's.
"""
import ctypes
import itertools
import os
import sys
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from numba import njit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "box"))
sys.path.insert(0, str(HERE.parent / "others"))
sys.path.insert(0, str(HERE.parent))
import filters as FLT                              # noqa: E402  (box2: entry filters + score sizing)
from box2_backtest import SPECS, load_big, implied_vol          # noqa: E402  (futures_1m loader, rolls, back-adjust)
from orb_backtest import hhmm, values             # noqa: E402

RESULTS = HERE.parent / "results"
NY = "America/New_York"
LEVELS = {"extreme": 100.0, "extended": 61.8, "zero": 0.0}
EXITS = {"opposite": 0, "zero": 1, "zone": 2}
REASONS = ["C1 signal exit", "C1 session flat", "Supertrend exit", "Break-even stop", "Hard stop",
           "C1 trailing stop", "Runner session flat", "Open", "C1 target", "Max hold"]
DEFAULTS = {
    "timeframe": 10, "session": "rth",
    "ema_len": 21, "atr_len": 14, "atr_mult": 3.0, "smooth_len": 3, "signal": "extreme",
    "entry_window": "09:30-11:00", "full_session": False, "flat_time": "16:00", "hold_overnight": False,
    "allow_long": True, "allow_short": True, "exit_rule": "opposite",
    "use_vwap": False, "vwap_mult": 2.5, "hard_stop_pct": None, "trail_pct": None,
    "st_atr_len": 10, "st_factor": 3.0, "tf2": 30, "tf3": 60, "tf4": 120, "runners_overnight": True,
    "target_pct": None, "be_pct": None, "max_hold_hours": None,
    "qty": 1,
}
# Settings a SHORT position may use on its own (short_<name>; null = the long / shared value above).
SIDE_KEYS = ["ema_len", "atr_len", "atr_mult", "smooth_len", "signal", "entry_window", "full_session",
             "hold_overnight", "exit_rule", "use_vwap", "vwap_mult", "hard_stop_pct", "trail_pct",
             "st_atr_len", "st_factor", "tf2", "tf3", "tf4", "runners_overnight", "target_pct", "be_pct"]
DEFAULTS.update({f"short_{k}": None for k in SIDE_KEYS})
DEFAULTS.update(FLT.DEFAULTS)     # box2: f_* filters (f_box_min unused here), f_min_score, size_up_score / size_up_mult


def side_params(p, side):
    """The settings one side trades with: the shared values, with short_* on top for shorts."""
    if side > 0:
        return p
    q = dict(p)
    for k in SIDE_KEYS:
        v = p.get(f"short_{k}")
        if v is not None and not (isinstance(v, float) and np.isnan(v)) and v != "null":
            q[k] = v
    return q
STATS = ["net_profit", "profit_factor", "max_drawdown", "net_to_dd", "legs", "win_rate", "entries",
         "gross_profit", "gross_loss", "open_pnl"]


# ----------------------------------------------------------------------------- Pine indicators (na-aware)
@njit(cache=True)
def pine_ma(src, n, alpha):
    """Pine's ta.ema / ta.rma: seeded with the SMA of the last n values whenever the previous value is na."""
    out = np.full(len(src), np.nan)
    for i in range(len(src)):
        prev = out[i - 1] if i > 0 else np.nan
        if np.isnan(prev):
            if i >= n - 1:
                s = 0.0
                ok = True
                for k in range(i - n + 1, i + 1):
                    if np.isnan(src[k]):
                        ok = False
                        break
                    s += src[k]
                if ok:
                    out[i] = s / n
        else:
            out[i] = alpha * src[i] + (1 - alpha) * prev
    return out


@njit(cache=True)
def true_range(h, l, c):
    tr = np.empty(len(c))
    for i in range(len(c)):
        tr[i] = h[i] - l[i] if i == 0 else max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    return tr


def ema(x, n):
    return pine_ma(np.asarray(x, float), int(n), 2.0 / (n + 1))


def atr(h, l, c, n):
    return pine_ma(true_range(h, l, c), int(n), 1.0 / n)


@njit(cache=True)
def supertrend_dir(h, l, c, at, factor):
    """ta.supertrend direction (-1 bullish, +1 bearish), TradingView's reference implementation."""
    n = len(c)
    d = np.empty(n)
    up_prev = lo_prev = st_prev = np.nan
    for i in range(n):
        src = (h[i] + l[i]) / 2
        ub = src + factor * at[i]
        lb = src - factor * at[i]
        pl = 0.0 if np.isnan(lo_prev) else lo_prev
        pu = 0.0 if np.isnan(up_prev) else up_prev
        cp = c[i - 1] if i > 0 else np.nan
        if not (lb > pl or cp < pl):
            lb = pl
        if not (ub < pu or cp > pu):
            ub = pu
        if i == 0 or np.isnan(at[i - 1]):
            di = 1.0
        elif st_prev == pu:
            di = -1.0 if c[i] > ub else 1.0
        else:
            di = 1.0 if c[i] < lb else -1.0
        st = lb if di == -1.0 else ub
        d[i] = di
        lo_prev, up_prev, st_prev = lb, ub, st
    return d


# ----------------------------------------------------------------------------- bars
def load_minutes(inst, adjust, session):
    m1 = load_big(inst, adjust)
    # back-adjustment of every row (adjusted - real price): % settings are taken of the REAL price
    m1["adj"] = (m1.close - load_big(inst, False).close) if adjust else 0.0
    tny = m1.t.dt.tz_convert(NY)
    mod = (tny.dt.hour * 60 + tny.dt.minute).to_numpy(np.int64)
    if session == "rth":
        keep = (mod >= 570) & (mod < 960) & (tny.dt.weekday < 5).to_numpy()
        m1, tny, mod = m1[keep].reset_index(drop=True), tny[keep].reset_index(drop=True), mod[keep]
        day = (tny.dt.tz_localize(None).dt.normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = mod - 570, 570
    elif session == "eth":
        day = (tny.dt.tz_localize(None) + pd.Timedelta(hours=6)).dt.normalize()
        day = (day - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = (mod - 1080) % 1440, 1080
    else:
        raise SystemExit(f"session must be eth | rth, not {session!r}")
    return m1, np.asarray(day, np.int64), minsess, s0


def bars_of(m1, day, minsess, tf, s0):
    """tf-minute bars aligned to the session start: arrays + the 1-minute rows of each bar."""
    key = day * 1440 + (minsess // tf) * tf
    starts = np.flatnonzero(np.r_[True, key[1:] != key[:-1]])
    bstart = np.r_[starts, len(key)].astype(np.int64)
    o = m1.open.to_numpy()[starts]
    h = np.maximum.reduceat(m1.high.to_numpy(), starts)
    l = np.minimum.reduceat(m1.low.to_numpy(), starts)
    c = m1.close.to_numpy()[bstart[1:] - 1]
    adj = m1.adj.to_numpy(float)[bstart[1:] - 1]
    v = np.add.reduceat(m1.volume.to_numpy(float), starts)
    open_min = (s0 + (minsess[starts] // tf) * tf) % 1440          # bar open, New York minute of day
    return dict(key=key[starts], bstart=bstart, o=o, h=h, l=l, c=c, adj=adj, v=v, open_min=open_min,
                day=day[starts])


class Data:
    """Chart bars of one (instrument, session, timeframe) + cached indicators."""

    def __init__(self, m1, day, minsess, s0, tf, session):
        self.m1, self.day1, self.minsess1, self.s0, self.tf, self.session = m1, day, minsess, s0, tf, session
        b = bars_of(m1, day, minsess, tf, s0)
        self.__dict__.update(b)
        self.n = len(self.o)
        # bar open time (New York) for the trade list
        start = s0 if session == "rth" else s0 - 1440            # session start vs its day (ETH: day before 18:00)
        sess_min = (self.minsess1[self.bstart[:-1]] // tf) * tf
        self.time = pd.to_datetime(self.day, unit="D") + pd.to_timedelta(start + sess_min, unit="m")
        self.close_min = (self.open_min + tf) % 1440
        self.cache = {}
        self.sides = OrderedDict()                                # side_arrays results, last 64 used

    def get(self, key, fn):
        if key not in self.cache:
            self.cache[key] = fn()
        return self.cache[key]

    def po(self, e, a, m, s):
        def f():
            pivot = ema(self.c, e)
            at = atr(self.h, self.l, self.c, a)
            with np.errstate(invalid="ignore", divide="ignore"):
                raw = np.where(at > 0, (self.c - pivot) / (m * at) * 100.0, 0.0)   # na ATR -> 0 (Pine)
            raw = np.where(np.isnan(at), 0.0, raw)
            return ema(raw, s), at
        return self.get(("po", e, a, m, s), f)

    def st_dir(self, tf_h, n_atr, factor):
        """Per chart bar: direction of the last COMPLETED tf_h bar (Pine: request.security(..., f()[1],
        lookahead_on)) - the higher-timeframe bar before the one this chart bar is in."""
        def f():
            if tf_h % self.tf:
                raise SystemExit(f"runner timeframe {tf_h} must be a multiple of the chart timeframe {self.tf}")
            hb = bars_of(self.m1, self.day1, self.minsess1, tf_h, self.s0)
            d = supertrend_dir(hb["h"], hb["l"], hb["c"], atr(hb["h"], hb["l"], hb["c"], n_atr), factor)
            mine = self.day * 1440 + (self._minsess_bars() // tf_h) * tf_h
            k = np.searchsorted(hb["key"], mine)                       # the tf_h bar this chart bar is in
            out = np.where(k >= 1, d[np.maximum(k - 1, 0)], np.nan)    # ... and the completed one before it
            return out
        return self.get(("st", tf_h, n_atr, factor), f)

    def _minsess_bars(self):
        return self.minsess1[self.bstart[:-1]] // self.tf * self.tf

    def vwap(self):
        def f():
            hlc3 = (self.h + self.l + self.c) / 3
            s = pd.DataFrame({"d": self.day, "pv": hlc3 * self.v, "v": self.v})
            g = s.groupby("d")
            with np.errstate(invalid="ignore", divide="ignore"):
                return (g.pv.cumsum() / g.v.cumsum()).to_numpy()
        return self.get(("vwap",), f)


def window(spec):
    a, b = (hhmm(x) for x in str(spec).split("-"))
    return a, b


def in_range(m, a, b):
    return (m >= a) & (m < b) if a < b else (m >= a) | (m < b)


# ----------------------------------------------------------------------------- simulation
@njit(cache=True)
def pct_px(x, a, s, p):
    """Price x moved by p % in direction s; the % is of the real price x - a (a = back-adjustment, 0 = none)."""
    if a == 0.0:
        return x * (1 + s * p / 100)
    return x + s * (x - a) * p / 100


@njit(cache=True)
def simulate(o, h, l, c, adj, bstart, mo, mh, ml, mc, magnifier,
             enter_l, enter_s, exit_l, exit_s, flat_now, in_rth, in_win, ready, d2, d3, d4,
             hold_on, run_on, hard, trail, tgt, bep, QM, maxbars, qty, comm, pv, tk, slip, rec,
             e1m=0, IML=None, IMS=None, IQL=None, IQS=None):
    """One run. in_win / ready / d2-d4 are (2, n) and hold_on / run_on / hard / trail (2,): row 0 = the long
    settings, row 1 = the short settings (each side trades with its own). Returns stats (STATS order) and,
    when rec, one row per leg: entry bar, exit bar, side, leg, entry, exit, pnl, reason."""
    n = len(o)
    T = np.empty((4 * n + 8 if rec else 1, 9))           # 8 = fill 1-minute row (EXPERIMENT)
    nt = 0
    sp = slip * tk
    open_ = np.zeros(4, np.bool_)
    ep = np.zeros(4)
    ebar = np.zeros(4, np.int64)
    stop = np.full(4, np.nan)
    side = 0
    pend_entry = 0                 # side of the batch to open at the next open
    pend_q = 1.0                   # box2: size multiplier of that batch (score sizing)
    qcur = qty                     # contracts per leg of the open batch
    pend_close = np.zeros(4, np.bool_)
    pend_reason = np.zeros(4, np.int64)
    core_closed = False
    last_exit = -1
    emin = 0                       # fill 1-minute row of the open batch
    tr_act = np.nan                # C1 trailing: activation price, offset (points), active, best price
    tr_off = 0.0
    tr_on = False
    tr_best = 0.0
    tg = np.nan                    # C1 take-profit limit price
    be_on = False                  # break-even armed (be_pct reached at a bar close)
    realized = 0.0
    peak = 0.0
    max_dd = 0.0
    gp = 0.0
    gl = 0.0
    wins = 0
    legs = 0
    entries = 0
    for i in range(n):
        fills = 0
        closed_c1 = False
        any_closed = False
        # ---- market orders placed at the last close fill at this open
        if pend_entry != 0:
            side = pend_entry
            qcur = qty * pend_q
            si = 0 if side > 0 else 1
            for k in range(4):
                open_[k] = True
                ep[k] = o[i] + side * sp
                ebar[k] = i
                stop[k] = np.nan
                if not np.isnan(hard[si]):                               # seed stops from the signal close
                    stop[k] = pct_px(c[i - 1], adj[i - 1], -side, hard[si])
            tr_act = np.nan
            be_on = False
            tg = pct_px(c[i - 1], adj[i - 1], side, tgt[si]) if not np.isnan(tgt[si]) else np.nan
            if not np.isnan(trail[si]):
                tr_act = pct_px(c[i - 1], adj[i - 1], side, trail[si])
                tr_off = max(1.0, np.floor((c[i - 1] - adj[i - 1]) * trail[si] / 100 / tk + 0.5)) * tk
                tr_on = False
            pend_entry = 0
            fills += 4
            entries += 1
            emin = bstart[i]
        for k in range(4):
            if pend_close[k] and open_[k]:
                px = o[i] - side * sp
                pnl = side * (px - ep[k]) * qcur * pv - 2 * qcur * comm
                realized += pnl
                legs += 1
                if pnl > 0:
                    gp += pnl
                    wins += 1
                else:
                    gl -= pnl
                if rec:
                    T[nt, 0], T[nt, 1], T[nt, 2], T[nt, 3] = ebar[k], i, side, k
                    T[nt, 4], T[nt, 5], T[nt, 6], T[nt, 7] = ep[k], px, pnl, pend_reason[k]
                    T[nt, 8] = emin
                    nt += 1
                open_[k] = False
                fills += 1
                any_closed = True
                if k == 0:
                    closed_c1 = True
            pend_close[k] = False
        # ---- 1m entry (EXPERIMENT): flat at the open with nothing filling -> the first signal minute of this bar
        jfrom = bstart[i]
        e1m_now = False
        if e1m == 1 and side == 0 and fills == 0 and not (open_[0] or open_[1] or open_[2] or open_[3]) \
                and last_exit < i and i < n - 1:
            mL = IML[i]
            mS = IMS[i]
            m = -1
            sd1 = 0
            if mL >= 0 and (mS < 0 or mL <= mS):
                m = mL
                sd1 = 1
            elif mS >= 0:
                m = mS
                sd1 = -1
            if m >= 0:
                side = sd1
                qcur = qty * (IQL[i] if sd1 > 0 else IQS[i])
                si = 0 if side > 0 else 1
                for k in range(4):
                    open_[k] = True
                    ep[k] = mo[m + 1] + side * sp                     # market order: the next minute's open
                    ebar[k] = i
                    stop[k] = np.nan
                    if not np.isnan(hard[si]):                       # seeded from the signal minute's close
                        stop[k] = pct_px(mc[m], adj[i], -side, hard[si])
                tr_act = np.nan
                be_on = False
                tg = pct_px(mc[m], adj[i], side, tgt[si]) if not np.isnan(tgt[si]) else np.nan
                if not np.isnan(trail[si]):
                    tr_act = pct_px(mc[m], adj[i], side, trail[si])
                    tr_off = max(1.0, np.floor((mc[m] - adj[i]) * trail[si] / 100 / tk + 0.5)) * tk
                    tr_on = False
                core_closed = False
                fills += 4
                entries += 1
                emin = m + 1
                jfrom = m + 1
                e1m_now = True
        # ---- stop orders inside the bar (chart OHLC path, or the 1-minute bars)
        if side != 0 and (open_[0] or open_[1] or open_[2] or open_[3]):
            j0, j1 = (jfrom, bstart[i + 1]) if magnifier else (0, 1)
            for j in range(j0, j1):
                bo, bh, bl = (mo[j], mh[j], ml[j]) if magnifier else (o[i], h[i], l[i])
                hi_first = bh - bo <= bo - bl
                pts = np.empty(3)
                pts[0] = bo
                pts[1] = bh if hi_first else bl
                pts[2] = bl if hi_first else bh
                for s in range(3):
                    # segment s: the open itself (s = 0, a gap through a stop fills at the open), then
                    # open -> nearer extreme, nearer -> farther extreme. Stops are checked with the trail
                    # as it stood BEFORE the segment; the segment's new best moves it afterwards.
                    a = pts[s]
                    lo = min(pts[max(s - 1, 0)], a)
                    hi = max(pts[max(s - 1, 0)], a)
                    for k in range(4):
                        if not open_[k]:
                            continue
                        st = stop[k]
                        why = 4 if (k == 0 or not core_closed) else 3
                        if k == 0 and tr_on:
                            tsx = tr_best - side * tr_off
                            if np.isnan(st) or side * (tsx - st) > 0:
                                st = tsx
                                why = 5
                        if np.isnan(st):
                            continue
                        adv = lo if side > 0 else hi
                        if side * (adv - st) <= 0:
                            px = (bo if (s == 0 and side * (bo - st) <= 0) else st) - side * sp
                            pnl = side * (px - ep[k]) * qcur * pv - 2 * qcur * comm
                            realized += pnl
                            legs += 1
                            if pnl > 0:
                                gp += pnl
                                wins += 1
                            else:
                                gl -= pnl
                            if rec:
                                T[nt, 0], T[nt, 1], T[nt, 2], T[nt, 3] = ebar[k], i, side, k
                                T[nt, 4], T[nt, 5], T[nt, 6], T[nt, 7] = ep[k], px, pnl, why
                                T[nt, 8] = emin
                                nt += 1
                            open_[k] = False
                            fills += 1
                            any_closed = True
                            if k == 0:
                                closed_c1 = True
                    # C1 take-profit limit: fills at the limit, or at the open when it gapped through
                    if open_[0] and not np.isnan(tg):
                        fav = hi if side > 0 else lo
                        if side * (fav - tg) >= 0:
                            px = bo if (s == 0 and side * (bo - tg) >= 0) else tg
                            pnl = side * (px - ep[0]) * qcur * pv - 2 * qcur * comm
                            realized += pnl
                            legs += 1
                            if pnl > 0:
                                gp += pnl
                                wins += 1
                            else:
                                gl -= pnl
                            if rec:
                                T[nt, 0], T[nt, 1], T[nt, 2], T[nt, 3] = ebar[0], i, side, 0
                                T[nt, 4], T[nt, 5], T[nt, 6], T[nt, 7] = ep[0], px, pnl, 8
                                T[nt, 8] = emin
                                nt += 1
                            open_[0] = False
                            fills += 1
                            any_closed = True
                            closed_c1 = True
                    # trailing stop of C1: activation and new best on this segment
                    if open_[0] and not np.isnan(tr_act):
                        fav = hi if side > 0 else lo
                        if not tr_on and side * (fav - tr_act) >= 0:
                            tr_on = True
                            tr_best = fav
                        if tr_on:
                            tr_best = max(tr_best, fav) if side > 0 else min(tr_best, fav)
        wl = l[i]
        wh = h[i]
        if e1m_now:                                    # held from the fill minute on
            wl = np.min(ml[jfrom:bstart[i + 1]])
            wh = np.max(mh[jfrom:bstart[i + 1]])
        # ---- equity: worst point of the bar with what is still open, then the close
        open_pnl_worst = 0.0
        open_pnl_close = 0.0
        npos = 0
        for k in range(4):
            if open_[k]:
                npos += 1
                worst = wl if side > 0 else wh
                open_pnl_worst += side * (worst - ep[k]) * qcur * pv
                open_pnl_close += side * (c[i] - ep[k]) * qcur * pv
        eq_w = realized + open_pnl_worst
        if peak - eq_w > max_dd:
            max_dd = peak - eq_w
        eq_c = realized + open_pnl_close
        if eq_c > peak:
            peak = eq_c
        if npos == 0:
            side_now = 0
        else:
            side_now = side
        # ---- the script at the bar close
        if closed_c1:
            core_closed = True
        if any_closed:
            last_exit = i
        if npos == 0:
            side = 0
        # protective stops from the real fills (re-issued every bar)
        si = 0 if side >= 0 else 1
        if side != 0 and not be_on and not np.isnan(bep[si]):
            fav = h[i] if side > 0 else l[i]
            if side * (fav - pct_px(ep[0], adj[i], side, bep[si])) >= 0:
                be_on = True
        if open_[0] and not np.isnan(tgt[si]):
            tg = pct_px(ep[0], adj[i], side, tgt[si])
        for k in range(4):
            if open_[k]:
                hs = pct_px(ep[k], adj[i], -side, hard[si]) if not np.isnan(hard[si]) else np.nan
                if be_on:
                    hs = ep[k] if np.isnan(hs) else (max(ep[k], hs) if side > 0 else min(ep[k], hs))
                if k == 0:
                    stop[0] = hs
                    if not np.isnan(trail[si]):
                        tr_act = pct_px(ep[0], adj[i], side, trail[si])
                        tr_off = max(1.0, np.floor((ep[0] - adj[i]) * trail[si] / 100 / tk + 0.5)) * tk
                else:
                    if core_closed:
                        stop[k] = ep[k] if np.isnan(hs) else (max(ep[k], hs) if side > 0 else min(ep[k], hs))
                    else:
                        stop[k] = hs
        if fills > 0:
            continue                                   # the script skips decisions on a fill bar
        pos = side_now
        ps = 0 if pos >= 0 else 1
        flat_due = flat_now[i] or (pos != 0 and not in_rth[i] and not in_win[ps, i])
        if open_[0]:
            if (pos > 0 and exit_l[i]) or (pos < 0 and exit_s[i]):
                pend_close[0], pend_reason[0] = True, 0
            elif not hold_on[ps] and flat_due:
                pend_close[0], pend_reason[0] = True, 1
        if pos != 0:
            for k in range(1, 4):
                d = d2[ps, i] if k == 1 else (d3[ps, i] if k == 2 else d4[ps, i])
                adverse = (not np.isnan(d)) and (d > 0 if pos > 0 else d < 0)
                if open_[k]:
                    if not run_on[ps] and flat_due:
                        pend_close[k], pend_reason[k] = True, 6
                    elif core_closed and adverse:
                        pend_close[k], pend_reason[k] = True, 2
            if not np.isnan(maxbars):                  # box2 addition: max_hold_hours -> every open leg out
                for k in range(4):
                    if open_[k] and not pend_close[k] and i - ebar[k] + 1 >= maxbars:
                        pend_close[k], pend_reason[k] = True, 9
        go_l = enter_l[i] and ready[0, i]
        go_s = enter_s[i] and ready[1, i]
        if pos == 0 and npos == 0 and last_exit < i and (go_l or go_s) and i < n - 1:
            core_closed = False
            pend_entry = 1 if go_l else -1
            pend_q = QM[0, i] if go_l else QM[1, i]
    open_pnl = 0.0
    for k in range(4):
        if open_[k]:
            v = side * (c[n - 1] - ep[k]) * qcur * pv
            open_pnl += v
            if rec:
                T[nt, 0], T[nt, 1], T[nt, 2], T[nt, 3] = ebar[k], n - 1, side, k
                T[nt, 4], T[nt, 5], T[nt, 6], T[nt, 7] = ep[k], c[n - 1], v, 7
                T[nt, 8] = emin
                nt += 1
    st = np.empty(10)
    st[0], st[1], st[2] = realized, gp / gl if gl > 0 else np.inf, max_dd
    st[3] = realized / max_dd if max_dd > 0 else np.inf
    st[4], st[5], st[6] = legs, wins / legs * 100 if legs else 0.0, entries
    st[7], st[8], st[9] = gp, gl, open_pnl
    return st, T[:nt]


# ----------------------------------------------------------------------------- one setting -> arrays
def side_arrays(D, p, cfg, side):
    """Entry / C1-exit signals and gates of ONE side (its own oscillator, window, runners); cached, so a
    sweep that only changes the other side's settings does not rebuild this side."""
    bt = cfg.get("backtest") or {}
    key = (side, p["allow_long" if side > 0 else "allow_short"], p["flat_time"], str(bt.get("start")),
           str(bt.get("end")), *(str(p[k]) for k in SIDE_KEYS), *(str(p.get(k)) for k in FLT.KEYS))
    if key in D.sides:
        D.sides.move_to_end(key)
        return D.sides[key]
    out = _side_arrays(D, p, cfg, side)
    D.sides[key] = out
    if len(D.sides) > 64:
        D.sides.popitem(last=False)
    return out


def _side_arrays(D, p, cfg, side):
    po, at = D.po(int(p["ema_len"]), int(p["atr_len"]), float(p["atr_mult"]), int(p["smooth_len"]))
    if p["signal"] not in LEVELS:
        raise SystemExit(f"signal must be one of {list(LEVELS)}")
    if p["exit_rule"] not in EXITS:
        raise SystemExit(f"exit_rule must be one of {list(EXITS)}")
    up = LEVELS[p["signal"]]
    lo = -up
    prev = np.r_[np.nan, po[:-1]]

    def xover(lv):
        return (po > lv) & (prev <= lv)

    def xunder(lv):
        return (po < lv) & (prev >= lv)

    rule = p["exit_rule"]
    if side > 0:
        signal = xover(up)
        exit_ = xunder(0.0) if rule == "zero" else xunder(up) if rule == "zone" else xunder(lo)
    else:
        signal = xunder(lo)
        exit_ = xover(0.0) if rule == "zero" else xover(lo) if rule == "zone" else xover(up)
    a, b = window(p["entry_window"])
    in_win = in_range(D.open_min, a, b)
    in_rth = in_range(D.open_min, 570, 960)
    fm = hhmm(p["flat_time"])
    cm = D.close_min
    entry_time = (in_rth if p["full_session"] else in_win) & (bool(p["hold_overnight"]) | (cm < fm))
    bt = cfg.get("backtest") or {}

    def dates():
        tt = D.time
        ok = np.ones(D.n, bool)
        if bt.get("start"):
            ok &= np.asarray(tt >= pd.Timestamp(bt["start"]))
        if bt.get("end"):
            ok &= np.asarray(tt < pd.Timestamp(bt["end"]) + pd.Timedelta(days=1))
        return ok
    in_dates = D.get(("dates", str(bt.get("start")), str(bt.get("end"))), dates)
    vwap_ok = np.ones(D.n, bool)
    if p["use_vwap"]:
        with np.errstate(invalid="ignore"):
            vwap_ok = ~(np.abs(D.c - D.vwap()) > float(p["vwap_mult"]) * at)
    allowed = bool(p["allow_long"]) if side > 0 else bool(p["allow_short"])
    enter = entry_time & in_dates & vwap_ok & allowed & signal
    # box2: f_* entry conditions (score) and score-based size
    F = D.get(("feat",), lambda: FLT.features(D.o, D.h, D.l, D.c, D.v, D.day, D.tf,
                                              implied_vol(pd.DatetimeIndex(D.time).tz_localize("America/New_York"),
                                                          cfg["data"]["instrument"], 252)[0]))
    sc, m = FLT.score_side(F, p, side)
    if m:
        enter = enter & (sc >= (m if FLT.off(p.get("f_min_score")) else float(p["f_min_score"])))
    qm = np.ones(D.n)
    if not FLT.off(p.get("size_up_score")):
        qm = np.where(sc >= float(p["size_up_score"]), float(p["size_up_mult"]), 1.0)
    d2, d3, d4 = (D.st_dir(int(p[k]), int(p["st_atr_len"]), float(p["st_factor"])) for k in ("tf2", "tf3", "tf4"))
    ready = ~np.isnan(d2) & ~np.isnan(d3) & ~np.isnan(d4)
    num = lambda k: np.nan if p[k] in (None, "null", "off") or float(p[k]) == 0 else float(p[k])   # 0 = off
    return dict(qm=qm, enter=enter, exit=exit_, in_win=in_win, in_rth=in_rth, ready=ready, d2=d2, d3=d3, d4=d4,
                hold=bool(p["hold_overnight"]), run=bool(p["runners_overnight"]),
                hard=num("hard_stop_pct"), trail=num("trail_pct"), tgt=num("target_pct"), be=num("be_pct"))


def prepare(D, p, cfg):
    """Signal / gate arrays of setting p on chart data D: the long side's and the short side's."""
    L, S = side_arrays(D, side_params(p, 1), cfg, 1), side_arrays(D, side_params(p, -1), cfg, -1)
    fm = hhmm(p["flat_time"])
    cm = D.close_min
    pcm = np.r_[-1, cm[:-1]]
    flat_now = (cm >= fm) & (pcm < fm)
    two = lambda k: np.stack([L[k], S[k]])
    return (L["enter"], S["enter"], L["exit"], S["exit"], flat_now, L["in_rth"], two("in_win"), two("ready"),
            two("d2"), two("d3"), two("d4"), np.array([L["hold"], S["hold"]]), np.array([L["run"], S["run"]]),
            np.array([L["hard"], S["hard"]], float), np.array([L["trail"], S["trail"]], float),
            np.array([L["tgt"], S["tgt"]], float), np.array([L["be"], S["be"]], float), two("qm"))


def run(D, p, cfg, rec, magnifier):
    cost = cfg["costs"]
    mo, mh, ml, mc = D.get(("m1",), lambda: tuple(D.m1[k].to_numpy() for k in ("open", "high", "low", "close")))
    args = prepare(D, p, cfg)
    mh_ = p.get("max_hold_hours")
    maxbars = np.nan if mh_ in (None, "null", "off") or float(mh_) == 0 else float(mh_) * 60.0 / float(p["timeframe"])
    if p.get("e1m"):
        if not magnifier:
            raise SystemExit("e1m needs the bar magnifier")
        I1 = intrabar(D, p, cfg)
    else:
        z = np.full(D.n, -1, np.int64)
        I1 = (z, z, np.ones(D.n), np.ones(D.n))
    return simulate(D.o, D.h, D.l, D.c, D.adj, D.bstart, mo, mh, ml, mc, magnifier, *args, maxbars,
                    float(p["qty"]), float(cost["commission"]), float(cost["point_value"]),
                    float(cost["tick"]), float(cost["slippage_ticks"]), rec, int(bool(p.get("e1m"))), *I1)


# ----------------------------------------------------------------------------- 1-minute entry (EXPERIMENT)
@njit(cache=True)
def partial_bars(bstart, mh, ml, mv):
    """per 1-minute row: high / low / volume of its chart bar so far (incl. this minute), bar index, last-minute flag"""
    nm = len(mh)
    ph = np.empty(nm)
    pl = np.empty(nm)
    pv = np.empty(nm)
    bi = np.empty(nm, np.int64)
    last = np.zeros(nm, np.bool_)
    for i in range(len(bstart) - 1):
        hh = -np.inf
        ll = np.inf
        vv = 0.0
        for j in range(bstart[i], bstart[i + 1]):
            hh = max(hh, mh[j])
            ll = min(ll, ml[j])
            vv += mv[j]
            ph[j] = hh
            pl[j] = ll
            pv[j] = vv
            bi[j] = i
        last[bstart[i + 1] - 1] = True
    return ph, pl, pv, bi, last


def _wilder_step(prev, x, n):
    return prev + (x - prev) / n


def feature_state(D, iv):
    """FLT.features() of the chart bars + the recursive states the partial-bar version continues from"""
    o, h, l, c, v, sess, tf = D.o, D.h, D.l, D.c, D.v, D.day, D.tf
    pc = np.r_[c[0], c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    a14, a150 = FLT._wilder(tr, 14), FLT._wilder(tr, 150)
    up, dn = h - np.r_[h[0], h[:-1]], np.r_[l[0], l[:-1]] - l
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    sp, sm = FLT._wilder(pdm, 14), FLT._wilder(mdm, 14)
    with np.errstate(invalid="ignore", divide="ignore"):
        pdi, mdi = 100 * sp / a14, 100 * sm / a14
        adx = FLT._wilder(np.nan_to_num(100 * np.abs(pdi - mdi) / (pdi + mdi)), 14)
    e50 = pd.Series(c).ewm(span=50, adjust=False).mean().to_numpy()
    e200 = pd.Series(c).ewm(span=200, adjust=False).mean().to_numpy()
    g = pd.DataFrame({"s": sess, "pv": (h + l + c) / 3 * v, "v": v, "h": h, "l": l})
    gs = g.groupby("s")
    day = gs.agg(hi=("h", "max"), lo=("l", "min"))
    adr = (day.hi - day.lo).rolling(20).mean().shift(1)
    return dict(a14=a14, a150=a150, sp=sp, sm=sm, adx=adx, e50=e50, e200=e200, cpv=gs.pv.cumsum().to_numpy(),
                cv=gs.v.cumsum().to_numpy(), chi=gs.h.cummax().to_numpy(), clo=gs.l.cummin().to_numpy(),
                adr_bar=adr.reindex(sess).to_numpy(), iv=np.full(len(c), np.nan) if iv is None else np.asarray(iv, float),
                k1=max(1, round(60 / tf)), k4=max(1, round(240 / tf)))


def partial_features(D, S, j, b, pc_, ph, pl, pvol):
    """FLT.features() for partial bars: minute rows j (bar b, close pc_, high / low / volume so far ph / pl / pvol)"""
    o, h, l, c = D.o, D.h, D.l, D.c
    b1 = b - 1
    cprev = c[b1]
    tr = np.maximum(ph - pl, np.maximum(np.abs(ph - cprev), np.abs(pl - cprev)))
    a14 = _wilder_step(S["a14"][b1], tr, 14)
    a150 = _wilder_step(S["a150"][b1], tr, 150)
    up, dn = ph - h[b1], l[b1] - pl
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    sp = _wilder_step(S["sp"][b1], pdm, 14)
    sm = _wilder_step(S["sm"][b1], mdm, 14)
    same = D.day[b] == D.day[b1]
    with np.errstate(invalid="ignore", divide="ignore"):
        pdi, mdi = 100 * sp / a14, 100 * sm / a14
        adx = _wilder_step(S["adx"][b1], np.nan_to_num(100 * np.abs(pdi - mdi) / (pdi + mdi)), 14)
        e50 = S["e50"][b1] + (pc_ - S["e50"][b1]) * (2 / 51)
        e200 = S["e200"][b1] + (pc_ - S["e200"][b1]) * (2 / 201)
        e50k = np.where(b >= S["k1"], S["e50"][np.maximum(b - S["k1"], 0)], np.nan)
        e200k = np.where(b >= S["k4"], S["e200"][np.maximum(b - S["k4"], 0)], np.nan)
        cpv = np.where(same, S["cpv"][b1], 0.0) + (ph + pl + pc_) / 3 * pvol
        cv = np.where(same, S["cv"][b1], 0.0) + pvol
        vwap = cpv / cv
        hi = np.where(same, np.maximum(S["chi"][b1], ph), ph)
        lo = np.where(same, np.minimum(S["clo"][b1], pl), pl)
        F = {"day_used": (hi - lo) / S["adr_bar"][b], "vwap": (pc_ - vwap) / a14, "e50s": (e50 - e50k) / a14,
             "e200s": (e200 - e200k) / a14, "e50d": (pc_ - e50) / a14, "adx": adx, "body": (pc_ - o[b]) / a14,
             "rng": (ph - pl) / a14, "sq": a14 / a150, "vr": np.full(len(j), np.nan), "iv": S["iv"][b], "atr14": a14}
    return F


def intrabar(D, p, cfg, check=False):
    """per chart bar: first 1-minute row (not the bar's last) where each side's entry fires, + its size multiplier.
    check=True: also returns the max difference between the partial values at each bar's LAST minute and the bar's
    own oscillator / features (must be ~0)."""
    x = float(p.get("e1m_x") or 0)
    mo, mh, ml, mc = D.get(("m1",), lambda: tuple(D.m1[k].to_numpy() for k in ("open", "high", "low", "close")))
    ph, pl, pvol, bi, last = D.get(("partial",), lambda: partial_bars(D.bstart, mh, ml, D.m1.volume.to_numpy(float)))
    j = np.flatnonzero(bi >= 1)
    b = bi[j]
    pc_, ph, pl, pvol = mc[j], ph[j], pl[j], pvol[j]
    bt = cfg.get("backtest") or {}
    ivv = implied_vol(pd.DatetimeIndex(D.time).tz_localize("America/New_York"), cfg["data"]["instrument"], 252)[0]
    S = D.get(("fstate",), lambda: feature_state(D, ivv))
    Fp = partial_features(D, S, j, b, pc_, ph, pl, pvol)
    diffs = {}
    if check:
        Ff = D.get(("feat",), lambda: FLT.features(D.o, D.h, D.l, D.c, D.v, D.day, D.tf, ivv))
        lj = last[j]
        for k in Fp:
            if k == "vr":
                continue
            a_, b_ = Fp[k][lj], Ff[k][b[lj]]
            ok_ = ~np.isnan(a_) & ~np.isnan(b_) & np.isfinite(a_) & np.isfinite(b_)
            diffs[k] = (float(np.max(np.abs(a_[ok_] - b_[ok_]) / np.maximum(1, np.abs(b_[ok_])))) if ok_.any() else 0.0,
                        int((np.isnan(a_) != np.isnan(b_)).sum()))
    out = []
    for side in (1, -1):
        q = side_params(p, side)
        if q["use_vwap"]:
            raise SystemExit("e1m: use_vwap not supported")
        if not FLT.off(q.get("f_vol_max")):
            raise SystemExit("e1m: f_vol_max not supported")
        e, a, m, s = int(q["ema_len"]), int(q["atr_len"]), float(q["atr_mult"]), int(q["smooth_len"])
        po, at = D.po(e, a, m, s)
        pivot = D.get(("pivot", e), lambda: ema(D.c, e))
        b1 = b - 1
        ae, aa, as_ = 2.0 / (e + 1), 1.0 / a, 2.0 / (s + 1)
        cprev = D.c[b1]
        trp = np.maximum(ph - pl, np.maximum(np.abs(ph - cprev), np.abs(pl - cprev)))
        atp = at[b1] + aa * (trp - at[b1])
        emp = pivot[b1] + ae * (pc_ - pivot[b1])
        with np.errstate(invalid="ignore", divide="ignore"):
            raw = np.where(atp > 0, (pc_ - emp) / (m * atp) * 100.0, 0.0)
        pop = po[b1] + as_ * (raw - po[b1])                  # nan while any state is still na (warm-up)
        if check:
            lj = last[j]
            ok_ = ~np.isnan(pop[lj]) & ~np.isnan(po[b[lj]])
            diffs[f"po{side}"] = (float(np.max(np.abs(pop[lj][ok_] - po[b[lj]][ok_]))), int((np.isnan(pop[lj]) != np.isnan(po[b[lj]])).sum()))
        up = LEVELS[q["signal"]]
        marg = as_ * 100.0 * x / m                           # x ATR in price past the level
        prev = po[b1]
        with np.errstate(invalid="ignore"):
            sig = (pop > up + marg) & (prev <= up) if side > 0 else (pop < -up - marg) & (prev >= -up)
        a_, b_ = window(q["entry_window"])
        in_win = in_range(D.open_min, a_, b_)
        in_rth = in_range(D.open_min, 570, 960)
        fm = hhmm(q["flat_time"])
        entry_time = (in_rth if q["full_session"] else in_win) & (bool(q["hold_overnight"]) | (D.close_min < fm))
        ok = np.ones(D.n, bool)
        if bt.get("start"):
            ok &= np.asarray(D.time >= pd.Timestamp(bt["start"]))
        if bt.get("end"):
            ok &= np.asarray(D.time < pd.Timestamp(bt["end"]) + pd.Timedelta(days=1))
        allowed = bool(q["allow_long"]) if side > 0 else bool(q["allow_short"])
        d2, d3, d4 = (D.st_dir(int(q[k]), int(q["st_atr_len"]), float(q["st_factor"])) for k in ("tf2", "tf3", "tf4"))
        ready = ~np.isnan(d2) & ~np.isnan(d3) & ~np.isnan(d4)
        gate = entry_time & ok & ready & allowed
        sc = np.zeros(len(j), np.int64)
        nc = 0
        for name in FLT.CONDS:
            if not FLT.off(q.get(name)):
                sc += FLT.cond_flags(Fp, name, float(q[name]), side)
                nc += 1
        go = sig & gate[b] & ~last[j]
        if nc:
            go &= sc >= (nc if FLT.off(q.get("f_min_score")) else float(q["f_min_score"]))
        qm = np.ones(len(j))
        if not FLT.off(q.get("size_up_score")):
            qm = np.where(sc >= float(q["size_up_score"]), float(q["size_up_mult"]), 1.0)
        rows = np.full(D.n, -1, np.int64)
        mult = np.ones(D.n)
        jj = j[go]
        bb = b[go]
        first = np.r_[True, bb[1:] != bb[:-1]]               # minutes are in time order: first per bar
        rows[bb[first]] = jj[first]
        mult[bb[first]] = qm[go][first]
        out += [rows, mult]
    res = (out[0], out[2], out[1], out[3])
    return (res, diffs) if check else res


# ----------------------------------------------------------------------------- reports
def fmt_stats(st):
    return (f"Net profit        ${st[0]:,.0f}\n"
            f"Gross profit/loss ${st[7]:,.0f} / ${st[8]:,.0f}\n"
            f"Profit factor     {st[1]:.2f}\n"
            f"Max drawdown      ${st[2]:,.0f}   (closed trades + open trades at each bar's worst price)\n"
            f"Net / max DD      {st[3]:.2f}\n"
            f"Closed legs       {int(st[4])}, win rate {st[5]:.1f}%\n"
            f"Entries (batches) {int(st[6])}\n"
            f"Open position P&L ${st[9]:,.0f}\n")


def trade_table(D, T, qty):
    t = D.time
    df = pd.DataFrame({
        "entry_time": t[T[:, 0].astype(int)].strftime("%Y-%m-%d %H:%M"),
        "exit_time": t[T[:, 1].astype(int)].strftime("%Y-%m-%d %H:%M"),
        "side": np.where(T[:, 2] > 0, "Long", "Short"), "leg": "C" + (T[:, 3].astype(int) + 1).astype(str),
        "entry_price": T[:, 4].round(2), "exit_price": T[:, 5].round(2), "contracts": qty,
        "pnl": T[:, 6].round(2), "exit": [REASONS[int(r)] for r in T[:, 7]],
        "bars": (T[:, 1] - T[:, 0]).astype(int)})
    return df


def analysis(tr):
    closed = tr[tr.exit != "Open"].copy()
    out = []
    pf = lambda x: x[x > 0].sum() / -x[x < 0].sum() if (x < 0).any() else np.inf

    def table(by, name):
        g = closed.groupby(by).pnl
        t = pd.DataFrame({"net": g.sum(), "legs": g.size(), "win%": g.apply(lambda x: (x > 0).mean() * 100),
                          "avg": g.mean(), "PF": g.apply(pf)}).round(2)
        out.append(f"\nBy {name}:\n{t.to_string()}")

    table("leg", "leg")
    table("side", "side")
    table("exit", "exit reason")
    table(closed.entry_time.str[:4].rename("year"), "year (entry)")
    table(closed.entry_time.str[11:13].rename("hour"), "entry hour (New York)")
    e = closed.groupby(["entry_time", "side"]).agg(pnl=("pnl", "sum"), bars=("bars", "max")).reset_index()
    out.append(f"\nPer entry (4 legs together): {len(e)} entries, win {(e.pnl > 0).mean() * 100:.1f}%, "
               f"avg ${e.pnl.mean():,.0f}, best ${e.pnl.max():,.0f}, worst ${e.pnl.min():,.0f}, "
               f"median hold {e.bars.median():.0f} bars")
    top = e.pnl.nlargest(10).sum()
    out.append(f"Top 10 entries make ${top:,.0f} of the ${e.pnl.sum():,.0f} total")
    return "\n".join(out)


# ----------------------------------------------------------------------------- driver
def load_cfg(path):
    cfg = yaml.safe_load(path.read_text()) or {}
    base = cfg.pop("base", None)
    if not base:
        return cfg
    out = load_cfg(path.parent / base)
    for sec, val in cfg.items():
        if isinstance(val, dict) and isinstance(out.get(sec), dict):
            out[sec].update(val)
        else:
            out[sec] = val
    return out


class Universe:
    """Data per (session, timeframe), loaded once."""

    def __init__(self, inst, adjust):
        self.inst, self.adjust, self.min, self.charts = inst, adjust, {}, {}

    def chart(self, session, tf):
        if session not in self.min:
            self.min[session] = load_minutes(self.inst, self.adjust, session)
        if (session, tf) not in self.charts:
            m1, day, ms, s0 = self.min[session]
            self.charts[(session, tf)] = Data(m1, day, ms, s0, int(tf), session)
        return self.charts[(session, tf)]


def run_single(U, p, cfg, stamp, magnifier):
    D = U.chart(p["session"], p["timeframe"])
    st, T = run(D, p, cfg, True, magnifier)
    tr = trade_table(D, T, p["qty"])
    data = cfg["data"]
    head = (f"Phase Oscillator 4 legs + HTF Supertrend runners - {data['instrument']} {p['timeframe']}m "
            f"{p['session'].upper()}, {'back-adjusted' if data['back_adjust'] else 'unadjusted'}, "
            f"bar magnifier {'on' if magnifier else 'off'}\n"
            f"Data {D.time[0]:%Y-%m-%d %H:%M} -> {D.time[-1]:%Y-%m-%d %H:%M} New York\n"
            f"Settings {p}\nCosts ${cfg['costs']['commission']}/contract/fill, "
            f"{cfg['costs']['slippage_ticks']} tick(s) slippage, ${cfg['costs']['point_value']}/point\n\n")
    text = head + fmt_stats(st) + analysis(tr) + "\n"
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"po_{stamp}_summary.txt").write_text(text, encoding="utf-8")
    tr.to_csv(RESULTS / f"po_{stamp}_trades.csv", index=False)
    print(text)
    print(f"-> results/po_{stamp}_summary.txt, results/po_{stamp}_trades.csv")
    return st, tr


def free_ram_gb():
    class MS(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                    ("avail", ctypes.c_ulonglong), ("a", ctypes.c_ulonglong), ("b", ctypes.c_ulonglong),
                    ("c", ctypes.c_ulonglong), ("d", ctypes.c_ulonglong), ("e", ctypes.c_ulonglong)]
    try:
        m = MS()
        m.len = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.avail / 1e9
    except Exception:
        return 64.0


_W = {}


def _worker_init(inst, adjust, cfg, magnifier):
    _W.update(U=Universe(inst, adjust), cfg=cfg, magnifier=magnifier)


def _worker_run(rows):
    U = _W["U"]
    return [run(U.chart(r["session"], r["timeframe"]), r, _W["cfg"], False, _W["magnifier"])[0] for r in rows]


def run_sweep(U, grid, cfg, stamp, magnifier):
    names = list(grid)
    combos = pd.DataFrame(list(itertools.product(*grid.values())), columns=names)
    # settings with no effect in a row -> one row
    combos.loc[~combos.use_vwap.astype(bool), "vwap_mult"] = DEFAULTS["vwap_mult"]
    combos = combos.drop_duplicates().reset_index(drop=True)
    # runner timeframes must be multiples of the chart timeframe (both sides) -> drop the rows where not
    ok = np.ones(len(combos), bool)
    for k in ("tf2", "tf3", "tf4"):
        for col in (k, f"short_{k}"):
            v = pd.to_numeric(combos[col], errors="coerce").fillna(combos[k]).astype(int)
            ok &= (v % combos.timeframe.astype(int)) == 0
    if not ok.all():
        print(f"skipping {(~ok).sum():,} combinations whose tf2 / tf3 / tf4 is not a multiple of the chart timeframe")
        combos = combos[ok].reset_index(drop=True)
    if combos.empty:
        raise SystemExit("no valid combinations")
    rows = combos.to_dict("records")
    # worker processes: engine.workers, or every core but one as far as the free memory allows (~1.2 GB each)
    w = (cfg.get("engine") or {}).get("workers")
    w = int(w) if w else max(1, min((os.cpu_count() or 2) - 1, int(free_ram_gb() / 1.2)))
    w = min(w, max(1, len(rows) // 50))
    print(f"{len(combos):,} combinations on {w} worker process(es)", flush=True)
    out = np.empty((len(combos), len(STATS)))
    t0 = time.time()
    # chunks of consecutive rows: neighbours share most settings, so each worker reuses its cached arrays
    size = 100
    chunks = [rows[a:a + size] for a in range(0, len(rows), size)]
    done = 0
    last = saved = time.time()
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"po_sweep_{stamp}.csv"

    def table(m):
        res = pd.concat([combos[:m], pd.DataFrame(out[:m], columns=STATS)], axis=1)
        res = res.sort_values("net_profit", ascending=False).round(
            {"net_profit": 0, "max_drawdown": 0, "gross_profit": 0, "gross_loss": 0, "open_pnl": 0,
             "profit_factor": 3, "net_to_dd": 2, "win_rate": 1})
        for col in ("legs", "entries"):
            res[col] = res[col].astype(int)
        return res

    def report():
        nonlocal last, saved
        el = time.time() - t0
        last = time.time()
        print(f"  {done:,} / {len(rows):,}  {el / 60:.1f} min, about {el / done * (len(rows) - done) / 60:.1f} min left",
              flush=True)
        if time.time() - saved > 300 and done < len(rows):         # progress file every 5 min
            table(done).to_csv(path, index=False)
            saved = time.time()

    try:
        if w == 1:
            for k, row in enumerate(rows):
                out[k] = run(U.chart(row["session"], row["timeframe"]), row, cfg, False, magnifier)[0]
                done = k + 1
                if done % 200 == 0 or done == len(rows):
                    report()
        else:
            data = cfg["data"]
            with ProcessPoolExecutor(w, initializer=_worker_init,
                                     initargs=(data["instrument"], bool(data["back_adjust"]), cfg, magnifier)) as ex:
                for k, res_ in enumerate(ex.map(_worker_run, chunks)):   # in order -> rows [0, done) are filled
                    out[k * size:k * size + len(res_)] = res_
                    done += len(res_)
                    if time.time() - last > 20 or done == len(rows):
                        report()
    except BaseException:
        if done:
            table(done).to_csv(path, index=False)
            print(f"\nstopped - the {done:,} finished combinations are saved in results/{path.name}")
        raise
    res = table(len(rows))
    res.to_csv(path, index=False)
    show = [c for c in names if len(grid[c]) > 1] + ["net_profit", "profit_factor", "max_drawdown", "net_to_dd",
                                                     "entries", "win_rate"]
    print("\nTop 5 by net profit:")
    print(res[show].head(5).to_string(index=False))
    print("\nTop 5 by net profit / max drawdown:")
    print(res[res.net_profit > 0].sort_values("net_to_dd", ascending=False)[show].head(5).to_string(index=False))
    mt = int((cfg.get("report") or {}).get("min_entries") or 0)
    if mt:
        print(f"\nTop 5 by net / max drawdown, at least {mt} entries:")
        r = res[(res.net_profit > 0) & (res.entries >= mt)].sort_values("net_to_dd", ascending=False)
        print(r[show].head(5).to_string(index=False))
    print(f"\n-> results/po_sweep_{stamp}.csv")


def check_lookahead(U, p, cfg, magnifier, cuts=6):
    """No-look-ahead test: the same run on data that ENDS at a cut date must give exactly the same trades
    before the cut (a decision that used later bars - indicator, higher timeframe, signal - would change)."""
    D = U.chart(p["session"], p["timeframe"])
    _, T = run(D, p, cfg, True, magnifier)
    full = trade_table(D, T, p["qty"])
    full = full[full.exit != "Open"]
    rng = np.random.default_rng(1)
    bad = 0
    m1, day, ms, s0 = U.min[p["session"]]
    for cut in np.sort(rng.choice(np.arange(int(D.n * 0.2), int(D.n * 0.95)), cuts, replace=False)):
        row = D.bstart[cut]
        Dc = Data(m1.iloc[:row].reset_index(drop=True), day[:row], ms[:row], s0, D.tf, D.session)
        _, Tc = run(Dc, p, cfg, True, magnifier)
        part = trade_table(Dc, Tc, p["qty"])
        part = part[part.exit != "Open"]
        cut_t = D.time[cut].strftime("%Y-%m-%d %H:%M")
        a = full[full.exit_time < cut_t].reset_index(drop=True)
        b = part[part.exit_time < cut_t].reset_index(drop=True)
        same = a.equals(b)
        bad += not same
        print(f"  cut {cut_t}: {len(a)} legs before the cut, truncated run {len(b)} -> "
              f"{'identical' if same else 'DIFFERENT'}")
    # higher-timeframe alignment: the direction used on a chart bar comes from a bar that closed before it
    for k in ("tf2", "tf3", "tf4"):
        tfh = int(p[k])
        mine = D.day * 1440 + (D._minsess_bars() // tfh) * tfh
        hb = bars_of(D.m1, D.day1, D.minsess1, tfh, D.s0)
        idx = np.searchsorted(hb["key"], mine) - 1
        okk = idx < 0
        okk |= hb["key"][np.maximum(idx, 0)] < mine
        print(f"  {k} = {tfh} min: every chart bar uses a {tfh}-min bar that ENDED before it: {bool(okk.all())}")
        bad += not okk.all()
    print("no look-ahead found" if not bad else "LOOK-AHEAD / MISMATCH FOUND")
    return bad == 0


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = Path(args[0]) if args else HERE / "po_NQ_params.yaml"
    if path.suffix.lower() not in (".yaml", ".yml"):
        raise SystemExit(f"{path} is not a settings file - pass a .yaml, e.g. po/po_ES_params.yaml")
    cfg = load_cfg(path)
    bad = [k for k in cfg["strategy"] if k not in DEFAULTS]
    if bad:
        raise SystemExit(f"strategy: unknown setting(s) {bad} (allowed: {list(DEFAULTS)})")
    grid = {k: values(cfg["strategy"].get(k, v)) for k, v in DEFAULTS.items()}
    data = cfg.setdefault("data", {})
    inst = data.setdefault("instrument", "NQ")
    data.setdefault("back_adjust", False)
    if inst not in SPECS:
        raise SystemExit(f"instrument must be one of {list(SPECS)}")
    cost = cfg.setdefault("costs", {})
    cost.setdefault("commission", 2.1)
    cost.setdefault("slippage_ticks", 1)
    if cost.get("point_value") is None:
        cost["point_value"] = SPECS[inst][0]
    cost["tick"] = SPECS[inst][1]
    magnifier = bool((cfg.get("engine") or {}).get("bar_magnifier", False))
    U = Universe(inst, bool(data["back_adjust"]))
    stamp = f"{inst}_{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}"
    single = all(len(v) == 1 for v in grid.values())
    if "--check-lookahead" in sys.argv:
        if not single:
            raise SystemExit("--check-lookahead needs a single setting (no lists)")
        ok = check_lookahead(U, {k: v[0] for k, v in grid.items()}, cfg, magnifier)
        sys.exit(0 if ok else 1)
    if single:
        run_single(U, {k: v[0] for k, v in grid.items()}, cfg, stamp, magnifier)
    else:
        run_sweep(U, grid, cfg, stamp, magnifier)


if __name__ == "__main__":
    main()
