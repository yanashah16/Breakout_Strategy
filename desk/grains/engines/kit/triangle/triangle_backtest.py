"""ASCENDING / DESCENDING TRIANGLE - port of AscendingTrianglesBacktest-main (Flag_Pattern_5min.ipynb + utilities.py)
onto the patterns engine (patterns/patterns_backtest.py: 1-minute fills, costs, 2-leg exits, trend filters, sweeps).

    python triangle/triangle_backtest.py triangle/triangle_ESNQ_zip.yaml      (single values -> one run per market)
    python triangle/triangle_backtest.py triangle/triangle_sweep.yaml         (lists -> sweep, results/*.csv)
    python triangle/triangle_backtest.py triangle/flagind_ESNQ.yaml           (setup: flagind, see below)

PATTERN (same maths as the zip's detect_flag, ascending; descending = mirror):
  pivot high = a high that is the highest of the pv_window bars on each side (zip: add_pivots); it is only USED once
  pv_window bars have closed after it (no look-ahead, as the zip does with last_confirmable = idx - pivot_window).
  At bar i take the pivots of bars i-tri_lookback .. i-pv_window, the last tri_pivots (4) highs and lows;
  need >= 2 highs, >= 2 lows and >= 5 in total.
  Fit a straight line through the highs and one through the lows (x = pivot number 0,1,2.. like the zip,
  not the bar position), slope / average price:
     |slope highs| <= max_high_slope (flat top = resistance)   and   slope lows >= min_low_slope (rising lows)
     R^2 of both lines >= min_r2.
  The shape is "on" for every bar where this holds (the zip's triangle_flag); one trade per pattern
  (pattern id = its first pivot high).
TRADE
  tri_side  fade     = trade AGAINST the triangle (zip: ascending -> SHORT, descending -> long)
            breakout = with it (ascending -> LONG above the flat top, descending -> short below the flat bottom)
  tri_entry close    = market at the close of the signal bar (zip: trade_on_close=True)
            stop     = stop order for the next bar: breakout 1 tick beyond the flat side, fade 1 tick beyond the
                       last pivot on the sloped side
  stop:     fade: signal bar high (short) / low (long); breakout: the last pivot on the sloped side;
            then  + sl_atr x ATR  and/or  tri_sl_pct % of price (zip: 1 % above the high, sl_atr 0)
  target:   tp_r x R (zip: rr 3, its optimiser picked 1.5). Runner / trail / filters: see patterns_backtest.py.
tri_shapes ascending | descending | both  (zip = ascending only)

setup: flagind - the "flag" of Flag_Pattern_Indicator.ipynb (a converging pennant, no pole check in the notebook)
  pivot = low (high) that no bar within pv_window bars on each side goes below (above); a bar that is both is ignored
  (notebook pivot == 1 / == 2 only). At bar i: bars i-fi_back-fi_window .. i-fi_window-1 (fi_window >= pv_window =
  no look-ahead), the last 3 pivot highs and the last 3 pivot lows, alternating low/high/low/high/low/high (or
  high-first); straight-line fit price vs bar index: R^2 of both >= fi_r2, lows rising >= fi_slope_atr x ATR per bar,
  highs falling <= -fi_slope_atr x ATR per bar (notebook: 0.0001 per 1h bar on EURUSD ~ 0.075 ATR).
  The notebook has no trade rules. Here: buy stop 1 tick above the upper line projected to the next bar (or above
  the close if price is already above it), stop = last pivot low - sl_atr ATR; sell stop mirrored. Both sides
  armed; trend_ema (if set) lets only the trend-side break trade. One trade per pattern.
"""
import itertools
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from numba import njit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "patterns"))
import patterns_backtest as pb   # noqa: E402

TRI = {"tri_lookback": 40, "pv_window": 3, "tri_pivots": 4, "max_high_slope": 0.0002, "min_low_slope": 0.0005,
       "min_r2": 0.7, "tri_shapes": "ascending", "tri_side": "fade", "tri_entry": "close", "tri_sl_pct": None}
FI = {"pv_window": 3, "fi_back": 35, "fi_window": 3, "fi_r2": 0.9, "fi_slope_atr": 0.075}
pb.SETUP_KEYS["triangle"] = TRI
pb.SETUP_KEYS["flagind"] = FI
pb.SETUPS = pb.SETUPS + ("triangle", "flagind")
PATS = {"triangle": ["atr_len"] + list(TRI), "flagind": ["atr_len"] + list(FI)}
PAT = PATS["triangle"]


