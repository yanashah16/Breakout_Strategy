"""Flat Zone: entry on the chart-bar CLOSE (live today) vs on the first 1-minute close beyond the level (experiment).

    python backtest/run_entry1m_flatzone.py                       # all flatzone cards, last 3 years, no costs
    python backtest/run_entry1m_flatzone.py --only nq-flatzone-3m --slip 1

Uses backtest/engines_1m/flatzone_backtest.py (engines/ + an `e1m` switch, built by engines_1m/make_flatzone_1m.py;
the rule is described there) and the cards in backtest/strategies/flatzone. Each strategy runs with its card's own
stop cap when it has one (the live setting), else without a cap. Variants: close | 1m | 1m+0.25atr | 1m+0.5atr |
1m+1atr (extra buffer beyond the level on the 1-minute check only, ATR(t_atr_len) of the bar before).
Output: close-vs-1m tables, a breakout-by-breakout comparison (close vs plain 1m) and
backtest/results/<time>_entry1m_flatzone_summary.csv / _trades.csv / _match.csv.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "engines_1m"))
import flatzone_backtest as FBx  # noqa: E402  (the 1m copy is imported first: run.py then uses it)

sys.path.insert(0, str(HERE))
import run as R  # noqa: E402

assert R.FB is FBx, "run.py did not pick up the 1m engine copy"
EXTRA = [0.0, 0.25, 0.5, 1.0]


def run_card(card, p, D, scen):
    """run.run_flatzone + the breakout's zone (start bar) and signal bar per trade. scen: name -> (cap.., e1m_x|None)"""
    inst = card["signal"]
    pv, tick = R.BB.SPECS[inst]
    cfg = {"data": {"instrument": inst}, "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "point_value": pv, "slippage_ticks": D.slip, "tick": tick}}
    bars = D.get(("flatzone", inst), lambda: FBx.Bars(D.m1(R.BB, inst, 60), cfg))
    bars.cfg = cfg
    p = dict(p, qty_tiers=None)                           # the desk trades fixed quantities (no price tiers)
    mt = bars.m1.t.dt.tz_convert(R.NY)
    bt = bars.get(int(p["timeframe"]))["t"]
    out = {}
    for name, (pct, mode, skp, x) in scen.items():
        q = dict(p, cap_pct=pct, cap_mode=mode, cap_skip=skp, e1m=0 if x is None else 1, e1m_x=x or 0.0)
        _, T, (sig, ztop, zbot, zlen, zfirst, started, vr, erow) = FBx.run(bars, q, cfg, True)
        trs = {}
        for r in T:
            k = (int(r[0]), int(r[2]))
            sb = int(r[8])
            tr = trs.setdefault(k, {"t": mt.iloc[int(r[0])], "exit_t": mt.iloc[int(r[1])], "side": int(r[2]),
                                    "entry": float(r[3]), "stop_pts": np.nan, "pnl": 0.0, "rev": bool(r[9]),
                                    "signal_bar": bt[sb], "zone_start": bt[zfirst[sb]], "brk_side": int(sig[sb]),
                                    "intrabar": bool(erow[sb] >= 0)})
            tr["pnl"] += float(r[5])
            tr["exit_t"] = max(tr["exit_t"], mt.iloc[int(r[1])])
        out[name] = list(trs.values())
    return out, pv


def match(close, one, scale):
    """breakouts (zone start + side, incl. their reverse trade) in close vs 1m"""
    def by_brk(trs):
        df = pd.DataFrame(trs)
        if df.empty:
            return pd.DataFrame(columns=["t", "entry", "intrabar", "usd"])
        df["usd"] = df.pnl * scale
        g = df.groupby(["zone_start", "brk_side"])
        first = df[~df.rev].groupby(["zone_start", "brk_side"])[["t", "entry", "intrabar"]].first()
        return first.join(g.usd.sum())
    a, b = by_brk(close), by_brk(one)
    both = a.join(b, how="inner", lsuffix="_c", rsuffix="_1")
    side = both.index.get_level_values("brk_side")
    both["min_earlier"] = (both.t_c - both.t_1).dt.total_seconds() / 60
    both["pts_better"] = (both.entry_c - both.entry_1) * side        # > 0: 1m entry better
    only1 = b.loc[b.index.difference(a.index)]
    onlyc = a.loc[a.index.difference(b.index)]
    same = both[both.t_c == both.t_1]
    diff = both[both.t_c != both.t_1]
    return {"both": len(both), "both_same_entry": len(same), "both_earlier": len(diff),
            "earlier_min_avg": round(diff.min_earlier.mean(), 1) if len(diff) else np.nan,
            "price_better": int((diff.pts_better > 0).sum()), "price_worse": int((diff.pts_better < 0).sum()),
            "pts_better_avg": round(diff.pts_better.mean(), 2) if len(diff) else np.nan,
            "both_usd_close": round(both.usd_c.sum()), "both_usd_1m": round(both.usd_1.sum()),
            "earlier_usd_close": round(diff.usd_c.sum()), "earlier_usd_1m": round(diff.usd_1.sum()),
            "only1m": len(only1), "only1m_usd": round(only1.usd.sum()),
            "only1m_intrabar": int(only1.intrabar.sum()) if len(only1) else 0,
            "onlyclose": len(onlyc), "onlyclose_usd": round(onlyc.usd.sum())}, both, only1, onlyc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", default=["flatzone"])
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--comm", type=float, default=0.0)
    ap.add_argument("--slip", type=float, default=0.0)
    a = ap.parse_args()
    cards = [c for c in R.load_strategies(a.only) if c["engine"] == "flatzone"]
    if not cards:
        raise SystemExit("no flatzone strategy matches")
    cards.sort(key=lambda c: (c["signal"], c["id"]))                 # one market's data at a time
    D = R.Data(a.start, a.end, a.comm, a.slip)
    rows, all_tr, mrows = [], [], []
    print(f"{len(cards)} strategies, {a.start} -> {a.end}, slip {a.slip:g} ticks, comm {a.comm:g}\n", flush=True)
    t_all = time.time()
    for card in cards:
        t0 = time.time()
        p = R.params(card)
        own = card.get("stop_cap") or {}
        if own.get("pct"):
            base = (float(own["pct"]), R.MODES[str(own.get("mode", "tighten"))], float(own.get("skip_above") or 0))
            cap = f"cap {own['pct']}% {own.get('mode', 'tighten')}"
        else:
            base, cap = (0.0, 0, 0.0), "no cap"
        sc = {"close": base + (None,)}
        for x in EXTRA:
            sc["1m" if x == 0 else f"1m+{x:g}atr"] = base + (x,)
        res, pv = run_card(card, p, D, sc)
        sized = bool(p.get("risk_usd"))
        mpv = R.micro_pv(card)
        scale = 1.0 if (sized or not mpv) else mpv / pv
        line = []
        for name, trs in res.items():
            st = R.stats(trs, scale)
            rows.append({"id": card["id"], "market": card["signal"], "tf": p.get("timeframe"), "cap": cap,
                         "entry": name, **st})
            all_tr += [{"id": card["id"], "mode": name, **x, "usd": x["pnl"] * scale} for x in trs]
            line.append(f"{name}: {st.get('trades', 0)}t ${st.get('net', 0):,} dd ${st.get('max_dd', 0):,}")
        m, *_ = match(res["close"], res["1m"], scale)
        mrows.append({"id": card["id"], **m})
        print(f"{card['id']:28} " + " | ".join(line) + f"  ({time.time() - t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    mdf = pd.DataFrame(mrows)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    R.OUT.mkdir(exist_ok=True)
    df.to_csv(R.OUT / f"{stamp}_entry1m_flatzone_summary.csv", index=False)
    pd.DataFrame(all_tr).to_csv(R.OUT / f"{stamp}_entry1m_flatzone_trades.csv", index=False)
    mdf.to_csv(R.OUT / f"{stamp}_entry1m_flatzone_match.csv", index=False)
    pd.set_option("display.width", 300)
    pd.set_option("display.max_columns", 50)
    names = list(sc)
    for col in ("trades", "net", "max_dd", "net_dd", "win%"):
        w = df.pivot_table(index="id", columns="entry", values=col, aggfunc="first")[names]
        print(f"\n=== {col} ===\n{w.to_string()}")
    tot = mdf.drop(columns="id").sum(numeric_only=True)
    for k in ("earlier_min_avg", "pts_better_avg"):
        tot[k] = np.nan
    mdf = pd.concat([mdf, pd.DataFrame([{"id": "TOTAL", **tot}])], ignore_index=True)
    print("\n=== close vs plain 1m, breakout by breakout (zone start + side; $ incl. the reverse trade) ===")
    print(mdf.to_string(index=False))
    print(f"\n{time.time() - t_all:.0f}s. written: {R.OUT / (stamp + '_entry1m_flatzone_summary.csv')} (+ _trades.csv, _match.csv)")


if __name__ == "__main__":
    main()
