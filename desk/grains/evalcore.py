"""What does each sub-strategy's backtest hold right now, and which orders does it have working for the next bar?

Runs inside a worker process (worker.py), one per engine, on the vendored research engines (engines/) themselves:
nothing of a strategy's rules is written again here. Input = the 1-minute window (back-adjusted + real close) up to
the asof minute; output per sub = a plain dict:

  book     {pos, side, key, started, fresh, stop, exits, ep, dist} the trade the backtest is in (None = flat)
  held     the same for the trade that is held live (its key was passed in), "closed" when its rules ended it,
           "gone" when the engine does not find it any more
  entries  working stop / limit entries [{side, qty, px, touch, stop, sl, exits, oca, key}]   (only when flat)
  next     {target, stop, key, exits}: a market order for the next session open

Stop entries of the kit patterns: the level is read out of the research code by adding one more minute with an
extreme high (then low): the engine answers with the price it would have filled at.
"""
from __future__ import annotations

import datetime as dt
import importlib
import inspect
import os
import sys
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

from desk.grains.livesim import _rnd, grains_sim, kit_state
from desk.grains.sessions import next_minute

HERE = Path(__file__).resolve().parent
ENG = HERE / "engines"
NY = "America/New_York"
FAR = 1e7
SHORT = 150            # days of 1-minute data for the chart bars; one-year daily filters (volatility rank ...) get all of it


def iso(t) -> str:
    return pd.Timestamp(t).strftime("%Y-%m-%dT%H:%M")


def whole(risk, dist, pv, qcap):
    q = max(1, int(np.floor(risk / (dist * pv) + 0.5)))
    return min(q, int(qcap)) if qcap else q


def tail(m1: pd.DataFrame, days: int) -> pd.DataFrame:
    k = int(m1.t.searchsorted(m1.t.iloc[-1].normalize() - pd.Timedelta(days=days)))
    return m1.iloc[k:].reset_index(drop=True) if k else m1


def tp1_qty(q, frac):
    """whole contracts at TP1, as the TradingView strategies: 1 contract = all of it"""
    return min(q - 1, max(1, int(np.floor(q * frac + 0.5)))) if frac < 0.999 and q >= 2 else q


def with_minute(m1: pd.DataFrame, t_ny: dt.datetime, up: float = 0.0, dn: float = 0.0) -> pd.DataFrame:
    """the window + one flat minute at the last close (up / dn: its high / low that far away)"""
    c = float(m1.close.iloc[-1]); r = float(m1.close_raw.iloc[-1])
    row = pd.DataFrame(dict(t=[pd.Timestamp(t_ny).tz_localize(NY).tz_convert("UTC")], open=[c], high=[c + up], low=[c - dn],
                            close=[c], volume=[0.0], close_raw=[r]))
    row["t"] = row["t"].astype(m1["t"].dtype)
    return pd.concat([m1, row], ignore_index=True)