@njit(cache=True)
def pivots(h, l, w):
    n = len(h)
    ph = np.zeros(n, np.bool_); pl = np.zeros(n, np.bool_)
    for j in range(w, n - w):
        mh = h[j]; ml = l[j]
        okh = True; okl = True
        for k in range(j - w, j + w + 1):
            if h[k] > mh:
                okh = False
            if l[k] < ml:
                okl = False
        ph[j] = okh; pl[j] = okl
    return ph, pl


@njit(cache=True)
def _fit(y, m, scale=0.0):
    """slope / |mean| and R^2 of y[0..m-1] against x = 0..m-1 (sklearn LinearRegression + score)."""
    sx = 0.0; sy = 0.0
    for k in range(m):
        sx += k; sy += y[k]
    mx = sx / m; my = sy / m
    sxx = 0.0; sxy = 0.0; syy = 0.0
    for k in range(m):
        sxx += (k - mx) ** 2; sxy += (k - mx) * (y[k] - my); syy += (y[k] - my) ** 2
    b = sxy / sxx
    ssr = 0.0
    for k in range(m):
        e = y[k] - (my + b * (k - mx))
        ssr += e * e
    r2 = 1.0 if syy == 0 else 1.0 - ssr / syy
    return b / (abs(scale) if scale != 0.0 else abs(my)), r2      # v2: scale = the REAL (unadjusted) price level


@njit(cache=True)
def det_tri(h, l, ph, pl, look, w, npv, max_hs, min_ls, r2min, soff):
    """ascending shape in this price space -> per bar: on, flat-side level R (max pivot high), last sloped pivot S,
    pattern id (first pivot high used)."""
    n = len(h)
    on = np.zeros(n, np.bool_); R = np.full(n, np.nan); S = np.full(n, np.nan); anc = np.full(n, -1, np.int64)
    yh = np.zeros(npv); yl = np.zeros(npv)
    for i in range(max(look, 2 * w + 1), n):
        nh = 0; nl = 0; first = -1
        for j in range(i - w, i - look - 1, -1):          # newest first, keep the last npv of each
            if ph[j] and nh < npv:
                nh += 1; first = j
            if pl[j] and nl < npv:
                nl += 1
        if nh < 2 or nl < 2 or nh + nl < 5:
            continue
        a = 0; b = 0                                     # fill in time order, only the last nh / nl
        kh = 0; kl = 0; ch = 0; cl = 0
        for j in range(i - look, i - w + 1):
            if ph[j]:
                ch += 1
            if pl[j]:
                cl += 1
        for j in range(i - look, i - w + 1):
            if ph[j]:
                if ch - kh <= nh:
                    yh[a] = h[j]; a += 1
                kh += 1
            if pl[j]:
                if cl - kl <= nl:
                    yl[b] = l[j]; b += 1
                kl += 1
        mh_ = 0.0; ml_ = 0.0
        for k in range(nh):
            mh_ += yh[k]
        for k in range(nl):
            ml_ += yl[k]
        sh, r2h = _fit(yh, nh, mh_ / nh - soff[i])      # v2: slope per bar / real mean price (soff = side x roll offset)
        sl, r2l = _fit(yl, nl, ml_ / nl - soff[i])
        if abs(sh) <= max_hs and sl >= min_ls and r2h >= r2min and r2l >= r2min:
            on[i] = True
            mx = yh[0]
            for k in range(nh):
                mx = max(mx, yh[k])
            R[i] = mx; S[i] = yl[nl - 1]; anc[i] = first
    return on, R, S, anc


@njit(cache=True)
def piv_nb(h, l, w):
    """notebook pivotid: 1 = pivot low only, 2 = pivot high only, 3 = both, 0 = none"""
    n = len(h)
    out = np.zeros(n, np.int8)
    for j in range(w, n - w):
        lo = True; hi = True
        for k in range(j - w, j + w + 1):
            if l[j] > l[k]:
                lo = False
            if h[j] < h[k]:
                hi = False
        out[j] = 3 if (lo and hi) else (1 if lo else (2 if hi else 0))
    return out


@njit(cache=True)
def _lin(x, y):
    """linregress: slope, intercept, r^2"""
    m = len(x)
    mx = x.mean(); my = y.mean()
    sxx = 0.0; sxy = 0.0; syy = 0.0
    for k in range(m):
        sxx += (x[k] - mx) ** 2; sxy += (x[k] - mx) * (y[k] - my); syy += (y[k] - my) ** 2
    if sxx == 0 or syy == 0:
        return 0.0, my, 0.0
    b = sxy / sxx
    return b, my - b * mx, sxy * sxy / (sxx * syy)


