"""
Stop-loss sizes of every strategy card, from each card's own research backtest.

    python tools/stop_ranges.py                         # all cards, last 3 years of the research data
    python tools/stop_ranges.py --start 2023-10-14 --cards nq-flatzone-10m dow-box-breakout

Every trade the backtest takes (reverses excluded - they reuse the first trade's risk) with its entry and
initial stop:
  * patterns / lines cards: the research run_one() trade rows (entry, stop)
  * flatzone cards: flatzone_backtest.run() trades; the stop from the card's entry rule at the signal bar
  * box cards: box2 simulate() trades; the stop from the card's entry rule at the signal bar
Output: data/stop_ranges/trades.csv (one row per trade) and summary.csv (one row per card), printed too.
"""
from __future__ import annotations

import argparse
import gc
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from desk import catalog, markets  # noqa: E402
from desk import logic as L  # noqa: E402
from desk import settings as S  # noqa: E402
from desk.bars import bucket  # noqa: E402

OUT = S.DATA / "stop_ranges"
NY = "America/New_York"


def pattern_trades(card, start, end):
    import replay as RP
    lg = L.make(card)
    m1 = RP.load_m1(card["signal"], start, end, 45)
    mk = RP.research(lg)[1](card["signal"], m1, lg.anchor_cfg)
    return [(r["bar"], r["side"], r["entry"], r["stop"]) for r in RP.reference(lg, mk, start)]


def flatzone_trades(card, start, end):
    import replay_flatzone as RF
    lg = L.make(card)
    m1 = RF.load_m1(card["signal"], start, end, 60)
    ref, bars, _ = RF.reference(lg, m1, start)
    a = lg.arrays(bars)
    stops = {}
    for j in np.nonzero((a["sig"] != 0) & a["ok"])[0]:
        for p in lg.plans_at(a, j):
            stops[(pd.Timestamp(p.after).value, p.side)] = p.stop
    out = []
    for tr in ref.values():
        if tr["rev"] or tr["t"] < start:
            continue
        st = stops.get((bucket(pd.Timestamp(tr["t"]), lg.timeframe).value, tr["side"]))
        out.append((tr["t"], tr["side"], tr["entry"], np.nan if st is None else st))
    return out


def box_trades(card, start, end):
    import replay_box as RB
    lg = L.make(card)
    RB.TF[0] = lg.timeframe
    m1 = RB.load_m1(card["signal"], start, end, 90)
    ref, cfg = RB.reference(lg, m1, start)
    a = lg.arrays(m1, {"backtest": {"start": cfg["backtest"]["start"]}, "data": {"instrument": lg.inst}})
    stops = {}
    for j in range(1, len(a["t"])):
        for p in lg.plans_at(a, j):
            stops[(pd.Timestamp(p.signal_time).value, p.side)] = p.stop
    out = []
    for tr in ref.values():
        if tr["rev"] or tr["t"] < start:
            continue
        st = stops.get((pd.Timestamp(tr["t"]).value, tr["side"]))
        out.append((tr["t"], tr["side"], tr["entry"], np.nan if st is None else st))
    return out


def summary(card, df):
    mk = [markets.get(m) for m in card["markets"]]
    micro = min(mk, key=lambda m: m.point_value)
    full = max(mk, key=lambda m: m.point_value)
    pts = df.stop_pts.dropna()
    if not len(pts):
        return {"id": card["id"], "name": card["name"], "engine": card["engine"], "trades": len(df)}
    by_year = df.dropna(subset=["stop_pts"]).groupby(df.t.dt.tz_convert(NY).dt.year).stop_pts.median()
    p90 = pts.quantile(0.9)
    return {"id": card["id"], "name": card["name"], "engine": card["engine"], "signal": card["signal"],
            "tf": L.make(card).timeframe, "trades": len(df), "stop_median": round(pts.median(), 2),
            "stop_p75": round(pts.quantile(0.75), 2), "stop_p90": round(p90, 2), "stop_max": round(pts.max(), 2),
            "pct_median": round(df.stop_pct.median(), 3), "pct_p90": round(df.stop_pct.quantile(0.9), 3),
            "pct_max": round(df.stop_pct.max(), 3),
            "micro": micro.symbol, "usd_micro_median": round(pts.median() * micro.point_value),
            "usd_micro_p90": round(p90 * micro.point_value), "usd_micro_max": round(pts.max() * micro.point_value),
            "full": full.symbol, "usd_full_median": round(pts.median() * full.point_value),
            "usd_full_max": round(pts.max() * full.point_value),
            "share_over_0.5pct": round(float((df.stop_pct > 0.5).mean()) * 100, 1),
            "share_over_1pct": round(float((df.stop_pct > 1.0).mean()) * 100, 1),
            "median_by_year": " ".join(f"{y}:{v:g}" for y, v in by_year.round(1).items())}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--cards", nargs="*")
    a = ap.parse_args()
    cards, _ = catalog.load()
    ids = a.cards or sorted(cards)
    start = pd.Timestamp(a.start, tz=NY).tz_convert("UTC")
    end = pd.Timestamp(a.end, tz=NY).tz_convert("UTC")
    OUT.mkdir(parents=True, exist_ok=True)
    rows, summ = [], []
    ids = sorted(ids, key=lambda k: (cards[k]["signal"], cards[k]["engine"], k))   # one market at a time
    for cid in ids:
        card = cards[cid]
        fn = {"box": box_trades, "flatzone": flatzone_trades}.get(card["engine"], pattern_trades)
        t0 = time.time()
        try:
            tr = fn(card, start, end)
        except Exception as exc:                                     # noqa: BLE001
            print(f"{cid}: FAILED {type(exc).__name__}: {exc}", flush=True)
            continue
        df = pd.DataFrame(tr, columns=["t", "side", "entry", "stop"])
        df["t"] = pd.to_datetime(df.t, utc=True)
        df = df[(df.t >= start) & (df.t <= end)].reset_index(drop=True)
        df["stop_pts"] = (df.entry - df.stop).abs()
        df["stop_pct"] = df.stop_pts / df.entry * 100
        df.insert(0, "id", cid)
        rows.append(df)
        s = summary(card, df)
        summ.append(s)
        print(f"{cid:32} {len(df):5} trades  stop median {s.get('stop_median')}  p90 {s.get('stop_p90')}  max {s.get('stop_max')}"
              f"  ({time.time() - t0:.0f}s)", flush=True)
        pd.concat(rows).to_csv(OUT / "trades.csv", index=False)
        pd.DataFrame(summ).to_csv(OUT / "summary.csv", index=False)
        gc.collect()
    sm = pd.DataFrame(summ)
    print()
    print(sm.to_string(index=False))
    print(f"\nwritten: {OUT / 'summary.csv'} and {OUT / 'trades.csv'}")


if __name__ == "__main__":
    main()
