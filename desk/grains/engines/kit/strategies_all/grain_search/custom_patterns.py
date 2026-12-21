"""Extra entry patterns for the grain search (ZC / ZS), made from what the grain study showed:

  orb    opening-range breakout of the grain day session (09:30 New York = 08:30 Chicago). Range = the first or_min
         minutes; then a BUY STOP 1 tick above the range high / SELL STOP 1 tick below the low, first touch per side,
         until `end` (New York). first_only: true = only the first side that breaks trades that day. (kind 1)
  pdhl   break of the previous N sessions' high / low (CME session 18:00-17:00 NY): stop order 1 tick beyond, first
         touch per side per session, optionally only inside `hours`. (kind 1)
  fade   mean reversion after a big bar: range >= k x ATR(14) of the bar before and the close in the outer
         close_pct of the range -> enter AGAINST it at the close (grains mean-revert at 3-5m). (kind 2)

Each returns the same entries dict as breakout_study/strategy_sweep.Ctx.entries, so strategy_sweep.sim / run.py can
trade them with the normal ATR stop (% cap), TP1, trail, time exit. Entries on bars opening 16:45-18:00 NY are skipped.
"""
import numpy as np
import pandas as pd
from numba import njit

PATTERNS = ("orb", "pdhl", "fade", "night_open", "donch", "squeeze", "dip", "ema_cross", "rsi_pb", "inside_brk")
# 2026-12-19, ideas from the ES / NQ / ZS winners (all on chart bars, close entries = kind 2 unless noted):
#   donch      close crosses above the highest high of the N bars before (below the lowest low) - INDEX_1h_55_breakout
#   squeeze    Bollinger(len, 2) inside Keltner(len, kck x ATR) for >= min_sq bars, then the first close outside the
#              Bollinger band trades that way - MULTI_4h_squeeze_break
#   dip        a new N-bar high in the last L bars, price pulled back >= k x ATR from the high of those L bars, then a
#              bullish bar closing above the previous high -> buy (mirror for shorts) - ZS_15m_candle_dip idea
#   ema_cross  EMA(fast) crosses EMA(slow)
#   rsi_pb     RSI(n) crosses below lvl while the close is above EMA(trend) -> buy (above 100-lvl under it -> sell)
#   inside_brk inside bar (optionally also the narrowest of the last nr bars) -> stop 1 tick beyond its high / low on
#              the next bar only (kind 1)
DAY_OPEN = {"SB": 3 * 60 + 30, "KC": 4 * 60 + 15, "CC": 4 * 60 + 45}   # orb range start, New York (ICE softs); others 09:30
DEFAULTS = {
    "orb": {"or_min": 30, "end": "13:00", "first_only": False},
    "pdhl": {"days": 1, "hours": "all"},
    "fade": {"k_atr": 3.0, "close_pct": 0.25, "hours": "all"},
    "night_open": {"at": "20:00", "side": 1, "skip_dow": None},
    "donch": {"n": 55, "hours": "all"},
    "squeeze": {"len": 20, "kck": 1.5, "min_sq": 5, "hours": "all"},
    "dip": {"n": 50, "look": 20, "k": 1.5, "hours": "all"},
    "ema_cross": {"fast": 9, "slow": 21, "hours": "all"},
    "rsi_pb": {"n": 2, "lvl": 10, "trend": 200, "hours": "all"},
    "inside_brk": {"nr": 0, "hours": "all"},
}
_HRS = ["09:30-14:20", "18:00-09:30"]
VARIANTS = {          # one-at-a-time entry variants for the search
    "orb": {"or_min": [15, 60, 90], "end": ["11:00", "12:00", "14:15"], "first_only": [True]},
    "pdhl": {"days": [2, 3, 5, 10], "hours": ["09:30-14:20", "18:00-09:30"]},
    "fade": {"k_atr": [2.0, 2.5, 4.0, 5.0], "close_pct": [0.15, 0.35], "hours": ["09:30-14:20", "18:00-09:30"]},
    "night_open": {"skip_dow": [2]},
    "donch": {"n": [20, 34, 100, 200], "hours": _HRS},
    "squeeze": {"len": [14, 30], "kck": [1.0, 2.0], "min_sq": [3, 10], "hours": _HRS},
    "dip": {"n": [20, 100], "look": [10, 40], "k": [1.0, 2.0, 3.0], "hours": _HRS},
    "ema_cross": {"fast": [5, 20], "slow": [50, 100], "hours": _HRS},
    "rsi_pb": {"n": [3, 14], "lvl": [5, 20, 30], "trend": [50, 100], "hours": _HRS},
    "inside_brk": {"nr": [4, 7], "hours": _HRS},
}
_ATR = {}


