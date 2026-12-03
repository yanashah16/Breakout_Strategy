"""
"po" logic engine: Phase Oscillator 4 legs + higher-timeframe Supertrend runners (nq_wae_backtest/box2/po/po_backtest.py).

Signals: at every chart-bar close the rolling window of 1-minute bars is turned into session-aligned chart bars
(ETH 18:00 / RTH 09:30, like po_backtest.load_minutes / Data) and goes through the research code's own prepare()
(research/po_backtest.py, vendored; only its `box_backtest` import points at box2_backtest). The last bar's values are
the live signal. Entry = plan kind "open": a market order at the first price after the signal bar closes (the
backtest: the next bar's open), only when the last bar had no exit (the backtest: no decision on a fill bar).

Exits: PoTrade below ports simulate()'s position loop with bar_magnifier on (live = the real 1-minute path):
  * 4 legs C1-C4. Stop orders inside the bar on the open -> nearer extreme -> farther extreme path of every minute:
    hard_stop_pct (seeded from the signal close, re-issued at every bar close from the fill), C1 trailing
    (trail_pct: active at +trail_pct %, trails by the same distance), C1 target_pct, be_pct (all legs to entry);
    once C1 is closed the runners' stops go to break-even.
  * At the bar close (market order now = the backtest's next-bar open): C1 on the exit rule (exit_l / exit_s) or the
    session flat; C2 / C3 / C4 when the last COMPLETED tf2 / tf3 / tf4 Supertrend turns against them (only after C1
    closed); max_hold_hours; no decisions on a bar where anything filled (entry, stop, or an exit sent at the last close).
Prices are real (unadjusted) live, so every % is of the traded price (the backtest's real-price rule).

Quantity boxes: 4 (C1-C4), contracts per leg; a high-score entry trades x size_up_mult (size_up_score).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import List, Optional

import numpy as np
import pandas as pd

from desk.logic.base import BarContext, ExitRules, Logic, Plan, register
from desk.logic.patterns.adapter import _RESEARCH  # noqa: F401  (puts research/ on sys.path)
from desk.logic import box as BX

import box2_backtest as B  # noqa: E402
import po_backtest as P  # noqa: E402  (research code, see SOURCE_HASHES.txt)

NAN = float("nan")
NY = "America/New_York"
OFF_LIVE = ()                                 # every po setting is supported live


def _clean(x):
    return None if isinstance(x, str) and x.strip().lower() in ("null", "none", "") else x


def full_params(logic: dict) -> dict:
    bad = [k for k in logic if k not in P.DEFAULTS]
    if bad:
        raise ValueError(f"unknown setting(s) {bad}")
    p = {k: _clean(logic.get(k, v)) for k, v in P.DEFAULTS.items()}
    if p["session"] not in ("eth", "rth"):
        raise ValueError("session must be eth | rth")
    if p["signal"] not in P.LEVELS or p["exit_rule"] not in P.EXITS:
        raise ValueError("bad signal / exit_rule")
    tf = int(p["timeframe"])
    for side in (1, -1):
        q = P.side_params(p, side)
        for k in ("tf2", "tf3", "tf4"):
            if int(q[k]) % tf:
                raise ValueError(f"{k} {q[k]} must be a multiple of the chart timeframe {tf}")
    return p


def _num(v) -> float:
    return NAN if v in (None, "null", "off") or float(v) == 0 else float(v)


def _iso(t) -> str:
    return pd.Timestamp(t).isoformat()


def pct_px(x: float, s: int, p: float) -> float:
    """po_backtest.pct_px with a = 0 (live prices are real)."""
    return x * (1 + s * p / 100)


def session_minutes(m1: pd.DataFrame, session: str):
    """po_backtest.load_minutes() on a live window (real prices: adj = 0)."""
    m1 = m1[["t", "open", "high", "low", "close", "volume"]].reset_index(drop=True).copy()
    m1["adj"] = 0.0
    tny = m1.t.dt.tz_convert(NY)
    mod = (tny.dt.hour * 60 + tny.dt.minute).to_numpy(np.int64)
    if session == "rth":
        keep = (mod >= 570) & (mod < 960) & (tny.dt.weekday < 5).to_numpy()
        m1, tny, mod = m1[keep].reset_index(drop=True), tny[keep].reset_index(drop=True), mod[keep]
        day = (tny.dt.tz_localize(None).dt.normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = mod - 570, 570
    else:
        day = (tny.dt.tz_localize(None) + pd.Timedelta(hours=6)).dt.normalize()
        day = (day - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = (mod - 1080) % 1440, 1080
    return m1, np.asarray(day, np.int64), minsess, s0


# =====================================================================================================  the trade
@dataclass
class PoTrade:
    side: int
    entry: float                         # the real fill (stops / target / trail re-issued from it at every bar close)
    stop0: float
    q: List[int]
    anchor: float = NAN                  # signal-bar close (the entry bar's stops are seeded from it)
    tick: float = 0.25
    hard: float = NAN                    # % settings of this side (nan = off)
    trail: float = NAN
    tgt: float = NAN
    bep: float = NAN
    hold_on: bool = False
    run_on: bool = True
    maxbars: float = NAN
    entry_minute: str = ""
    # ---- state (simulate's names)
    st: List[float] = field(default_factory=lambda: [NAN] * 4)
    core_closed: bool = False
    tr_act: float = NAN
    tr_off: float = 0.0
    tr_on: bool = False
    tr_best: float = 0.0
    tg: float = NAN
    be_on: bool = False
    nbars: int = 0                       # chart bars since the entry bar (the entry bar's close = 1)
    fills: int = 0                       # fills in the current chart bar
    fills_next: int = 0                  # exits sent at the last close = fills at this bar's open (backtest)
    bar_hi: float = NAN
    bar_lo: float = NAN
    init: bool = False
    reverse_ready: Optional[dict] = None
    is_rev: bool = False
    # ---- the Trade interface
    open: List[bool] = field(default_factory=lambda: [True] * 4)
    stop: List[float] = field(default_factory=lambda: [NAN] * 4)
    kind: List[int] = field(default_factory=lambda: [0] * 4)
    tp1: float = NAN
    tp2: float = NAN
    risk: float = 0.0
    tp1_done: bool = False
    bars_closed: int = 0
    exits: List[dict] = field(default_factory=list)

    def __post_init__(self):
        if self.init:
            return
        self.init = True
        self.q = list(self.q) + [0] * (4 - len(self.q))
        self.open = [True] * 4               # every leg runs its rules (a leg with 0 contracts trades nothing)
        s, a = self.side, self.anchor
        hs = pct_px(a, -s, self.hard) if not math.isnan(self.hard) else NAN
        self.st = [hs] * 4
        self.tg = pct_px(a, s, self.tgt) if not math.isnan(self.tgt) else NAN
        if not math.isnan(self.trail):
            self.tr_act = pct_px(a, s, self.trail)
            self.tr_off = max(1.0, math.floor(a * self.trail / 100 / self.tick + 0.5)) * self.tick
            self.tr_on = False
        self.fills = 4                       # the entry fill: no decision at the entry bar's close
        self.stop0 = hs
        self.risk = s * (self.entry - hs) if not math.isnan(hs) else 0.0
        if not self.risk > 0:
            self.risk = self.tick            # gapped past the stop: the first minute's open stops it (backtest)
        self._ui()

    def set_entry(self, px: float):
        """The real fill. The entry bar keeps its stops from the signal close (backtest); every bar close
        re-issues them from this price."""
        self.entry = float(px)
        if not math.isnan(self.stop0):
            r = self.side * (self.entry - self.stop0)
            self.risk = r if r > 0 else self.tick
        self._ui()

    # ------------------------------------------------------------------ levels
    def _eff(self, k: int):
        st, why = self.st[k], ("stop" if (k == 0 or not self.core_closed) else "be")
        if k == 0 and self.tr_on:
            tsx = self.tr_best - self.side * self.tr_off
            if math.isnan(st) or self.side * (tsx - st) > 0:
                st, why = tsx, "trail"
        return st, why

    def _ui(self):
        out, kd = [], []
        for k in range(4):
            st, why = self._eff(k)
            out.append(st)
            kd.append({"stop": 0, "be": 1, "trail": 2}[why])
        self.stop, self.kind = out, kd
        self.tp1 = self.tg
        self.tp2 = NAN

    def shift(self, d: float):
        self.entry += d
        self.anchor += d
        self.stop0 += d
        self.st = [x + d for x in self.st]
        for k in ("tg", "tr_act", "tr_best", "bar_hi", "bar_lo"):
            setattr(self, k, getattr(self, k) + d)
        self._ui()

    @property
    def is_open(self) -> bool:
        return any(self.open)

    def open_qty(self) -> int:
        return sum(q for q, o in zip(self.q, self.open) if o)

    def target_position(self) -> int:
        return self.side * self.open_qty()

    def r_now(self, px: Optional[float]) -> float:
        if px is None or self.risk <= 0:
            return NAN
        return self.side * (px - self.entry) / self.risk

    def _out(self, k: int, reason: str, px: float, when: str):
        from desk.trade import Exit
        self.open[k] = False
        self.fills += 1
        e = Exit(k + 1, reason, float(px), when)
        self.exits.append(asdict(e))
        return e

    def close_all(self, reason: str, level: float, when: str = ""):
        out = [self._out(k, reason, level, when) for k in range(4) if self.open[k]]
        self._ui()
        return out

    # ------------------------------------------------------------------ completed minute (simulate's j loop, magnifier)
    def on_minute(self, o: float, h: float, l: float, c: float, minute: str, rules=None):
        if not self.is_open:
            return []
        self.bar_hi = h if math.isnan(self.bar_hi) else max(self.bar_hi, h)
        self.bar_lo = l if math.isnan(self.bar_lo) else min(self.bar_lo, l)
        side = self.side
        out = []
        hi_first = h - o <= o - l
        pts = (o, h if hi_first else l, l if hi_first else h)
        for s in range(3):
            a = pts[s]
            lo = min(pts[max(s - 1, 0)], a)
            hi = max(pts[max(s - 1, 0)], a)
            for k in range(4):
                if not self.open[k]:
                    continue
                st, why = self._eff(k)
                if math.isnan(st):
                    continue
                adv = lo if side > 0 else hi
                if side * (adv - st) <= 0:
                    px = o if (s == 0 and side * (o - st) <= 0) else st
                    out.append(self._out(k, why, px, minute))
            if self.open[0] and not math.isnan(self.tg):
                fav = hi if side > 0 else lo
                if side * (fav - self.tg) >= 0:
                    px = o if (s == 0 and side * (o - self.tg) >= 0) else self.tg
                    out.append(self._out(0, "tp1", px, minute))
                    self.tp1_done = True
            if self.open[0] and not math.isnan(self.tr_act):
                fav = hi if side > 0 else lo
                if not self.tr_on and side * (fav - self.tr_act) >= 0:
                    self.tr_on = True
                    self.tr_best = fav
                if self.tr_on:
                    self.tr_best = max(self.tr_best, fav) if side > 0 else min(self.tr_best, fav)
        self._ui()
        return out

    # ------------------------------------------------------------------ live price (exits only, nothing moves)
    def on_price(self, px: float, when: str = ""):
        if not self.is_open or px is None or math.isnan(px):
            return []
        side, out = self.side, []
        for k in range(4):
            if self.open[k]:
                st, why = self._eff(k)
                if not math.isnan(st) and side * (px - st) <= 0:
                    out.append(self._out(k, why, st, when))
        if self.open[0] and not math.isnan(self.tg) and side * (px - self.tg) >= 0:
            out.append(self._out(0, "tp1", self.tg, when))
            self.tp1_done = True
        self._ui()
        return out

    # ------------------------------------------------------------------ chart bar close (the script)
    def on_bar_close(self, close: float, flat: bool, rules=None, when: str = "", vals: Optional[dict] = None):
        if not self.is_open:
            return []
        self.nbars += 1
        self.bars_closed = self.nbars
        fills = self.fills + self.fills_next
        self.fills, self.fills_next = 0, 0
        hi, lo = self.bar_hi, self.bar_lo
        self.bar_hi = self.bar_lo = NAN
        side, ep = self.side, self.entry
        if not self.open[0] and not self.core_closed:   # C1 closed in this bar (stop / target / an exit at its open)
            self.core_closed = True
        # protective stops from the real fill (re-issued every bar)
        if not self.be_on and not math.isnan(self.bep) and not math.isnan(hi):
            fav = hi if side > 0 else lo
            if side * (fav - pct_px(ep, side, self.bep)) >= 0:
                self.be_on = True
        if self.open[0] and not math.isnan(self.tgt):
            self.tg = pct_px(ep, side, self.tgt)
        for k in range(4):
            if not self.open[k]:
                continue
            hs = pct_px(ep, -side, self.hard) if not math.isnan(self.hard) else NAN
            if self.be_on:
                hs = ep if math.isnan(hs) else (max(ep, hs) if side > 0 else min(ep, hs))
            if k == 0:
                self.st[0] = hs
                if not math.isnan(self.trail):
                    self.tr_act = pct_px(ep, side, self.trail)
                    self.tr_off = max(1.0, math.floor(ep * self.trail / 100 / self.tick + 0.5)) * self.tick
            elif self.core_closed:
                self.st[k] = ep if math.isnan(hs) else (max(ep, hs) if side > 0 else min(ep, hs))
            else:
                self.st[k] = hs
        out = []
        if fills > 0 or not vals:
            self._ui()
            return out                                   # the script makes no decision on a fill bar
        ps = 0 if side > 0 else 1
        flat_due = bool(vals["flat_now"]) or (not vals["in_rth"] and not vals["in_win"][ps])
        pend = [False] * 4
        if self.open[0]:
            if (side > 0 and vals["exit_l"]) or (side < 0 and vals["exit_s"]):
                pend[0] = "signal"
            elif not self.hold_on and flat_due:
                pend[0] = "eod"
        for k in range(1, 4):
            d = vals[("d2", "d3", "d4")[k - 1]][ps]
            adverse = (not math.isnan(d)) and (d > 0 if side > 0 else d < 0)
            if self.open[k]:
                if not self.run_on and flat_due:
                    pend[k] = "eod"
                elif self.core_closed and adverse:
                    pend[k] = "st"
        if not math.isnan(self.maxbars):
            for k in range(4):
                if self.open[k] and not pend[k] and self.nbars >= self.maxbars:
                    pend[k] = "hold"
        for k in range(4):
            if pend[k]:
                out.append(self._out(k, pend[k], close, when))
        self.fills = 0                                  # those fill at the next bar's open:
        self.fills_next = len(out)                      # ... that bar makes no decision
        self._ui()
        return out

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "PoTrade":
        return PoTrade(**{k: d[k] for k in PoTrade.__dataclass_fields__ if k in d})


# =====================================================================================================  the logic
@register("po")
class PoLogic(Logic):
    trade_cls = PoTrade
    clean_bar_entry = True                    # no entry at the close of a bar in which the last trade had an exit

    def __init__(self, card: dict):
        super().__init__(card)
        self.p = full_params(card["logic"])
        self.inst = card["signal"]
        self.timeframe = int(self.p["timeframe"])
        self.warmup_days = 30
        self.max_day_trades = 0
        self.risk_usd = 0.0
        self.tick = B.SPECS[self.inst][1]
        p = self.p
        mh = p.get("max_hold_hours")
        self.maxbars = NAN if mh in (None, "null", "off") or float(mh) == 0 else float(mh) * 60.0 / self.timeframe

    def exit_rules(self) -> ExitRules:
        return ExitRules(be_after_tp1=False, trail=not B.is_off(self.p.get("trail_pct")))

    def leg_qty(self, boost: bool):
        m = float(self.p["size_up_mult"] or 1) if boost and not B.is_off(self.p.get("size_up_score")) else 1.0
        return tuple(float(self.p["qty"] or 1) * m for _ in range(4))

    # ------------------------------------------------------------------ arrays (run(), before simulate)
    def arrays(self, m1: pd.DataFrame, cfg: Optional[dict] = None) -> dict:
        p, tf = self.p, self.timeframe
        if self.inst in B.IV_INDEX:
            BX.iv_file(B.IV_INDEX[self.inst])
            B.IVDIR = BX.IV_DIR
        cfg = cfg or {"backtest": {}, "data": {"instrument": self.inst}}
        mm, day, minsess, s0 = session_minutes(m1, p["session"])
        D = P.Data(mm, day, minsess, s0, tf, p["session"])
        (enter_l, enter_s, exit_l, exit_s, flat_now, in_rth, in_win, ready, d2, d3, d4,
         hold_on, run_on, hard, trail, tgt, bep, qm) = P.prepare(D, p, cfg)
        t = mm.t.to_numpy()[D.bstart[:-1]]
        t = pd.DatetimeIndex(t).tz_convert("UTC") if pd.DatetimeIndex(t).tz is not None else \
            pd.DatetimeIndex(t).tz_localize("UTC")
        t = pd.DatetimeIndex([x.floor(f"{tf}min") for x in t])
        return dict(t=t, c=D.c, o=D.o, h=D.h, l=D.l, enter_l=enter_l, enter_s=enter_s, exit_l=exit_l, exit_s=exit_s,
                    flat_now=flat_now, in_rth=in_rth, in_win=in_win, ready=ready, d2=d2, d3=d3, d4=d4,
                    hold_on=hold_on, run_on=run_on, hard=hard, trail=trail, tgt=tgt, bep=bep, qm=qm, D=D)

    def _ctx_arrays(self, ctx: BarContext) -> dict:
        key = ("po_arrays", self.card["id"])
        a = ctx.shared.get(key)
        if a is None:
            a = ctx.shared[key] = self.arrays(ctx.m1)
        return a

    def values_at(self, a: dict, j: int) -> dict:
        return {"exit_l": bool(a["exit_l"][j]), "exit_s": bool(a["exit_s"][j]), "flat_now": bool(a["flat_now"][j]),
                "in_rth": bool(a["in_rth"][j]), "in_win": [bool(a["in_win"][0, j]), bool(a["in_win"][1, j])],
                "d2": [float(a["d2"][0, j]), float(a["d2"][1, j])], "d3": [float(a["d3"][0, j]), float(a["d3"][1, j])],
                "d4": [float(a["d4"][0, j]), float(a["d4"][1, j])]}

    def bar_values(self, ctx: BarContext) -> dict:
        a = self._ctx_arrays(ctx)
        j = len(a["t"]) - 1
        return self.values_at(a, j) if j >= 0 else {}

    def trade_bar_args(self, trade: PoTrade, vals: dict) -> dict:
        return {"vals": vals}

    def on_bar_close(self, ctx: BarContext) -> List[Plan]:
        a = self._ctx_arrays(ctx)
        if len(a["t"]) < 2:
            return []
        return self.plans_at(a, len(a["t"]) - 1)

    # ------------------------------------------------------------------ simulate()'s entry decision for bar i
    def plans_at(self, a: dict, i: int) -> List[Plan]:
        go_l = bool(a["enter_l"][i] and a["ready"][0, i])
        go_s = bool(a["enter_s"][i] and a["ready"][1, i])
        if not (go_l or go_s):
            return []
        d = 1 if go_l else -1
        si = 0 if d > 0 else 1
        c = float(a["c"][i])
        hard = float(a["hard"][si])
        stop = pct_px(c, -d, hard) if not math.isnan(hard) else NAN
        boost = bool(a["qm"][si, i] > 1.0)
        t = a["t"]
        nxt = t[i] + pd.Timedelta(minutes=self.timeframe)
        return [Plan(side=d, kind="open", level=c, anchor=_iso(t[i]), signal_time=_iso(t[i]), after=_iso(nxt),
                     stop_ref=stop, atr=NAN, target_ref=c, boost=boost, final=True, entry_bar=_iso(nxt),
                     valid_until=_iso(nxt + pd.Timedelta(minutes=self.timeframe)), stop=stop,
                     note=f"po {'long' if d > 0 else 'short'}")]

    def finalize(self, plan: Plan, entry_bar: pd.Timestamp) -> bool:
        return True

    # ------------------------------------------------------------------ trades
    def make_trade(self, plan: Plan, px: float, q: List[int], when: str) -> PoTrade:
        sp = P.side_params(self.p, plan.side)
        em = pd.Timestamp(when).tz_convert("UTC").floor("min")
        return PoTrade(side=plan.side, entry=float(px), stop0=NAN, q=list(q), anchor=float(plan.level), tick=self.tick,
                       hard=_num(sp["hard_stop_pct"]), trail=_num(sp["trail_pct"]), tgt=_num(sp["target_pct"]),
                       bep=_num(sp["be_pct"]), hold_on=bool(sp["hold_overnight"]), run_on=bool(sp["runners_overnight"]),
                       maxbars=self.maxbars, entry_minute=em.isoformat())