@njit(cache=True)
def det_flagind(h, l, c, A, pv, back, win, r2min, slope_atr, tick):
    n = len(c)
    LL = np.full(n, np.nan); LS = np.full(n, np.nan); SL_ = np.full(n, np.nan); SS = np.full(n, np.nan)
    anc = np.full(n, -1, np.int64)
    xh = np.zeros(3); yh = np.zeros(3); xl = np.zeros(3); yl = np.zeros(3)
    for i in range(back + win + 1, n):
        a = A[i]
        if np.isnan(a) or a <= 0:
            continue
        nh = 0; nl = 0
        for j in range(i - win - 1, i - back - win - 1, -1):     # newest first: the last 3 of each
            if pv[j] == 2 and nh < 3:
                xh[2 - nh] = j; yh[2 - nh] = h[j]; nh += 1
            elif pv[j] == 1 and nl < 3:
                xl[2 - nl] = j; yl[2 - nl] = l[j]; nl += 1
        if nh < 3 or nl < 3:
            continue
        alt = (xl[0] < xh[0] < xl[1] < xh[1] < xl[2] < xh[2]) or (xh[0] < xl[0] < xh[1] < xl[1] < xh[2] < xl[2])
        if not alt:
            continue
        smin, imin, rmin = _lin(xl, yl)
        smax, imax, rmax = _lin(xh, yh)
        if rmax < r2min or rmin < r2min or smin < slope_atr * a or smax > -slope_atr * a:
            continue
        up = smax * (i + 1) + imax; dn = smin * (i + 1) + imin
        LL[i] = max(up, c[i]) + tick; LS[i] = yl[2]
        SL_[i] = min(dn, c[i]) - tick; SS[i] = yh[2]
        anc[i] = int(min(xl[0], xh[0]))
    return LL, LS, SL_, SS, anc


_RAW = {}


def _roll_off(mk, tf, c, bstart):
    """v2: back-adjustment offset per chart bar = adjusted close - real (unadjusted) close (same 1m rows)"""
    key = (mk.inst, tf, len(c))
    if key not in _RAW:
        if mk.inst not in _RAW:
            _RAW.clear()
            _RAW[mk.inst] = pb.load_big(mk.inst, False).close.to_numpy(float)
        rcm = _RAW[mk.inst]
        _RAW[key] = np.asarray(c, float) - rcm[np.asarray(bstart)[1:] - 1]
    return _RAW[key]


