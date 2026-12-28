"""What does each mean reversion backtest hold right now, and what does it do at the next bar's open?

Runs in the "meanrev" worker process on the research code itself (engine/: mr_engine.py, intraday_strategy.py,
video_strategy.py, copied by tools/deploy_meanrev.py). simulate() is used as it is, except that at the end of the data it
reports the open trade and the orders for the next open instead of closing the trade (the source text is patched, asserted).

A flat minute is added after the data: a chart bar or a higher-timeframe bar counts as complete only when the next one
has begun, so an unfinished 60-minute / daily bar is never used.

Answer per strategy: the format of desk/grains/evalcore.py (book, held, entries, next). Every entry and every rule exit
is a market order at the next open ("next"); the stop (trailing included) and the target belong to the trade.
"""
from __future__ import annotations

import datetime as dt
import math
import sys
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

from desk.grains.sessions import next_minute

ENG = Path(__file__).resolve().parent / "engine"
NY = "America/New_York"
START = 60                 # days: a strategy that holds nothing is simulated from here (its trades last days)
COMM = 2.5


def iso(t) -> str:
    return pd.Timestamp(t).strftime("%Y-%m-%dT%H:%M")


def live_sim(mr):
    """mr_engine.simulate, stopped at 'now'. S = side entry erow stop goal qty best unit why want dist qty unit target bar"""
    src = (ENG / "mr_engine.py").read_text(encoding="utf-8")
    a = src.index("@njit(cache=True, nogil=True)\ndef simulate("); b = src.index("def stats(T, dd):")
    s = src[a:b].replace("@njit(cache=True, nogil=True)\ndef simulate(", "@njit\ndef live(")

    def sub(old, new):
        nonlocal s
        assert s.count(old) == 1, f"mr_engine.py changed: {old!r} found {s.count(old)}x"
        s = s.replace(old, new)
    sub("hold, hold_min, tdist, tick):", "hold, hold_min, tdist, tick, partial, S):")
    sub("        if i == n - 1:\n            break\n", "        if i == n - 1 and partial:\n            break\n")
    sub("            side, erow, held = want, a, 0\n", "            side, erow, held = want, a, 0\n            S[14] = i - 1\n")
    sub("    if side != 0:\n        k = len(mc) - 1\n",
        "    S[0], S[1], S[2], S[3], S[4], S[5], S[6], S[7] = side, entry, erow, stop, goal, qty, best, u\n"
        "    S[8], S[9], S[10], S[11], S[12], S[13] = why, want, wdist, wqty, wunit, wt\n"
        "    if side != 0:\n        k = len(mc) - 1\n")
    ns = {"njit": mr.njit, "np": np, "put": mr.put}
    exec(compile(s, "mr_live", "exec"), ns)            # noqa: S102 - our own vendored source
    return ns["live"]


