"""After a live run: what would the backtest engines have traded on the very prices the desk saw?

    python tests/live_grains_compare.py <kit|grains|desk> <from "YYYY-MM-DD HH:MM"> <to> [state folder, default state/grains_check]

Reads data/bars/grains_series_<SYM>.parquet (saved by the desk) and the desk's fills. Lists every backtest trade that
starts in the period next to the live one: side, time and entry price. New York time. No hub, no orders.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk.grains.analysis import read_fills, round_trips  # noqa: E402
from desk.grains.evalcore import start, tail, with_minute  # noqa: E402
from desk.grains.sessions import next_minute  # noqa: E402


def trades(E, eng, s, m1):
    """[(entry time, side)] of the whole backtest on m1"""
    y = s["y"]
    if eng == "kit":
        if y.get("engine"):
            return []
        E._use(y["instrument"], m1 if E._long(y) else tail(m1, 150))
        td = E.R.run_one(dict(y))[1]; step = pd.Timedelta(minutes=int(y["timeframe"]))
        cx, e = E._entries(y); close = e["kind"] == 2
        return [(t.entry_time + (step if close else pd.Timedelta(0)), 1 if t.side == "long" else -1, None if close else step) for t in td.itertuples()]
    ny = m1.t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    if eng == "grains":
        d = with_minute(tail(m1, 150), next_minute(y["instrument"], (ny.iloc[-1] + pd.Timedelta(minutes=1)).to_pydatetime())); M = E.x3.market(d); tick, pv = E.SPEC[y["instrument"]]
        D = E.tv.chart_bars(m1, 1440); b = E.tv.chart_bars(d, int(y["timeframe"])); T = E.s3.TFData(b, D); V = E.x3.vol_arrays(b, len(d)); q = E.s3.entries(y["strategy"], T, y["entry"], D)
        x = np.array([float(y["exit"].get(k, 0.0)) for k in E.KEYS]); x[14] = 0
        _, _, ei, _, d_, _ = E.x3.trades(M, q, V, x, tick, pv)
        return [(pd.Timestamp(np.datetime64(int(M[4][i]), "m")), int(k), pd.Timedelta(minutes=1)) for i, k in zip(ei, d_) if i < len(d) - 1]
    import importlib
    m = m1[m1.t >= m1.t.iloc[-1] - pd.Timedelta(days=int(y.get("window_days", 150)))].reset_index(drop=True); b = E.tv.chart_bars(m, int(y["timeframe"]))
    c = getattr(importlib.import_module(y["module"]), y["cls"]); kw = {"m1": m} if "m1" in c.__init__.__code__.co_varnames else {}
    o = c(y["pine"], b, params=dict(y.get("params") or {}), **kw)
    if hasattr(o, "lastBar") and o.nyMin[-1] + int(y["timeframe"]) != 860:
        o.lastBar[-1] = False
    o.run(); step = pd.Timedelta(minutes=int(y["timeframe"])); L = {(k.ebar, 1 if k.size > 0 else -1) for k in o.bk.closed} | {(k.bar, 1 if k.qty > 0 else -1) for k in o.bk.lots}
    return [(pd.Timestamp(b["t"].iloc[i]) + (step if o.bk.poc else pd.Timedelta(0)), d, step) for i, d in sorted(L)]


def main():
    eng, t0, t1 = sys.argv[1], pd.Timestamp(sys.argv[2]), pd.Timestamp(sys.argv[3]); st = ROOT / (sys.argv[4] if len(sys.argv) > 4 else "state/grains_check")
    G = json.loads((ROOT / "desk/grains/deployed.json").read_text(encoding="utf-8"))["groups"]; trips = round_trips(read_fills(st / "fills.jsonl"))
    notes = {k: v.get("note") for k, v in json.loads((st / "runners.json").read_text(encoding="utf-8")).items()}
    E = start(eng, ROOT / "data/vix.csv"); n = [0, 0, 0]
    for g in G:
        if g["inst"] in ("KC", "CC", "SB"):
            continue
        for s in g["subs"]:
            if s["engine"] != eng:
                continue
            m1 = pd.read_parquet(ROOT / "data/bars" / f"grains_series_{g['inst']}.parquet"); ny = m1.t.dt.tz_convert("America/New_York").dt.tz_localize(None); m1 = m1[ny < t1].reset_index(drop=True)
            B = [x for x in trades(E, eng, s, m1) if t0 <= x[0] < t1]; L = [t for t in trips if t["sub"] == s["id"] and t0 <= pd.Timestamp(t["entry"]) < t1]; used = set()
            for t, d, w in B:
                hit = next((i for i, x in enumerate(L) if i not in used and x["side"] == d and -pd.Timedelta(minutes=2) <= pd.Timestamp(x["entry"]) - t <= (w or pd.Timedelta(0)) + pd.Timedelta(minutes=3)), None)
                n[0] += 1
                if hit is None:
                    print(f"  MISSED {s['id']:32s} backtest {t:%H:%M} {d:+d}   note: {notes.get(s['id'])}")
                else:
                    used.add(hit); n[2] += 1; print(f"  same   {s['id']:32s} backtest {t:%H:%M} {d:+d}   live {L[hit]['entry'][11:]} @ {L[hit]['avg_in']}")
            for i, x in enumerate(L):
                n[1] += 1
                if i not in used:
                    print(f"  EXTRA  {s['id']:32s} live {x['entry'][11:]} {x['side']:+d} @ {x['avg_in']} ({x['how']})")
    print(f"{eng}: backtest {n[0]}, live {n[1]}, same {n[2]}")


if __name__ == "__main__":
    main()
