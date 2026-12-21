"""The 15 grain ports (60m flag dropped) on ZL / ZM / ZW with the ZS settings as they are (no re-tuning).
python run_new_markets.py [ZL ZM ZW]  ->  run_new_markets.csv (one row per market x strategy)"""
import sys; sys.path[:0] = ['.', 'strategies']
import gc, inspect, importlib
import numpy as np, pandas as pd
from tvbars import load_m1, chart_bars

SPECS = {"ZL": (0.01, 600.0), "ZM": (0.1, 100.0), "ZW": (0.25, 50.0), "ZS": (0.25, 50.0), "ZC": (0.25, 50.0)}  # tick, $/point
L = [(5, "p2", "P2", "ZS_5m_P2", None), (5, "night_open_limit", "NightOpenLimit", "ZS_5m_night_open_limit", None),
     (10, "trendline", "Trendline", "ZS_10m_trendline", None), (15, "trendline", "Trendline", "ZS_15m_trendline", None),
     (15, "multitouch", "Multitouch", "ZS_15m_multitouch", None), (15, "zoneline", "Zoneline", "ZS_15m_zoneline_retest", None),
     (15, "candle_dip", "CandleDip", "ZS_15m_candle_dip", None), (30, "multitouch", "Multitouch", "ZS_30m_multitouch", None),
     (30, "zoneline", "Zoneline", "ZS_30m_zoneline_bounce", None),
     (60, "multitouch", "Multitouch", "ZS_60m_multitouch", None), (60, "zoneline", "Zoneline", "ZS_60m_zoneline_bounce", None),
     (60, "trendline", "Trendline", "ZC_60m_trendline", None),
     (1440, "daily", "Daily", "ZS_1D_rsi21", dict(which=1)), (1440, "daily", "Daily", "ZS_1D_stoch", dict(which=2)),
     (1440, "daily", "Daily", "ZS_1D_donchian", dict(which=3))]


def nd(u):
    if len(u) == 0:
        return 0.0, 0.0, 0.0
    e = np.cumsum(u); dd = float(np.max(np.maximum.accumulate(np.r_[0, e])[1:] - e))
    return float(e[-1]), dd, (float(e[-1]) / dd if dd > 0 else float("inf"))


def summary(inst, nm, T):
    T = T.sort_values("exit_t")
    u = T.usd.to_numpy(float); y = pd.to_datetime(T.exit_t).dt.year.to_numpy()
    net, dd, r = nd(u)
    a = nd(u[y <= 2022])[2]; b = nd(u[y >= 2023])[2]
    yrs = pd.Series(u).groupby(y).sum()
    return dict(inst=inst, strategy=nm, trades=len(T), net=round(net), dd=round(dd), nd=round(r, 2),
                nd_16_22=round(a, 2), nd_23_26=round(b, 2), years_pos=f"{int((yrs > 0).sum())}/{len(yrs)}")


if __name__ == "__main__":
    insts = sys.argv[1:] or ["ZL", "ZM", "ZW"]
    rows = []
    for inst in insts:
        tick, pv = SPECS[inst]
        m1 = load_m1(inst)
        for tf, mod, cls, nm, par in L:
            C = getattr(importlib.import_module(mod), cls)
            sig = inspect.signature(C).parameters
            kw = {"params": par, "tick": tick, "pv": pv}
            if "m1" in sig:
                kw["m1"] = m1
            try:
                s = C(nm, chart_bars(m1, tf), **kw).run()
                rows.append(summary(inst, nm, s.table()))
            except Exception as e:  # noqa: BLE001
                rows.append(dict(inst=inst, strategy=nm, error=repr(e)[:200]))
            print(rows[-1], flush=True)
            pd.DataFrame(rows).to_csv("run_new_markets.csv", index=False)
        del m1; gc.collect()
