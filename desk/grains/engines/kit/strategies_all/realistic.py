"""Realistic fills for run.py (yaml key  fills: realistic): the same rules as breakout_study/strategy_sweep.sim, but
  * the stop, TP1, the stop lock and the ATR trail are rounded to the tick AGAINST the trader
    (long stop down, long TP1 up, short mirrored), as a real order has to sit on a tick;
  * a stop that the market gaps through is filled at the bar's OPEN, not at the stop price.
Costs are the yaml costs, as with exact fills. Only the ATR trail exists here (trail: bars is not supported).
Same code as grain_search/grain_search.py sim().
"""
import math

import numpy as np
from numba import njit


@njit(cache=True)
def _rnd(p, sd, is_stop, tick):
    q = p / tick
    if is_stop == (sd == 1):
        return math.floor(q + 1e-9) * tick
    return math.ceil(q - 1e-9) * tick


@njit(cache=True)
def sim(EB, SD, F, AT, PX, o, h, l, c, kind, slk, cap, minstop, tp1, frac, lock, tval, maxhold, costpts, tick, real):
    """-> trades (k, exit bar, net R, cost R, risk): k = index into the entries"""
    n = len(EB); N = len(c)
    tr = np.zeros((n, 5)); nt = 0
    busy = -1
    for t in range(n):
        i = EB[t]
        if i <= busy:
            continue
        sd = SD[t]; f = F[t]; a = AT[t]
        if not (a > 0):
            continue
        dist = min(slk * a, cap * PX[t] / 100.0)
        if dist < minstop:
            continue
        risk = dist
        s = f - sd * dist
        tpx = f + sd * tp1 * risk
        if real:
            s = _rnd(s, sd, True, tick); tpx = _rnd(tpx, sd, False, tick)
        start = i + 1 if kind == 2 else i
        last = min(N - 1, i + maxhold)
        if start > last:
            continue
        open1 = True; w = 1.0; res = 0.0; ns = s; best = f; done = False; jx = last
        for j in range(start, last + 1):
            s = ns
            if (sd == 1 and l[j] <= s) or (sd == -1 and h[j] >= s):
                fill = s
                if real and j > i:
                    fill = min(s, o[j]) if sd == 1 else max(s, o[j])
                res += w * (fill - f) * sd / risk
                done = True; jx = j
                break
            if open1 and ((sd == 1 and h[j] >= tpx) or (sd == -1 and l[j] <= tpx)):
                res += frac * (tpx - f) * sd / risk; w = 1.0 - frac; open1 = False
                lk = f + sd * lock * risk
                if real:
                    lk = _rnd(lk, sd, True, tick)
                ns = max(ns, lk) if sd == 1 else min(ns, lk)
                if w <= 1e-9:
                    done = True; jx = j
                    break
            if sd == 1:
                best = max(best, h[j])
            else:
                best = min(best, l[j])
            if not open1:
                tl = best - sd * tval * a
                if real:
                    tl = _rnd(tl, sd, True, tick)
                ns = max(ns, tl) if sd == 1 else min(ns, tl)
        if not done:
            res += w * (c[last] - f) * sd / risk
        busy = jx
        tr[nt, 0] = t; tr[nt, 1] = jx; tr[nt, 2] = res - costpts / risk; tr[nt, 3] = costpts / risk; tr[nt, 4] = risk
        nt += 1
    return tr[:nt]


def stat_cols(net):
    """the run.py stats keys (..._all) from a net-R array"""
    n = len(net)
    eq = np.cumsum(net)
    dd = float((np.maximum.accumulate(np.r_[0.0, eq]) - np.r_[0.0, eq]).max()) if n else 0.0
    tot = float(net.sum()) if n else 0.0
    pos, neg = float(net[net > 0].sum()), float(net[net < 0].sum())
    return {"n_all": n, "win%_all": round(100 * float((net > 0).mean()), 1) if n else 0.0, "netR_all": round(tot, 2),
            "avgR_all": round(tot / max(n, 1), 3), "dd_all": round(dd, 2),
            "pf_all": round(pos / -neg, 2) if neg < 0 else np.nan, "ndd_all": round(tot / dd, 2) if dd > 0 else np.nan}
