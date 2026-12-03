"""
Phase Oscillator (po) parity replay: the live Deployment + PoTrade vs research/po_backtest.py simulate() (bar magnifier on).

    python tests/replay_po.py nikkei-po-5m 2026-01-01 2026-10-14 [--window 15]

Same unadjusted 1-minute data on both sides, no slippage / commission. The live side is a real Deployment in practice
mode fed minute by minute like the engine. Compared per trade: entry bar, side, entry price, and each leg's exit
(stops / target: the minute's bar and the price; bar-close exits: the decision bar and the reason).
--window N: N random signal bars recomputed from a 30-day live window (warm-up check of the live signal).
"""
from __future__ import annotations

import argparse
import random
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import replay_box as RB  # noqa: E402  (data paths, FakeHub, Settings, loaders)
from desk import catalog, markets  # noqa: E402
from desk import deployment as DEP  # noqa: E402
from desk import logic as L  # noqa: E402
from desk.bars import bucket, is_last_minute  # noqa: E402
from desk.logic import po as PO  # noqa: E402
from desk.logic.base import BarContext  # noqa: E402

P = PO.P
B = PO.B
NAN = float("nan")
CODE = {0: "signal", 1: "eod", 2: "st", 3: "be", 4: "stop", 5: "trail", 6: "eod", 7: "open", 8: "tp1", 9: "hold"}
BAR_EXITS = ("signal", "eod", "st", "hold")


def reference(logic, m1, start):
    p, inst = logic.p, logic.inst
    cfg = {"data": {"instrument": inst}, "backtest": {"start": str(start.tz_convert("America/New_York").date())},
           "costs": {"commission": 0.0, "point_value": B.SPECS[inst][0], "tick": B.SPECS[inst][1], "slippage_ticks": 0}}
    mm, day, minsess, s0 = PO.session_minutes(m1, p["session"])
    D = P.Data(mm, day, minsess, s0, logic.timeframe, p["session"])
    st, T = P.run(D, p, cfg, True, True)
    a = logic.arrays(m1, {"backtest": {"start": cfg["backtest"]["start"]}, "data": {"instrument": inst}})
    t = a["t"]
    out = {}
    for r in T:
        i0, i1, side, leg = int(r[0]), int(r[1]), int(r[2]), int(r[3])
        k = (t[i0].value, side)
        tr = out.setdefault(k, {"t": t[i0], "side": side, "entry": float(r[4]), "legs": {}})
        why = CODE[int(r[7])]
        bar = t[i1 - 1] if why in BAR_EXITS else t[i1]          # bar-close exits: the decision bar
        tr["legs"][leg + 1] = (bar, why, float(r[5]))
    return out, a


class ReplayLogic:
    def __init__(self, logic, arrays):
        self.lg, self.a = logic, arrays
        self.index = {pd.Timestamp(x).value: k for k, x in enumerate(arrays["t"])}

    def __getattr__(self, k):
        return getattr(self.lg, k)

    def _j(self, ctx):
        return self.index.get(pd.Timestamp(ctx.shared["bar_open"]).value)

    def on_bar_close(self, ctx):
        j = self._j(ctx)
        return [] if j is None or j == 0 else self.lg.plans_at(self.a, j)

    def bar_values(self, ctx):
        j = self._j(ctx)
        return {} if j is None else self.lg.values_at(self.a, j)


def live(card, logic, arrays, m1, start, tmp):
    DEP.STATE = tmp
    DEP.JOURNAL = tmp / "journal.jsonl"
    mkt = markets.get(card["markets"][-1])
    cfg = {"id": "replay", "strategy": card["id"], "market": mkt.symbol, "qty": card["default_qty"], "enabled": True}
    d = DEP.Deployment(cfg, card, ReplayLogic(logic, arrays), mkt, RB.FakeHub(), RB.Settings())
    d.save = lambda: None
    clock = {"t": None}
    d.now = lambda: clock["t"]
    done = []
    tf = logic.timeframe

    def item(tr):
        k = bucket(pd.Timestamp(tr.entry_minute), tf)
        legs = {}
        for e in tr.exits:
            t = pd.Timestamp(e["time"])
            bar = bucket(t - pd.Timedelta(minutes=1), tf) if e["reason"] in BAR_EXITS else bucket(t, tf)
            legs[e["leg"]] = (bar, e["reason"], e["level"])
        return {"t": k, "side": tr.side, "entry": tr.entry, "legs": legs}

    d._journal_close = lambda: done.append(item(d.trade))
    contract = (1, "209912")
    rows = m1[m1.t >= start - pd.Timedelta(days=1)].reset_index(drop=True)
    ob, closed, prev_close = None, None, None
    for row in rows.itertuples(index=False):
        b = bucket(row.t, tf)
        if ob is not None and b > ob and closed != ob:
            clock["t"] = b
            d.on_bar_close(ob, float(prev_close), BarContext("X", None, None, {"bar_open": ob}), contract)
            closed = ob
        clock["t"] = row.t + pd.Timedelta(minutes=1)
        d.on_minute(row, contract)
        ob, prev_close = b, row.close
        if is_last_minute(row.t, tf):
            d.on_bar_close(b, float(row.close), BarContext("X", None, None, {"bar_open": b}), contract)
            closed = b
    if d.trade:
        x = item(d.trade)
        for k in range(4):
            if d.trade.open[k]:
                x["legs"][k + 1] = (rows.t.iloc[-1], "open", NAN)
        done.append(x)
    return {(pd.Timestamp(x["t"]).value, x["side"]): x for x in done}


