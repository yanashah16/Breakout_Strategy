"""
Phase Oscillator cards (engine: po) from the box2 po results in nq_wae_backtest/box2/best_cap/.

    python tools/import_po.py

Writes strategies/po/<id>.yaml with the frozen settings; the header keeps the backtest numbers.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT.parent / "nq_wae_backtest" / "box2" / "best_cap"
OUT = ROOT / "strategies" / "po"
# (file, id, family, short name, markets) - po results with backtest net/DD above ~16, stop <= 0.5 % (2026-11-27)
CARDS = [
    ("po_NKD_c5_tf5.yaml", "nikkei-po-5m", "Nikkei 225", "Nikkei PO 5m", ["NKD"]),
    ("po_NQ_c5_grp.yaml", "nq-po-5m", "Nasdaq", "Nasdaq PO 5m", ["MNQ", "NQ"]),
]


def words(p):
    lv = {"extreme": "+-100", "extended": "+-61.8", "zero": "0"}[p["signal"]]
    enter = (f"Phase Oscillator (EMA {p['ema_len']}, {p['atr_mult']} x ATR {p['atr_len']}, smoothed {p['smooth_len']}) "
             f"on {p['timeframe']}-minute candles crosses {lv}: 4 contracts in, at the next candle's open. Entries only "
             f"for candles opening {p['entry_window']} New York, with every Supertrend ready.")
    f = [k for k in p if k.startswith("f_") and k != "f_min_score" and p[k] is not None]
    if f:
        enter += f" Entry conditions: {', '.join(x[2:] for x in f)}."
    ex = "C1 leaves on the oscillator exit rule (" + str(p["exit_rule"]) + ")"
    if p.get("trail_pct") is not None:
        ex += f", or its trailing stop (active at +{p['trail_pct']} %, trails by the same distance)"
    ex += (f". C2 / C3 / C4 leave when the Supertrend ({p['st_factor']}, {p['st_atr_len']}) of the {p['tf2']} / {p['tf3']}"
           f" / {p['tf4']}-minute candles turns, after C1 is out (their stop then at break-even).")
    if p.get("hard_stop_pct") is not None:
        ex += f" Stop {p['hard_stop_pct']} % from the entry"
        if p.get("short_hard_stop_pct") is not None:
            ex += f" (shorts {p['short_hard_stop_pct']} %)"
        ex += "."
    if p.get("max_hold_hours"):
        ex += f" Closed after {p['max_hold_hours']} market hours."
    return enter, ex


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for fn, cid, fam, short, markets in CARDS:
        path = SRC / fn
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
        p = dict(cfg["strategy"])
        inst = cfg["data"]["instrument"]
        head = [ln.rstrip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.startswith("#")]
        enter, ex = words({**{"short_hard_stop_pct": None, "trail_pct": None, "hard_stop_pct": None,
                              "max_hold_hours": None, "exit_rule": "opposite"}, **p})
        q = int(p.get("qty") or 1)
        card = {"id": cid, "name": short, "family": fam, "signal": inst, "markets": markets,
                "pattern": "Phase Oscillator, 4 legs, Supertrend runners",
                "summary": f"Phase Oscillator breakout on {p['timeframe']}-minute candles, 4 legs, long and short.",
                "how_it_enters": enter, "how_it_exits": ex, "experimental": False,
                "default_qty": [q, q, q, q], "engine": "po",
                "source": f"nq_wae_backtest/box2/best_cap/{fn}", "data": {}, "logic": p}
        text = "\n".join([f"# {card['name']}  -  from {card['source']} (backtest: research/po_backtest.py, bar magnifier on)",
                          "# Research notes:"] + head) + "\n"
        text += yaml.safe_dump(card, sort_keys=False, allow_unicode=True, width=120)
        (OUT / f"{cid}.yaml").write_text(text, encoding="utf-8")
        print(f"{cid:24s} {inst} qty {card['default_qty']}")


if __name__ == "__main__":
    main()