class MeanRev:
    def __init__(self, vix=None):
        sys.path.insert(0, str(ENG))
        import intraday_strategy
        import mr_engine
        import video_strategy
        for m in (mr_engine, intraday_strategy, video_strategy):
            if ENG not in Path(m.__file__).resolve().parents:
                raise RuntimeError(f"{m.__name__} was loaded from {m.__file__}, not from {ENG}")
        self.mr, self.sig = mr_engine, {"intraday": intraday_strategy.signals, "video": video_strategy.signals}
        self.live = live_sim(mr_engine)
        self.clock = {}                                # market -> UTC times and their New York times (converting them is the slow part)

    # ------------------------------------------------------------------ the market up to asof
    def new_york(self, inst: str, t: pd.Series) -> np.ndarray:
        u = t.astype("int64").to_numpy(); old = self.clock.get(inst); n = min(len(u), len(old[0])) if old else 0
        if n and u[0] == old[0][0] and u[n - 1] == old[0][n - 1]:
            if n == len(u):
                return old[1][:n]
            ny = np.r_[old[1][:n], t.iloc[n:].dt.tz_convert(NY).dt.tz_localize(None).to_numpy()]
        else:
            ny = t.dt.tz_convert(NY).dt.tz_localize(None).to_numpy()
        self.clock[inst] = (u, ny)
        return ny

    def market(self, inst: str, m1: pd.DataFrame, asof: dt.datetime):
        """mr_engine.Market on these minutes + the added one (tests: the same fields as Market itself makes)"""
        mr = self.mr; mk = mr.Market.__new__(mr.Market); mins = lambda x: (x - x.astype("datetime64[D]")) // np.timedelta64(1, "m")     # noqa: E731
        ny = self.new_york(inst, m1.t); v = [m1[k].to_numpy(np.float64) for k in ("open", "high", "low", "close", "volume")]
        if inst in mr.SESSION:                         # stray prints outside the session, as the research loader
            a, n = mr.SESSION[inst]; k = (mins(ny) - a) % 1440 < n
            if not k.all():
                ny, v = ny[k], [x[k] for x in v]
        c = v[3][-1]; ny = np.r_[ny, np.datetime64(next_minute(inst, asof)).astype(ny.dtype)]
        mk.o, mk.h, mk.l, mk.c, mk.v = (np.r_[x, z] for x, z in zip(v, (c, c, c, c, 0.0)))
        mk.open, mk.tick = mr.SESSION.get(inst, (18 * 60,))[0], mr.TICKS.get(inst, 0.25)
        s = ny + np.timedelta64(1440 - mk.open, "m")
        mk.day, mk.smin = s.astype("datetime64[D]").astype(np.int64), mins(s).astype(np.int64)
        mk.ny, mk.instrument, mk.pv, mk._b, mk.ok = pd.Series(ny), inst, mr.POINT[inst], {}, np.ones(len(ny), bool)
        mk.live_from = int(np.searchsorted(ny, ny[-1] - np.timedelta64(START, "D")))
        return mk

    def run(self, inst, m1, asof, jobs):
        """jobs: [(id, y, risk, qcap, held_key, full)]"""
        out, mk = {}, None
        for sid, y, risk, _qcap, key, full in jobs:
            try:
                mk = mk or self.market(inst, m1, asof)
                out[sid] = self._one(mk, y, risk, key, full)
            except (Exception, SystemExit):            # noqa: BLE001 - the research code leaves with SystemExit
                out[sid] = dict(error=traceback.format_exc()[-600:])
        return out

    # ------------------------------------------------------------------ one strategy
    def arrays(self, mk, y, risk):
        """entries, exits, sizes: the steps of mr_engine.run"""
        mr, p = self.mr, dict(y["strategy"], risk_usd=risk); off = mr.off
        b, eL, eS, xL, xS, dist, *more = self.sig[y["engine"]](mk, p)
        tdist = more[0] if more else np.full(b.n, np.nan)
        ok = np.ones(b.n, bool)
        if not off(p.get("skip_dates")):
            ok &= mr.dates_mask(mk, b, p["skip_dates"])
        if off(p.get("add_len")):
            ok &= mr.hours_mask(b, p.get("skip_hours"))
        if not off(p.get("stop_atr")):
            ok &= ~np.isnan(dist)
        atr = mk.htf(b, "D", "atr", 14); ok &= ~np.isnan(atr)
        d = str(p.get("direction", "Both"))
        eL = eL & ok & (d != "Short only"); eS = eS & ok & ~eL & (d != "Long only")
        flat = np.zeros(b.n, bool)
        if not off(p.get("flat_time")):
            f = (int(str(p["flat_time"])[:-3]) * 60 + int(str(p["flat_time"])[-2:]) - mk.open) % 1440
            flat = b.smin + 2 * b.tf > f
        size = np.maximum(1.0, np.round(risk / (np.where(np.isnan(atr), np.inf, atr) * mk.pv)))
        return p, b, eL, eS, xL, xS, flat, dist, size, atr, tdist

    def sim(self, mk, A, first_bar: int, slip_ticks: float):
        """the strategy from chart bar first_bar to now -> closed trades, state"""
        p, b, eL, eS, xL, xS, flat, dist, size, atr, tdist = A
        end = len(mk.c) - 1                            # the added minute does not trade
        partial = b.start[b.n - 1] < end               # the last bar has real minutes: it is still being built
        n = b.n if partial else b.n - 1
        first_bar = max(0, min(first_bar, n - 1)); k0 = int(b.start[first_bar]); w = slice(first_bar, n)
        start = np.r_[b.start[first_bar:n], end] - k0; S = np.full(16, np.nan)
        T, _ = self.live(start, mk.o[k0:end], mk.h[k0:end], mk.l[k0:end], mk.c[k0:end], eL[w], eS[w], xL[w], xS[w], flat[w], dist[w],
                         int(p.get("max_hold_bars") or 0), size[w], COMM, mk.pv, slip_ticks * mk.tick, mk.day[k0:end], atr[w], float(p.get("trail_atr") or 0),
                         float(p.get("trail_start_atr") or 0), int(p.get("hold_sessions") or 0), float(p.get("hold_min_atr") or 0), tdist[w], mk.tick,
                         partial, S)
        return T, S, first_bar, n, partial

    def _one(self, mk, y, risk, key, full):
        A = self.arrays(mk, y, risk); b = A[1]; slip = float(y.get("slippage_ticks", 1)); bars = mk.ny.iloc[b.start[:-1]].to_numpy()
        at = lambda i: iso(bars[int(i)])                                                       # noqa: E731
        first = int(np.searchsorted(b.start, mk.live_from)); res = dict(book=None, held=None, entries=[] if full else None, next=None)
        if key:                                        # the trade held live: simulated from its own signal bar
            i = int(np.searchsorted(bars, np.datetime64(key.split("|")[0]))); d = 1 if key.endswith("|1") else -1
            if i >= b.n or at(i) != key.split("|")[0] or not (A[2] if d > 0 else A[3])[i]:
                res["held"] = "gone"
                if not full:
                    return res
            else:
                first = i
        elif not full:
            return res
        T, S, f0, n, partial = self.sim(mk, A, first, slip); side = int(S[0]); tick = mk.tick
        ok = lambda v: None if math.isnan(v) else float(v)                                     # noqa: E731
        tgt = lambda s, v: [] if math.isnan(v[0]) else [dict(px=float(v[0] + s * tick), qty=int(v[1]))]     # noqa: E731 - a limit fills when price trades through it
        if side:
            k = f"{at(f0 + S[14])}|{side}"; stop = ok(S[3])
            res["book"] = dict(pos=side * int(S[5]), side=side, key=k, started=iso(mk.ny.iloc[int(b.start[f0]) + int(S[2])]), fresh=False, ep=float(S[1]), stop=stop,
                               dist=abs(S[1] - stop) if stop is not None else None, exits=tgt(side, (S[4], S[5])))
        if key and res["held"] is None:
            res["held"] = res["book"] if res["book"] and res["book"]["key"] == key else "closed"
        why, want = int(S[8]), int(S[9])
        if full and not partial and (why >= 0 or want):
            nx = dict(target=0, stop=None, exits=[], key=None)
            if want:
                c = float(mk.c[-2]) + want * slip * tick; rt = lambda v: round(v / tick) * tick            # noqa: E731
                nx = dict(target=want * int(S[11]), key=f"{at(n - 1)}|{want}", stop=None if math.isnan(S[10]) else float(rt(c - want * S[10])),
                          exits=tgt(want, (rt(c + want * S[13]) if not math.isnan(S[13]) else math.nan, S[11])))
            res["next"] = nx
        return res


def start(engine: str, vix=None):
    return MeanRev(vix)
