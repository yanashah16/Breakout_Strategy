"""Replay the Mean Reversion runners minute by minute on past data and compare them with the backtest.

    python tests/replay_meanrev.py <SYM> <from YYYY-MM-DD> <to YYYY-MM-DD> [-v]

Each runner sees what it would live: every minute's price path (open, the two extremes, close; the one nearer the open first), at
each bar close the evaluator's answer on the data up to then, and every minute while it holds a trade. Market orders fill at the
current price + 1 tick, stops rest at the simulated broker."""
from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from desk import markets as mkts  # noqa: E402
from desk.grains.runner import Runner  # noqa: E402
from desk.grains.sessions import bucket, is_open, next_minute  # noqa: E402
from desk.meanrev.evalcore import start as start_engine  # noqa: E402
from replay_grains import Sim  # noqa: E402

M1 = dt.timedelta(minutes=1)


def replay(inst, t0, t1, verbose=False, days=0):
    dep = json.loads((ROOT / "desk/meanrev/deployed.json").read_text(encoding="utf-8")); g = next(g for g in dep["groups"] if g["id"] == inst)
    mk = mkts.get(inst); b = Sim(mk.tick); fills = {}; start, end = pd.Timestamp(t0), pd.Timestamp(t1); R = []
    for s in g["subs"]:
        r = Runner(dict(s, max_qty=99), g, b, dict(enabled_at=start.isoformat()), mk.point_value, lambda r, f: fills.setdefault(r.id, []).append(f)); r.enabled = True; R.append(r)
    m1 = pd.read_parquet(ROOT / "data/meanrev_base" / f"{inst}.parquet"); E = start_engine("meanrev")
    ny = m1.t.dt.tz_convert("America/New_York").dt.tz_localize(None); a, z = int(ny.searchsorted(start)), int(ny.searchsorted(end)); errs, secs, n, big = 0, 0.0, 0, 0.0
    path = m1[["open", "high", "low", "close"]].to_numpy(float); T0 = ny.to_numpy()
    for k in range(a, z):
        t = pd.Timestamp(T0[k]).to_pydatetime(); o, h, l, c = path[k]
        if not is_open(inst, t):
            continue
        for i, p in enumerate((o, h, l, c) if h - o <= o - l else (o, l, h, c)):
            b.px = float(p)
            for r in R:
                r.on_price(b.px, b.px, t + dt.timedelta(seconds=5 + 15 * i))
        now = t + M1; nxt = next_minute(inst, now); jobs = []
        nx_data = pd.Timestamp(T0[k + 1]).to_pydatetime() if k + 1 < z else nxt
        for r in R:                                    # quiet minutes are missing in the data: the bar ends with them
            full = bucket(inst, t, r.tf) != bucket(inst, nx_data, r.tf)
            if full or r.st["pos"]:
                jobs.append((r.id, r.sub["y"], float(g["risk_usd"]), 0, r.st["key"], full))
        if jobs:
            asof = now if not any(j[5] for j in jobs) else max(now, _close(inst, t, min(r.tf for r in R)))
            w = time.perf_counter(); res = E.run(inst, m1.iloc[max(0, k + 1 - 180000):k + 1], asof, jobs); w = time.perf_counter() - w; secs += w; n += 1; big = max(big, w if n > 3 else 0)
            for r in R:
                x = res.get(r.id)
                if x:
                    errs += "error" in x
                    if "error" in x:
                        print(r.id, x["error"][-400:])
                    r.on_snapshot(x, asof, asof + dt.timedelta(seconds=2))
    tot = dict(bt=0, live=0, same=0, usd_bt=0.0, usd=0.0, errors=errs, ms=round(1000 * secs / max(1, n)), worst_ms=round(1000 * big))
    for r in R:
        F = pd.DataFrame(fills.get(r.id, []), columns=["t", "qty", "px", "why", "pos", "real", "key", "expiry"]); F["t"] = pd.to_datetime(F.t); ent = F[(F.pos != 0) & (F.pos == F.qty)]
        T = pd.read_csv(ROOT / "data/meanrev_base/trades" / f"{r.id}.csv", parse_dates=["entry", "exit"]); W = T[(T.entry > start) & (T.entry < end - pd.Timedelta(minutes=r.tf))]; used = set(); same = 0; sq = 0
        for e in W.itertuples():
            for j, f in ent.iterrows():
                if j not in used and (f.qty > 0) == (e.side > 0) and abs(f.t - e.entry) <= pd.Timedelta(minutes=2):
                    used.add(j); same += 1; sq += abs(f.qty) == e.qty; break
        done = W[W.exit < end - pd.Timedelta(minutes=2 * r.tf)]; comm = (done.side * (done.xp - done.ep) * done.qty * mk.point_value).sum()
        tot["bt"] += len(W); tot["live"] += len(ent); tot["same"] += same; tot["usd_bt"] += comm; tot["usd"] += F.real.sum()
        print(f"  {r.id:22s} backtest {len(W):3d}  live {len(ent):3d}  matched {same:3d} (same size {sq})   $ backtest {comm:9.0f}  live {F.real.sum():9.0f}  holding {r.st['pos']:+d} {r.st['note']}")
        if verbose:
            print(W.to_string()); print(F.drop(columns="expiry").to_string())
    tot.update(usd_bt=round(tot["usd_bt"]), usd=round(tot["usd"])); print(inst, tot, flush=True)
    return tot


def _close(inst, t, tf):
    """end of the tf bar that holds minute t"""
    k = bucket(inst, t, tf); e = t + M1
    while is_open(inst, e) and bucket(inst, e, tf) == k:
        e += M1
    return e


if __name__ == "__main__":
    a = [x for x in sys.argv[1:] if x != "-v"]
    replay(a[0], a[1], a[2], "-v" in sys.argv)
