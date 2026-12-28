"""All strategies of the Mean Reversion page: the evaluator at the close of the signal bar of every backtest trade of the last 65
days, at every exit by rule, and at random moments, with only the data known then, compared with the backtest's own trades.

    python tests/check_meanrev_eval.py [SYM ...]"""
from __future__ import annotations

import datetime as dt
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk.grains.sessions import is_open, last_boundary  # noqa: E402


def check(inst):
    from desk.meanrev.evalcore import start
    g = next(g for g in json.loads((ROOT / "desk/meanrev/deployed.json").read_text(encoding="utf-8"))["groups"] if g["id"] == inst)
    E = start("meanrev"); m = pd.read_parquet(ROOT / "data/meanrev_base" / f"{inst}.parquet"); ny = m.t.dt.tz_convert("America/New_York").dt.tz_localize(None).to_numpy()
    end = pd.Timestamp(ny[-1]); rng = np.random.default_rng(1); out = []
    upto = lambda t: m.iloc[:int(np.searchsorted(ny, np.datetime64(t)))]                         # noqa: E731
    for s in g["subs"]:
        T = pd.read_csv(ROOT / "data/meanrev_base/trades" / f"{s['id']}.csv", parse_dates=["entry", "exit"]); T = T[T.exit >= end - pd.Timedelta(days=65)]
        n = dict(id=s["id"], entries=0, same=0, stops=0, exits=0, exits_same=0, times=0, times_same=0); bad = []
        ev = lambda t, key=None: E.run(inst, upto(t), t, [(s["id"], s["y"], float(g["risk_usd"]), 0, key, True)])[s["id"]]        # noqa: E731, B023
        for x in T[T.entry >= end - pd.Timedelta(days=65)].itertuples():
            t = pd.Timestamp(ny[int(np.searchsorted(ny, np.datetime64(x.entry))) - 1]).to_pydatetime() + dt.timedelta(minutes=1)     # the last minute before the entry
            b = last_boundary(inst, x.entry.to_pydatetime(), s["tf"]); t = max(t, b) if b else t
            r = ev(t); nx = r.get("next") or {}; n["entries"] += 1; ok = nx.get("target") == x.side * x.qty; n["same"] += ok
            if not ok:
                bad.append((str(x.entry), x.side * x.qty, str(r)[:300]))
                continue
            n["stops"] += nx["stop"] is None or abs(nx["stop"] - x.ep) > 0
            if x.reason in ("Signal exit", "Time exit", "Reverse", "Flat time") and x.exit < end:
                e = pd.Timestamp(ny[int(np.searchsorted(ny, np.datetime64(x.exit))) - 1]).to_pydatetime() + dt.timedelta(minutes=1)
                b = last_boundary(inst, x.exit.to_pydatetime(), s["tf"]); q = ev(max(e, b) if b else e, nx["key"]); z = q.get("next"); n["exits"] += 1
                k = bool(z and z["target"] * x.side <= 0 and isinstance(q["held"], dict)); n["exits_same"] += k
                if not k:
                    bad.append(("exit", str(x.exit), x.reason, str(q)[:300]))
        for k in rng.integers(int(np.searchsorted(ny, np.datetime64(end - pd.Timedelta(days=40)))), len(m) - 2, 15):
            t = pd.Timestamp(ny[k]).to_pydatetime()
            if not is_open(inst, t):
                continue
            r = ev(t); p = r["book"]["pos"] if r.get("book") else 0; h = T[(T.entry < t) & (T.exit >= t)]; w = int((h.side * h.qty).sum())
            n["times"] += 1; n["times_same"] += p == w
            if p != w:
                bad.append(("time", str(t), p, w))
        out.append((n, bad))
    return out


if __name__ == "__main__":
    G = [g["id"] for g in json.loads((ROOT / "desk/meanrev/deployed.json").read_text(encoding="utf-8"))["groups"]]
    with ProcessPoolExecutor(7) as ex:
        R = [x for r in ex.map(check, sys.argv[1:] or G) for x in r]
    print(pd.DataFrame([n for n, _ in R]).to_string(index=False)); print(pd.DataFrame([n for n, _ in R]).drop(columns="id").sum().to_dict())
    for n, bad in R:
        for b in bad[:3]:
            print(n["id"], b)
