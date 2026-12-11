"""
Import the stock pattern strategies (nq_wae_backtest/stocks/nq5_opt, set15_v2.pkl = the 88 strategies of PINE_FINAL)
into config/stock_patterns.json, the list the Stock Patterns page trades.

    python tools/import_stock_patterns.py [path/to/set15_v2.pkl]

Each strategy = one stock x one setting of Classic / Active / Swift Flag (patterns engine) or FlatZone hi / FZ Select
(flatzone engine), with its own chart timeframe (1-15 minutes). The settings are normalised exactly as the research
evaluated them (stocks/nq5_opt/opt.py to_params + core.Evaluator.full): legs -> qty1 / qty2 (no runner = no trail),
flat zone qty_tiers off. risk_usd is NOT part of the logic: the desk sizes every trade from the row's "Risk $".
Every card is built with the live logic once, so a setting the live engine cannot run fails here, not at 09:30.
"""
from __future__ import annotations

import json
import pickle
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk import logic as L  # noqa: E402
from desk.stockpat import catalog as C  # noqa: E402  (registers the stock symbols with the research engines)

DEFAULT_SRC = ROOT.parent / "nq_wae_backtest" / "stocks" / "nq5_opt" / "set15_v2.pkl"
OUT = ROOT / "config" / "stock_patterns.json"

ENGINE = {"Classic Flag": "patterns", "Active Flag": "patterns", "Swift Flag": "patterns",
          "FlatZone hi": "flatzone", "FZ Select": "flatzone"}
ORIGIN = {"Classic Flag": "NQ_v5", "Active Flag": "NQ_v1", "Swift Flag": "extra_NQ_a",
          "FlatZone hi": "NQ flat zone hi", "FZ Select": "NQ flat zone lo"}


def logic_of(strat: str, setting: dict) -> dict:
    s = dict(setting)
    s.pop("risk_usd", None)                       # sizing lives in the desk (Risk $ per row)
    if ENGINE[strat] == "patterns":
        import patterns_backtest as R
        if "legs" in s:
            s["qty1"], s["qty2"] = (int(x) for x in s.pop("legs"))
            if s["qty2"] == 0:
                s["trail"] = False
        s["setup"] = "flag"
        allowed = {**R.COMMON, **R.SETUP_KEYS["flag"], **R.FLAG_EXTRA}
        extra = {k: v for k, v in s.items() if k not in allowed}
        if any(v is not None for v in extra.values()):
            raise ValueError(f"settings the flag engine does not know: { {k: v for k, v in extra.items() if v is not None} }")
        return {k: v for k, v in s.items() if k in allowed}
    import flatzone_backtest as F
    s["qty_tiers"] = None
    extra = {k: v for k, v in s.items() if k not in F.DEFAULTS}
    if any(v is not None for v in extra.values()):
        raise ValueError(f"settings the flat zone engine does not know: { {k: v for k, v in extra.items() if v is not None} }")
    return {k: v for k, v in s.items() if k in F.DEFAULTS}


def main():
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    B = pickle.load(open(src, "rb")).reset_index(drop=True)
    out, seen = [], set()
    for r in B.itertuples():
        setting = json.loads(r.setting)
        lg = logic_of(r.strat, setting)
        direction = str(r.direction)
        sid = C.make_id(r.sym, r.strat, int(r.tf), direction)
        if sid in seen:
            raise SystemExit(f"duplicate strategy id {sid}")
        seen.add(sid)
        tr = r.trades
        years = sorted(set(tr.t.dt.year)) if len(tr) else []
        card = {
            "id": sid, "stock": r.sym, "family": r.strat, "timeframe": int(r.tf), "direction": direction,
            "engine": ENGINE[r.strat], "origin": ORIGIN[r.strat], "search": r.src, "logic": lg,
            # flags: higher-timeframe candles start 09:30 New York (= TradingView), as every search that produced
            # these settings ran them (opt2 / opt3 / study4 / select2.verify: core.flag_cfg htf_anchor "09:30")
            "htf_anchor": "09:30" if ENGINE[r.strat] == "patterns" else None,
            "backtest": {"trades": int(r.n), "per_year": int(r.per_yr), "win_pct": float(r.win), "pf": float(r.pf),
                         "net_usd": int(r.net_usd), "dd_usd": int(r.dd_usd), "net_dd": float(r.nd),
                         "years_positive": r.ypos, "from": str(tr.t.min().date()) if len(tr) else None,
                         "to": str(tr.t.max().date()) if len(tr) else None, "years": len(years)},
        }
        L.make(C.card(card))                      # the live logic must build
        out.append(card)
    out.sort(key=lambda c: (c["stock"], c["timeframe"], c["family"], c["direction"]))
    doc = {"_about": "Stock pattern strategies (nq_wae_backtest/stocks/nq5_opt set15_v2 = PINE_FINAL). "
                     "Backtest 2016-11..2026-10, $1,000 risk per trade, $0.005/share + 1 cent slippage. "
                     "Made by tools/import_stock_patterns.py - do not edit by hand.",
           "source": str(src.name), "strategies": out}
    OUT.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    by = {}
    for c in out:
        by[c["stock"]] = by.get(c["stock"], 0) + 1
    print(f"{len(out)} strategies -> {OUT}")
    print("  " + ", ".join(f"{k} {v}" for k, v in sorted(by.items())))


if __name__ == "__main__":
    main()
