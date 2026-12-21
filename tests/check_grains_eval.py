"""Does the live evaluator (desk/grains/evalcore.py) hold what the backtest held? For N past moments per market the
sub-strategies are evaluated on the data up to that moment only and compared with the backtest's trade list
(FINAL_STRATEGIES/results/trades): same side, same entry bar, flat when flat.

    python tests/check_grains_eval.py <kit|grains|desk> <SYM> [moments=12] [seed=1]
"""
from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk.grains.evalcore import start as start_engine  # noqa: E402
from desk.grains.sessions import last_boundary  # noqa: E402


def main():
    eng, inst = sys.argv[1], sys.argv[2]
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 12
    rnd = random.Random(int(sys.argv[4]) if len(sys.argv) > 4 else 1)
    dep = json.loads((ROOT / "desk/grains/deployed.json").read_text(encoding="utf-8"))
    subs = [(s, g["tf"]) for g in dep["groups"] if g["inst"] == inst for s in g["subs"] if s["engine"] == eng]
    m1 = pd.read_parquet(ROOT / "data/grains_base" / f"{inst}.parquet")
    TR = {s["id"]: pd.read_csv(Path(dep["source"]) / "results/trades" / f"{s['id']}.csv", parse_dates=["entry", "exit"]) for s, _ in subs}
    E = start_engine(eng, ROOT / "data" / "vix.csv" if (ROOT / "data" / "vix.csv").exists() else Path(dep["source"]).parent / "data/iv/VIX.csv")
    ny = m1.t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    hi = len(m1) - 2000; lo = max(int(len(m1) * 0.85), 0)
    ok = bad = 0; opened = 0; secs = []; out = []; orders = 0
    for _ in range(n):
        k = rnd.randrange(lo, hi); now = ny.iloc[k].to_pydatetime()
        by = {}
        for s, tf in subs:
            by.setdefault(last_boundary(inst, now, tf), []).append((s, tf))
        for asof, lst in by.items():
            m = m1[ny < asof].reset_index(drop=True); t0 = time.perf_counter()
            R = E.run(inst, m, asof, [(s["id"], s["y"], 1000.0, s["qcap"], None, True) for s, _ in lst]); secs.append((time.perf_counter() - t0) / len(lst))
            for s, tf in lst:
                r = R[s["id"]]; T = TR[s["id"]]; step = pd.Timedelta(minutes=tf)
                if "error" in r:
                    bad += 1; out.append((s["id"], str(asof), "ERROR", r["error"][-300:])); continue
                b = r["book"]; orders += len(r["entries"]) + (r["next"] is not None)
                # kit / desk rows carry bar open times, grains rows minutes
                if eng == "grains" or s["id"].startswith("KC_bk"):
                    o = T[(T.entry < asof) & (T.exit >= asof)]
                else:
                    o = T[(T.entry + step <= asof) & (T.exit + step > asof)]
                want = int(o.side.iloc[-1]) if len(o) else 0; have = b["side"] if b else 0
                if want or have:
                    opened += 1
                # an entry at the very next minute's open is already in the evaluator's book
                # ... and so is an exit at that open
                if want == have or (b and b["fresh"] and not want) or (not b and len(o) and o.exit.iloc[-1] == asof):
                    ok += 1
                else:
                    bad += 1; out.append((s["id"], str(asof), f"backtest {want}", f"live {have}", str(o.entry.iloc[-1]) if len(o) else "", str(o.exit.iloc[-1]) if len(o) else "", b and (b["started"], b["pos"], b["stop"])))
    print(f"{eng} {inst}: {len(subs)} subs x {n} moments: {ok} same, {bad} differ ({opened} with an open trade, {orders} working orders); {1000 * sum(secs) / len(secs):.0f} ms per sub")
    for r in out[:14]:
        print("  ", *r)


if __name__ == "__main__":
    main()