def signals3(mk, p):
    if p["setup"] == "flagind":
        tf = int(p["timeframe"])
        t, o, h, l, c, bstart = mk.bars(tf)
        A = mk.memo(("atr", tf, p["atr_len"]), lambda: pb.atr(h, l, c, int(p["atr_len"])))
        if int(p["fi_window"]) < int(p["pv_window"]):
            raise SystemExit("fi_window must be >= pv_window (else the pivots look ahead)")

        def build():
            pv = mk.memo(("pivnb", tf, int(p["pv_window"])), lambda: piv_nb(h, l, int(p["pv_window"])))
            LL, LS, SL_, SS, anc = det_flagind(h, l, c, A, pv, int(p["fi_back"]), int(p["fi_window"]),
                                               float(p["fi_r2"]), float(p["fi_slope_atr"]), mk.tick)
            nanv = np.full(len(c), np.nan); none = np.full(len(c), -1)
            return {1: (LL, LS, none, anc, nanv), -1: (SL_, SS, none, anc, nanv)}
        return mk.memo(("fi", tf) + tuple(p[k] for k in PATS["flagind"]), build), A
    if p["setup"] != "triangle":
        return _orig_signals(mk, p)
    tf = int(p["timeframe"])
    t, o, h, l, c, bstart = mk.bars(tf)
    A = mk.memo(("atr", tf, p["atr_len"]), lambda: pb.atr(h, l, c, int(p["atr_len"])))
    key = ("tri", tf) + tuple(p[k] for k in PAT)

    def build():
        n = len(c)
        L = [np.full(n, np.nan), np.full(n, np.nan), np.full(n, -1), np.full(n, -1), np.full(n, np.nan)]
        Sh = [np.full(n, np.nan), np.full(n, np.nan), np.full(n, -1), np.full(n, -1), np.full(n, np.nan)]
        shapes = {"ascending": (1,), "descending": (-1,), "both": (1, -1)}[str(p["tri_shapes"])]
        fade = p["tri_side"] == "fade"
        if p["tri_side"] not in ("fade", "breakout") or p["tri_entry"] not in ("close", "stop"):
            raise SystemExit("tri_side: fade | breakout, tri_entry: close | stop")
        pct = float(p["tri_sl_pct"] or 0) / 100
        for s in shapes:                                  # s = 1 ascending (real prices), -1 descending (mirrored)
            hh, ll = (h, l) if s == 1 else (-l, -h)
            ph, pl = mk.memo(("piv", tf, s, int(p["pv_window"])), lambda: pivots(hh, ll, int(p["pv_window"])))
            soff = s * _roll_off(mk, tf, c, bstart)
            on, R, S, anc = det_tri(hh, ll, ph, pl, int(p["tri_lookback"]), int(p["pv_window"]), int(p["tri_pivots"]),
                                    float(p["max_high_slope"]), float(p["min_low_slope"]), float(p["min_r2"]), soff)
            ix = np.flatnonzero(on)
            d = -s if fade else s                         # real trade direction
            tk = mk.tick
            if fade:                                      # against the shape: stop beyond the signal bar
                lvl = S[ix] - tk; ref = hh[ix]
            else:                                         # with the shape: beyond the flat side, stop at the sloped side
                lvl = R[ix] + tk; ref = S[ix]
            lvl = s * lvl; ref = s * ref                  # back to real prices
            if pct:
                ref = ref * (1 + pct) if d == -1 else ref * (1 - pct)
            if p["tri_entry"] == "close":
                lvl = c[ix]
            arr = L if d == 1 else Sh
            arr[0][ix] = lvl; arr[1][ix] = ref; arr[3][ix] = anc[ix] * 2 + (s == 1)   # id unique per shape
        return {1: tuple(L), -1: tuple(Sh)}
    return mk.memo(key, build), A


_orig_signals = pb.signals
pb.signals = signals3
pb.MEMO_CAP["tri"] = 4
pb.MEMO_CAP["piv"] = 4
pb.MEMO_CAP["fi"] = 4
pb.MEMO_CAP["pivnb"] = 4
_orig_run_one = pb.run_one


def run_one(mk, p, cfg, rec, Q1=None, Q2=None):
    """patterns_backtest.run_one with kind 2 (market at the close) for tri_entry: close."""
    tf = int(p["timeframe"])
    t, o, h, l, c, bstart = mk.bars(tf)
    LL, LS, LT, LA, SL_, SS, ST, SA, trend, A, ok, flat, day, ETH, sig = pb.prepared(mk, p, cfg)
    kind = 2 if p["setup"] == "trendline" or (p["setup"] == "triangle" and p.get("tri_entry") == "close") else 1
    co = cfg["costs"]
    single = Q1 is None
    if single:
        Q1 = np.array([float(p["qty1"])]); Q2 = np.array([float(p["qty2"])])
    st, T = pb.simulate(c, bstart, mk.mo, mk.mh, mk.ml, ok, flat, trend, A, day, int(p["max_day_trades"] or 0),
                        LL, LS, LT, LA, SL_, SS, ST, SA, kind, float(p["sl_atr"]), float(p["tp_r"]),
                        p["tp_mode"] == "pole", float(p["be_r"] or 0), int(p["max_bars"] or 0),
                        mk.pv, mk.tick, float(co.get("commission", 2.5)), float(co.get("slippage_ticks", 0)),
                        np.asarray(Q1, np.float64), np.asarray(Q2, np.float64), bool(p["trail"]), float(p["trail_r"]),
                        -1.0 if p["trail_start_r"] is None else float(p["trail_start_r"]), float(p["tp2_r"] or 0),
                        bool(p["be_after_tp1"]), rec,
                        ETH, float(p["sl_atr"] if p["eth_sl_atr"] is None else p["eth_sl_atr"]),
                        float(p["tp_r"] if p["eth_tp_r"] is None else p["eth_tp_r"]),
                        float(p["trail_r"] if p["eth_trail_r"] is None else p["eth_trail_r"]), float(p["risk_usd"] or 0),
                        *(-1.0 if p.get(k) is None else float(p[k]) for k in ("short_sl_atr", "short_tp_r", "short_trail_r")),
                        float(p.get("tp1_lock_r") or 0))
    return (st[0] if single else st), T, sig


