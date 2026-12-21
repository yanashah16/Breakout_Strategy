"""Breakout search on ZS / ZC (2026-12-17).
Families: opening range (day 9:30 and night 20:00 New York, first 5-60 min), previous day / day-session / week high-low,
floor pivots R1/S1 and R2/S2, overnight range, Larry Williams volatility breakout (open +- k x yesterday's range),
Donchian N-bar high/low on 15/30/60m (gold_weeklybar.txt idea; its weekly-open bias is one of the filters),
Nifty momentum (nifty_buy_strategy.pptx: Supertrend + Bollinger + pivot + RSI + Williams %R, Supertrend exit),
and false-break FADES of the levels (15m candle trades through the level and closes back inside).
Fills on 1-minute bars: stop entry 1 tick through the level + 1 tick slippage (gap -> the open), market entry at the next
1m open + 1 tick, stop + 1 tick (gaps at the open), target must trade 1 tick through, timed exit at a 1m open + 1 tick,
$2.50 a side. One position at a time per strategy. Results in R (equal $ risk per trade).
python grain_breakout/bk.py ZS [seed]     seed > 0 = luck run: every signal moved to a random other day (same clock time)"""
import sys, os, time, pickle
from pathlib import Path
HERE = Path(__file__).resolve().parent; ROOT = HERE.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT.parent / "breakout_study"))
import numpy as np, pandas as pd
from numba import njit

CUT = 1215            # 14:15 New York in session minutes (0 = 18:00)
DAY0, DAYEND = 930, 1200   # 9:30 NY, last new day entry 14:00 NY
NIGHT0 = 120          # 20:00 NY
# ICE softs have no night session: env BK_INST=SB|KC|CC switches to (day open, last new entry, flat) and NIGHT0 = day open
# (night ranges = day ranges, overnight range empty). Separate from yt.py's YT_INST so yt runs keep the CME prep().
SOFT = {"SB": (570, 1080, 1135), "KC": (615, 1110, 1165), "CC": (645, 1110, 1165)}   # 3:30 / 4:15 / 4:45 open, last entry 12:00 / 12:30, flat 12:55 / 13:25 NY
BK_COM = float(os.environ.get("BK_COM", "2.5"))          # $ per side; BK_COM=0 -> results/<inst>_<seed>_c0.parquet
BK_SUF = f"_c{os.environ['BK_COM']}" if os.environ.get("BK_COM") else ""
if os.environ.get("BK_INST") in SOFT:
    DAY0, DAYEND, CUT = SOFT[os.environ["BK_INST"]]; NIGHT0 = DAY0