def compare(ref, got, tick):
    ok, bad = 0, []
    for k in sorted(set(ref) | set(got)):
        r, g = ref.get(k), got.get(k)
        if r is None or g is None:
            bad.append(("only in " + ("live" if r is None else "backtest"), r or g))
            continue
        why = []
        if abs(r["entry"] - g["entry"]) > tick / 2:
            why.append(f"entry {r['entry']} vs {g['entry']}")
        for leg in (1, 2, 3, 4):
            a, b = r["legs"].get(leg), g["legs"].get(leg)
            if a is None or b is None:
                why.append(f"leg {leg}: {a} vs {b}")
                continue
            if a[1] == "open" or b[1] == "open":
                continue
            same = pd.Timestamp(a[0]) == pd.Timestamp(b[0]) and a[1] == b[1]
            if same and a[1] not in BAR_EXITS and abs(a[2] - b[2]) > tick / 2:
                same = False
            if not same:
                why.append(f"leg {leg}: {pd.Timestamp(a[0]):%m-%d %H:%M} {a[1]} {a[2]:g} vs "
                           f"{pd.Timestamp(b[0]):%m-%d %H:%M} {b[1]} {b[2]:g}")
        if why:
            bad.append(("; ".join(why), r))
        else:
            ok += 1
    return ok, bad


def window_check(logic, m1, arrays, n, days=30, seed=1):
    t = arrays["t"]
    has = [j for j in range(1, len(t)) if logic.plans_at(arrays, j)]
    pick = random.Random(seed).sample(has, min(n, len(has)))
    same, diffs = 0, []
    for j in pick:
        end = t[j] + pd.Timedelta(minutes=logic.timeframe)
        w = m1[(m1.t < end) & (m1.t >= end - pd.Timedelta(days=days))]
        a = logic.arrays(w.reset_index(drop=True))
        jj = len(a["t"]) - 1
        key = lambda ps: sorted((p.side, round(p.level, 6), round(p.stop, 6), p.boost) for p in ps)  # noqa: E731
        got, want = key(logic.plans_at(a, jj)), key(logic.plans_at(arrays, j))
        if a["t"][jj] == t[j] and got == want and logic.values_at(a, jj) == logic.values_at(arrays, j):
            same += 1
        else:
            diffs.append((str(t[j]), want, got))
    return same, len(pick), diffs


def run(card, start, end, window_n=0):
    logic = L.make(card)
    m1 = RB.load_m1(card["signal"], start, end, 90)
    t0 = time.time()
    ref, arrays = reference(logic, m1, start)
    with tempfile.TemporaryDirectory() as td:
        got = live(card, logic, arrays, m1, start, Path(td))
    ok, bad = compare(ref, got, logic.tick)
    out = {"id": card["id"], "backtest": len(ref), "live": len(got), "match": ok, "diff": len(bad),
           "secs": round(time.time() - t0, 1)}
    print(out)
    for why, r in bad[:25]:
        print(f"   {pd.Timestamp(r['t']).tz_convert('America/New_York'):%Y-%m-%d %H:%M} {'L' if r['side'] > 0 else 'S'}: {why}")
    if window_n:
        s, n, diffs = window_check(logic, m1, arrays, window_n)
        print(f"   live 30-day window vs full history: {s}/{n} signal bars identical")
        for x in diffs[:10]:
            print("     ", x)
        out["diff"] += len(diffs)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("card")
    ap.add_argument("start")
    ap.add_argument("end")
    ap.add_argument("--window", type=int, default=0)
    a = ap.parse_args()
    cards, _ = catalog.load()
    ids = sorted(k for k, c in cards.items() if c.get("engine") == "po") if a.card == "all" else [a.card]
    start = pd.Timestamp(a.start, tz="America/New_York").tz_convert("UTC")
    end = pd.Timestamp(a.end, tz="America/New_York").tz_convert("UTC")
    out = [run(cards[i], start, end, a.window) for i in ids]
    bad = sum(r["diff"] for r in out)
    print("PARITY OK" if bad == 0 else f"PARITY: {bad} trade(s) differ")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
