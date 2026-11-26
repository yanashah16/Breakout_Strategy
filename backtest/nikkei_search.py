"""
Nikkei Box Breakout: search quantities x stop x exits x entry settings, with and without a stop cap.

    python backtest/nikkei_search.py --n 250 --seed 1 --tag a          # random search + hill-climb
    python backtest/nikkei_search.py --climb-only --tag a              # hill-climb from the saved random results

Every version runs these scenarios over 2016-10-14 .. 2026-10-14 (NKD $, the version's own quantities):
  off | skip 2.5% | tighten 1.5% | tighten 1% | tighten 0.8% | tighten 1% skip>2% | skip 1%
Score of a version = net / drawdown of its best scenario with a stop <= --max-cap % (default 1). Also kept:
each half's net / DD (2016-21, 2021-26) and the worst trade.
Stage 1: --n random versions. Stage 2: hill-climb - from the --top best, change one or two settings at a time and
keep the change when the score rises (--steps per start).
Output: results/nikkei_<tag>.csv (every version x scenario).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import optimize as OP  # noqa: E402
import run as RN  # noqa: E402

CID = "nikkei-box-breakout"
SCEN = {"off": (0.0, 0, 0.0), "skip 2.5%": (2.5, 1, 0.0), "tighten 1.5%": (1.5, 2, 0.0), "tighten 1%": (1.0, 2, 0.0),
        "tighten 0.8%": (0.8, 2, 0.0), "tighten 1% skip>2%": (1.0, 2, 2.0), "skip 1%": (1.0, 1, 0.0)}
QTY = [(3, 3, 1), (1, 1, 1), (1, 0, 1), (1, 1, 0), (2, 1, 1), (1, 2, 1), (2, 0, 1), (1, 1, 2), (2, 2, 1), (1, 0, 0),
       (0, 1, 1), (3, 0, 1)]
SPACE = {
    "qty": QTY,
    "size_up_mult": [1, 1.5, 2, 2.5, 3, 4], "size_up_score": [5, 6, 7],
    "sl_box_pct": [30, 40, 50, 60, 75, 90, 100], "tp1_mult": [0.5, 0.75, 1, 1.25, 1.5, 2, 3],
    "tp3_mult": [3, 4, 6, 8, 10, 15, 20], "trail_pct": [20, 30, 40, 50, 60, 70, 80],
    "leg2_ema_len": [5, 10, 20, 50, 100, 200], "reverse": [True, False], "reverse_bars": [5, 10, 20, 30],
    "be_mult": [None, 0.5, 1, 1.5, 2], "box_bars": [30, 45, 60, 90, 120], "max_box_atr": [6, 8, 10, 12, 15, 20, 30],
    "break_buffer": [0.1, 0.2, 0.3, 0.5, 0.75], "f_min_score": [2, 3, 4, 5],
}


def cap_of(s):
    m = re.match(r"(skip|tighten) ([\d.]+)%", s)
    return float(m.group(2)) if m else np.inf


def expand(v, base):
    p = dict(base)
    for k, x in v.items():
        if k == "qty":
            p["qty1"], p["qty2"], p["qty3"] = x
        else:
            p[k] = x
    return p


def valid(p):
    return p["tp1_mult"] < p["tp3_mult"] and p["qty1"] + p["qty2"] + p["qty3"] > 0


class Search:
    def __init__(self, a):
        self.a = a
        self.card = {c["id"]: c for c in RN.load_strategies([CID])}[CID]
        self.base = RN.params(self.card)
        self.D = RN.Data(a.start, a.end, 0.0, 0.0)
        self.split = pd.Timestamp(a.split, tz="America/New_York")
        self.rows, self.done = [], {}
        self.out = RN.OUT / f"nikkei_{a.tag}.csv"

    def key(self, v):
        return json.dumps({k: v[k] for k in sorted(v)}, default=str)

    def score(self, v):
        """(score, best capped scenario) of a version; runs it once"""
        k = self.key(v)
        if k in self.done:
            return self.done[k]
        p = expand(v, self.base)
        if not valid(p):
            self.done[k] = (-1e9, None)
            return self.done[k]
        try:
            res, _ = RN.run_box(self.card, p, self.D, SCEN)
        except Exception as exc:                                   # noqa: BLE001
            print("  failed:", exc, flush=True)
            self.done[k] = (-1e9, None)
            return self.done[k]
        best = (-1e9, None)
        vid = len(self.done)
        for name, trs in res.items():
            st = OP.scored(trs, 1.0, self.split)
            self.rows.append({"vid": vid, "scenario": name, "settings": k, **st})
            if cap_of(name) <= self.a.max_cap and st["trades"] >= 100 and st["net_dd"] > best[0]:
                best = (st["net_dd"], name)
        self.done[k] = best
        if len(self.done) % 10 == 0:
            pd.DataFrame(self.rows).to_csv(self.out, index=False)
        return best

    def load(self, tags):
        """earlier results (results/nikkei_<tag>.csv): not run again; returns [(score, version)]"""
        out = []
        for t in tags:
            f = RN.OUT / f"nikkei_{t}.csv"
            if not f.exists():
                continue
            df = pd.read_csv(f)
            df["cap"] = df.scenario.map(cap_of)
            for k, g in df.groupby("settings", sort=False):
                if k in self.done:
                    continue
                ok = g[(g.cap <= self.a.max_cap) & (g.trades >= 100)]
                best = (float(ok.net_dd.max()), ok.loc[ok.net_dd.idxmax(), "scenario"]) if len(ok) else (-1e9, None)
                vid = len(self.done)
                self.done[k] = best
                for r in g.drop(columns="cap").to_dict("records"):
                    self.rows.append({**r, "vid": vid})
                v = json.loads(k)
                v["qty"] = tuple(v["qty"])
                out.append((best[0], v))
        print(f"loaded {len(out)} earlier versions from {tags}", flush=True)
        return out

    def rand(self, rnd):
        return {k: rnd.choice(vals) for k, vals in SPACE.items()}

    def mutate(self, v, rnd):
        w = dict(v)
        for k in rnd.sample(list(SPACE), rnd.choice((1, 1, 2))):
            vals = SPACE[k]
            if k != "qty" and w.get(k) in vals and rnd.random() < 0.7:     # a neighbour value
                i = vals.index(w[k])
                w[k] = vals[max(0, min(len(vals) - 1, i + rnd.choice((-1, 1))))]
            else:
                w[k] = rnd.choice(vals)
        return w


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=250)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--tag", default="a")
    ap.add_argument("--top", type=int, default=4)
    ap.add_argument("--steps", type=int, default=40)
    ap.add_argument("--max-cap", type=float, default=1.0)
    ap.add_argument("--start", default="2016-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--split", default="2021-10-14")
    ap.add_argument("--climb-only", action="store_true", help="no random stage: climb from the --resume results")
    ap.add_argument("--resume", nargs="*", default=[], help="tags of earlier runs to reuse (e.g. a b)")
    a = ap.parse_args()
    S = Search(a)
    rnd = random.Random(a.seed)
    t0 = time.time()
    scored = S.load(a.resume)
    card_v = {"qty": (3, 3, 1), **{k: S.base.get(k) for k in SPACE if k != "qty"}}
    cand = [] if a.climb_only else [card_v] + [S.rand(rnd) for _ in range(a.n)]
    for i, v in enumerate(cand):
        sc = S.score(v)
        scored.append((sc[0], v))
        if i % 25 == 0:
            b = max(scored, key=lambda x: x[0])
            print(f"random {i}/{len(cand)}  best {b[0]:.2f}  ({time.time() - t0:.0f}s)", flush=True)
    scored.sort(key=lambda x: -x[0])
    for s0, v in scored[:a.top]:                                   # stage 2: hill-climb
        cur, cs = v, s0
        for _ in range(a.steps):
            w = S.mutate(cur, rnd)
            ws = S.score(w)[0]
            if ws > cs:
                cur, cs = w, ws
        print(f"climb: {s0:.2f} -> {cs:.2f}  {S.key(cur)}  ({time.time() - t0:.0f}s)", flush=True)
    df = pd.DataFrame(S.rows)
    df.to_csv(S.out, index=False)
    df["cap"] = df.scenario.map(cap_of)
    pd.set_option("display.width", 300)
    pd.set_option("display.max_colwidth", 400)
    for title, sub in (("capped <= %g %%" % a.max_cap, df[(df.cap <= a.max_cap) & (df.trades >= 100)]),
                       ("any (incl. off / skip 2.5 %)", df[df.trades >= 100])):
        print(f"\n=== top 8, {title} ===")
        print(sub.sort_values("net_dd", ascending=False).head(8)[
            ["vid", "scenario", "trades", "net", "max_dd", "net_dd", "h1", "h2", "worst", "settings"]].to_string(index=False))
    print(f"\n{time.time() - t0:.0f}s  written: {S.out}")


if __name__ == "__main__":
    main()
