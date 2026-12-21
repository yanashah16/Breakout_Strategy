"""Breakout R-excursion study: how far does each pattern breakout run (in R) before its initial stop?

    python breakout_study/mfe_study.py                       (settings: breakout_study/study.yaml)
    python breakout_study/mfe_study.py other.yaml

Patterns come from the existing detectors (patterns/patterns_backtest.py, triangle/triangle_backtest.py) with all
filters off, plus a box-breakout detector here with the same rules as box/box_backtest.py. See study.yaml for the
measuring rules. Output (breakout_study/results/):
    trades/<INST>_<pattern>.csv   one row per trade: times, side, entry, stop, R, max R, max R in the first day ...
    reach_counts.csv              per instrument x pattern: trades and how many reached each R level
    reach_pct.csv                 the same in % of the trades, + max / median / mean of the max R
    reach_day_pct.csv             the same, counting only the first day_bars bars after the entry
"""
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from numba import njit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "patterns"))
sys.path.insert(0, str(ROOT / "triangle"))
import patterns_backtest as pb          # noqa: E402
import triangle_backtest as _tb         # noqa: E402,F401  (registers setups triangle + flagind in pb)

OUT = HERE / "results"
LINE = ("trendline", "multitouch", "zoneline")     # market entry at the signal close; the others = stop order next bar
TCOLS = ["sig_bar", "entry_bar", "side", "entry", "stop", "risk", "risk_atr", "max_r", "max_r_day", "bars_held",
         "bars_to_max", "status"]
STATUS = {0: "stopped", 1: "open at data end", 2: "horizon end"}


# ----------------------------------------------------------------------------- box detector (box_backtest.py rules)
@njit(cache=True)
def box_signals(h, l, c, A, BA, n, maxb, buf, slp):
    N = len(c)
    LL = np.full(N, np.nan); LS = np.full(N, np.nan); SL_ = np.full(N, np.nan); SS = np.full(N, np.nan)
    prevU = False; prevD = False
    for i in range(n, N):
        top = h[i - n]; bot = l[i - n]
        for k in range(i - n + 1, i):
            top = max(top, h[k]); bot = min(bot, l[k])
        ht = top - bot
        a = A[i]
        up = (not np.isnan(a)) and c[i] > top + buf * a
        dn = (not np.isnan(a)) and c[i] < bot - buf * a
        side = maxb <= 0 or ((not np.isnan(BA[i - 1])) and ht <= maxb * BA[i - 1])
        if side and up and not prevU:
            LL[i] = c[i]; LS[i] = c[i] - slp * ht
        if side and dn and not prevD:
            SL_[i] = c[i]; SS[i] = c[i] + slp * ht
        prevU = up; prevD = dn
    return LL, LS, SL_, SS


# ----------------------------------------------------------------------------- the walker
@njit(cache=True)
def _follow(sd, f, st, e, start, h, l, N, day_bars, horizon):
    """best favourable move (price) before the stop; same for the first day_bars bars; bars held; bar of the best"""
    mfe = 0.0; mfd = 0.0; jb = e; status = 1; last = N - 1
    for j in range(start, N):
        if horizon > 0 and j - e > horizon:
            status = 2; last = j - 1
            break
        if (sd == 1 and l[j] <= st) or (sd == -1 and h[j] >= st):
            status = 0; last = j
            break
        fav = h[j] - f if sd == 1 else f - l[j]
        if fav > mfe:
            mfe = fav; jb = j
        if j - e <= day_bars and fav > mfd:
            mfd = fav
    return mfe, mfd, last - e, jb - e, status


