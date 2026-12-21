"""Entry x exit engine v3 (numba, 1-minute bars). As xeng.py plus:
 * commission configurable (default 0), slippage 1 tick on market and stop fills
 * OCO brackets: typ 3 = stop entries at lvl (long) / lvl2 (short), typ 4 = limit entries at lvl (short) / lvl2 (long);
   the first level touched decides the side (dir 0 in the table)
 * stats over three periods (2016-19, 2020-22, 2023-26) for a consistency score
 * per trade: side recorded (for the overlap check between strategies)

Entry table fields: i (first minute the order is live), exp (minute it dies), dir (+1/-1, 0 = bracket), typ
(0 market at i's open, 1 limit, 2 stop, 3 stop bracket, 4 limit bracket), lvl, lvl2, a0 (chart ATR), a1 (daily ATR),
sd (pattern stop distance, -1 none), opp (minute of the next opposite signal, -1 none), hot (entry-candle volume flag).

Exit vector (15): 0 unit (0 chart ATR, 1 daily ATR)  1 slA  2 smode (1 = pattern stop capped at slA)  3 tp1R  4 frac
 5 tp2R  6 beR  7 trA  8 trStart  9 hold (minutes, capped at 7 days)  10 eod  11 flip  12 lockBE
 13 vmode (0 off, 1 2x on a hot entry candle, 2 add-on on a hot candle our way right after the entry, 3 both)
 14 record (analysis)  15 base quantity cap (0 off)  16 minimum stop in ticks (0 off)
"""
from __future__ import annotations

import math

import numba as nb
import numpy as np

NX = 17
EF = ("i", "exp", "dir", "typ", "lvl", "lvl2", "a0", "a1", "sd", "opp", "hot")


