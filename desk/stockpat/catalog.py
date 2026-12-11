"""
The stock pattern strategies: config/stock_patterns.json (made by tools/import_stock_patterns.py from the research
set15_v2 = the 88 strategies of PINE_FINAL). One entry = one stock x one flag / flat zone setting on its own chart
timeframe. card() turns an entry into the card the shared Deployment / logic classes expect.
"""
from __future__ import annotations

import json
import logging
from typing import Dict, List, Tuple

from desk import logic as L
from desk.logic.patterns.adapter import _RESEARCH  # noqa: F401  (puts the vendored research code on sys.path)
from desk.settings import ROOT

import box_backtest as _B  # noqa: E402  (SPECS is shared by the patterns and flatzone engines)

log = logging.getLogger("desk.stockpat")
PATH = ROOT / "config" / "stock_patterns.json"
FAMILY_CODE = {"Classic Flag": "classic-flag", "Active Flag": "active-flag", "Swift Flag": "swift-flag",
               "FlatZone hi": "flatzone-hi", "FZ Select": "fz-select"}


def register(sym: str):
    """US stock = $1 per share-point, 1 cent tick (as the research's data: stock: true)."""
    _B.SPECS.setdefault(sym, (1.0, 0.01))


def make_id(sym: str, family: str, tf: int, direction: str) -> str:
    d = "long" if direction.lower().startswith("long") else "short" if direction.lower().startswith("short") else "both"
    return f"{sym.lower()}-{FAMILY_CODE[family]}-{int(tf)}m-{d}"


def name_of(e: dict) -> str:
    d = {"Long only": "Long", "Short only": "Short", "Both": "Long + Short"}.get(e["direction"], e["direction"])
    return f"{e['stock']} {e['family']} {e['timeframe']}m · {d}"


def card(e: dict) -> dict:
    """Entry -> the card format of desk/catalog.py (Deployment / L.make read it)."""
    register(e["stock"])
    lg = e["logic"]
    if e["engine"] == "patterns":
        q = [int(lg.get("qty1") or 0), int(lg.get("qty2") or 0)]
    else:
        q = [int(lg.get("qty_t1") or 1), int(lg.get("qty_t2") or 2)]
    return {"id": e["id"], "name": name_of(e), "family": e["family"], "engine": e["engine"], "signal": e["stock"],
            "markets": [e["stock"]], "logic": dict(lg), "default_qty": q, "data": {"htf_anchor": e.get("htf_anchor")},
            "stock": e["stock"], "timeframe": e["timeframe"], "direction": e["direction"],
            "backtest": e.get("backtest") or {}, "origin": e.get("origin")}


def load() -> Tuple[Dict[str, dict], List[str]]:
    """{id: card} (only cards whose live logic builds) and the problems."""
    cards, problems = {}, []
    try:
        doc = json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, [f"{PATH.name} not found - run tools/import_stock_patterns.py"]
    for e in doc.get("strategies") or []:
        try:
            c = card(e)
            L.make(c)
            cards[c["id"]] = c
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{e.get('id')}: {exc}")
            log.error(f"stock strategy {e.get('id')} skipped: {exc}")
    return cards, problems


# ---------------------------------------------------------------------------------------------- plain words
def _n(x, d=2) -> str:
    return f"{float(x):.{d}f}".rstrip("0").rstrip(".")