def load(inst):
    f = HERE / "cache" / f"{inst}.pkl"
    if f.exists(): return pickle.load(open(f, "rb"))
    import strategy_sweep as ss
    mk = ss.pb.Market(inst, {"data": {"back_adjust": True}, "costs": {}}); d = mk.m1
    t = pd.to_datetime(d["t"]); loc = t.dt.tz_convert("America/New_York").dt.tz_localize(None)
    mi = ((loc - pd.Timestamp("2000-01-01")) // pd.Timedelta(minutes=1)).to_numpy(np.int64) - 1080
    g = lambda k: d[k].to_numpy(float)
    y = dict(mi=mi, O=g("open"), H=g("high"), L=g("low"), C=g("close"), tick=mk.tick, pv=mk.pv)
    (HERE / "cache").mkdir(exist_ok=True); pickle.dump(y, open(f, "wb")); return y


def wilder(x, n): return pd.Series(x).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


def prep(inst):
    D = load(inst); mi = D["mi"]; O, H, L, C = D["O"], D["H"], D["L"], D["C"]; n = len(mi)
    dayid = mi // 1440; sm = mi % 1440
    U, st = np.unique(dayid, return_index=True); en = np.r_[st[1:], n]; ND = len(U)
    k = np.repeat(np.arange(ND), en - st)
    def agg(mask):
        df = pd.DataFrame({"k": k[mask], "h": H[mask], "l": L[mask], "o": O[mask], "c": C[mask]}).groupby("k").agg(h=("h", "max"), l=("l", "min"), o=("o", "first"), c=("c", "last"))
        df = df.reindex(range(ND)); return df.h.to_numpy(), df.l.to_numpy(), df.o.to_numpy(), df.c.to_numpy()
    Hf, Lf, Of, Cf = agg(np.ones(n, bool)); Hr, Lr, Or, Cr = agg((sm >= DAY0) & (sm < 1220)); Ho, Lo, _, _ = agg((sm >= NIGHT0) & (sm < DAY0))
    pc = np.r_[np.nan, Cf[:-1]]; tr = np.fmax(Hf - Lf, np.fmax(abs(Hf - pc), abs(Lf - pc))); atr = wilder(np.nan_to_num(tr), 14)
    sh = lambda x, j=1: np.r_[np.full(j, np.nan), x[:-j]]
    datr = sh(atr); sma200 = sh(pd.Series(Cf).rolling(200).mean().to_numpy()); e20 = pd.Series(Cf).ewm(span=20, adjust=False).mean().to_numpy(); e50 = pd.Series(Cf).ewm(span=50, adjust=False).mean().to_numpy()
    trend = sh(np.sign(e20 - e50)); volr = datr / pd.Series(datr).rolling(250).median().to_numpy(); rng = Hf - Lf
    nr7 = sh((rng <= pd.Series(rng).rolling(7).min().to_numpy()).astype(float)) > 0; inside = sh(((Hf <= sh(Hf)) & (Lf >= sh(Lf))).astype(float)) > 0
    sdate = pd.Timestamp("2000-01-01") + pd.to_timedelta(U + 1, "D"); wk = (sdate - pd.to_timedelta(sdate.weekday, "D")).to_numpy()
    yr = sdate.year.to_numpy()
    wser = pd.Series(Of).groupby(wk).transform("first").to_numpy()
    W = pd.DataFrame({"w": wk, "h": Hf, "l": Lf}); wh = W.groupby("w").h.max(); wl = W.groupby("w").l.min(); uw = wh.index.to_numpy()
    pwh = pd.Series(np.r_[np.nan, wh.to_numpy()[:-1]], uw).reindex(wk).to_numpy(); pwl = pd.Series(np.r_[np.nan, wl.to_numpy()[:-1]], uw).reindex(wk).to_numpy()
    wrh = W.groupby("w").h.transform(lambda x: x.cummax().shift(1)).to_numpy(); wrl = W.groupby("w").l.transform(lambda x: x.cummin().shift(1)).to_numpy()
    ok = (np.arange(ND) >= 260) & ~np.isnan(Hr) & ~np.isnan(datr) & (datr > 0)
    cmh = pd.Series(H).groupby(k).cummax().to_numpy(); cml = pd.Series(L).groupby(k).cummin().to_numpy()
    return dict(inst=inst, mi=mi, O=O, H=H, L=L, C=C, sm=sm, k=k, U=U, ND=ND, tick=D["tick"], pv=D["pv"], Hf=Hf, Lf=Lf, Of=Of, Cf=Cf, Hr=Hr, Lr=Lr, Or=Or, Ho=Ho, Lo=Lo,
                datr=datr, sma200=sma200, trend=trend, volr=volr, nr7=nr7, inside=inside, wopen=wser, pwh=pwh, pwl=pwl, wrh=wrh, wrl=wrl, ok=ok, yr=yr, cmh=cmh, cml=cml)


def idx(P, kk, s): return np.searchsorted(P["mi"], P["U"][kk] * 1440 + s)


# ----------------------------------------------------------------------------- signal families
def spec(name, kk, sd, lvl, ws, we, risk, pre, mode, emL=None, emS=None):
    return dict(name=name, k=np.asarray(kk, np.int64), sd=np.asarray(sd, np.int64), lvl=np.asarray(lvl, float), ws=np.asarray(ws, np.int64), we=np.asarray(we, np.int64),
                rrisk=np.asarray(risk, float), pre=np.asarray(pre, float), mode=np.asarray(mode, np.int64), emL=emL, emS=emS)


def level_spec(P, name, hi, lo, s0, s1, rrisk=None, unbroken=True, wk_pre=False):
    """stop entries: long 1 tick above hi[k], short below lo[k], window session minutes s0..s1 of day k"""
    kk = np.flatnonzero(P["ok"] & ~np.isnan(hi) & ~np.isnan(lo)); ws = idx(P, kk, s0); we = idx(P, kk, s1)
    good = ws < we; kk, ws, we = kk[good], ws[good], we[good]
    same = (ws > 0) & (P["k"][np.maximum(ws - 1, 0)] == kk)
    preH = np.where(same & unbroken, P["cmh"][np.maximum(ws - 1, 0)], -np.inf); preL = np.where(same & unbroken, P["cml"][np.maximum(ws - 1, 0)], np.inf)
    if wk_pre: preH = np.fmax(preH, np.nan_to_num(P["wrh"][kk], nan=-np.inf)); preL = np.fmin(preL, np.nan_to_num(P["wrl"][kk], nan=np.inf))
    rr = np.full(len(kk), np.nan) if rrisk is None else rrisk[kk]
    z = len(kk)
    return spec(name, np.r_[kk, kk], np.r_[np.ones(z), -np.ones(z)], np.r_[hi[kk], lo[kk]], np.r_[ws, ws], np.r_[we, we], np.r_[rr, rr], np.r_[preH, preL], np.zeros(2 * z))


def range_of(P, s0, s1):
    m = (P["sm"] >= s0) & (P["sm"] < s1)
    df = pd.DataFrame({"k": P["k"][m], "h": P["H"][m], "l": P["L"][m]}).groupby("k").agg(h=("h", "max"), l=("l", "min")).reindex(range(P["ND"]))
    return df.h.to_numpy(), df.l.to_numpy()


def bars(P, tf):
    g = P["mi"] // tf; st = np.flatnonzero(np.r_[True, g[1:] != g[:-1]]); en = np.r_[st[1:], len(g)]
    return st, en, P["O"][st], np.maximum.reduceat(P["H"], st), np.minimum.reduceat(P["L"], st), P["C"][en - 1]


@njit(cache=True)
def st_dir(h, l, c, at, m):
    n = len(c); d = np.ones(n); up = np.nan; dn = np.nan
    for i in range(1, n):
        mid = (h[i] + l[i]) / 2; a = mid - m * at[i]; b = mid + m * at[i]
        if not np.isnan(up) and c[i - 1] > up: a = max(a, up)
        if not np.isnan(dn) and c[i - 1] < dn: b = min(b, dn)
        d[i] = d[i - 1]
        if not np.isnan(dn) and d[i - 1] < 0 and c[i] > dn: d[i] = 1
        elif not np.isnan(up) and d[i - 1] > 0 and c[i] < up: d[i] = -1
        up = a; dn = b
    return d


def families(P):
    S = []; sh = lambda x: np.r_[np.nan, x[:-1]]
    for N in (5, 10, 15, 30, 60):
        h, l = range_of(P, DAY0, DAY0 + N); S.append(level_spec(P, f"day open range {N}m", h, l, DAY0 + N, DAYEND, h - l, unbroken=False))
    for N in (5, 15, 30, 60):
        h, l = range_of(P, NIGHT0, NIGHT0 + N); S.append(level_spec(P, f"night open range {N}m", h, l, NIGHT0 + N, DAYEND, h - l, unbroken=False))
    pH, pL, pC = sh(P["Hf"]), sh(P["Lf"]), sh(P["Cf"]); piv = (pH + pL + pC) / 3
    for nm, hi, lo in (("prev day high/low", pH, pL), ("prev day-session high/low", sh(P["Hr"]), sh(P["Lr"])), ("pivot R1/S1", 2 * piv - pL, 2 * piv - pH), ("pivot R2/S2", piv + pH - pL, piv - pH + pL)):
        S.append(level_spec(P, nm + " (all day)", hi, lo, NIGHT0, DAYEND)); S.append(level_spec(P, nm + " (day session)", hi, lo, DAY0, DAYEND))
    S.append(level_spec(P, "overnight range", P["Ho"], P["Lo"], DAY0, DAYEND, P["Ho"] - P["Lo"], unbroken=False))
    S.append(level_spec(P, "prev week high/low", P["pwh"], P["pwl"], NIGHT0, DAYEND, wk_pre=True))
    for kx in (0.25, 0.5, 0.75):
        r = sh(P["Hf"] - P["Lf"]); S.append(level_spec(P, f"Williams open +-{kx} x range", P["Or"] + kx * r, P["Or"] - kx * r, DAY0 + 1, DAYEND, unbroken=False))
    # Donchian N-bar breakout on tf candles (gold weekly-bar idea), only the first break after 5 quiet candles
    for tf in (15, 30, 60):
        st, en, o, h, l, c = bars(P, tf)
        for N in (20, 55, 165):
            hh = pd.Series(h).rolling(N).max().to_numpy(); ll = pd.Series(l).rolling(N).min().to_numpy()
            nh = h > np.r_[np.nan, hh[:-1]]; nl = l < np.r_[np.nan, ll[:-1]]
            qh = pd.Series(nh.astype(float)).rolling(5).max().to_numpy() == 0; ql = pd.Series(nl.astype(float)).rolling(5).max().to_numpy() == 0
            i = np.arange(len(st) - 1); kk = P["k"][st[i + 1]]; base = P["ok"][kk]
            iL = i[base & qh[i] & ~np.isnan(hh[i])]; iS = i[base & ql[i] & ~np.isnan(ll[i])]
            S.append(spec(f"Donchian {N} on {tf}m", np.r_[P["k"][st[iL + 1]], P["k"][st[iS + 1]]], np.r_[np.ones(len(iL)), -np.ones(len(iS))], np.r_[hh[iL], ll[iS]], np.r_[st[iL + 1], st[iS + 1]],
                          np.r_[en[iL + 1], en[iS + 1]], np.full(len(iL) + len(iS), np.nan), np.r_[np.full(len(iL), -np.inf), np.full(len(iS), np.inf)], np.zeros(len(iL) + len(iS))))
    # Nifty momentum (pptx), market entry at the next candle, Supertrend exit option
    for tf in (3, 5, 15):
        st, en, o, h, l, c = bars(P, tf); kb = P["k"][st]; at10 = wilder(np.fmax(h - l, np.fmax(abs(h - np.r_[c[0], c[:-1]]), abs(l - np.r_[c[0], c[:-1]]))), 10)
        d3 = st_dir(h, l, c, at10, 3.); d4 = st_dir(h, l, c, at10, 4.); s = pd.Series(c); m20 = s.rolling(20).mean().to_numpy(); sd20 = s.rolling(20).std(ddof=0).to_numpy()
        dc = s.diff(); rsi = (100 * dc.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean() / dc.abs().ewm(alpha=1 / 14, adjust=False).mean()).to_numpy()
        hh14 = pd.Series(h).rolling(14).max().to_numpy(); ll14 = pd.Series(l).rolling(14).min().to_numpy(); wr = -100 * (hh14 - c) / np.maximum(hh14 - ll14, 1e-12)
        up = np.diff(h, prepend=h[0]); dn = -np.diff(l, prepend=l[0]); pdm = np.where((up > dn) & (up > 0), up, 0); mdm = np.where((dn > up) & (dn > 0), dn, 0); at14 = wilder(np.fmax(h - l, abs(h - np.r_[c[0], c[:-1]])), 14)
        pdi = 100 * wilder(pdm, 14) / at14; mdi = 100 * wilder(mdm, 14) / at14; adx = wilder(100 * abs(pdi - mdi) / np.maximum(pdi + mdi, 1e-12), 14)
        R1 = (2 * piv - pL)[kb]; S1 = (2 * piv - pH)[kb]
        V = {"full": ((d3 > 0) & (c > m20 + 3.5 * sd20) & (c > R1) & (rsi > 75) & (wr > -10), (d4 < 0) & (c < m20 - 3 * sd20) & (c < S1) & (rsi < 25) & (adx < 30), d3, d4),
             "no pivot": ((d3 > 0) & (c > m20 + 3.5 * sd20) & (rsi > 75) & (wr > -10), (d4 < 0) & (c < m20 - 3 * sd20) & (rsi < 25) & (adx < 30), d3, d4),
             "loose": ((d3 > 0) & (c > m20 + 2 * sd20) & (rsi > 70), (d3 < 0) & (c < m20 - 2 * sd20) & (rsi < 30), d3, d3)}
        for vn, (sl_, ss_, dx, dy) in V.items():
            i = np.arange(len(st) - 1); kk = P["k"][st[i + 1]]; base = P["ok"][kk] & (P["sm"][st[i + 1]] >= NIGHT0) & (P["sm"][st[i + 1]] < DAYEND)
            fL = sl_ & ~np.r_[False, sl_[:-1]]; fS = ss_ & ~np.r_[False, ss_[:-1]]; iL = i[base & fL[i]]; iS = i[base & fS[i]]
            emL = np.zeros(len(P["O"]), bool); emS = np.zeros(len(P["O"]), bool); emL[st[1:][dx[:-1] < 0]] = True; emS[st[1:][dy[:-1] > 0]] = True
            S.append(spec(f"Nifty momentum {vn} {tf}m", np.r_[P["k"][st[iL + 1]], P["k"][st[iS + 1]]], np.r_[np.ones(len(iL)), -np.ones(len(iS))], np.r_[c[iL], c[iS]], np.r_[st[iL + 1], st[iS + 1]], np.r_[st[iL + 1], st[iS + 1]] + 1,
                          np.full(len(iL) + len(iS), np.nan), np.r_[np.full(len(iL), -np.inf), np.full(len(iS), np.inf)], np.ones(len(iL) + len(iS)), emL, emS))
    # false-break fades on 15m candles: high through the level, close back under it -> sell at the next open (mirror at lows)
    st, en, o, h, l, c = bars(P, 15); kb = P["k"][st]; smb = P["sm"][st]; dh, dl = range_of(P, DAY0, DAY0 + 30)
    for nm, hi, lo, s0 in (("prev day high/low", pH, pL, NIGHT0), ("prev day-session high/low", sh(P["Hr"]), sh(P["Lr"]), NIGHT0), ("pivot R1/S1", 2 * piv - pL, 2 * piv - pH, NIGHT0),
                           ("day open range 30m", dh, dl, DAY0 + 30), ("overnight range", P["Ho"], P["Lo"], DAY0), ("prev week high/low", P["pwh"], P["pwl"], NIGHT0)):
        Hk, Lk = hi[kb], lo[kb]; w = (smb >= s0) & (smb < DAYEND - 15) & P["ok"][kb]
        sS = w & (h > Hk) & (c < Hk); sL = w & (l < Lk) & (c > Lk); i = np.arange(len(st) - 1)
        firstday = lambda m: m & (pd.Series(m.astype(int)).groupby(kb).cumsum().to_numpy() == 1)
        sS = firstday(sS); sL = firstday(sL); iS = i[sS[:-1]]; iL = i[sL[:-1]]
        S.append(spec(f"FADE false break {nm}", np.r_[P["k"][st[iL + 1]], P["k"][st[iS + 1]]], np.r_[np.ones(len(iL)), -np.ones(len(iS))], np.r_[c[iL], c[iS]], np.r_[st[iL + 1], st[iS + 1]], np.r_[st[iL + 1], st[iS + 1]] + 1,
                      np.full(len(iL) + len(iS), np.nan), np.r_[np.full(len(iL), -np.inf), np.full(len(iS), np.inf)], np.ones(len(iL) + len(iS))))
    return S


def shuffle(P, S, seed):
    """luck run: each signal moved to a random other valid day, same clock time, level kept at the same distance from the price"""
    rg = np.random.default_rng(seed); good = np.flatnonzero(P["ok"]); out = []
    for s in S:
        m = len(s["k"]); k2 = rg.choice(good, m); smw = P["sm"][s["ws"]]; ws2 = idx(P, k2, smw); dur = s["we"] - s["ws"]; we2 = ws2 + dur
        ws2 = np.minimum(ws2, len(P["O"]) - 2); we2 = np.minimum(we2, len(P["O"]) - 1); ok = P["k"][ws2] == k2
        sc = P["datr"][k2] / P["datr"][s["k"]]; d0 = P["O"][s["ws"]]; d1 = P["O"][ws2]
        lvl = d1 + (s["lvl"] - d0) * sc; pre = np.where(np.isfinite(s["pre"]), d1 + (s["pre"] - d0) * sc, s["pre"])
        z = spec(s["name"], k2[ok], s["sd"][ok], lvl[ok], ws2[ok], we2[ok], (s["rrisk"] * sc)[ok], pre[ok], s["mode"][ok], s["emL"], s["emS"]); out.append(z)
    return out


# ----------------------------------------------------------------------------- simulation
@njit(cache=True)
def sim(ws, we, lvl, sd, risk, pre, mode, tg, trail, hold, O, H, L, dk, sm, tick, com, cut, emL, emS, useind):
    m = len(ws); n = len(O); R = np.full(m, np.nan); EN = np.full(m, -1, np.int64); EX = np.full(m, -1, np.int64)
    for i in range(m):
        if not risk[i] > 0: continue
        s0 = sd[i]
        if s0 == 1 and pre[i] >= lvl[i]: continue
        if s0 == -1 and pre[i] <= lvl[i]: continue
        a = -1; f = 0.0
        if mode[i] == 1:
            a = ws[i]; f = O[a] + s0 * tick
        else:
            for j in range(ws[i], min(we[i], n)):
                if s0 == 1 and H[j] >= lvl[i] + tick: a = j; f = max(O[j], lvl[i] + tick) + tick; break
                if s0 == -1 and L[j] <= lvl[i] - tick: a = j; f = min(O[j], lvl[i] - tick) - tick; break
        if a < 0: continue
        if hold == 0 and sm[a] >= cut - 15: continue
        Ld = max(4.0, np.ceil(risk[i] / tick - 1e-9)) * tick; s = f - s0 * Ld; t = f + s0 * np.ceil(tg * Ld / tick - 1e-9) * tick
        last = dk[a] + hold; best = f; x = np.nan; e = -1
        for j in range(a, n):
            if j > a:
                if dk[j] > last or (dk[j] == last and sm[j] >= cut and sm[j] < 1320):
                    x = O[j] - s0 * tick; e = j; break
                if useind and ((s0 == 1 and emL[j]) or (s0 == -1 and emS[j])):
                    x = O[j] - s0 * tick; e = j; break
            if s0 == 1:
                if L[j] <= s: x = (s if j == a else min(s, O[j])) - tick; e = j; break
                if tg > 0 and H[j] >= t + tick: x = t if j == a else max(t, O[j]); e = j; break
                if trail and H[j] > best: best = H[j]; s = max(s, np.floor((best - Ld) / tick + 1e-9) * tick)
            else:
                if H[j] >= s: x = (s if j == a else max(s, O[j])) + tick; e = j; break
                if tg > 0 and L[j] <= t - tick: x = t if j == a else min(t, O[j]); e = j; break
                if trail and L[j] < best: best = L[j]; s = min(s, np.ceil((best + Ld) / tick - 1e-9) * tick)
        if e >= 0: R[i] = ((x - f) * s0 - com) / Ld; EN[i] = a; EX[i] = e
    return R, EN, EX


@njit(cache=True)
def stats(order, R, EN, EX, yr):
    lastx = -1; n = 0; cum = 0.; peak = 0.; dd = 0.; win = 0; ys = np.zeros(40); yc = np.zeros(40)
    for q in order:
        if EN[q] < 0 or EN[q] <= lastx: continue
        lastx = EX[q]; r = R[q]; n += 1; cum += r; win += r > 0; peak = max(peak, cum); dd = max(dd, peak - cum); ys[yr[q] - 2000] += r; yc[yr[q] - 2000] += 1
    up = 0; tot = 0
    for y in range(40):
        if yc[y] > 0: tot += 1; up += ys[y] > 0
    return n, cum, dd, win, up, tot


@njit(cache=True)
def trades(order, EN, EX):
    lastx = -1; keep = np.zeros(len(order), np.bool_)
    for z in range(len(order)):
        q = order[z]
        if EN[q] < 0 or EN[q] <= lastx: continue
        lastx = EX[q]; keep[z] = True
    return order[keep]


FILT = ["all", "above 200d (with)", "below 200d (against)", "20/50 trend with", "20/50 trend against", "high vol", "low vol", "after NR7 day", "after inside day",
        "yesterday closed with", "yesterday closed against", "weekly open bias with", "weekly open bias against"]


def filters(P, s):
    k, sd, px = s["k"], s["sd"], s["lvl"]; pc = np.r_[np.nan, P["Cf"][:-1]]; pc2 = np.r_[np.nan, np.nan, P["Cf"][:-2]]
    a200 = np.sign(pc[k] - P["sma200"][k]) * sd; tr = P["trend"][k] * sd; yc = np.sign(pc[k] - pc2[k]) * sd; wb = np.sign(px - P["wopen"][k]) * sd
    return [np.ones(len(k), bool), a200 > 0, a200 < 0, tr > 0, tr < 0, P["volr"][k] >= 1, P["volr"][k] < 1, P["nr7"][k], P["inside"][k], yc > 0, yc < 0, wb > 0, wb < 0]


STOPS = ["0.25 day ATR", "0.5 day ATR", "1 day ATR", "range"]; TGS = ["1R", "2R", "3R", "none (time)", "trail", "Supertrend"]; HOLDS = [0, 1, 3]


def exits(s):
    for si in range(4):
        if si == 3 and np.isnan(s["rrisk"]).all(): continue
        for ti in range(6):
            if ti == 5 and s["emL"] is None: continue
            for hi in range(3): yield si, ti, hi


def risk_of(P, s, si): return s["rrisk"] if si == 3 else (.25, .5, 1.)[si] * P["datr"][s["k"]]


def run_spec(P, s, si, ti, hi):
    tg = (1., 2., 3., 0., 0., 0.)[ti]; z = np.zeros(1, np.bool_)
    return sim(s["ws"], s["we"], s["lvl"], s["sd"], risk_of(P, s, si), s["pre"], s["mode"], tg, ti == 4, HOLDS[hi], P["O"], P["H"], P["L"], P["k"], P["sm"], P["tick"], 2 * BK_COM / P["pv"], CUT,
               s["emL"] if s["emL"] is not None else z, s["emS"] if s["emS"] is not None else z, ti == 5)


def search(inst, seed=0, min_n=150):
    P = prep(inst); S = families(P)
    if seed: S = shuffle(P, S, seed)
    rows = []; t0 = time.time()
    for s in S:
        if len(s["k"]) == 0: continue
        _, EN, _ = run_spec(P, s, 1, 3, 1); keep = EN >= 0          # orders that never fill are dropped once (filling does not depend on the exit)
        s = {**s, **{q: s[q][keep] for q in ("k", "sd", "lvl", "ws", "we", "rrisk", "pre", "mode")}}
        F = filters(P, s); yr = P["yr"][s["k"]].astype(np.int64)
        for si, ti, hi in exits(s):
            R, EN, EX = run_spec(P, s, si, ti, hi); order = np.argsort(EN, kind="stable")
            for fi, fm in enumerate(F):
                for side in (1, -1, 0):
                    m = fm & ((s["sd"] == side) if side else True); o2 = order[m[order]]
                    n, cum, dd, win, up, tot = stats(o2, R, EN, EX, yr)
                    if n >= min_n: rows.append((s["name"], FILT[fi], {1: "long", -1: "short", 0: "both"}[side], STOPS[si], TGS[ti], HOLDS[hi], n, win / n * 100, cum, dd, cum / max(dd, 1e-9), up, tot))
        print(f"  {s['name']:45s} {len(s['k']):7d} signals  {time.time() - t0:6.0f}s", flush=True)
    df = pd.DataFrame(rows, columns=["rule", "filter", "side", "stop", "target", "hold", "n", "win", "R", "dd", "ndd", "up", "yrs"])
    (HERE / "results").mkdir(exist_ok=True); df.to_parquet(HERE / "results" / f"{inst}_{seed}{BK_SUF}.parquet"); return df


if __name__ == "__main__":
    inst = sys.argv[1]; seed = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    df = search(inst, seed); pd.set_option("display.width", 250)
    for mn in (300, 1000):
        print(f"\n{inst} seed {seed}: best net/DD with >= {mn} trades"); print(df[df.n >= mn].sort_values("ndd", ascending=False).head(15).round(2).to_string(index=False))