@nb.njit(cache=True)
def _sim(o, h, l, c, tmin, eodf, yr, E_i, E_exp, E_dir, E_typ, E_lvl, E_lvl2, E_a0, E_a1, E_sd, E_opp, E_hot,
         bidx, bend, bok, X, tick, pv, risk, fee, out_u, out_y, out_e, out_x, out_d, out_m):
    n_e = len(E_i); nm = len(o); nb_ = len(bend)
    slip = tick
    last = -1; k = 0
    unit = int(X[0]); slA = X[1]; smode = int(X[2]); tp1R = X[3]; frac = X[4]; tp2R = X[5]
    beR = X[6]; trA = X[7]; trS = X[8]; hold = min(X[9], 10080.0); eod = X[10] > 0.5; flip = X[11] > 0.5
    lockBE = X[12] > 0.5; vm = int(X[13]); want_m = 0.5 < X[14] < 1.5; want_q = int(X[14] + 0.5)   # 2 largest position, 3 base qty, 4 stop ticks, 5 pattern stop used
    for e in range(n_e):
        i0 = E_i[e]
        if i0 <= last or i0 >= nm:
            continue
        a = E_a0[e] if unit == 0 else E_a1[e]
        if not (a > 0):
            continue
        typ = E_typ[e]; d = E_dir[e]
        fi = -1; ep = 0.0
        if typ == 0:
            fi = i0; ep = o[i0] + d * slip
        else:
            lv = E_lvl[e]; lv2 = E_lvl2[e]
            for j in range(i0, min(E_exp[e], nm)):
                if typ == 1:
                    if d > 0 and l[j] <= lv - tick:      # a limit fills only when traded through by a tick
                        fi = j; ep = min(o[j], lv); break
                    if d < 0 and h[j] >= lv + tick:
                        fi = j; ep = max(o[j], lv); break
                elif typ == 2:
                    if d > 0 and h[j] >= lv:
                        fi = j; ep = max(o[j], lv) + slip; break
                    if d < 0 and l[j] <= lv:
                        fi = j; ep = min(o[j], lv) - slip; break
                elif typ == 3:                   # stop bracket: the side touched first (nearer the open on a 2-sided minute)
                    up = h[j] >= lv; dn = l[j] <= lv2
                    if up and dn:
                        if abs(lv - o[j]) <= abs(o[j] - lv2):
                            dn = False
                        else:
                            up = False
                    if up:
                        d = 1; fi = j; ep = max(o[j], lv) + slip; break
                    if dn:
                        d = -1; fi = j; ep = min(o[j], lv2) - slip; break
                else:                            # limit bracket: fade the level traded through by a tick
                    up = h[j] >= lv + tick; dn = l[j] <= lv2 - tick
                    if up and dn:
                        if abs(lv - o[j]) <= abs(o[j] - lv2):
                            dn = False
                        else:
                            up = False
                    if up:
                        d = -1; fi = j; ep = max(o[j], lv); break
                    if dn:
                        d = 1; fi = j; ep = min(o[j], lv2); break
            if fi < 0:
                continue
        dist = slA * a
        if smode == 1 and E_sd[e] > 0:
            dist = min(E_sd[e], slA * a)
        dist = max(dist, 2 * tick)
        if X[16] > 0:
            dist = max(dist, X[16] * tick)
        dist = math.ceil(dist / tick - 1e-9) * tick
        qb = max(1.0, math.floor(risk / (dist * pv) + 0.5))
        if X[15] > 0:
            qb = min(qb, X[15])
        q = qb * 2.0 if ((vm == 1 or vm == 3) and E_hot[e] > 0) else qb
        q1 = q
        if frac < 0.999 and q >= 2:
            q1 = min(q - 1, max(1.0, math.floor(q * frac + 0.5)))
        stop = ep - d * dist
        t1 = ep + d * math.ceil(tp1R * dist / tick - 1e-9) * tick if tp1R > 0 else np.nan
        t2 = ep + d * math.ceil(tp2R * dist / tick - 1e-9) * tick if tp2R > 0 else np.nan
        left = q; pnl = -fee * q; best = ep; done1 = tp1R <= 0; avg = ep
        opp = E_opp[e] if typ < 3 else -1
        t0 = tmin[fi]
        addAt = -1
        b0 = bidx[fi]
        if (vm == 2 or vm == 3) and b0 >= 0:
            ab = b0 if typ == 0 else b0 + 1
            if ab < nb_ and bok[ab] == d:
                addAt = bend[ab]
        xj = -1; maxq = q
        lim = typ == 1 or typ == 4               # a limit fill: the fill minute's far extreme may come before the fill
        for j in range(fi, nm):
            nof = lim and j == fi
            if j == addAt and left > 0:
                px = o[j] + d * slip
                avg = (avg * left + px * qb) / (left + qb); left += qb; pnl -= fee * qb
                maxq = max(maxq, left)
            if j > fi and flip and opp >= 0 and j >= opp:
                px = o[j] - d * slip
                pnl += d * (px - avg) * pv * left - fee * left; left = 0; xj = j; break
            if (d > 0 and l[j] <= stop) or (d < 0 and h[j] >= stop):
                px = (min(o[j], stop) if d > 0 else max(o[j], stop)) - d * slip
                if j == fi:
                    px = stop - d * slip
                pnl += d * (px - avg) * pv * left - fee * left; left = 0; xj = j; break
            if not nof and not done1 and ((d > 0 and h[j] >= t1) or (d < 0 and l[j] <= t1)):
                done1 = True
                px = max(o[j], t1) if d > 0 else min(o[j], t1)
                if j == fi:
                    px = t1
                qq = min(q1, left)
                pnl += d * (px - avg) * pv * qq - fee * qq; left -= qq
                if lockBE:
                    stop = max(stop, ep) if d > 0 else min(stop, ep)
                if left <= 0:
                    xj = j; break
            if not nof and tp2R > 0 and ((d > 0 and h[j] >= t2) or (d < 0 and l[j] <= t2)):
                px = max(o[j], t2) if d > 0 else min(o[j], t2)
                if j == fi:
                    px = t2
                pnl += d * (px - avg) * pv * left - fee * left; left = 0; xj = j; break
            if eod and eodf[j]:
                px = c[j] - d * slip
                pnl += d * (px - avg) * pv * left - fee * left; left = 0; xj = j; break
            if j + 1 >= nm or tmin[j + 1] - t0 >= hold:
                px = c[j] - d * slip
                pnl += d * (px - avg) * pv * left - fee * left; left = 0; xj = j; break
            if not nof:
                best = max(best, h[j]) if d > 0 else min(best, l[j])
            mfe = d * (best - ep)
            if beR > 0 and mfe >= beR * dist:
                stop = max(stop, ep) if d > 0 else min(stop, ep)
            if trA > 0 and mfe >= trS * dist:
                ns = best - d * trA * a
                stop = max(stop, ns) if d > 0 else min(stop, ns)
        if want_m:
            st0 = ep - d * dist; bm = ep
            for j in range(fi, nm):
                if tmin[j] - t0 >= 10080.0:
                    break
                if (d > 0 and l[j] <= st0) or (d < 0 and h[j] >= st0):
                    break
                if lim and j == fi:
                    continue
                bm = max(bm, h[j]) if d > 0 else min(bm, l[j])
            out_m[k] = d * (bm - ep) / dist
        if want_q == 2:
            out_m[k] = maxq
        elif want_q == 3:
            out_m[k] = qb
        elif want_q == 4:
            out_m[k] = dist / tick
        elif want_q == 5:
            out_m[k] = 1.0 if (smode == 1 and E_sd[e] > 0 and E_sd[e] < slA * a) else 0.0
        out_u[k] = pnl; out_y[k] = yr[xj]; out_e[k] = fi; out_x[k] = xj; out_d[k] = d; k += 1
        last = xj
    return k


@nb.njit(cache=True)
def _nd(u, y, n, y0, y1):
    eq = 0.0; pk = 0.0; dd = 0.0; cnt = 0
    for i in range(n):
        if y[i] < y0 or y[i] > y1:
            continue
        eq += u[i]; pk = max(pk, eq); dd = max(dd, pk - eq); cnt += 1
    r = eq / dd if dd > 0 else (20.0 if eq > 0 else 0.0)
    return eq, dd, r, cnt