def hhmm(s):
    a, b = str(s).split(":")
    return int(a) * 60 + int(b)


def _atr(cx, tf):
    key = (cx.inst, tf)
    if key not in _ATR:
        t, o, h, l, c = cx.mk.bars(tf)[:5]
        _ATR.clear()
        import strategy_sweep as ss                 # engine ATR (= ta.atr, RMA) so the stop matches the other patterns
        _ATR[key] = np.asarray(ss.pb.atr(h, l, c, 14), float)
    return _ATR[key]


def _mins(t):
    return np.asarray(t.hour * 60 + t.minute, np.int64)


def _window(m, hours):
    if hours in (None, "all"):
        return np.ones(len(m), np.bool_)
    a, b = (hhmm(x) for x in str(hours).split("-"))
    return ((m >= a) & (m < b)) if a <= b else ((m >= a) | (m < b))


def _pack(cx, tf, SB, EB, SD, F, kind):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    rc = cx.raw.bars(tf)[4]
    off = c - rc
    A = _atr(cx, tf)
    SB = np.asarray(SB, np.int64); EB = np.asarray(EB, np.int64)
    SD = np.asarray(SD, np.int64); F = np.asarray(F, float)
    m = _mins(t)
    ok = ~((m[EB] >= 16 * 60 + 45) & (m[EB] < 18 * 60)) & (SB >= 0)
    SB, EB, SD, F = SB[ok], EB[ok], SD[ok], F[ok]
    o_ = np.argsort(EB, kind="stable")
    SB, EB, SD, F = SB[o_], EB[o_], SD[o_], F[o_]
    return dict(kind=kind, EB=EB, SD=SD, F=F, AT=A[SB], PX=F - off[EB], ISB=np.zeros(len(EB), np.bool_),
                bars=(t, o, h, l, c))


@njit(cache=True)
def _first_hit(a, b, mo, mh, ml, lv, sv):
    """v2: both stop entries inside one chart bar -> the side the 1-minute bars a..b-1 reach first (+1 / -1);
    both inside one minute -> the level nearer to that minute's open (a live OCA pair fills the first one touched)"""
    for j in range(a, b):
        up = mh[j] >= lv; dn = ml[j] <= sv
        if up and dn:
            return 1 if abs(lv - mo[j]) <= abs(mo[j] - sv) else -1
        if up:
            return 1
        if dn:
            return -1
    return 1 if abs(lv - mo[a]) <= abs(mo[a] - sv) else -1


def _m1(cx, tf):
    mk = cx.mk
    return mk.bars(tf)[5], mk.mo, mk.mh, mk.ml


