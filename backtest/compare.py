"""
Best stop-cap setting per strategy from a run.py result, and what the cap changed trade by trade.

    python backtest/compare.py                       # the latest results/<time>_summary.csv
    python backtest/compare.py --run 20261125_103229 --keep 0.95

Best = the highest net / drawdown among the scenarios that keep at least --keep x the no-cap net profit
(default 0.95: a cap must not cost more than 5 % of the profit); none better than no cap -> "off".
Trade by trade vs no cap (matched on entry time + side):
  removed   trades no cap takes and the cap does not (skip: the wide-stop trades), split winners / losers
  added     trades only the cap scenario takes (a skipped trade frees the strategy for a later signal)
  changed   same trade, other result (tighten: the tighter stop hit, or a different reverse)
--split DATE: the scenario must ALSO beat no cap on net / drawdown in each half (before / after DATE) on its
own - guards against a setting that only fits one stretch of years by chance.
--max-cap X: only scenarios whose widest allowed stop is <= X % (skip / tighten X, tighten X skip>Y).
Output: printed + results/<time>_best.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent / "results"


def changes(tr, sid, scen):
    a = tr[(tr.id == sid) & (tr.scenario == "off")].set_index(["t", "side"]).usd
    b = tr[(tr.id == sid) & (tr.scenario == scen)].set_index(["t", "side"]).usd
    a = a[~a.index.duplicated()]
    b = b[~b.index.duplicated()]
    rem = a[~a.index.isin(b.index)]
    add = b[~b.index.isin(a.index)]
    com = a.index.intersection(b.index)
    d = b[com] - a[com]
    ch = d[d.abs() > 1]
    return {"removed": len(rem), "removed_win": int((rem > 0).sum()), "removed_loss": int((rem <= 0).sum()),
            "removed_net": round(rem.sum()), "added": len(add), "added_net": round(add.sum()),
            "changed": len(ch), "changed_win_to_loss": int(((a[ch.index] > 0) & (b[ch.index] <= 0)).sum()),
            "changed_net": round(ch.sum())}


def half_ndd(tr, sid, scen, split):
    """(net / dd before split, after split) of one scenario, from its trades in exit order"""
    x = tr[(tr.id == sid) & (tr.scenario == scen)].sort_values("exit_t")
    out = []
    for part in (x[x.exit_t < split], x[x.exit_t >= split]):
        eq = part.usd.cumsum()
        dd = float((eq.cummax().clip(lower=0) - eq).max()) if len(part) else 0.0
        out.append(part.usd.sum() / dd if dd > 0 else (np.inf if part.usd.sum() > 0 else 0.0))
    return out


def cap_of(scen):
    """widest stop a scenario allows, in %"""
    import re
    m = re.match(r"(skip|tighten) ([\d.]+)%", scen)
    return float(m.group(2)) if m else np.inf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", help="results stamp (default: the latest)")
    ap.add_argument("--keep", type=float, default=0.95)
    ap.add_argument("--split", help="e.g. 2021-10-14")
    ap.add_argument("--max-cap", type=float)
    ap.add_argument("--ids", nargs="*")
    a = ap.parse_args()
    stamp = a.run or sorted(OUT.glob("*_summary.csv"))[-1].name.replace("_summary.csv", "")
    s = pd.read_csv(OUT / f"{stamp}_summary.csv")
    tr = pd.read_csv(OUT / f"{stamp}_trades.csv")
    tr["exit_t"] = pd.to_datetime(tr.exit_t, utc=True)
    if a.ids:
        s = s[s.id.isin(a.ids)]
    if a.max_cap is not None:
        s = s[(s.scenario == "off") | (s.scenario.map(cap_of) <= a.max_cap + 1e-9)]
    split = pd.Timestamp(a.split, tz="America/New_York") if a.split else None
    rows = []
    for sid, g in s.groupby("id"):
        off = g[g.scenario == "off"].iloc[0]
        ok = g[(g.scenario != "off") & (g.net >= a.keep * off.net) & (g.net_dd > off.net_dd)]
        if split is not None and len(ok):
            h0 = half_ndd(tr, sid, "off", split)
            good = [sc for sc in ok.scenario
                    if all(h > b for h, b in zip(half_ndd(tr, sid, sc, split), h0))]
            ok = ok[ok.scenario.isin(good)]
        best = ok.loc[ok.net_dd.idxmax()] if len(ok) else off
        top = g.loc[g.net_dd.idxmax()]                       # highest net / dd whatever the profit
        r = {"id": sid, "market": off.market, "best": best.scenario,
             "net_off": off.net, "net_best": best.net, "net_chg": best.net - off.net,
             "dd_off": off.max_dd, "dd_best": best.max_dd, "dd_chg": best.max_dd - off.max_dd,
             "ndd_off": off.net_dd, "ndd_best": best.net_dd,
             "trades_off": off.trades, "trades_best": best.trades, "win%_off": off["win%"], "win%_best": best["win%"],
             "worst_off": off.worst, "worst_best": best.worst,
             "top_ndd_scenario": top.scenario, "top_ndd": top.net_dd, "top_ndd_net": top.net}
        if best.scenario != "off":
            r.update(changes(tr, sid, best.scenario))
        rows.append(r)
    df = pd.DataFrame(rows).sort_values("net_off", ascending=False)
    df.to_csv(OUT / f"{stamp}_best.csv", index=False)
    pd.set_option("display.width", 300)
    pd.set_option("display.max_columns", 40)
    print(df.to_string(index=False))


if __name__ == "__main__":
    main()