@nb.njit(cache=True)
def _stats(u, y, n):
    """[net, dd, nd, nd 16-22, nd 23-26, years+, years, nd 16-19, nd 20-22, nd 23-26]"""
    res = np.zeros(10)
    if n == 0:
        return res
    a = _nd(u, y, n, 2000, 2100); res[0] = a[0]; res[1] = a[1]; res[2] = a[2]
    # v2 (2026-12-20): in-sample = up to 2023, out-of-sample = 2024 on (walk-forward re-optimisation)
    res[3] = _nd(u, y, n, 2000, 2023)[2]; res[4] = _nd(u, y, n, 2024, 2100)[2]
    res[7] = _nd(u, y, n, 2000, 2019)[2]; res[8] = _nd(u, y, n, 2020, 2023)[2]; res[9] = res[4]
    yp = 0; yn = 0
    for yy in range(2010, 2030):
        s = 0.0; has = False
        for i in range(n):
            if y[i] == yy:
                s += u[i]; has = True
        if has:
            yn += 1
            if s > 0:
                yp += 1
    res[5] = yp; res[6] = yn
    return res


@nb.njit(parallel=True, cache=True)
def grid(o, h, l, c, tmin, eodf, yr, E_i, E_exp, E_dir, E_typ, E_lvl, E_lvl2, E_a0, E_a1, E_sd, E_opp, E_hot,
         bidx, bend, bok, XS, tick, pv, risk, fee):
    """per exit vector: [trades, net, dd, nd, nd1, nd2, yp, yn, ndA, ndB, ndC]"""
    m = XS.shape[0]; n = len(E_i)
    R = np.zeros((m, 11))
    for p in nb.prange(m):
        u = np.zeros(n); y = np.zeros(n, np.int64); ee = np.zeros(n, np.int64); xx = np.zeros(n, np.int64)
        dd_ = np.zeros(n, np.int64); mm = np.zeros(1)
        x = XS[p].copy(); x[14] = 0.0
        k = _sim(o, h, l, c, tmin, eodf, yr, E_i, E_exp, E_dir, E_typ, E_lvl, E_lvl2, E_a0, E_a1, E_sd, E_opp, E_hot,
                 bidx, bend, bok, x, tick, pv, risk, fee, u, y, ee, xx, dd_, mm)
        R[p, 0] = k
        R[p, 1:] = _stats(u, y, k)
    return R


def xvec(X):
    X = np.asarray(X, float)
    if X.ndim == 1:
        return np.r_[X, np.zeros(NX - len(X))] if len(X) < NX else X
    return np.hstack([X, np.zeros((X.shape[0], NX - X.shape[1]))]) if X.shape[1] < NX else X


def grid_run(M, E, V, XS, tick, pv, risk=1000.0, fee=0.0):
    return grid(*M, *(E[f] for f in EF), *V, np.ascontiguousarray(xvec(XS), float), tick, pv, risk, fee)


def trades(M, E, V, X, tick, pv, risk=1000.0, fee=0.0, mfe=False, qty=False):
    """per trade: pnl $, exit year, entry minute, exit minute, side, potential R (mfe=True) or largest position (qty=True)."""
    n = len(E["i"]); x = xvec(X).copy(); x[14] = float(qty) if qty else (1.0 if mfe else 0.0)
    u = np.zeros(n); y = np.zeros(n, np.int64); ee = np.zeros(n, np.int64); xx = np.zeros(n, np.int64)
    dd_ = np.zeros(n, np.int64); mm = np.zeros(n)
    k = _sim(*M, *(E[f] for f in EF), *V, x, tick, pv, risk, fee, u, y, ee, xx, dd_, mm)
    return u[:k], y[:k], ee[:k], xx[:k], dd_[:k], mm[:k]


def market(m1):
    ny = m1["t"].dt.tz_convert("America/New_York").dt.tz_localize(None)
    mod = (ny.dt.hour * 60 + ny.dt.minute).to_numpy()
    tmin = ny.to_numpy().astype("datetime64[m]").astype(np.int64)
    nxt = np.r_[mod[1:], -1]
    eodf = (mod >= 570) & (mod < 860) & ((mod == 859) | (nxt >= 860) | (nxt < 570))
    yr = ny.dt.year.to_numpy().astype(np.int64)
    return tuple(np.ascontiguousarray(m1[k].to_numpy(float)) for k in ("open", "high", "low", "close")) + (tmin, eodf, yr)


def vol_arrays(bars, nmin):
    st = bars.m1_start.to_numpy(np.int64); en = bars.m1_end.to_numpy(np.int64)
    bidx = np.full(nmin, -1, np.int64)
    for b in range(len(st)):
        bidx[st[b]:en[b]] = b
    v = bars.v.to_numpy(float); o = bars.o.to_numpy(float); c = bars.c.to_numpy(float)
    avg6 = np.r_[np.full(6, np.nan), np.convolve(v, np.ones(6) / 6, "valid")[:-1]]
    with np.errstate(invalid="ignore"):
        hot = v >= 1.5 * avg6
    bok = np.where(hot & (c > o), 1, np.where(hot & (c < o), -1, 0)).astype(np.int64)
    return bidx, np.ascontiguousarray(np.minimum(en, nmin - 1)), bok