@njit(cache=True)
def _orb_loop(day, m, o, h, l, tick, open_m, or_end, end_m, first_only, bs, mo, mh, ml):
    n = len(day)
    SB = np.empty(2 * n // 10 + 10, np.int64); EB = np.empty_like(SB); SD = np.empty_like(SB); F = np.empty(len(SB))
    k = 0
    cur = -1; hi = -1e18; lo = 1e18; doneL = False; doneS = False; have = False
    for i in range(1, n):
        if day[i] != cur:
            cur = day[i]; hi = -1e18; lo = 1e18; doneL = False; doneS = False; have = False
        if m[i] >= open_m and m[i] < or_end:
            hi = max(hi, h[i]); lo = min(lo, l[i]); have = True
            continue
        if not have or m[i] < or_end or m[i] >= end_m or k >= len(SB) - 2:
            continue
        lv = hi + tick; sv = lo - tick
        hitL = (not doneL) and h[i] >= lv
        hitS = (not doneS) and l[i] <= sv
        if hitL and hitS:                          # v2: both sides on one bar -> the one the 1m bars reach first
            sd1 = _first_hit(bs[i], bs[i + 1], mo, mh, ml, lv, sv)
            hitL = sd1 == 1; hitS = sd1 == -1
            doneL = True; doneS = True
        if hitL:
            SB[k] = i - 1; EB[k] = i; SD[k] = 1; F[k] = max(lv, o[i]); k += 1; doneL = True
            if first_only:
                doneS = True
        elif hitS:
            SB[k] = i - 1; EB[k] = i; SD[k] = -1; F[k] = min(sv, o[i]); k += 1; doneS = True
            if first_only:
                doneL = True
    return SB[:k], EB[:k], SD[:k], F[:k]


@njit(cache=True)
def _touch_loop(sess, lvH, lvL, ok, o, h, l, tick, bs, mo, mh, ml):
    n = len(sess)
    SB = np.empty(n // 5 + 10, np.int64); EB = np.empty_like(SB); SD = np.empty_like(SB); F = np.empty(len(SB))
    k = 0; cur = -1; doneL = False; doneS = False
    for i in range(1, n):
        if sess[i] != cur:
            cur = sess[i]; doneL = False; doneS = False
        if not ok[i] or np.isnan(lvH[i]) or k >= len(SB) - 2:
            continue
        lv = lvH[i] + tick; sv = lvL[i] - tick
        hitL = (not doneL) and h[i] >= lv
        hitS = (not doneS) and l[i] <= sv
        if hitL and hitS:                          # v2: the side the 1m bars reach first
            sd1 = _first_hit(bs[i], bs[i + 1], mo, mh, ml, lv, sv)
            hitL = sd1 == 1; hitS = sd1 == -1
            doneL = True; doneS = True
        if hitL:
            SB[k] = i - 1; EB[k] = i; SD[k] = 1; F[k] = max(lv, o[i]); k += 1; doneL = True
        elif hitS:
            SB[k] = i - 1; EB[k] = i; SD[k] = -1; F[k] = min(sv, o[i]); k += 1; doneS = True
    return SB[:k], EB[:k], SD[:k], F[:k]


def orb(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    om = int(p["or_min"])
    if om % tf or tf > 30:
        raise SystemExit(f"orb: or_min {om} needs a timeframe that divides it (<= 30m)")
    m = _mins(t)
    day = np.asarray((t.tz_localize(None).normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1), np.int64)
    op = DAY_OPEN.get(cx.mk.inst, 9 * 60 + 30)
    r = _orb_loop(day, m, o, h, l, cx.mk.tick, op, op + om, hhmm(p["end"]), bool(p["first_only"]), *_m1(cx, tf))
    return _pack(cx, tf, *r, kind=1)


def pdhl(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    sess = np.asarray(((t.tz_localize(None) + pd.Timedelta(hours=6)).normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1),
                      np.int64)
    g = pd.DataFrame({"s": sess, "h": h, "l": l}).groupby("s").agg(h=("h", "max"), l=("l", "min"))
    n = int(p["days"])
    H = g.h.rolling(n).max().shift(); L = g.l.rolling(n).min().shift()
    lvH = H.reindex(sess).to_numpy(); lvL = L.reindex(sess).to_numpy()
    ok = _window(_mins(t), p["hours"])
    r = _touch_loop(sess, lvH, lvL, ok, o, h, l, cx.mk.tick, *_m1(cx, tf))
    return _pack(cx, tf, *r, kind=1)


def fade(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    A = _atr(cx, tf)
    rng = h - l
    Ap = np.r_[np.nan, A[:-1]]
    big = rng >= float(p["k_atr"]) * Ap
    cp = float(p["close_pct"])
    with np.errstate(invalid="ignore", divide="ignore"):
        pos = (c - l) / np.where(rng > 0, rng, np.nan)
    up = big & (pos >= 1 - cp) & (c > o)
    dn = big & (pos <= cp) & (c < o)
    ok = _window(_mins(t), p["hours"])
    iu = np.flatnonzero(up & ok); idn = np.flatnonzero(dn & ok)
    SB = np.r_[iu, idn]; SD = np.r_[-np.ones(len(iu), np.int64), np.ones(len(idn), np.int64)]
    return _pack(cx, tf, SB, SB.copy(), SD, c[SB], kind=2)


def night_open(cx, tf, p):
    """buy (side 1) at the OPEN of the bar starting at `at` (New York; 20:00 = grain night-session open, 19:00 Chicago).
    Needs an order in the pre-open so it fills in the opening match. skip_dow: session weekday to skip (0 = Monday
    session = Sunday night). kind 1 with the fill = that bar's open."""
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    m = _mins(t)
    i = np.flatnonzero(m == hhmm(p["at"]))
    i = i[i > 0]
    if p.get("skip_dow") is not None:
        sess = (t.tz_localize(None) + pd.Timedelta(hours=6))[i]
        i = i[np.asarray(sess.dayofweek) != int(p["skip_dow"])]
    sd = int(p.get("side", 1))
    return _pack(cx, tf, i - 1, i, np.full(len(i), sd, np.int64), o[i], kind=1)


def _ema(x, n): return pd.Series(x).ewm(span=int(n), adjust=False).mean().to_numpy()


def _close_entries(cx, tf, up, dn, p):
    """close entries (kind 2): long where up, short where dn, inside p['hours']"""
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    ok = _window(_mins(t), p.get("hours", "all"))
    up = np.nan_to_num(up, nan=0).astype(bool) & ok; dn = np.nan_to_num(dn, nan=0).astype(bool) & ok
    iu = np.flatnonzero(up); idn = np.flatnonzero(dn)
    SB = np.r_[iu, idn]; SD = np.r_[np.ones(len(iu), np.int64), -np.ones(len(idn), np.int64)]
    return _pack(cx, tf, SB, SB.copy(), SD, c[SB], kind=2)


def donch(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    n = int(p["n"])
    hh = pd.Series(h).rolling(n).max().shift(1).to_numpy(); ll = pd.Series(l).rolling(n).min().shift(1).to_numpy()
    with np.errstate(invalid="ignore"):
        up = (c > hh) & (np.r_[np.nan, c[:-1]] <= np.r_[np.nan, hh[:-1]])
        dn = (c < ll) & (np.r_[np.nan, c[:-1]] >= np.r_[np.nan, ll[:-1]])
    return _close_entries(cx, tf, up, dn, p)


def squeeze(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    n = int(p["len"]); A = _atr(cx, tf)
    m = pd.Series(c).rolling(n).mean().to_numpy(); sd = pd.Series(c).rolling(n).std(ddof=0).to_numpy()
    with np.errstate(invalid="ignore"):
        sq = (m + 2 * sd < m + float(p["kck"]) * A) & (m - 2 * sd > m - float(p["kck"]) * A)
    run = pd.Series(sq.astype(int)).groupby((~sq).cumsum()).cumsum().to_numpy()          # bars in a row squeezed
    prev_run = np.r_[0, run[:-1]]
    rel = (~sq) & (prev_run >= int(p["min_sq"]))
    with np.errstate(invalid="ignore"):
        up = rel & (c > m + 2 * sd); dn = rel & (c < m - 2 * sd)
    return _close_entries(cx, tf, up, dn, p)


def dip(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    n, L, k = int(p["n"]), int(p["look"]), float(p["k"]); A = _atr(cx, tf)
    newH = h >= pd.Series(h).rolling(n).max().to_numpy(); newL = l <= pd.Series(l).rolling(n).min().to_numpy()
    recH = pd.Series(newH.astype(float)).rolling(L).max().shift(1).to_numpy() > 0
    recL = pd.Series(newL.astype(float)).rolling(L).max().shift(1).to_numpy() > 0
    hiL = pd.Series(h).rolling(L).max().shift(1).to_numpy(); loL = pd.Series(l).rolling(L).min().shift(1).to_numpy()
    pc = np.r_[np.nan, c[:-1]]; ph = np.r_[np.nan, h[:-1]]; pl = np.r_[np.nan, l[:-1]]; pA = np.r_[np.nan, A[:-1]]
    with np.errstate(invalid="ignore"):
        up = recH & (hiL - pc >= k * pA) & (c > o) & (c > ph)
        dn = recL & (pc - loL >= k * pA) & (c < o) & (c < pl)
    return _close_entries(cx, tf, up, dn, p)


def ema_cross(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    d = _ema(c, p["fast"]) - _ema(c, p["slow"]); pd_ = np.r_[np.nan, d[:-1]]
    with np.errstate(invalid="ignore"):
        up = (d > 0) & (pd_ <= 0); dn = (d < 0) & (pd_ >= 0)
    up[: int(p["slow"])] = False; dn[: int(p["slow"])] = False
    return _close_entries(cx, tf, up, dn, p)


def rsi_pb(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    n, lv = int(p["n"]), float(p["lvl"])
    dlt = np.diff(c, prepend=c[0]); g = pd.Series(np.maximum(dlt, 0)).ewm(alpha=1 / n, adjust=False).mean().to_numpy()
    ls = pd.Series(np.maximum(-dlt, 0)).ewm(alpha=1 / n, adjust=False).mean().to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        r = 100 - 100 / (1 + g / ls)
    pr = np.r_[np.nan, r[:-1]]; tr = _ema(c, p["trend"])
    with np.errstate(invalid="ignore"):
        up = (r < lv) & (pr >= lv) & (c > tr); dn = (r > 100 - lv) & (pr <= 100 - lv) & (c < tr)
    up[: int(p["trend"])] = False; dn[: int(p["trend"])] = False
    return _close_entries(cx, tf, up, dn, p)


def inside_brk(cx, tf, p):
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    tick = cx.mk.tick; nr = int(p["nr"])
    ins = np.r_[False, (h[1:] <= h[:-1]) & (l[1:] >= l[:-1])]                    # bar j inside bar j-1
    if nr > 1:
        rg = h - l; ins &= rg <= pd.Series(rg).rolling(nr).min().to_numpy()
    ok = _window(_mins(t), p.get("hours", "all"))
    i = np.flatnonzero(ins[:-1]) + 1                                            # order bar = the bar after the inside bar
    i = i[ok[i]]
    lv = h[i - 1] + tick; sv = l[i - 1] - tick
    hl = h[i] >= lv; hs = l[i] <= sv
    bs, mo, mh, ml = _m1(cx, tf)                                                 # v2: both hit -> first on 1m
    for q in np.flatnonzero(hl & hs):
        if _first_hit(bs[i[q]], bs[i[q] + 1], mo, mh, ml, lv[q], sv[q]) == 1:
            hs[q] = False
        else:
            hl[q] = False
    one = hl ^ hs
    il, is_ = i[one & hl], i[one & hs]
    SB = np.r_[il - 1, is_ - 1]; EB = np.r_[il, is_]
    SD = np.r_[np.ones(len(il), np.int64), -np.ones(len(is_), np.int64)]
    F = np.r_[np.maximum(h[il - 1] + tick, o[il]), np.minimum(l[is_ - 1] - tick, o[is_])]
    return _pack(cx, tf, SB, EB, SD, F, kind=1)


def entries(cx, tf, name, p):
    q = dict(DEFAULTS[name]); q.update({k: v for k, v in (p or {}).items() if k in q})
    return {"orb": orb, "pdhl": pdhl, "fade": fade, "night_open": night_open, "donch": donch, "squeeze": squeeze, "dip": dip,
            "ema_cross": ema_cross, "rsi_pb": rsi_pb, "inside_brk": inside_brk}[name](cx, tf, q)
