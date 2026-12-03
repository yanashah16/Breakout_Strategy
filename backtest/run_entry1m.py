"""Entry on the chart-bar CLOSE (live today) vs on the first 1-minute close beyond the level (experiment).

    python backtest/run_entry1m.py                          # box strategies, last 3 years, no costs
    python backtest/run_entry1m.py --only nikkei --start 2016-10-14 --slip 1

Uses backtest/engines_1m/ (copies of engines/ with an `e1m` switch, see engines_1m/make_*_1m.py) and the cards
in backtest/strategies/. Each strategy runs with its card's own stop cap when it has one (the live setting),
else without a cap. Output: one table, close vs 1m, + backtest/results/<time>_entry1m_summary.csv / _trades.csv.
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
import box2_backtest as B2x  # noqa: E402  (the 1m copy is imported first: run.py then uses it)

sys.path.insert(0, str(HERE))
import run as R  # noqa: E402

E1M = 10            # scenario mode + 10*k = the same scenario with the 1-minute entry, extra buffer EXTRA[k-1] ATR
EXTRA = [0.0, 0.25, 0.5, 1.0]


def _wrap(mod):
    sim = mod.simulate

    def simulate(*a):
        a = list(a)
        e1m, x = 0, 0.0
        if int(a[-2]) >= E1M:
            k = int(a[-2]) // E1M                 # 1.. = index into EXTRA
            a[-2] = int(a[-2]) % E1M
            e1m, x = 1, EXTRA[k - 1]
        return sim(*a, e1m, x)
    mod.simulate = simulate


_wrap(B2x)
assert R.B2 is B2x, "run.py did not pick up the 1m engine copy"
ENGINES = {"box"}                    # engines with a 1m switch so far


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", default=["box"])
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--comm", type=float, default=0.0)
    ap.add_argument("--slip", type=float, default=0.0)
    a = ap.parse_args()
    cards = [c for c in R.load_strategies(a.only) if c["engine"] in ENGINES]
    if not cards:
        raise SystemExit(f"no strategy with a 1m switch matches (engines so far: {sorted(ENGINES)})")
    cards.sort(key=lambda c: (c["signal"], c["id"]))
    D = R.Data(a.start, a.end, a.comm, a.slip)
    rows, all_tr = [], []
    print(f"{len(cards)} strategies, {a.start} -> {a.end}, slip {a.slip:g} ticks, comm {a.comm:g}\n", flush=True)
    t_all = time.time()
    for card in cards:
        t0 = time.time()
        p = R.params(card)
        own = card.get("stop_cap") or {}
        if own.get("pct"):
            if own.get("tighten_above"):
                base = (float(own["pct"]), 3, float(own["tighten_above"]))
            else:
                base = (float(own["pct"]), R.MODES[str(own.get("mode", "tighten"))], float(own.get("skip_above") or 0))
            cap = f"cap {own['pct']}% {own.get('mode', 'tighten')}"
        else:
            base, cap = (0.0, 0, 0.0), "no cap"
        sc = {"close": base}
        for k, x in enumerate(EXTRA, 1):
            sc["1m" if x == 0 else f"1m+{x:g}atr"] = (base[0], base[1] + E1M * k, base[2])
        res, pv = R.RUN[card["engine"]](card, p, D, sc)
        sized = bool(p.get("risk_usd")) or bool(p.get("risk_trade_usd"))
        mpv = R.micro_pv(card)
        scale = 1.0 if (sized or not mpv) else mpv / pv
        line = []
        for name, trs in res.items():
            st = R.stats(trs, scale)
            rows.append({"id": card["id"], "market": card["signal"], "tf": p.get("timeframe"), "cap": cap,
                         "entry": name, **st})
            all_tr += [{"id": card["id"], "mode": name, **x, "usd": x["pnl"] * scale} for x in trs]
            line.append(f"{name}: {st.get('trades', 0)}t ${st.get('net', 0):,} dd ${st.get('max_dd', 0):,}")
        print(f"{card['id']:28} " + " | ".join(line) + f"  ({time.time() - t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    R.OUT.mkdir(exist_ok=True)
    df.to_csv(R.OUT / f"{stamp}_entry1m_summary.csv", index=False)
    pd.DataFrame(all_tr).to_csv(R.OUT / f"{stamp}_entry1m_trades.csv", index=False)
    w = df.pivot_table(index=["id", "market", "tf", "cap"], columns="entry",
                       values=["trades", "net", "max_dd", "net_dd", "win%", "avg"], aggfunc="first")
    out = pd.DataFrame({
        "trades close": w["trades"]["close"], "trades 1m": w["trades"]["1m"],
        "net close": w["net"]["close"], "net 1m": w["net"]["1m"],
        "net chg %": ((w["net"]["1m"] - w["net"]["close"]) / w["net"]["close"].abs() * 100).round(0),
        "dd close": w["max_dd"]["close"], "dd 1m": w["max_dd"]["1m"],
        "net/dd close": w["net_dd"]["close"], "net/dd 1m": w["net_dd"]["1m"],
        "win% close": w["win%"]["close"], "win% 1m": w["win%"]["1m"],
    }).reset_index().sort_values("net/dd close", ascending=False)
    out["better?"] = np.where(out["net/dd 1m"] > out["net/dd close"] * 1.05, "1m better",
                              np.where(out["net/dd 1m"] < out["net/dd close"] * 0.95, "close better", "same"))
    pd.set_option("display.width", 260)
    print("\n" + out.to_string(index=False))
    print(f"\n{time.time() - t_all:.0f}s. written: {R.OUT / (stamp + '_entry1m_summary.csv')} (+ _trades.csv)")


if __name__ == "__main__":
    main()
