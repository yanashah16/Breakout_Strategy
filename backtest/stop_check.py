"""
How big are the stops, and do the big ones hurt? Per strategy, every trade's stop in % of the entry price
(tools/stop_ranges.py: data/stop_ranges/trades.csv) matched to its result in a run.py backtest (scenario off).

    python tools/stop_ranges.py --start 2016-10-14 --cards <ids>
    python backtest/run.py --start 2016-10-14 --no-card --only <ids>
    python backtest/stop_check.py [--run <stamp>] [--ids <ids>]

Buckets: stop < 0.5 %, 0.5-1 %, 1-2 %, > 2 % - trades, win %, net $, avg $ per trade. Reverses are not in the
stop list (they reuse the first trade's stop) and are left out.
Output: printed + results/<stamp>_stop_check.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
STOPS = HERE.parent / "data" / "stop_ranges" / "trades.csv"
BINS = [0, 0.5, 1.0, 2.0, np.inf]
LABELS = ["<0.5%", "0.5-1%", "1-2%", ">2%"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run")
    ap.add_argument("--ids", nargs="*")
    a = ap.parse_args()
    stamp = a.run or sorted(OUT.glob("*_trades.csv"))[-1].name.replace("_trades.csv", "")
    tr = pd.read_csv(OUT / f"{stamp}_trades.csv")
    tr = tr[tr.scenario == "off"].copy()
    tr["t"] = pd.to_datetime(tr.t, utc=True)
    st = pd.read_csv(STOPS)
    st["t"] = pd.to_datetime(st.t, utc=True)
    ids = a.ids or sorted(set(tr.id) & set(st.id))
    rows, buck = [], []
    for sid in ids:
        x = tr[tr.id == sid].sort_values("t")
        s = st[(st.id == sid)].dropna(subset=["stop_pct"]).sort_values("t")
        if not len(x) or not len(s):
            continue
        m = pd.merge_asof(s, x[["t", "side", "usd"]], on="t", by="side", tolerance=pd.Timedelta(minutes=20),
                          direction="nearest")
        m = m.dropna(subset=["usd"])
        m["bucket"] = pd.cut(m.stop_pct, BINS, labels=LABELS, right=False)
        big = m[m.stop_pct >= 0.5]
        r = {"id": sid, "trades": len(x), "matched": len(m), "stop_med%": round(m.stop_pct.median(), 2),
             "stop_p90%": round(m.stop_pct.quantile(0.9), 2), "stop_max%": round(m.stop_pct.max(), 2),
             "n>0.5%": len(big), "share>0.5%": round(100 * len(big) / len(m), 1) if len(m) else 0,
             "win%>0.5": round(100 * (big.usd > 0).mean(), 1) if len(big) else np.nan,
             "net>0.5": round(big.usd.sum()), "win%<0.5": round(100 * (m[m.stop_pct < 0.5].usd > 0).mean(), 1),
             "net<0.5": round(m[m.stop_pct < 0.5].usd.sum()), "net_all": round(x.usd.sum()),
             "worst>0.5": round(big.usd.min()) if len(big) else np.nan}
        rows.append(r)
        g = m.groupby("bucket", observed=False).usd
        for b, n, w, net in zip(LABELS, g.size(), g.apply(lambda v: (v > 0).mean() * 100 if len(v) else np.nan), g.sum()):
            buck.append({"id": sid, "bucket": b, "trades": n, "win%": round(w, 1) if n else np.nan, "net": round(net),
                         "avg": round(net / n) if n else np.nan})
    df = pd.DataFrame(rows).sort_values("share>0.5%", ascending=False)
    bk = pd.DataFrame(buck)
    df.to_csv(OUT / f"{stamp}_stop_check.csv", index=False)
    bk.to_csv(OUT / f"{stamp}_stop_buckets.csv", index=False)
    pd.set_option("display.width", 300)
    pd.set_option("display.max_columns", 30)
    print(df.to_string(index=False))
    print()
    print(bk.pivot_table(index="id", columns="bucket", values=["trades", "net"], aggfunc="first", observed=False)
          .reindex(df.id).to_string())


if __name__ == "__main__":
    main()