pb.run_one = run_one


# ----------------------------------------------------------------------------- sweep (own workers: they import this file)
_W = {}


def _init(inst, cfg, base):
    pb.low_priority()
    _W["mk"] = pb.Market(inst, cfg); _W["cfg"] = cfg; _W["base"] = base


def _run(jobs):
    b = _W["base"]
    return pb._run_jobs(_W["mk"], _W["cfg"], [({**b, **d}, ix, q1, q2) for d, ix, q1, q2 in jobs])


def sweep(combos, swept, cfg, inst, stamp, min_trades):
    from concurrent.futures import ProcessPoolExecutor
    t0 = time.time()
    jobs = pb.make_jobs(combos, swept)
    workers = pb.pick_workers(cfg, combos)
    sw = list(swept) + [k for k in ("qty1", "qty2") if k not in swept]
    base = {k: v for k, v in combos[0].items() if k not in sw}
    jobs = [({k: p[k] for k in sw}, ix, q1, q2) for p, ix, q1, q2 in jobs]
    size = max(2, min(200, -(-len(jobs) // (workers * 6))))
    chunks = [jobs[a:a + size] for a in range(0, len(jobs), size)]
    print(f"{inst}: {len(combos):,} combos, {len(jobs):,} simulations, {workers} workers", flush=True)
    stats = [None] * len(combos)
    done = 0; nxt = 0.0
    import triangle_backtest as me
    with ProcessPoolExecutor(workers, initializer=me._init, initargs=(inst, cfg, base)) as ex:
        for res in ex.map(me._run, chunks):
            for ix, st in res:
                for k, row in zip(ix, st):
                    stats[k] = row
                done += len(ix)
            if done / len(combos) >= nxt:
                nxt += 0.1
                el = time.time() - t0
                print(f"  {done:,}/{len(combos):,}  {el / 60:.1f} min, ~{el / done * (len(combos) - done) / 60:.1f} min left", flush=True)
    df = pd.DataFrame([{**{k: p[k] for k in swept}, **dict(zip(pb.STAT_COLS, st))} for p, st in zip(combos, stats)])
    pb.RESULTS.mkdir(exist_ok=True)
    out = pb.RESULTS / f"triangle_sweep_{stamp}.csv"
    df.to_csv(out, index=False)
    pd.set_option("display.width", 250)
    print("\nTop 10 by net profit:\n" + df.sort_values("net_profit", ascending=False).head(10).round(3).to_string(index=False))
    good = df[(df.trades >= min_trades) & (df.net_profit > 0)].sort_values("net_to_dd", ascending=False)
    print(f"\nTop 10 net/DD (profitable, >= {min_trades} trades):\n" + good.head(10).round(3).to_string(index=False))
    print(f"\n-> {out}")


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cfg = pb.load_cfg(Path(sys.argv[1]))
    cfg.setdefault("costs", {}); cfg.setdefault("data", {})
    s = cfg["strategy"]
    setup = s.get("setup", "triangle")
    if setup not in PATS:
        raise SystemExit(f"setup must be one of {list(PATS)}, not {setup!r}")
    allowed = {**pb.COMMON, **pb.SETUP_KEYS[setup]}
    bad = [k for k in s if k not in allowed]
    if bad:
        raise SystemExit(f"strategy: unknown setting(s) {bad} (allowed: {list(allowed)})")

    def clean(x):
        return None if isinstance(x, str) and x.strip().lower() in ("null", "none", "") else x
    grid = {k: [clean(x) for x in pb.values(s.get(k, v))] for k, v in allowed.items()}
    grid["setup"] = [setup]
    first = ["setup", "timeframe"] + PATS[setup]
    order = first + [k for k in grid if k not in first]
    loop = [k for k in order if len(grid[k]) > 1]
    fixed = {k: grid[k][0] for k in order}
    combos = [{**fixed, **dict(zip(loop, v))} for v in itertools.product(*(grid[k] for k in loop))]
    insts = cfg["data"].get("instrument", "ES")
    pb.low_priority()
    for inst in (insts if isinstance(insts, list) else [insts]):
        stamp = f"{inst}_{datetime.now():%Y%m%d_%H%M%S}"
        if len(combos) == 1:
            pb.run_single(pb.Market(inst, cfg), combos[0], cfg, stamp)
        else:
            sweep(combos, loop, cfg, inst, stamp, int(cfg.get("min_trades", 100)))


if __name__ == "__main__":
    main()
