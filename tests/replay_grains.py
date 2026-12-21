"""Replay the Grains runners minute by minute on past data and compare them with the backtest.

    python tests/replay_grains.py <kit|grains|desk> <SYM> <from YYYY-MM-DD> <to YYYY-MM-DD> [tf,tf,...]

Each runner sees what it would live: every minute's price path (open, the two extremes, close; the one nearer the open
first), and at each of its bar closes the evaluator's answer on the data up to then. A simulated broker fills market
orders at the current price + 1 tick and rests the stops. Compared per sub: live trades vs the backtest's trades that
START in the period (same side and entry within one bar), and the P&L of both in $ (backtest: whole contracts differ,
it closes half a contract at TP1 where the live desk closes 1).
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk.grains.evalcore import start as start_engine  # noqa: E402
from desk.grains.runner import Broker, Runner  # noqa: E402
from desk.grains.sessions import bucket, is_open, next_minute  # noqa: E402

SPEC = {"ZS": (.25, 50), "ZC": (.25, 50), "ZW": (.25, 50), "ZL": (.01, 600), "ZM": (.1, 100), "KC": (.05, 375), "CC": (1, 10), "SB": (.01, 1120)}
M1 = dt.timedelta(minutes=1)


class Sim(Broker):
    def __init__(self, tick):
        self.tick, self.px, self.stops = tick, None, {}

    def market(self, r, qty, why):
        return qty, self.px + (self.tick if qty > 0 else -self.tick)

    def set_stop(self, r, qty, level):
        self.stops[r.id] = (qty, level) if qty and level is not None else None

    def has_stop(self, r):
        return bool(self.stops.get(r.id))

    def price(self, r):
        return self.px

    def stop_filled(self, r):
        s = self.stops.get(r.id)
        if s and (self.px <= s[1] if s[0] < 0 else self.px >= s[1]):
            self.stops[r.id] = None
            return s[0], (min if s[0] < 0 else max)(self.px, s[1]) + (self.tick if s[0] > 0 else -self.tick)
        return None


def main():
    eng, inst, t0, t1 = sys.argv[1:5]; tfs = {int(x) for x in sys.argv[5].split(",")} if len(sys.argv) > 5 else None
    dep = json.loads((ROOT / "desk/grains/deployed.json").read_text(encoding="utf-8"))
    tick, pv = SPEC[inst]; b = Sim(tick); fills = {}
    start, end = pd.Timestamp(t0), pd.Timestamp(t1)
    R = []
    for g in dep["groups"]:
        if g["inst"] == inst and (tfs is None or g["tf"] in tfs):
            for s in g["subs"]:
                if s["engine"] == eng:
                    r = Runner(s, g, b, dict(enabled_at=start.isoformat()), pv, lambda r, f: fills.setdefault(r.id, []).append(f)); r.enabled = True; R.append(r)
    m1 = pd.read_parquet(ROOT / "data/grains_base" / f"{inst}.parquet"); vix = ROOT / "data/vix.csv"
    E = start_engine(eng, vix if vix.exists() else Path(dep["source"]).parent / "data/iv/VIX.csv")
    ny = m1.t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    a, z = int(ny.searchsorted(start)), int(ny.searchsorted(end))
    errs = 0
    for k in range(a, z):
        t = ny.iloc[k].to_pydatetime()
        if not is_open(inst, t):
            continue
        o, h, l, c = (float(m1[x].iat[k]) for x in ("open", "high", "low", "close"))
        for i, p in enumerate((o, h, l, c) if h - o <= o - l else (o, l, h, c)):
            b.px = p
            for r in R:
                r.on_price(p, p, t + dt.timedelta(seconds=5 + 15 * i))
        now = t + M1; nxt = next_minute(inst, now); jobs = {}
        for r in R:
            full = bucket(inst, t, r.tf) != bucket(inst, nxt, r.tf) and (r.tf > 1 or bool(r.st["pos"]) or now.minute % 15 == 0)
            if full or (eng == "grains" and r.st["pos"]):
                jobs[r.id] = (r, full)
        if jobs:
            m = m1.iloc[:k + 1].reset_index(drop=True)
            res = E.run(inst, m, now, [(r.id, r.sub["y"], 1000.0, r.sub["qcap"], r.st["key"], f) for r, f in jobs.values()])
            for sid, x in res.items():
                errs += "error" in x
                if "error" in x:
                    print(sid, x["error"][-300:])
                jobs[sid][0].on_snapshot(x, now, now + dt.timedelta(seconds=2))
    tot = [0, 0, 0, 0.0, 0.0]
    for r in R:
        F = pd.DataFrame(fills.get(r.id, []), columns=["t", "qty", "px", "why", "pos", "real", "key", "expiry"]); F["t"] = pd.to_datetime(F.t)
        ent = F[(F.pos != 0) & (F.pos == F.qty)]
        T = pd.read_csv(Path(dep["source"]) / "results/trades" / f"{r.id}.csv", parse_dates=["entry", "exit"]); T = T[(T.entry >= start) & (T.entry < end)]
        tol = pd.Timedelta(minutes=min(r.tf, 1440) + 1); used = set(); same = 0
        for e in T.itertuples():
            for j, f in ent.iterrows():
                if j not in used and (f.qty > 0) == (e.side > 0) and -pd.Timedelta(minutes=2) <= f.t - e.entry <= tol + (pd.Timedelta(hours=12) if r.tf >= 60 else pd.Timedelta(0)):
                    used.add(j); same += 1; break
        done = T[T.exit < end - pd.Timedelta(minutes=r.tf)]
        tot[0] += len(T); tot[1] += len(ent); tot[2] += same; tot[3] += done.usd.sum(); tot[4] += F.real.sum()
        if len(T) or len(ent):
            print(f"  {r.id:34s} backtest {len(T):3d}  live {len(ent):3d}  matched {same:3d}   $ backtest {done.usd.sum():9.0f}  live {F.real.sum():9.0f}  holding {r.st['pos']:+d}")
            if "-v" in sys.argv:
                print(T.to_string()); print(F.drop(columns="expiry").to_string())
    print(f"{eng} {inst} {t0}..{t1}: backtest {tot[0]} trades, live {tot[1]}, matched {tot[2]}; closed $ {tot[3]:,.0f} vs {tot[4]:,.0f}; errors {errs}")


if __name__ == "__main__":
    main()
