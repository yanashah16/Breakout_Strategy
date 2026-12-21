"""Desk engine: the 6 Pattern Desk strategies that the run-kit / grains engines have no rule for (TradingView-matched
ports: P2, night open limit, candle dip, 3 daily swings): strategy yaml(s) -> trade list csv, New York time.

    python export_trades.py <out_dir> <yaml> [<yaml> ...]

Fills on chart bars (vbook.py), 1 tick slippage on market / stop fills, no commission - the same costs as the other two
engines. One row per entry (partial exits summed; exit = the last one). Entry / exit = bar open times.
"""
import importlib
import inspect
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE / "strategies")]

import numpy as np      # noqa: E402
import pandas as pd     # noqa: E402
import yaml             # noqa: E402
from tvbars import chart_bars, load_m1      # noqa: E402

COLS = ["entry", "exit", "side", "qty", "usd"]


def make(y, bars, m1):
    cls = getattr(importlib.import_module(y["module"]), y["cls"])
    kw = {"params": y.get("params") or None}
    if "m1" in inspect.signature(cls).parameters:
        kw["m1"] = m1
    s = cls(y["pine"], bars, **kw)
    s.bk.fee = 0.0; s.bk.slip = float((y.get("costs") or {}).get("slippage_ticks", 1)) * s.bk.tick
    return s


def run_one(y, m1):
    b = chart_bars(m1, int(y["timeframe"])); s = make(y, b, m1).run()
    t = pd.to_datetime(b["t"]).to_numpy()
    d = pd.DataFrame([dict(ebar=k.ebar, entry=t[k.ebar], exit=t[k.xbar], side=1 if k.size > 0 else -1, qty=abs(k.size),
                           usd=k.size * (k.xp - k.ep) * s.bk.pv) for k in s.bk.closed])
    d = d.groupby(["ebar", "side"], as_index=False).agg(entry=("entry", "first"), exit=("exit", "max"), qty=("qty", "sum"), usd=("usd", "sum"))
    d["qty"] = d.qty.astype(int); d["usd"] = d.usd.round(2)
    return d.sort_values(["exit", "entry"])[COLS]


def main():
    out = Path(sys.argv[1]); out.mkdir(parents=True, exist_ok=True)
    ys = sorted((yaml.safe_load(Path(p).read_text(encoding="utf-8")) for p in sys.argv[2:]), key=lambda y: y["instrument"])
    inst, m1 = None, None
    for y in ys:
        if y["instrument"] != inst:
            inst = y["instrument"]; m1 = load_m1(inst)
        t = run_one(y, m1); t.to_csv(out / f"{y['name']}.csv", index=False)
        e = np.cumsum(t.usd.to_numpy()); dd = float(np.max(np.maximum.accumulate(np.maximum(e, 0)) - e))
        print(f"  {y['name']:34s} trades {len(t):5d}  net ${e[-1]:11,.0f}  DD ${dd:9,.0f}  net/DD {e[-1] / dd:6.2f}  max qty {t.qty.max()}", flush=True)
    print(f"desk: {len(ys)} strategies")


if __name__ == "__main__":
    main()
