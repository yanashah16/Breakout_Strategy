"""Deploy the mean reversion strategies of nq_wae_backtest/mean_reversion to the Mean Reversion page.

    python tools/deploy_meanrev.py [mean_reversion folder]      (default ..\\nq_wae_backtest\\mean_reversion)

Takes the strategies in LIST (settings: <folder>/general_v4/*.yaml, size: RISK below) and writes
  desk/meanrev/engine/               the research code, copied as it is (SOURCE_HASHES.txt)
  desk/meanrev/deployed.json         markets -> strategies (settings, most contracts, backtest reference)
  data/meanrev_base/<SYM>.parquet    5 years of price data (30-minute rows, the last 130 days 1-minute)
  desk/meanrev/seed/<SYM>.parquet    the same as 30-minute rows: part of the repository, so every computer has it
  data/meanrev_base/trades/<id>.csv  the backtest's trades (tests compare with them)
Restart the desk afterwards. Switches, risk and fills (state/meanrev) are kept.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 and __name__ == "__main__" else ROOT.parent / "nq_wae_backtest" / "mean_reversion"
DST, BASE = ROOT / "desk" / "meanrev", ROOT / "data" / "meanrev_base"
FILES = ("mr_engine.py", "intraday_strategy.py", "video_strategy.py")
YEARS = 5
MOST = 3                   # contracts: no trade is ever bigger, whatever the size rule or the risk setting says
# market -> dollars per one daily ATR (sized 2026-12-28 so that no trade of the last 3 years is above 3 contracts), strategies
LIST = {
    "MNQ": (1300, ["general_NQ_5m", "intraday_NQ_5m", "intraday_NQ_15m_best"]),
    "MES": (700, ["general_ES_5m", "intraday_ES_10m"]),
    "MYM": (500, ["intraday_MYM_5m", "video_MYM_5m", "intraday_MYM_15m", "video_MYM_15m"]),
    "M2K": (500, ["intraday_M2K_5m", "general_M2K_15m", "video_M2K_15m"]),
    "NKD": (5000, ["intraday_NKD_5m", "intraday_NKD_15m", "video_NKD_15m"]),
    "MGC": (650, ["intraday_MGC_5m", "intraday_MGC_15m"]),
    "MCL": (450, ["intraday_MCL_5m"]),
    "ZS": (2050, ["video_ZS", "intraday_ZS_15m", "intraday_ZS_15m_2"]),
    "ZC": (850, ["video_ZC_15m_2"]),
    "ZW": (1350, ["intraday_ZW_5m", "intraday_ZW_15m"]),
    "ZL": (1700, ["video_ZL_5m", "video_ZL_15m_2"]),
    "CC": (2400, ["intraday_CC_15m"]),
    "SB": (1050, ["video_SB_15m"]),
}
NAMES = {"MNQ": "Nasdaq", "MES": "S&P 500", "MYM": "Dow", "M2K": "Russell 2000", "NKD": "Nikkei", "MGC": "Gold", "MCL": "Crude oil", "ZS": "Soybeans",
         "ZC": "Corn", "ZW": "Wheat", "ZL": "Soybean oil", "CC": "Cocoa", "SB": "Sugar"}
FAMILY = {**{s: "Index futures" for s in ("MNQ", "MES", "MYM", "M2K", "NKD")}, "MGC": "Metals & energy", "MCL": "Metals & energy",
          **{s: "Grains & softs" for s in ("ZS", "ZC", "ZW", "ZL", "CC", "SB")}}


def market(inst: str):
    """(all in one process per market) -> the group of the page"""
    sys.path.insert(0, str(DST / "engine"))
    import intraday_strategy
    import mr_engine as mr
    import video_strategy

    from desk.grains.sessions import OPEN
    from desk.meanrev.series import compact
    from tools.deploy_grains import reference
    mr.DATA = SRC.parent / "data"
    risk, ids = LIST[inst]; mk = mr.Market(inst); subs, AT = [], []; okb = mk.ok.copy()
    for n, sid in enumerate(ids, 1):
        y = yaml.safe_load((SRC / "general_v4" / f"{sid}.yaml").read_text(encoding="utf-8"))
        assert y["data"]["instrument"] == inst, sid
        eng = "video" if sid.startswith("video") else "intraday"; p = dict(y["strategy"], risk_usd=risk); bt = y["backtest"]
        assert all(not isinstance(v, (list, dict)) for v in p.values()) and not p.get("boost_x"), sid
        mk.ok = okb & ((mk.ny >= pd.Timestamp(str(bt["start"]))) & (mk.ny < pd.Timestamp(str(bt["end"])) + pd.Timedelta(days=1))).to_numpy()
        T, _ = mr.run(mk, p, y["costs"], (video_strategy if eng == "video" else intraday_strategy).signals)
        ny = mk.ny.to_numpy(); q = np.rint(T[:, 5] / (T[:, 2] * (T[:, 4] - T[:, 3]) * mk.pv - 2 * y["costs"]["commission"]))
        t = pd.DataFrame(dict(entry=ny[T[:, 0].astype(int)], exit=ny[T[:, 1].astype(int)], side=T[:, 2].astype(int), qty=q.astype(int), ep=T[:, 3], xp=T[:, 4],
                              usd=T[:, 5].round(2), reason=[mr.REASONS[int(k)] for k in T[:, 6]]))
        t.to_csv(BASE / "trades" / f"{sid}.csv", index=False); AT.append(t)
        p.pop("risk_usd")
        subs.append(dict(id=sid, tag=f"S{n}", tf=int(p["timeframe"]), engine="meanrev", direction=p.get("direction", "Both"),
                         y=dict(engine=eng, strategy=p, slippage_ticks=y["costs"].get("slippage_ticks", 1)), qcap=0,
                         max_qty=min(MOST, int(t[t.entry >= t.entry.max() - pd.DateOffset(years=3)].qty.max())),
                         max_day=2 * int(t.groupby(t.entry.dt.date).size().max()) + 1, ref=reference(t)))
    d = mr.load_1m(inst); d = d[d.t >= d.t.iloc[-1] - pd.DateOffset(years=YEARS)][["t", "open", "high", "low", "close", "volume"]].reset_index(drop=True)
    raw = mr.load_1m(inst, False); d["close_raw"] = raw.close.to_numpy(float)[-len(d):]
    d["t"] = d.t.astype("datetime64[ns, UTC]")
    d = compact(d, OPEN[inst]); d.to_parquet(BASE / f"{inst}.parquet", index=False); seed(inst)
    print(f"  {inst}: {len(subs)} strategies, most contracts {[s['max_qty'] for s in subs]}, {len(d):,} rows until {d.t.iloc[-1]:%Y-%m-%d %H:%M} UTC", flush=True)
    return dict(id=inst, name=f"{inst} · {NAMES[inst]}", inst=inst, family=FAMILY[inst], tf=min(s["tf"] for s in subs), risk_usd=risk, pine=[], subs=subs,
                ref=reference(pd.concat(AT)))


def seed(inst: str):
    from desk.grains.sessions import OPEN
    from desk.meanrev.series import SEED, compact
    d = compact(pd.read_parquet(BASE / f"{inst}.parquet"), OPEN[inst], 0)
    for c in ("open", "high", "low", "close", "close_raw"):
        d[c] = d[c].astype(float).round(6)
    SEED.mkdir(parents=True, exist_ok=True); d.to_parquet(SEED / f"{inst}.parquet", index=False, compression="zstd")


def main():
    (DST / "engine").mkdir(parents=True, exist_ok=True); (BASE / "trades").mkdir(parents=True, exist_ok=True)
    for f in FILES:
        shutil.copy2(SRC / f, DST / "engine" / f)
    (DST / "engine" / "SOURCE_HASHES.txt").write_text(f"# copied from {SRC}\n" + "".join(
        f"{hashlib.sha256((SRC / f).read_bytes()).hexdigest()[:16]}  {f}\n" for f in FILES), encoding="utf-8")
    with ProcessPoolExecutor(5) as ex:
        out = list(ex.map(market, LIST))
    (DST / "deployed.json").write_text(json.dumps(dict(source=str(SRC), deployed=pd.Timestamp.now().isoformat(timespec="seconds"), groups=out), indent=1),
                                       encoding="utf-8")
    print(f"{len(out)} markets, {sum(len(g['subs']) for g in out)} strategies, net ${sum(g['ref']['net'] for g in out):,}")


if __name__ == "__main__":
    main()