def describe(c: dict) -> dict:
    """summary / how it enters / how it exits, from the card's own numbers."""
    p, tf = c["logic"], c["timeframe"]
    side = {"Long only": "Buys only", "Short only": "Sells short only", "Both": "Buys and sells short"}[c["direction"]]
    if c["engine"] == "patterns":
        hours = p.get("trade_hours") or "09:30-16:00"
        filt = []
        if p.get("trend_tf") and p.get("trend_ema"):
            filt.append(f"{int(p['trend_tf'])}-minute candles close {'above' if c['direction'] != 'Short only' else 'below'} "
                        f"their EMA {int(p['trend_ema'])}" + (" and the EMA is moving that way" if p.get("trend_slope") else ""))
        if p.get("fast_slope_atr"):
            filt.append(f"the {int(p['fast_tf'])}-minute EMA {int(p.get('fast_ema') or 50)} slopes at least "
                        f"{_n(p['fast_slope_atr'])} ATR")
        if p.get("st_tf"):
            filt.append(f"the {int(p['st_tf'])}-minute Supertrend does not point against the trade")
        if p.get("htf_adx_tf") and (p.get("htf_adx_min") or p.get("htf_adx_max")):
            filt.append(f"the {int(p['htf_adx_tf'])}-minute ADX is "
                        + (f"{_n(p['htf_adx_min'])}-{_n(p['htf_adx_max'])}" if p.get("htf_adx_min") and p.get("htf_adx_max")
                           else f"at least {_n(p['htf_adx_min'])}" if p.get("htf_adx_min") else f"at most {_n(p['htf_adx_max'])}"))
        if p.get("adx_min"):
            filt.append(f"the {tf}-minute ADX is at least {_n(p['adx_min'])}")
        if p.get("pole_min_datr"):
            filt.append(f"the pole is at least {int(float(p['pole_min_datr']) * 100)} % of the daily range")
        if p.get("pb_vol_max"):
            filt.append(f"the flag's volume is at most {_n(p['pb_vol_max'])} x the pole's")
        enters = (f"{side}. On the {tf}-minute chart: a pole (a move of at least {_n(p['pole_atr'])} x ATR within "
                  f"{int(p['pole_bars'])} candles), then a flag of {int(p['flag_min_bars'])}-{int(p['flag_max_bars'])} "
                  f"candles that gives back at most {int(float(p['max_retrace']) * 100)} % of the pole. A stop order sits "
                  f"1 cent beyond the flag for the next candle only. Only for candles between {hours} New York"
                  + (f", when {'; '.join(filt)}" if filt else "") + ". One trade per pattern"
                  + (f", at most {int(p['max_day_trades'])} a day" if p.get("max_day_trades") else "") + ".")
        q1, q2 = int(p.get("qty1") or 0), int(p.get("qty2") or 0)
        stop = (f"Stop {_n(p['sl_atr'])} x ATR beyond the flag's other end." if float(p.get("sl_atr") or 0)
                else "Stop at the flag's other end.")
        if q1 and q2:
            legs = (f" {q1}/{q1 + q2} of the shares take profit at {_n(p['tp_r'])} R; the rest is a runner"
                    + (f" that trails {_n(p['trail_r'])} R behind the best price once target 1 is reached" if p.get("trail") else "")
                    + (" with its stop moved to the entry after target 1" if p.get("be_after_tp1") else "")
                    + (f", final target {_n(p['tp2_r'])} R" if p.get("tp2_r") else "") + ".")
        elif q1:
            legs = f" All shares take profit at {_n(p['tp_r'])} R."
        else:
            legs = (f" All shares are one runner: from {_n(p['tp_r'])} R in profit "
                    + (f"its stop trails {_n(p['trail_r'])} R behind the best price" if p.get("trail") else "its stop goes to the entry")
                    + (f", final target {_n(p['tp2_r'])} R" if p.get("tp2_r") else "") + ".")
        exits = stop + legs + " Positions are held overnight."
        summary = f"{c['family']} (pole & flag) on a {tf}-minute chart."
    else:
        vol = f" Only when the breakout candle's volume is at least {_n(p['vol_min'])} x normal for that time of day" if p.get("vol_min") else ""
        enters = (f"{side}. On the {tf}-minute chart: a flat zone of {int(p['min_bars'])}-{int(p['max_bars'])} quiet candles "
                  f"(at most {_n(p['max_h_atr'])} x ATR high). When a candle closes outside it, the trade opens at the next "
                  f"price.{vol}."
                  + (f" Volume of {_n(p['vol_boost'])} x normal or more trades double size." if p.get("vol_boost") else "")
                  + (f" No new trades {p['skip_hours']}." if p.get("skip_hours") else ""))
        t2 = f", the rest at {_n(p['t2_atr'])} ATR" if p.get("t2_atr") else ""
        trail = f"; the rest trails {_n(p['trail_atr'])} ATR behind the best price" if p.get("trail_atr") else ""
        exits = (f"Stop {_n(p['sl_atr'])} x ATR from the breakout close. 1/3 of the shares take profit at "
                 f"{_n(p['t1_atr'])} ATR{t2}{trail}."
                 + (" After target 1 the stop moves to the entry." if p.get("be_after_t1") else "")
                 + (f" If the first stop is hit within {int(p['rev_bars'])} candles, it turns around (same size, other way)."
                    if p.get("rev_bars") else "")
                 + (f" Closes after {_n(p['max_hold_days'])} day(s) at the latest." if p.get("max_hold_days") else "")
                 + " Positions are held overnight.")
        summary = f"Flat zone breakout ({c['family']}) on a {tf}-minute chart."
    b = c.get("backtest") or {}
    bt = (f"{b.get('trades')} trades ({b.get('per_year')}/yr), win {b.get('win_pct')} %, profit factor {b.get('pf')}, "
          f"net ${b.get('net_usd', 0):,}, max drawdown ${b.get('dd_usd', 0):,}, net/DD {b.get('net_dd')}, "
          f"{b.get('years_positive')} years positive ({b.get('from')} to {b.get('to')}, $1,000 risk per trade)")
    return {"summary": summary, "how_it_enters": enters, "how_it_exits": exits, "backtest_text": bt}
