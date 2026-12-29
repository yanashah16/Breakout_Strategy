"""Write desk/optcombo/strategies.json (the 7 strategies of the SPX Options page) and desk/optcombo/mr_signals.json (the two mean
reversion strategies whose signals they use, with the settings of the options backtest).

    python tools/deploy_optcombo.py
Needs ../numba_backtest/{es,nq}_signals_spx/results and ../nq_wae_backtest/mean_reversion/old_settings. The desk itself needs only
the two JSON files. Restart the desk afterwards."""
import json
from pathlib import Path

import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT.parent
OLD = DATA / "nq_wae_backtest/mean_reversion/old_settings/before_general_2026-12-28"
OUT = ROOT / "desk/optcombo"
MR = {"mean-reversion-10m": "mr-es-10m", "mean-reversion-15m": "mr-nq-15m"}
ES5 = ["sp-strong-trend-flag", "sp-big-move-flag", "mean-reversion-10m", "sp-thrust-flag", "es-zone-retest-reverse"]
ES3 = ["sp-strong-trend-flag", "sp-big-move-flag", "es-zone-retest-reverse"]
NQ9 = ["nq-active-flag", "nq-big-move-flag", "nq-classic-flag", "nq-flatzone-10m", "nq-flatzone-10m-select", "nq-flatzone-15m",
       "nq-selective-flag", "nq-swift-flag", "nq-thrust-runner"]
NQ7 = ["nq-big-move-flag", "nq-flatzone-10m-select", "nq-flatzone-15m", "nq-flatzone-15m-select", "nq-selective-flag", "nq-steady-flag",
       "nq-thrust-runner"]
LIST = [("es-sell-5", "ES Sell 5", "ES", "sell", ES5), ("es-buy-3", "ES Buy 3", "ES", "buy", ES3), ("es-buy-5", "ES Buy 5", "ES", "buy", ES5),
        ("nq-sell-22", "NQ Sell 22", "NQ", "sell", None), ("nq-buy-22", "NQ Buy 22", "NQ", "buy", None),
        ("nq-sell-9", "NQ Sell 9", "NQ", "sell", NQ9), ("nq-buy-7", "NQ Buy 7", "NQ", "buy", NQ7)]


SETS = {"es-sell-5": "own", "es-buy-3": "own", "es-buy-5": "sell list", "nq-sell-22": "all (22)", "nq-buy-22": "all (22)", "nq-sell-9": "ratio5+ (9)",
        "nq-buy-7": "ratio5+ (7)"}


def reported(sid, m, kind):
    """net and drawdown (open trades marked every 5 minutes, bid/ask fills) as the backtest report shows them"""
    d = pd.read_csv(DATA / f"numba_backtest/{m.lower()}_signals_spx/results" / ("combo_ratio5.csv" if m == "ES" else "combos.csv"))
    r = d[(d["set"] == SETS[sid]) & (d["mode"] == kind) & (d["fill"] == "bid/ask")]
    assert len(r) == 1, sid
    return float(r.net.iloc[0]), float(r.dd.iloc[0])


def main():
    book = {}
    for m in ("ES", "NQ"):
        r = DATA / f"numba_backtest/{m.lower()}_signals_spx/results"
        t, g = (pd.concat([pd.read_csv(r / f"{k}_{i}.csv") for i in (0, 1)], ignore_index=True) for k in ("trades", "segments"))
        book[m] = t[(t.segs > 0) & (t.strategy != "NET")], g
    out = []
    for sid, name, m, kind, members in LIST:
        t, g = book[m]
        members = members or sorted(t.strategy.unique())
        t = t[(t["mode"] == kind) & t.strategy.isin(members)].sort_values("closed")
        g = g[(g["mode"] == kind) & g.strategy.isin(members)]
        assert sorted(t.strategy.unique()) == sorted(members), sid
        net, dd = reported(sid, m, kind)
        assert abs(net - t.real.sum()) < 100, (sid, net, t.real.sum())
        lots = pd.concat([pd.Series(1, t.opened), pd.Series(-1, t.closed)]).groupby(level=0).sum().cumsum().max()
        cap = ((g.strike - g.hedge).abs() if kind == "sell" else g.main_open) * 100
        cap = pd.concat([pd.Series(cap.values, g.open_ts), pd.Series(-cap.values, g.close_ts)]).groupby(level=0).sum().cumsum().max()
        out.append(dict(id=sid, name=name, market=m, kind=kind, members=[MR.get(x, x) for x in members],
                        ref=dict(net=round(t.real.sum()), dd=round(dd), ratio=round(net / dd, 1), trades=len(t),
                                 win=round(100 * float((t.real > 0).mean()), 1), worst=round(t.real.min()), most_lots=int(lots), most_capital=round(float(cap)))))
        print(sid, len(members), out[-1]["ref"])
    (OUT / "strategies.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    groups = []
    for sid, inst, f, nm in (("mr-es-10m", "MES", "intraday_ES_10m", "S&P Mean Reversion 10m"), ("mr-nq-15m", "MNQ", "intraday_NQ_15m_best", "Nasdaq Mean Reversion 15m")):
        y = yaml.safe_load((OLD / f"{f}.yaml").read_text(encoding="utf-8"))
        p = {k: v for k, v in y["strategy"].items() if k not in ("risk_usd", "boost_x", "boost_vol", "boost_vol_len")}      # size only, never the signals
        assert all(not isinstance(v, (list, dict)) for v in p.values())
        sub = dict(id=sid, tag="S1", tf=int(p["timeframe"]), engine="meanrev", direction="Both", y=dict(engine="intraday", strategy=p, slippage_ticks=0),
                   qcap=0, max_qty=1, max_day=40, ref={})
        groups.append(dict(id=sid, name=nm, inst=inst, family="Signals", tf=sub["tf"], risk_usd=1.0, pine=[], subs=[sub], ref={}))
    (OUT / "mr_signals.json").write_text(json.dumps(dict(source=str(OLD.name), groups=groups), indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
