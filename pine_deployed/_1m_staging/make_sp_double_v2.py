"""Build the 1m Pine of sp-double-measured-v2 (S&P Double Top/Bottom 10m v2) from the 1m Pine of sp-double-measured.

    python pine_deployed/_1m_staging/make_sp_double_v2.py      # -> pine_deployed/ES/S&P Double Top-Bottom 10m v2.pine

Source: the archived 1m Pine of the old card (_pattern_desk_archive_2026-12-03/pattern_desk/pine_deployed/removed_2026-12-03/ES/S&P Double Top-Bottom 5m.pine,
built by make_patterns_1m.py). Every change is asserted:
  * input defaults = the v2 card's logic (strategies/double/sp-double-measured-v2.yaml), signal timeframe 10
  * two inputs the old card did not need, with the Python rules of backtest/engines/patterns_backtest.py:
      direction  Long only | Short only | Both  (Python: the other side's levels are dropped)
      ADX filter chart ADX(14) (ta.dmi(14, 14) = Python adx_ind) at the signal bar between min and max (0 = off)
  * title / header notes. Engine, pattern code and fill rules are unchanged.
Run set_titles.py afterwards is NOT needed (the title is written here in its final form).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
PD = HERE.parent
ROOT = PD.parent
SRC = PD.parent.parent / "_pattern_desk_archive_2026-12-03" / "pattern_desk" / "pine_deployed" / "removed_2026-12-03" / "ES" / "S&P Double Top-Bottom 5m.pine"
OUT = PD / "ES" / "S&P Double Top-Bottom 10m v2.pine"
CARD = ROOT / "strategies" / "double" / "sp-double-measured-v2.yaml"


def sub1(text, old, new, regex=False):
    n = len(re.findall(old, text, re.M)) if regex else text.count(old)
    assert n == 1, (old, n)
    return re.sub(old, new, text, count=1, flags=re.M) if regex else text.replace(old, new, 1)


def setin(text, var, value):
    """change the default of `var = input.xxx(<default>, ...`"""
    return sub1(text, rf"^({re.escape(var)}\s*=\s*input\.\w+\()([^,]+)(,)", rf"\g<1>{value}\g<3>", regex=True)


def main():
    lg = yaml.safe_load(CARD.read_text(encoding="utf-8"))["logic"]
    t = SRC.read_text(encoding="utf-8")
    # ---- inputs = the v2 card (only these differ from the old card; asserted against the card below)
    want = {"atrLen": lg["atr_len"], "pvBars": lg["pv_bars"], "minGap": lg["min_gap"], "maxGap": lg["max_gap"],
            "tolAtr": lg["tol_atr"], "heightAtr": lg["height_atr"], "priorAtr": lg["prior_atr"],
            "priorBars": lg["prior_bars"], "maxAge": lg["max_age"], "maxDay": lg["max_day_trades"],
            "slAtr": lg["sl_atr"], "minRiskPct": lg["min_risk_pct"], "tpMm": lg["tp_mm"], "tpR": lg["tp_r"],
            "qty1": lg["qty1"], "qty2": lg["qty2"], "voBoost": lg["vo_boost"], "buildBoost": lg["build_boost"],
            "bQty1": lg["boost_qty1"], "bQty2": lg["boost_qty2"], "trailR": lg["trail_r"], "tp2R": lg["tp2_r"],
            "sigTf": lg["timeframe"]}
    assert lg["tp_mode"] == "r" and lg["be_after_tp1"] and lg["trail"] and not lg.get("eth_tp_r") and not lg.get("trend_ema")
    for k, v in want.items():
        t = setin(t, k, v)
    # ---- direction + ADX filter (Python: patterns_backtest.py `direction`, double adx_min / adx_max)
    t = sub1(t, 'maxAge    = input.int(',
             'dirMode   = input.string("{d}", "Direction", options = ["Both", "Long only", "Short only"], group = G1)\n'
             'adxMin    = input.float(0, "Chart ADX(14) at the signal bar >= x (0 = off)", minval = 0, group = G1)\n'
             'adxMax    = input.float({x}, "Chart ADX(14) at the signal bar <= x (0 = off)", minval = 0, group = G1)\n'
             'maxAge    = input.int('.format(d=lg["direction"], x=lg.get("adx_max") or 0))
    t = sub1(t, "filt = passes()\n",
             "filt = passes()\n"
             "[_dip, _dim, adxV] = ta.dmi(14, 14)                     // Python adx_ind(h, l, c, 14, 14)\n"
             "adxOk = (adxMin <= 0 or adxV >= adxMin) and (adxMax <= 0 or adxV <= adxMax)\n")
    t = sub1(t, "lvL = not na(rawL) and filt ? rawL : na",
             'lvL = not na(rawL) and filt and adxOk and dirMode != "Short only" ? rawL : na')
    t = sub1(t, "lvS = not na(rawS) and filt ? rawS : na",
             'lvS = not na(rawS) and filt and adxOk and dirMode != "Long only" ? rawS : na')
    # ---- title + notes
    t = sub1(t, 'strategy("S&P Double Top/Bottom 5m [1m chart]", shorttitle = "S&P Double Top/Bottom 5m"',
             'strategy("S&P Double Top/Bottom 10m v2 [1m chart]", shorttitle = "S&P Double Top/Bottom 10m v2"')
    t = sub1(t, "(signals use the 5-minute bars internally)", "(signals use the 10-minute bars internally)")
    t = sub1(t, "Signals = the closed 5-minute bar", "Signals = the closed 10-minute bar")
    t = sub1(t, "// Pattern Desk card sp-double-measured + STOP CAP",
             "// Pattern Desk card sp-double-measured-v2 (deployed 2026-12-03; built by _1m_staging/make_sp_double_v2.py from the\n"
             "// sp-double-measured 1m Pine): 10-minute signals, LONG ONLY, chart ADX(14) <= 25 at the signal bar; research\n"
             "// 2016-10 -> 2026-10 (back-adjusted, cap tighten 0.8 %, 0 tick): 476 trades, net/DD 23.4, 1 tick 20.4. The notes below\n"
             "// describe the original 5m card; its pattern / exit rules are the same, only the input values differ.\n"
             "// Pattern Desk card sp-double-measured + STOP CAP")
    t = t.replace("The pattern, its filters and levels come from the CLOSED 5-minute bar",
                  "The pattern, its filters and levels come from the CLOSED 10-minute bar")
    OUT.write_text(t, encoding="utf-8", newline="\n")
    print("wrote", OUT.relative_to(PD))


if __name__ == "__main__":
    main()
