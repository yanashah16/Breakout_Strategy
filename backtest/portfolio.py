"""
Per-instrument portfolio backtest: every desk strategy of a market, together, over the whole period.

    python backtest/portfolio.py                          # ES NQ GC CL, 2016-10-14 -> 2026-10-14, live stop caps
    python backtest/portfolio.py --markets NQ --slip 1

Strategies = backtest/strategies (the desk cards + their live stop_cap) plus cards only in ../strategies
(nq-box-breakout, nq-po-5m). Scenarios: "card" = the live cap (same as "off" for cards without one), "off" = no cap.
$ per micro contract (card quantities). Output: backtest/results/<time>_portfolio_trades.csv (one row per trade).
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import run as R  # noqa: E402

LIVE = HERE.parent / "strategies"


def cards_for(markets):
    have = {}
    for f in sorted(R.STRATS.glob("*/*.yaml")) + sorted(LIVE.glob("*/*.yaml")):
        c = yaml.safe_load(f.read_text(encoding="utf-8"))
        if c["signal"] in markets and c["id"] not in have:
            have[c["id"]] = c
    return list(have.values())


def run_po(card, D):
    from desk.logic import po as PO
    P = PO.P
    p = PO.full_params(card["logic"])
    inst = card["signal"]
    pv, tick = R.B2.SPECS[inst]
    cfg = {"data": {"instrument": inst}, "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "point_value": pv, "tick": tick, "slippage_ticks": D.slip}}
    m1 = D.get(("box", inst), lambda: D.m1(R.B2, inst, 120))
    mm, day, minsess, s0 = PO.session_minutes(m1, p["session"])
    Dp = P.Data(mm, day, minsess, s0, int(p["timeframe"]), p["session"])
    _, T = P.run(Dp, p, cfg, True, True)
    tt = Dp.time.tz_localize(R.NY) if Dp.time.tz is None else Dp.time.tz_convert(R.NY)
    trs = {}
    for r in T:
        if int(r[7]) == 7:                       # still open at the end of the data
            continue
        k = (int(r[0]), int(r[2]))
        tr = trs.setdefault(k, {"t": tt[int(r[0])], "exit_t": tt[int(r[1])], "side": int(r[2]), "entry": float(r[4]),
                                "stop_pts": np.nan, "pnl": 0.0, "rev": False})
        tr["pnl"] += float(r[6])
        tr["exit_t"] = max(tr["exit_t"], tt[int(r[1])])
    lst = list(trs.values())
    return {"card": lst, "off": lst}, pv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", nargs="*", default=["ES", "NQ", "GC", "CL"])
    ap.add_argument("--start", default="2016-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--slip", type=float, default=0.0)
    ap.add_argument("--comm", type=float, default=0.0)
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    cards = cards_for(set(a.markets))
    order = {"box": 0, "po": 0, "flatzone": 1, "lines": 2, "patterns": 3}
    cards.sort(key=lambda c: (c["signal"], order.get(c["engine"], 9), c["id"]))
    D = R.Data(a.start, a.end, a.comm, a.slip)
    R.OUT.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{a.tag}" if a.tag else "")
    rows = []
    print(f"{len(cards)} strategies {a.start} -> {a.end}", flush=True)
    for card in cards:
        t0 = time.time()
        try:
            if card["engine"] == "po":
                res, pv = run_po(card, D)
                sized, p = False, card["logic"]
            else:
                p = R.params(card)
                sc = {"off": (0.0, 0, 0.0)}
                own = card.get("stop_cap") or {}
                if own.get("pct"):
                    if own.get("tighten_above"):
                        sc["card"] = (float(own["pct"]), 3, float(own["tighten_above"]))
                    else:
                        sc["card"] = (float(own["pct"]), R.MODES[str(own.get("mode", "tighten"))],
                                      float(own.get("skip_above") or 0))
                res, pv = R.RUN[card["engine"]](card, p, D, sc)
                if "card" not in res:
                    res["card"] = res["off"]
                sized = bool(p.get("risk_usd")) or bool(p.get("risk_trade_usd"))
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"{card['id']:30} FAILED {type(exc).__name__}: {exc}", flush=True)
            continue
        mpv = R.micro_pv(card)
        scale = 1.0 if (sized or not mpv) else mpv / pv
        for name, trs in res.items():
            for x in trs:
                rows.append({"market": card["signal"], "id": card["id"], "name": card["name"], "engine": card["engine"],
                             "setup": (card.get("logic") or {}).get("setup", card["engine"]), "scenario": name,
                             "sized": sized, **x, "usd": x["pnl"] * scale})
        n = len(res["card"])
        net = sum(x["pnl"] for x in res["card"]) * scale
        print(f"{card['signal']} {card['id']:30} {n:5d} trades  net ${net:,.0f}  ({time.time() - t0:.0f}s)", flush=True)
    out = R.OUT / f"{stamp}_portfolio_trades.csv"
    pd.DataFrame(rows).to_csv(out, index=False)
    print("written", out)


if __name__ == "__main__":
    main()
