"""Deploy the combined strategies of FINAL_STRATEGIES to the Grains page.

    python tools/deploy_grains.py [FINAL_STRATEGIES folder]      (default ..\\nq_wae_backtest\\FINAL_STRATEGIES)

Takes every enabled strategy of strategies.csv whose combined Pine exists (a deleted Pine = not deployed) and writes
  desk/grains/engines/             the research engines, copied as they are (SOURCE_HASHES.txt)
  desk/grains/deployed.json        combined strategies -> sub-strategies (settings, size cap, backtest reference)
  data/grains_base/<SYM>.parquet   the last 430 days of 1-minute research data (warm-up of the indicators)
Restart the desk afterwards. Switches, risk and fills (state/grains) are kept.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT.parent / "nq_wae_backtest" / "FINAL_STRATEGIES"
DST = ROOT / "desk" / "grains"
KIT = ["box", "breakout_study", "others", "patterns", "triangle", "strategies_all"]
PV = {"ZS": 50.0, "ZC": 50.0, "ZW": 50.0, "ZL": 600.0, "ZM": 100.0, "KC": 375.0, "CC": 10.0, "SB": 1120.0}
NAMES = {"ZS": "Soybeans", "ZC": "Corn", "ZW": "Wheat", "ZL": "Soybean oil", "ZM": "Soybean meal", "KC": "Coffee", "CC": "Cocoa",
         "SB": "Sugar"}
WINDOW = {"ZS_5m_p2_night_day": 45, "ZS_5m_night_open_limit": 45, "ZS_15m_candle_dip": 60}
DAYS = 430


def engines() -> int:
    E = DST / "engines"; seen = set()
    skip = shutil.ignore_patterns("__pycache__", "*.csv", "*.pkl", "*.parquet", "cache", "results*", "data", "*.png", "*.log", "*.md")

    def cp(a, b):
        seen.add(Path(b).resolve())
        return shutil.copy2(a, b)
    for a, b in [(SRC / "engine" / "kit" / d, E / "kit" / d) for d in KIT] + [
            (SRC / "engine" / "grains" / "grains" / "live", E / "grains" / "grains" / "live"), (SRC / "engine" / "desk", E / "desk")]:
        shutil.copytree(a, b, ignore=skip, copy_function=cp, dirs_exist_ok=True)
    for f in E.rglob("*"):                             # files the research engines do not have any more
        if f.is_file() and "__pycache__" not in f.parts and f.resolve() not in seen:
            f.unlink()
    L = [f"{hashlib.sha256(f.read_bytes()).hexdigest()[:16]}  {f.relative_to(E).as_posix()}" for f in sorted(E.rglob("*")) if f.is_file() and "__pycache__" not in f.parts]
    (E / "SOURCE_HASHES.txt").write_text(f"# copied from {SRC / 'engine'}\n" + "\n".join(L) + "\n", encoding="utf-8")
    return len(L)


def pines(grp: str) -> dict:
    """engine -> the Pine script its subs are in (only scripts that exist)"""
    P = SRC / "pine" / "strategy"
    std = f"{grp}_combined_strategy"
    names = {"kit": std, "grains": std, "desk": std if grp.endswith("_1D") else f"{grp}_desk_combined_strategy"}
    if grp == "KC_1m":
        names, P = {"kit": "KC_bk_pivot_R1_day_session_a"}, SRC / "pine" / "single"
    return {e: n for e, n in names.items() if (P / f"{n}.pine").exists()}


def trades(sid: str) -> pd.DataFrame:
    """whole contracts at TP1 (tools/whole_contracts.py) where they exist: what the live desk can really trade"""
    f = SRC / "results" / "trades_whole" / f"{sid}.csv"
    return pd.read_csv(f if f.exists() else SRC / "results" / "trades" / f"{sid}.csv", parse_dates=["entry", "exit"])


def reference(t: pd.DataFrame) -> dict:
    """what the backtest says, for the analysis panel: per trade (all years) and per month (the last 3 years)"""
    t = t.sort_values("exit"); u = t.usd.to_numpy(); e = np.cumsum(u)
    dd = float(np.max(np.maximum.accumulate(np.maximum(e, 0)) - e)); los = -float(u[u < 0].sum())
    r = t[t.exit >= t.exit.max() - pd.DateOffset(years=3)]; m = r.groupby(r.exit.dt.to_period("M")).usd.sum()
    return dict(trades=len(t), net=round(float(u.sum())), dd=round(dd), nd=round(float(u.sum()) / dd, 2) if dd else None,
                win=round(float((u > 0).mean() * 100), 1), pf=round(float(u[u > 0].sum()) / los, 2) if los else None, avg=round(float(u.mean()), 1),
                since=str(t.entry.min().date()), until=str(t.exit.max().date()), m3_trades=round(len(r) / 36, 1),
                m3_net=round(float(r.usd.sum()) / 36), m3_worst=round(float(m.min())), m3_up=round(float((m > 0).mean() * 100)))


def groups():
    S = pd.read_csv(SRC / "strategies.csv"); S = S[S.enabled == 1]
    out, skipped = [], []
    for grp, G in S.groupby("group", sort=False):
        have, subs, T = pines(grp), [], []
        G = G.sort_values(["engine", "id"], key=lambda c: c.replace("desk", "z_desk") if c.name == "engine" else c)
        for n, r in enumerate(G.itertuples(), 1):
            if r.engine not in have:
                skipped.append(r.id)
                continue
            y = yaml.safe_load((SRC / r.file).read_text(encoding="utf-8"))
            for k in ("info", "expected", "v2", "min_trades", "data_period"):
                y.pop(k, None)
            if r.id in WINDOW:
                y["window_days"] = WINDOW[r.id]
            t = trades(r.id); qcap = 0; T.append(t)
            if "risk_pts" in t and t.risk_pts.notna().all():       # 3 x the median size, as the backtest's trade export
                qcap = int(3 * max(1.0, float(np.median(np.maximum(1, np.floor(1000.0 / (t.risk_pts * PV[r.inst]) + 0.5))))))
            mq = int(t.qty.abs().max()) or 3                       # hard limit: the most it ever held in the backtest (KC pivot: no sizes there)
            qcap = min(qcap or mq, mq) if r.engine == "kit" else 0
            subs.append(dict(id=r.id, tag=f"S{n}", engine=r.engine, direction=r.direction, y=y, qcap=qcap, max_qty=mq,
                             max_day=2 * int(t.groupby(t.entry.dt.date).size().max()) + 1, ref=reference(t)))
        if subs:
            tf, inst = int(G.tf.iloc[0]), G.inst.iloc[0]
            out.append(dict(id=grp, name=f"{inst} {'1D' if tf == 1440 else f'{tf}m'} combined", inst=inst, family=NAMES[inst], tf=tf,
                            pine=sorted({have[s["engine"]] for s in subs}), subs=subs, ref=reference(pd.concat(T))))
    order = list(NAMES)
    out.sort(key=lambda g: (order.index(g["inst"]), g["tf"]))
    return out, skipped


def base(insts):
    sys.path[:0] = [str(SRC / "engine" / "kit" / "box"), str(SRC / "engine" / "kit" / "others")]
    from box_backtest import load_big
    B = ROOT / "data" / "grains_base"; B.mkdir(parents=True, exist_ok=True)
    for s in insts:
        a = load_big(s, True); a["close_raw"] = load_big(s, False).close.to_numpy(float)
        a = a[a.t >= a.t.iloc[-1] - pd.Timedelta(days=DAYS)].reset_index(drop=True)
        a.to_parquet(B / f"{s}.parquet", index=False)
        print(f"  {s}: {len(a):,} minutes until {a.t.iloc[-1]:%Y-%m-%d %H:%M} UTC", flush=True)


def main():
    out, skipped = groups()
    n = engines()
    (DST / "deployed.json").write_text(json.dumps(dict(source=str(SRC), deployed=pd.Timestamp.now().isoformat(timespec="seconds"),
                                                       groups=out), indent=1), encoding="utf-8")
    base(sorted({g["inst"] for g in out}))
    print(f"{len(out)} combined strategies, {sum(len(g['subs']) for g in out)} sub-strategies, {n} engine files"
          + (f"; no Pine, not deployed: {skipped}" if skipped else ""))


if __name__ == "__main__":
    main()
