"""Strategy 3 - intraday mean reversion with daily context (5 - 60 min, ES / NQ / grains / softs, long and short, 1 position).

    python mean_reversion/intraday_strategy.py mean_reversion/intraday_NQ_10m.yaml

LONG (short = mirror image), all on completed bars, filled at the next bar's open:
  entry       move:   close is entry_level x daily ATR below the close entry_len bars ago
              zscore: close is entry_level standard deviations below its entry_len average
              rsi:    RSI(entry_len) < entry_level
  confirm     turn = the bar after the signal closes up | ibs = the bar closes in the bottom 20 % of its range | null
  filters     trend_ema (60m EMA: long only above), day_ema (daily EMA), day_ibs (last session closed in the bottom
              part of its range: IBS < day_ibs), day_vol_max (daily ATR5 / ATR50 below it), adx_min / adx_max (60m ADX14 between them),
              htf_rsi (240m RSI(5): long only below it, short only above 100 - it)
  exit        exit: zscore / rsi / sma back on the other side | null; stop = stop_atr x daily ATR; target_atr x daily ATR
              (limit order, null = off); max_hold_bars;
              flat_time; or the opposite signal
  runner      hold_sessions + hold_min_atr: at flat_time keep the trade for up to that many more sessions when it is at least
              hold_min_atr daily ATRs in profit; trail_atr / trail_start_atr: trailing stop once that far in profit
  second rule add_len (null = off): "move" entry of add_level daily ATRs over add_len bars, with its own add_confirm,
              add_trend_ema, add_day_ema, add_day_ibs ("0.3-0.7" = zone of the last session's IBS) and add_skip_hours
Daily values always come from the last session that is already complete.
Size: risk_usd = whole contracts so that one daily ATR is worth about risk_usd (equal risk in 2017 and 2026).
"""
import numpy as np

from mr_engine import hours_mask, main, off


def second_rule(mk, b, p, datr):
    """Entries that the main rule misses: a pullback of add_level daily ATRs that goes against the bigger trend."""
    c, n = b.c, int(p["add_len"])
    x = np.r_[np.full(n, np.nan), c[n:] - c[:-n]] / datr
    L, S = x < -p["add_level"], x > p["add_level"]
    if p.get("add_confirm") == "turn":
        L, S = np.r_[False, L[:-1]] & (c > b.o), np.r_[False, S[:-1]] & (c < b.o)
    elif p.get("add_confirm") == "ibs":
        L, S = L & (b.get("ibs") < 0.2), S & (b.get("ibs") > 0.8)
    elif not off(p.get("add_confirm")):
        raise SystemExit("add_confirm must be turn, ibs or null")
    for tf, key in ((60, "add_trend_ema"), ("D", "add_day_ema")):
        if not off(p.get(key)):
            e = mk.htf(b, tf, "ema", int(p[key]))
            L, S = L & (c > e), S & (c < e)
    if not off(p.get("add_day_ibs")):
        lo, hi = (float(v) for v in str(p["add_day_ibs"]).split("-"))
        e = mk.htf(b, "D", "ibs")
        L, S = L & (e >= lo) & (e <= hi), S & (e >= 1 - hi) & (e <= 1 - lo)
    ok = hours_mask(b, p.get("add_skip_hours")) & ~np.isnan(datr)
    return L & ok, S & ok


def signals(mk, p):
    b = mk.bars(p["timeframe"])
    c, n, lv = b.c, int(p["entry_len"]), p["entry_level"]
    datr = mk.htf(b, "D", "atr", 14)
    with np.errstate(invalid="ignore"):
        if p["entry"] == "move":
            x = np.r_[np.full(n, np.nan), c[n:] - c[:-n]] / datr
            L, S = x < -lv, x > lv
        elif p["entry"] == "zscore":
            x = b.get("z", n)
            L, S = x < -lv, x > lv
        elif p["entry"] == "rsi":
            x = b.get("rsi", n)
            L, S = x < lv, x > 100 - lv
        else:
            raise SystemExit("entry must be move, zscore or rsi")
        if p.get("confirm") == "turn":
            L, S = np.r_[False, L[:-1]] & (c > b.o), np.r_[False, S[:-1]] & (c < b.o)
        elif p.get("confirm") == "ibs":
            L, S = L & (b.get("ibs") < 0.2), S & (b.get("ibs") > 0.8)
        elif not off(p.get("confirm")):
            raise SystemExit("confirm must be turn, ibs or null")
        for tf, key in ((60, "trend_ema"), ("D", "day_ema")):
            if not off(p.get(key)):
                e = mk.htf(b, tf, "ema", int(p[key]))
                L, S = L & (c > e), S & (c < e)
        if not off(p.get("day_ibs")):
            e = mk.htf(b, "D", "ibs")
            L, S = L & (e < p["day_ibs"]), S & (e > 1 - p["day_ibs"])
        if not off(p.get("day_vol_max")):
            ok = mk.htf(b, "D", "atr", 5) / mk.htf(b, "D", "atr", 50) < p["day_vol_max"]
            L, S = L & ok, S & ok
        if not off(p.get("adx_min")):
            ok = mk.htf(b, 60, "adx", 14) > p["adx_min"]
            L, S = L & ok, S & ok
        if not off(p.get("adx_max")):
            ok = mk.htf(b, 60, "adx", 14) < p["adx_max"]
            L, S = L & ok, S & ok
        if not off(p.get("htf_rsi")):
            e = mk.htf(b, 240, "rsi", 5)
            L, S = L & (e < p["htf_rsi"]), S & (e > 100 - p["htf_rsi"])
        ok = ~np.isnan(datr)
        L, S = L & ok, S & ok
        S &= ~L
        if not off(p.get("add_len")):
            L, S = L & hours_mask(b, p.get("skip_hours")), S & hours_mask(b, p.get("skip_hours"))
            L2, S2 = second_rule(mk, b, p, datr)
            L2 &= ~L
            S2 &= ~S & ~L2
            L, S = (L | L2) & ~S, (S | S2) & ~L & ~L2
        ex = p.get("exit")
        if off(ex):
            xL = xS = np.zeros(b.n, bool)
        else:
            k = {"zscore": "z", "rsi": "rsi", "sma": "sma"}[ex]
            v, m = b.get(k, int(p["exit_len"])), p.get("exit_level")
            xL, xS = {"z": lambda: (v > m, v < -m), "rsi": lambda: (v > m, v < 100 - m),
                      "sma": lambda: (c > v, c < v)}[k]()
    dist = np.full(b.n, np.nan) if off(p.get("stop_atr")) else p["stop_atr"] * datr
    goal = np.full(b.n, np.nan) if off(p.get("target_atr")) else p["target_atr"] * datr
    return b, L, S, xL & ~L, xS & ~S, dist, goal


if __name__ == "__main__":
    main(signals, "intraday", "intraday_NQ_10m.yaml")