@njit(cache=True)
def walk(kind, o, h, l, c, A, ok, LL, LS, LA, SL_, SS, SA, day_bars, horizon):
    N = len(c)
    out = np.zeros((N // 2 + 10, 12))
    nt = 0
    usedL = np.zeros(2 * N + 4, np.bool_); usedS = np.zeros(2 * N + 4, np.bool_)
    for i in range(1, N):
        if not ok[i]:
            continue
        for sd in (1, -1):
            k = i - 1 if kind == 1 else i                       # signal bar
            lv = LL[k] if sd == 1 else SL_[k]
            if np.isnan(lv):
                continue
            anc = LA[k] if sd == 1 else SA[k]
            used = usedL if sd == 1 else usedS
            if anc >= 0 and used[anc]:
                continue
            st = LS[k] if sd == 1 else SS[k]
            if np.isnan(st):
                continue
            if kind == 1:
                if (sd == 1 and h[i] < lv) or (sd == -1 and l[i] > lv):
                    continue                                    # stop order not touched on this bar
                f = max(lv, o[i]) if sd == 1 else min(lv, o[i])
            else:
                f = c[i]
            risk = (f - st) * sd
            if risk <= 0:
                continue
            if anc >= 0:
                used[anc] = True
            if kind == 1:
                if (sd == 1 and l[i] <= st) or (sd == -1 and h[i] >= st):
                    mfe = 0.0; mfd = 0.0; held = 0; jb = 0; status = 0   # fill bar also hit the stop: worst case
                else:
                    fav0 = h[i] - f if sd == 1 else f - l[i]
                    mfe, mfd, held, jb, status = _follow(sd, f, st, i, i + 1, h, l, N, day_bars, horizon)
                    if fav0 >= mfe:
                        mfe = fav0; jb = 0
                    mfd = max(mfd, fav0)
            else:
                mfe, mfd, held, jb, status = _follow(sd, f, st, i, i + 1, h, l, N, day_bars, horizon)
            if nt >= len(out):
                break
            out[nt, 0] = k; out[nt, 1] = i; out[nt, 2] = sd; out[nt, 3] = f; out[nt, 4] = st; out[nt, 5] = risk
            out[nt, 6] = risk / A[k] if A[k] > 0 else np.nan
            out[nt, 7] = mfe / risk; out[nt, 8] = mfd / risk; out[nt, 9] = held; out[nt, 10] = jb; out[nt, 11] = status
            nt += 1
    return out[:nt]


# ----------------------------------------------------------------------------- signals per pattern
def pattern_signals(mk, name, s, cfg):
    """-> kind, long level, long stop, long anchor, short level, short stop, short anchor, ATR, ok"""
    tf = int(cfg["timeframe"])
    t, o, h, l, c, bstart = mk.bars(tf)
    ok = pb.bar_flags(t, tf, None, {})[0]
    if name == "box":
        A = pb.atr(h, l, c, int(s["atr_len"]))
        BA = pb.atr(h, l, c, int(s["box_atr_len"]))
        LL, LS, SL_, SS = box_signals(h, l, c, A, BA, int(s["box_bars"]), float(s["max_box_atr"] or 0),
                                      float(s["break_buffer"]), float(s["sl_box_pct"]) / 100)
        anc = np.arange(len(c), dtype=np.int64)
        return 2, LL, LS, anc, SL_, SS, anc, A, ok
    setup = s.get("setup", name)
    p = {**pb.COMMON, **pb.SETUP_KEYS[setup], **(pb.FLAG_EXTRA if setup == "flag" else {})}
    bad = [k for k in s if k not in p]
    if bad:
        raise SystemExit(f"{name}: unknown setting(s) {bad}")
    p.update(s)
    p.update(setup=setup, timeframe=tf, trend_ema=None, direction="Both", reverse=False)
    LL, LS, LT, LA, SL_, SS, ST, SA, trend, A, ok2, *_ = pb.prepared(mk, p, {"data": {}, "costs": {}})
    sl = float(p["sl_atr"])
    kind = 2 if setup in LINE else 1
    LA = np.asarray(LA, np.int64); SA = np.asarray(SA, np.int64)
    return kind, LL, LS - sl * A, LA, SL_, SS + sl * A, SA, A, ok & ok2


# ----------------------------------------------------------------------------- one instrument
def out_dir(cfg):
    """results folder: cfg out_dir (relative to breakout_study/) or results/"""
    return HERE / cfg["out_dir"] if cfg.get("out_dir") else OUT


def day_bars(cfg):
    """bars in the 'first day' view: cfg day_bars, or 24 h worth of bars at the timeframe"""
    return int(cfg.get("day_bars") or 1440 // int(cfg["timeframe"]))


def run_instrument(args):
    inst, cfg = args
    OUT = out_dir(cfg)
    t0 = time.time()
    mk = pb.Market(inst, {"data": {"back_adjust": cfg.get("back_adjust", True)}, "costs": {}})
    tf = int(cfg["timeframe"])
    t, o, h, l, c, bstart = mk.bars(tf)
    rows = []
    (OUT / "trades").mkdir(parents=True, exist_ok=True)
    raw = None
    for name, s in cfg["patterns"].items():
        t1 = time.time()
        s = dict(s or {})
        use = mk
        if s.get("setup") == "triangle" and l.min() <= 0:
            # triangle slopes are measured in % of price: a back-adjusted series that reaches <= 0 breaks them
            # -> this pattern runs on the unadjusted series (its own bars; R distances are the same either way)
            if raw is None:
                raw = pb.Market(inst, {"data": {"back_adjust": False}, "costs": {}})
            use = raw
            print(f"  {inst}: back-adjusted prices reach <= 0 -> triangle on unadjusted data", flush=True)
        uo, uh, ul, uc = use.bars(tf)[1:5]
        kind, LL, LS, LA, SL_, SS, SA, A, ok = pattern_signals(use, name, s, cfg)
        T = walk(kind, uo, uh, ul, uc, A, ok, LL, LS, LA, SL_, SS, SA, day_bars(cfg),int(cfg["horizon_bars"] or 0))
        df = pd.DataFrame(T, columns=TCOLS)
        for col in ("sig_bar", "entry_bar", "side", "bars_held", "bars_to_max", "status"):
            df[col] = df[col].astype(np.int64)
        df.insert(0, "entry_time", use.bars(tf)[0][df.entry_bar.to_numpy()].tz_localize(None))
        df["side"] = np.where(df.side == 1, "long", "short")
        df["status"] = df.status.map(STATUS)
        df.round({c_: 4 for c_ in ("entry", "stop", "risk", "risk_atr", "max_r", "max_r_day")}).to_csv(OUT / "trades" / f"{inst}_{name}.csv", index=False)
        rows.append((inst, name, df[["entry_time", "side", "max_r", "max_r_day", "risk_atr", "status"]]))
        print(f"  {inst:4s} {name:16s} {len(df):7,} trades  {time.time() - t1:6.1f} s", flush=True)
    print(f"{inst} done in {(time.time() - t0) / 60:.1f} min", flush=True)
    return rows


def summarize(rows, levels):
    cnt, pct, day = [], [], []
    for inst, name, df in rows:
        n = len(df)
        base = {"instrument": inst, "pattern": name, "trades": n, "longs": int((df.side == "long").sum()),
                "years": round((df.entry_time.max() - df.entry_time.min()).days / 365.25, 1) if n else 0,
                "avg_risk_atr": round(df.risk_atr.mean(), 2) if n else np.nan}
        stats = {"max_R": round(df.max_r.max(), 2) if n else np.nan,
                 "median_maxR": round(df.max_r.median(), 2) if n else np.nan,
                 "mean_maxR": round(df.max_r.mean(), 2) if n else np.nan,
                 "still_open": int((df.status != "stopped").sum())}
        cnt.append({**base, **{f"{x:g}R": int((df.max_r >= x).sum()) for x in levels}, **stats})
        pct.append({**base, **{f"{x:g}R": round(100 * (df.max_r >= x).mean(), 1) if n else np.nan for x in levels},
                    **stats})
        day.append({**base, **{f"{x:g}R": round(100 * (df.max_r_day >= x).mean(), 1) if n else np.nan for x in levels},
                    "max_R_day": round(df.max_r_day.max(), 2) if n else np.nan,
                    "median_maxR_day": round(df.max_r_day.median(), 2) if n else np.nan})
    return pd.DataFrame(cnt), pd.DataFrame(pct), pd.DataFrame(day)


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "study.yaml"
    cfg = yaml.safe_load(path.read_text())
    insts = cfg["instruments"]
    levels = [float(x) for x in cfg["r_levels"]]
    OUT = out_dir(cfg)
    OUT.mkdir(parents=True, exist_ok=True)
    pb.low_priority()
    t0 = time.time()
    rows = []
    jobs = [(i, cfg) for i in insts]
    w = max(1, min(int(cfg.get("workers", 1)), len(jobs)))
    if w == 1:
        for j in jobs:
            rows += run_instrument(j)
    else:
        with ProcessPoolExecutor(w) as ex:
            for r in ex.map(run_instrument, jobs):
                rows += r
    cnt, pct, day = summarize(rows, levels)
    cnt.to_csv(OUT / "reach_counts.csv", index=False)
    pct.to_csv(OUT / "reach_pct.csv", index=False)
    day.to_csv(OUT / "reach_day_pct.csv", index=False)
    pd.set_option("display.width", 300); pd.set_option("display.max_columns", 60); pd.set_option("display.max_rows", 500)
    print("\n% of trades reaching each R before the stop:\n" + pct.to_string(index=False))
    print(f"\n-> {OUT}  ({(time.time() - t0) / 60:.1f} min)")


if __name__ == "__main__":
    main()