# ====================================================================================================== kit
class Kit:
    def __init__(self, vix):
        k = ENG / "kit" / "strategies_all"
        sys.path[:0] = [str(k), str(k / "grain_search"), str(k / "grain_breakout"), str(k.parent / "breakout_study")]
        os.chdir(k)
        import run as RUN
        import custom_patterns as cp
        import triangle_backtest as tb
        import xfilters as xf
        self.R, self.cp, self.xf, self.tb, self.pb = RUN, cp, xf, tb, RUN.ss.pb
        xf.VIXF = Path(vix)
        self.frame = {}
        self.pb.load_big = self._load

    def _load(self, inst, adjust=True):
        d = self.frame[inst]
        if adjust:
            return d[["t", "open", "high", "low", "close", "volume"]].copy()
        off = d.close - d.close_raw
        return pd.DataFrame(dict(t=d.t, open=d.open - off, high=d.high - off, low=d.low - off, close=d.close_raw, volume=d.volume))

    def _use(self, inst, d):
        self.frame = {inst: d}
        self.R._CTX.clear(); self.cp._ATR.clear(); self.xf._C.clear(); self.tb._RAW.clear()

    def _entries(self, y):
        cx = self.R.ctx(y["instrument"], self.R.make_cfg(y))
        return cx, self.R.entries(cx, int(y["timeframe"]), y["pattern"], dict(y["pattern_settings"]))

    @staticmethod
    def _long(y):
        return y.get("engine") == "grain_breakout/bk.py" or any(k.startswith(("xf_hvr", "xf_dadx")) for k in y.get("pattern_settings") or {})

    def run(self, inst, m1, asof, jobs):
        """jobs: [(id, y, risk, qcap, held_key, full)]"""
        out = {}
        for long_ in (False, True):
            part = [j for j in jobs if self._long(j[1]) == long_]
            if part:
                out.update(self._run(inst, m1 if long_ else tail(m1, SHORT), asof, part))
        return out

    def _run(self, inst, m1, asof, jobs):
        out, flat = {}, []
        nxt = next_minute(inst, asof)
        self._use(inst, m1)
        for sid, y, risk, qcap, key, _full in jobs:
            try:
                if y.get("engine") == "grain_breakout/bk.py":
                    out[sid] = self._bk(inst, m1, nxt, y, risk, qcap, key)
                    continue
                cx, e = self._entries(y)
                r = out[sid] = dict(book=self._trade(cx, y, e, risk, qcap, None), held=None, entries=[], next=None)
                if key:
                    r["held"] = self._trade(cx, y, e, risk, qcap, key)
                if r["book"] is None and (e["kind"] == 1):
                    flat.append((sid, y, risk, qcap, y["pattern"] == "night_open"))
            except (Exception, SystemExit):  # noqa: BLE001 - the research code leaves with SystemExit
                out[sid] = dict(error=traceback.format_exc()[-600:])
        for side in (1, -1):
            todo = [j for j in flat if side == 1 or not j[4]]
            if not todo:
                continue
            self._use(inst, with_minute(m1, nxt, up=FAR if side == 1 else 0.0, dn=FAR if side == -1 else 0.0))
            for sid, y, risk, qcap, at_open in todo:
                try:
                    self._probe(out[sid], y, risk, qcap, side, at_open)
                except (Exception, SystemExit):  # noqa: BLE001 - the research code leaves with SystemExit
                    out[sid] = dict(error=traceback.format_exc()[-600:])
        return out

    @staticmethod
    def _args(cx, y, e):
        x, (_, o, h, l, c) = y["exit"], e["bars"]
        return (o, h, l, c, e["kind"], float(x["sl_atr"]), float(x["cap_pct"]), cx.minstop, float(x["tp1"]), float(x["frac"]),
                float(x["lock"]), float(x["trail_v"]), int(cx.cfg["max_hold_min"]) // int(y["timeframe"]), cx.mk.tick)

    def _trade(self, cx, y, e, risk, qcap, key):
        t = e["bars"][0]; EB, SD = e["EB"], e["SD"]; only = -1
        if key:
            kt, ks = key.split("|")
            i = int(np.searchsorted(t.tz_localize(None).values, np.datetime64(kt)))
            m = np.flatnonzero((EB == i) & (SD == int(ks))) if i < len(t) and iso(t[i].tz_localize(None)) == kt else []
            if not len(m):
                return "gone"
            only = int(m[0])
        s = kit_state(EB, SD, e["F"], e["AT"], e["PX"], *self._args(cx, y, e), only)
        if key and s[0] == 2:
            return "closed"
        if s[0] != 1:
            return "gone" if key else None
        k = int(s[1]); d = int(SD[k]); dist = float(s[7])
        q = whole(risk, dist, cx.mk.pv, qcap); q1 = tp1_qty(q, float(y["exit"]["frac"])); before_tp1 = s[3] > 0.5
        i = int(EB[k]); bar = t[i].tz_localize(None)
        return dict(pos=d * (q if before_tp1 else q - q1), side=d, key=f"{iso(bar)}|{d}", ep=float(s[6]), dist=dist, stop=float(s[4]),
                    started=iso(bar + pd.Timedelta(minutes=int(y["timeframe"])) if e["kind"] == 2 else bar), fresh=i == len(t) - 1,
                    exits=[dict(px=float(s[5]), qty=q1)] if before_tp1 else [])

    def _probe(self, r, y, risk, qcap, side, at_open):
        cx, e = self._entries(y); N = len(e["bars"][4]) - 1
        m = np.flatnonzero((e["EB"] == N) & (at_open | (e["SD"] == side)))
        if not len(m):
            return
        k = int(m[0]); d = int(e["SD"][k]); f = float(e["F"][k]); a = float(e["AT"][k]); x = y["exit"]
        dist = min(float(x["sl_atr"]) * a, float(x["cap_pct"]) * float(e["PX"][k]) / 100.0)
        if not a > 0 or dist < cx.minstop:
            return
        tick = cx.mk.tick; q = whole(risk, dist, cx.mk.pv, qcap)
        sl = float(_rnd(f - d * dist, d, True, tick)); tp = float(_rnd(f + d * float(x["tp1"]) * dist, d, False, tick))
        ex = [dict(px=tp, qty=tp1_qty(q, float(x["frac"])))]
        key = f"{iso(e['bars'][0][N].tz_localize(None))}|{d}"
        if at_open:
            r["next"] = dict(target=d * q, stop=sl, exits=ex, key=key, dist=dist)
        else:
            r["entries"].append(dict(side=d, qty=q, px=f, touch="up" if d > 0 else "down", stop=True, sl=sl, exits=ex, key=key,
                                     dist=dist, oca="E"))

    # ------------------------------------------------- KC pivot R1 (bk.py): stop entry at R1 in the day session, trailing stop
    def _bk(self, inst, m1, nxt, y, risk, qcap, key):
        os.environ["BK_COM"] = "0"; os.environ["BK_INST"] = inst
        import bk
        assert y["rule"] == "pivot R1/S1 (day session)" and y["target"] == "trail" and y["stop"] == "0.5 day ATR"
        d = with_minute(m1, nxt); loc = d.t.dt.tz_convert(NY).dt.tz_localize(None)
        mi = ((loc - pd.Timestamp("2000-01-01")) // pd.Timedelta(minutes=1)).to_numpy(np.int64) - 1080
        pv, tick = self.pb.SPECS[inst]
        bk.load = lambda _i: dict(mi=mi, O=d.open.to_numpy(float), H=d.high.to_numpy(float), L=d.low.to_numpy(float),
                                  C=d.close.to_numpy(float), tick=tick, pv=pv)
        P = bk.prep(inst)
        H1, L1, C1 = (np.r_[np.nan, P[k][:-1]] for k in ("Hf", "Lf", "Cf")); piv = (H1 + L1 + C1) / 3
        s = bk.level_spec(P, y["rule"], 2 * piv - L1, 2 * piv - H1, bk.DAY0, bk.DAYEND)
        want = {"long": 1, "short": -1}[y["side"]]
        flt = bk.filters(P, s)[bk.FILT.index(y["filter"])] & (s["sd"] == want)
        O, H, L, dk, sm = P["O"], P["H"], P["L"], P["k"], P["sm"]; n = len(O) - 1          # n = the added minute
        at = lambda j: iso(loc.iloc[j])                                                    # noqa: E731
        r = dict(book=None, held="gone" if key else None, entries=[], next=None)
        busy = -1
        for q in np.flatnonzero(flt)[-12:]:
            sd = int(s["sd"][q]); lv = float(s["lvl"][q]); rk = 0.5 * float(P["datr"][s["k"][q]])
            if not rk > 0 or (sd == 1 and s["pre"][q] >= lv) or (sd == -1 and s["pre"][q] <= lv):
                continue
            Ld = float(max(4.0, np.ceil(rk / tick - 1e-9)) * tick); trig = lv + sd * tick; qty = whole(risk, Ld, pv, qcap)
            rng = np.arange(int(s["ws"][q]), min(int(s["we"][q]), n))
            hit = rng[(H[rng] >= trig) if sd == 1 else (L[rng] <= trig)]
            if not len(hit):
                if s["k"][q] == dk[n] and bk.DAY0 <= sm[n] < bk.DAYEND and busy < n:
                    r["entries"].append(dict(side=sd, qty=qty, px=trig, touch="up" if sd > 0 else "down", stop=True, sl=trig - sd * Ld,
                                             exits=[], key=f"{at(n)[:10]}T00:00|{sd}", dist=Ld, oca="E"))
                continue
            a = int(hit[0])
            if a <= busy:
                continue
            f = (max(O[a], trig) if sd == 1 else min(O[a], trig)) + sd * tick
            st = f - sd * Ld; best = f; end = None; last = dk[a] + int(y["hold_days"])
            for j in range(a, n + 1):
                if j > a and (dk[j] > last or (dk[j] == last and bk.CUT <= sm[j] < 1320)):
                    end = j; break
                if j == n:
                    break
                if (L[j] <= st) if sd == 1 else (H[j] >= st):
                    end = j; break
                if sd == 1 and H[j] > best:
                    best = H[j]; st = max(st, np.floor((best - Ld) / tick + 1e-9) * tick)
                elif sd == -1 and L[j] < best:
                    best = L[j]; st = min(st, np.ceil((best + Ld) / tick - 1e-9) * tick)
            kk = f"{at(a)[:10]}T00:00|{sd}"
            tr = "closed" if end is not None else dict(pos=sd * qty, side=sd, key=kk, ep=float(f), dist=Ld, stop=float(st), started=at(a),
                                                       fresh=a >= n - 2, exits=[])
            busy = end if end is not None else n + 1
            if tr != "closed":
                r["book"] = tr
            if key == kk:
                r["held"] = tr
        return r


# ====================================================================================================== grains
class Grains:
    KEYS = ["unit", "slA", "smode", "tp1R", "frac", "tp2R", "beR", "trA", "trStart", "hold", "eod", "flip", "lockBE", "vmode", "rec",
            "qcap", "min_ticks"]
    SPEC = {"ZL": (0.01, 600.0), "ZM": (0.1, 100.0), "ZW": (0.25, 50.0), "ZC": (0.25, 50.0), "ZS": (0.25, 50.0)}

    def __init__(self, vix=None):
        live = ENG / "grains" / "grains" / "live"
        sys.path[:0] = [str(live), str(live / "strategies")]
        os.chdir(live)
        import signals3
        import tvbars
        import xeng3
        self.tv, self.x3, self.s3 = tvbars, xeng3, signals3
        self.live = grains_sim(live)
        self.rows = {}                        # sub id -> its entry table + volume arrays at the last bar close
        self.daily = {}                       # market -> (trading day, daily bars): only finished days are read from them

    def run(self, inst, m1, asof, jobs):
        out = {}
        nxt = next_minute(inst, asof)
        d = with_minute(tail(m1, SHORT), nxt)
        M = self.x3.market(d); nm = len(d); tick, pv = self.SPEC[inst]
        D = None; T = {}; V = {}
        for sid, y, risk, _qcap, key, full in jobs:
            try:
                if not full:
                    out[sid] = self._minute(sid, M, nm, y, risk, tick, pv, key)
                    continue
                tf = int(y["timeframe"])
                if D is None:
                    day = ((nxt + dt.timedelta(hours=4)).date(), m1.t.iloc[0], float(m1.close.iloc[0]))
                    if self.daily.get(inst, (None,))[0] != day:
                        self.daily[inst] = (day, self.tv.chart_bars(with_minute(m1, nxt), 1440))
                    D = self.daily[inst][1]
                if tf not in T:
                    b = self.tv.chart_bars(d, tf)
                    T[tf] = self.s3.TFData(b, D); V[tf] = self.x3.vol_arrays(b, nm)
                E = self.s3.entries(y["strategy"], T[tf], y["entry"], D)
                self.rows[sid] = dict(E=E, V=V[tf], t0=int(M[4][0]))
                out[sid] = self._full(E, V[tf], M, y, risk, tick, pv, key)
            except (Exception, SystemExit):  # noqa: BLE001 - the research code leaves with SystemExit
                out[sid] = dict(error=traceback.format_exc()[-600:])
        return out

    def _call(self, M, E, V, y, risk, tick, pv):
        x = np.array([float(y["exit"].get(k, 0.0)) for k in self.KEYS]); x[14] = 0.0
        n = len(E["i"]); S = np.zeros(16); S[12] = -1
        o = [np.zeros(n)] + [np.zeros(n, np.int64) for _ in range(4)] + [np.zeros(n)]
        k = self.live(*M, *(E[f] for f in self.x3.EF), *V, x, tick, pv, risk, 0.0, *o, S)
        return S, k

    @staticmethod
    def _at(M, j):
        return iso(np.datetime64(int(M[4][j]), "m"))

    def _state(self, S, E, M):
        e, d, fi = int(S[1]), int(S[2]), int(S[10])
        ex = [dict(px=float(S[5]), qty=int(S[6]))] if S[5] == S[5] else []
        if S[7] == S[7]:
            ex.append(dict(px=float(S[7]), qty=int(S[3])))
        return dict(pos=d * int(S[3]), side=d, key=f"{self._at(M, int(E['i'][e]))}|{d}", ep=float(S[8]), dist=float(S[9]), stop=float(S[4]),
                    started=self._at(M, fi), fresh=fi >= len(M[0]) - 3, exits=ex)

    def _held(self, E, V, M, y, risk, tick, pv, key):
        kt, ks = key.split("|"); t = int(np.datetime64(kt).astype("datetime64[m]").astype(np.int64))
        i = int(np.searchsorted(M[4], t))
        if i >= len(M[4]) or M[4][i] != t:
            return "gone"
        m = np.flatnonzero((E["i"] == i) & ((E["dir"] == int(ks)) | (E["dir"] == 0)))
        if not len(m):
            return "gone"
        R = {k: v[m[0]:m[0] + 1].copy() for k, v in E.items() if isinstance(v, np.ndarray)}
        S, k = self._call(M, R, V, y, risk, tick, pv)
        return self._state(S, R, M) if S[0] == 1 else ("closed" if k else "gone")

    def _full(self, E, V, M, y, risk, tick, pv, key):
        r = dict(book=None, held=None, entries=[], next=None)
        S, _ = self._call(M, E, V, y, risk, tick, pv)
        if S[0] == 1:
            r["book"] = self._state(S, E, M)
        else:
            r["entries"] = self._pending(E, M, y, risk, tick, pv, int(S[12]))
        if key:
            r["held"] = self._held(E, V, M, y, risk, tick, pv, key)
        return r

    def _minute(self, sid, M, nm, y, risk, tick, pv, key):
        """between two bar closes only the held trade moves on (1-minute trail / break-even / time exit)"""
        c = self.rows.get(sid)
        if c is None or c["t0"] != int(M[4][0]) or not key:
            return dict(skip=True)                     # nothing cached (restart / window trimmed): the next bar close does it
        b, e, bok = c["V"]
        b = b[:nm] if len(b) >= nm else np.r_[b, np.full(nm - len(b), b[-1])]
        return dict(book=None, held=self._held(c["E"], (b, e, bok), M, y, risk, tick, pv, key), entries=None, next=None)

    def _pending(self, E, M, y, risk, tick, pv, last):
        """stop / limit orders still working at the added minute (the engine's levels, size and stop rules)"""
        nm = len(M[0]); x = y["exit"]; out = []
        for e in np.flatnonzero((E["typ"] >= 1) & (E["i"] > last) & (E["i"] <= nm - 1) & (E["exp"] >= nm))[-6:]:
            a = float(E["a0"][e] if int(x["unit"]) == 0 else E["a1"][e])
            if not a > 0:
                continue
            dist = float(x["slA"]) * a
            if int(x["smode"]) == 1 and E["sd"][e] > 0:
                dist = min(float(E["sd"][e]), dist)
            dist = max(dist, 2 * tick, float(x.get("min_ticks", 0) or 0) * tick); dist = float(np.ceil(dist / tick - 1e-9) * tick)
            qb = max(1.0, np.floor(risk / (dist * pv) + 0.5))
            if float(x.get("qcap", 0) or 0) > 0:
                qb = min(qb, float(x["qcap"]))
            q = int(qb * 2 if int(x["vmode"]) in (1, 3) and E["hot"][e] > 0 else qb)
            typ, d0 = int(E["typ"][e]), int(E["dir"][e]); lv, lv2 = float(E["lvl"][e]), float(E["lvl2"][e])
            legs = {1: [(d0, lv, False)], 2: [(d0, lv, True)], 3: [(1, lv, True), (-1, lv2, True)], 4: [(-1, lv, False), (1, lv2, False)]}[typ]
            for d, px, stp in legs:
                ep = px + d * tick if stp else px
                tgt = lambda R: ep + d * float(np.ceil(R * dist / tick - 1e-9)) * tick       # noqa: E731, B023
                ex = [dict(px=tgt(float(x["tp1R"])), qty=tp1_qty(q, float(x["frac"])))] if float(x["tp1R"]) > 0 else []
                if float(x["tp2R"]) > 0:
                    ex.append(dict(px=tgt(float(x["tp2R"])), qty=q))
                up = (d > 0) == stp                    # a limit fills only when the price trades a tick through it
                out.append(dict(side=d, qty=q, px=px if stp else px - d * tick, touch="up" if up else "down", stop=stp, sl=ep - d * dist,
                                exits=ex, key=f"{self._at(M, int(E['i'][e]))}|{d}", dist=dist, oca="E"))
        return out


# ====================================================================================================== desk ports
class Desk:
    """the 6 Pattern Desk ports (vbook.py): replayed on the window at every bar close"""

    def __init__(self, vix=None):
        e = ENG / "desk"
        sys.path[:0] = [str(e), str(e / "strategies")]
        os.chdir(e)
        import tvbars
        self.tv = tvbars

    def run(self, inst, m1, asof, jobs):
        out = {}
        for sid, y, risk, _qcap, _key, _full in jobs:
            try:
                out[sid] = self._one(m1, y, risk)
            except (Exception, SystemExit):  # noqa: BLE001 - the research code leaves with SystemExit
                out[sid] = dict(error=traceback.format_exc()[-600:])
        return out

    def _one(self, m1, y, risk):
        tf = int(y["timeframe"])
        m = m1[m1.t >= m1.t.iloc[-1] - pd.Timedelta(days=int(y.get("window_days", 150)))].reset_index(drop=True)
        b = self.tv.chart_bars(m, tf)
        cls = getattr(importlib.import_module(y["module"]), y["cls"])
        p = dict(y.get("params") or {}); p["risk" if y["cls"] in ("P2", "Daily") else "riskUsd"] = risk
        kw = dict(params=p)
        if "m1" in inspect.signature(cls).parameters:
            kw["m1"] = m
        s = cls(y["pine"], b, **kw); s.bk.fee = 0.0
        if hasattr(s, "lastBar") and s.nyMin[-1] + tf != 860:
            s.lastBar[-1] = False                      # the port takes the end of the data for the end of the session (170 orders in 3 days)
        s.run(); bk = s.bk
        r = dict(book=None, held=None, entries=[], next=None, replay=True)
        pos = int(round(bk.pos())); stops, exits, queued = [], [], []
        ok = lambda v: v is not None and v == v                                              # noqa: E731
        for o in bk.ords:
            live, side, sp, lp = bk.trig(o)
            if o.isMkt:
                queued.append(o); continue
            if o.isExit:
                if live and ok(sp):
                    stops.append(float(sp))
                if live and ok(lp):
                    exits.append(dict(px=float(lp), qty=int(abs(bk._exit_qty(o, bk.pos_of(o.frm))))))
                continue
            xs = [x for x in bk.ords if x.isExit and x.frm == o.id]
            for lvl, stp in ((sp, True), (lp, False)):
                if not ok(lvl):
                    continue
                sl = [x.stp for x in xs if ok(x.stp)] + [lvl - o.side * x.lossT * bk.tick for x in xs if ok(x.lossT)]
                # a share of the entry ("50 %") counts of the entry's size
                n_ = lambda x: int(x.qty if ok(x.qty) else max(1, round(o.qty * x.pct / 100)) if ok(x.pct) else o.qty)    # noqa: E731, B023
                ex = [dict(px=float(lvl + o.side * x.profT * bk.tick), qty=n_(x)) for x in xs if ok(x.profT)]
                ex += [dict(px=float(x.lim), qty=n_(x)) for x in xs if ok(x.lim)]
                r["entries"].append(dict(side=int(o.side), qty=int(o.qty), px=float(lvl), touch="up" if (o.side > 0) == stp else "down", stop=stp,
                                         sl=float(max(sl) if o.side > 0 else min(sl)) if sl else None, exits=ex, key=None, oca=o.oca or None,
                                         add=bool(pos and (pos > 0) == (o.side > 0))))
        if pos:
            d = 1 if pos > 0 else -1; k = bk.first_bar(); t = pd.Timestamp(b["t"].iloc[k]); ep = float(bk.avg())
            stop = float(max(stops) if d > 0 else min(stops)) if stops else None
            at_close = bk.poc and tf < 1440 and abs(bk.lots[0].px - float(b["c"].iloc[k])) <= bk.slip + 1e-9
            r["book"] = dict(pos=pos, side=d, key=f"{iso(t)}|{d}", ep=ep, stop=stop, dist=abs(ep - stop) if stop is not None else None,
                             started=iso(t + pd.Timedelta(minutes=tf) if at_close else t), fresh=k >= len(b) - 1, exits=exits)
        if queued:
            q, lots = pos, len(bk.lots)
            for o in queued:
                if o.isExit:
                    q = 0
                elif q == 0 or (q > 0) != (o.side > 0):
                    q = int(o.side * o.qty)
                elif lots < max(1, bk.pyr):
                    q += int(o.side * o.qty)
            ids = {o.id for o in queued if not o.isExit}; sg = 1 if q > 0 else -1; c = float(b["c"].iloc[-1])
            xs = [x for x in bk.ords if x.isExit and x.frm in ids]
            sl = [x.stp for x in xs if ok(x.stp)] + [c - sg * x.lossT * bk.tick for x in xs if ok(x.lossT)]
            r["next"] = dict(target=q, stop=float(max(sl) if q > 0 else min(sl)) if sl and q else None, exits=[], key=None)
        return r


ENGINES = {"kit": Kit, "grains": Grains, "desk": Desk}


def start(engine: str, vix):
    """import the engine from engines/ only: other desks keep research copies with the same module names on the path"""
    root = HERE.parents[1]
    sys.path[:] = [p for p in sys.path if not p or Path(p).resolve() == root or root / "desk" not in [Path(p).resolve(), *Path(p).resolve().parents]]
    for n, m in list(sys.modules.items()):             # a spawned process re-imports the main script, and with it those copies
        f = getattr(m, "__file__", None)
        if f and not n.startswith(("desk", "__")) and root / "desk" in Path(f).resolve().parents:
            del sys.modules[n]
    e = ENGINES[engine](vix)
    for n in ("box_backtest", "orb_backtest", "patterns_backtest", "triangle_backtest", "strategy_sweep", "xeng3", "signals3", "tvbars", "vbook"):
        f = getattr(sys.modules.get(n), "__file__", None)
        if f and ENG / engine not in Path(f).resolve().parents:
            raise RuntimeError(f"{n} was loaded from {f}, not from {ENG / engine}")
    return e
