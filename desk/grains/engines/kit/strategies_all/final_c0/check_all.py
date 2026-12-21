"""Re-run every final pick and compare with picks.csv (trades and net/DD must match).

    python final_c0\check_all.py            (from bt\strategies_all)
    python final_c0\check_all.py KC         (one market only)

Prints one line per strategy and a PASS / FAIL count; writes final_c0\check_all.csv.
"""
import os
import sys
import time
from pathlib import Path

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent; ROOT = HERE.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(HERE)); os.chdir(ROOT)
import run as RUN          # noqa: E402
import collect_c0          # noqa: E402


def main():
    only = set(a.upper() for a in sys.argv[1:])
    P = pd.read_csv(HERE / "picks.csv")
    if only: P = P[P.inst.isin(only)]
    P = P.sort_values(["inst", "name"])
    rows, t0 = [], time.time()
    for r in P.itertuples():
        y = yaml.safe_load((ROOT / r.yaml).read_text(encoding="utf-8"))
        try:
            if "engine" in y:
                st, _ = collect_c0.bk_trades(y); n, ndd = st["n"], st["ndd"]
            else:
                s, _ = RUN.run_one(dict(y)); n, ndd = int(s["n_all"]), float(s["ndd_all"])
            ok = n == r.trades and abs(ndd - r.ndd) <= 0.02
        except Exception as e:                                   # noqa: BLE001
            n, ndd, ok = -1, float("nan"), False
            print("  error:", repr(e)[:200])
        rows.append(dict(name=r.name, trades_expected=r.trades, trades=n, ndd_expected=r.ndd, ndd=round(ndd, 2), ok=ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {r.name:40s} trades {n:5d} (expected {r.trades:5d})  net/DD {ndd:6.2f} (expected {r.ndd:6.2f})", flush=True)
    D = pd.DataFrame(rows); D.to_csv(HERE / "check_all.csv", index=False)
    print(f"\n{int(D.ok.sum())} PASS, {int((~D.ok).sum())} FAIL of {len(D)}  ({time.time() - t0:.0f} s)  -> {HERE / 'check_all.csv'}")


if __name__ == "__main__":
    main()
