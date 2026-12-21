"""Strategy hunt on ZL ZM ZW ZC ZS: every family x timeframe (5m and up), entry settings + common filters (RSI, vol
rank, weekly bias) sampled, exit methods sampled (ATR / daily-ATR stops and targets, partials, trail, BE, volume
2x / add-on, hold <= 7 days), then hill-climbing of the best in each trade-count band: 20-400, 400-800, 800+.
Costs: 1 tick slippage on market / stop fills, no commission. Score = the weakest nd of 2016-19, 2020-22, 2023-26
(+ a little of the full nd): settings that work in every period, not just the peak.
python hunt.py [workers=9] [stage1_sec=100] [climb_sec=50]  ->  hunt/<INST>.csv (rows per band per task)"""
import os
os.environ.setdefault("NUMBA_NUM_THREADS", "2")
import sys; sys.path[:0] = ['.', 'strategies']
import gc, json, random, time, zlib, multiprocessing as mp
import numpy as np, pandas as pd

INSTS = ["ZL", "ZM", "ZW", "ZC", "ZS"]
TFS = [5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240]
BANDS = [(20, 400), (400, 800), (800, 10 ** 9)]
FILT = dict(rsiF=[0, 0, 1, 2, 3, 4], ivr=[0, 0, 0, 1, 2, 3, 4, 5], wb=[0, 0, 1, 2])
EG = {
    "rsi": dict(n=[7, 9, 14, 21], ema=[5, 10, 20, 50], adxMax=[20, 25, 30, 100], mid=[45, 50, 55], sess=[0, 1, 2]),
    "stoch": dict(n=[5, 9, 14], sm=[2, 3, 5], os=[20, 30, 40], adxMax=[20, 25, 30, 100], sess=[0, 1, 2]),
    "donchian": dict(n=[5, 10, 20, 40, 60], ema=[0, 20, 50, 100], adxMax=[25, 30, 100], sess=[0, 1, 2]),
    "trendline": dict(pvLeft=[3, 5, 8], pvRight=[2, 3, 5], minSpan=[5, 10, 20], maxSpan=[60, 120], maxAge=[10, 30, 60],
                      breakAtr=[0, 0.1, 0.25], minRisk=[0, 0.5, 1], trendEma=[20, 50, 100], hAdxMax=[0, 20, 25, 30], sess=[0, 1, 2]),
    "multitouch": dict(pivotBars=[2, 3, 5], minTouch=[2, 3], tolAtr=[0.25, 0.35, 0.5], slopeMax=[0.5, 1, 2], minSpan=[5, 9, 15],
                       breakAtr=[0, 0.1, 0.25], minRisk=[0, 0.5, 1.5], hAdxMin=[0, 15, 20], promAtr=[0, 0.5, 1], minGap=[0, 5, 10], sess=[0, 1, 2]),
    "zoneline_retest": dict(pivotBars=[3, 5, 8], minTouch=[2, 3], tolAtr=[0.15, 0.25, 0.35], retestBars=[15, 30, 60], hAdxMin=[0, 15, 20],
                            needTrend=[True, False], minRisk=[0, 0.5], promAtr=[0, 0.5, 1], sess=[0, 1, 2]),
    "zoneline_bounce": dict(pivotBars=[3, 5, 8], minTouch=[2, 3], tolAtr=[0.15, 0.25, 0.35], retestBars=[15, 30, 60], needTrend=[True, False],
                            needLH=[True, False], regMin=[0, 0.8, 1.0], promAtr=[0, 0.5, 1], sess=[0, 1, 2]),
    "candle_dip": dict(look=[5, 10, 20, 30], volMin=[0, 1, 1.5, 2], useVwap=[True, False], offAtr=[0, 0.25, 0.5, 0.75], waitB=[2, 4, 8], sess=[0, 1, 2]),
    "wopen": dict(N=[20, 50, 100, 165, 250, 400], V=[3, 5, 10, 20], ref=[0, 1], sess=[0, 1, 2]),
    "orb": dict(orbSess=[0, 1, 2], W=[2, 4, 8, 16, 32], buf=[0, 0.1, 0.25]),
    "pdhl": dict(mode=[0, 1], buf=[0, 0.05, 0.1, 0.25], sess=[0, 1, 2]),
    "ibnr": dict(kind=[0, 4, 7], W=[1, 2, 4, 8], buf=[0, 0.1, 0.25], sess=[0, 1, 2]),
    "emax": dict(fast=[5, 9, 13, 20], slow=[20, 34, 50, 100, 200], sess=[0, 1, 2]),
    "stflip": dict(n=[7, 10, 14, 21], mult=[1.5, 2, 3, 4], sess=[0, 1, 2]),
    "bbmr": dict(n=[10, 20, 30], k=[1.5, 2, 2.5], rN=[2, 3, 5], lv=[5, 10, 20, 30], tr=[0, 50, 100, 200], sess=[0, 1, 2]),
    "squeeze": dict(kk=[1.0, 1.5, 2.0], mb=[3, 6, 12], bk=[0, 0.5, 1.0], sess=[0, 1, 2]),
    "drive": dict(k=[0, 1, 2, 4], thr=[0.1, 0.2, 0.35, 0.5], dSess=[0, 1, 2], mode=[0, 1]),
}
FAM_TF = {f: TFS for f in ("rsi", "stoch", "donchian", "wopen", "ibnr", "emax", "stflip", "bbmr", "squeeze")}
FAM_TF.update({"orb": [5, 10, 15, 30, 60], "drive": [5, 10, 15, 30, 60], "pdhl": [5, 15, 60],
               "trendline": [5, 10, 15, 30, 60, 90], "multitouch": [10, 15, 30, 60, 90], "zoneline_retest": [10, 15, 30, 60, 90],
               "zoneline_bounce": [10, 15, 30, 60, 90], "candle_dip": [5, 10, 15, 20, 30, 45, 60]})

KEYS = ["unit", "slA", "smode", "tp1R", "frac", "tp2R", "beR", "trA", "trStart", "hold", "eod", "flip", "lockBE", "vmode"]
SL = {0: [0.75, 1, 1.5, 2, 3, 4, 6, 8], 1: [0.15, 0.2, 0.3, 0.4, 0.6, 0.8, 1.0, 1.5]}
TR = {0: [0, 1, 2, 3, 5, 8], 1: [0, 0.15, 0.25, 0.35, 0.5, 0.75, 1.0]}
XL = dict(smode=[0, 1], tp1R=[0, 0.5, 1, 1.5, 2, 3, 4, 6], frac=[0.5, 1], tp2R=[0, 2, 3, 5, 8, 12], beR=[0, 0.5, 1, 2],
          trStart=[0, 0.5, 1, 2], hold=[60, 120, 240, 480, 960, 1440, 2880, 4320, 7200, 10080], eod=[0, 1], flip=[0, 1],
          lockBE=[0, 1], vmode=[0, 0, 1, 2, 3])
CTX = {}


class Ctx:
    def __init__(self, inst):
        from tvbars import load_m1, chart_bars
        from run_new_markets import SPECS
        import xeng3, signals3
        self.inst = inst; self.tick, self.pv = SPECS[inst]
        m1 = load_m1(inst)
        self.M = xeng3.market(m1); self.nmin = len(m1)
        self.D = chart_bars(m1, 1440)
        self.B = {tf: chart_bars(m1, tf) for tf in TFS}
        del m1; gc.collect()
        self.T = {}; self.V = {}; self.cache = {}
        self.xeng3, self.signals3 = xeng3, signals3

    def tfd(self, tf):
        if tf not in self.T:
            self.T[tf] = self.signals3.TFData(self.B[tf], self.D)
            self.V[tf] = self.xeng3.vol_arrays(self.B[tf], self.nmin)
        return self.T[tf]

    def E(self, fam, tf, p):
        key = (fam, tf, json.dumps(p, sort_keys=True))
        if key not in self.cache:
            try:
                E = self.signals3.entries(fam, self.tfd(tf), p, self.D); E["tf"] = tf
            except Exception as e:  # noqa: BLE001
                print("entry error", self.inst, fam, tf, p, repr(e)[:160], flush=True); E = None
            self.cache[key] = E
            if len(self.cache) > 20:
                self.cache.pop(next(iter(self.cache)))
        return self.cache[key]

    def run(self, E, XS):
        self.tfd(E["tf"])
        return self.xeng3.grid_run(self.M, E, self.V[E["tf"]], XS, self.tick, self.pv)

    def trades(self, E, x, mfe=False, qty=False):
        self.tfd(E["tf"])
        return self.xeng3.trades(self.M, E, self.V[E["tf"]], x, self.tick, self.pv, mfe=mfe, qty=qty)


def get_ctx(inst):
    if inst not in CTX:
        CTX.clear(); gc.collect(); CTX[inst] = Ctx(inst)
    return CTX[inst]


def score_band(R, band):
    lo, hi = band
    ok = (R[:, 0] >= lo) & (R[:, 0] < hi) & (R[:, 1] > 0) & (R[:, 6] >= 0.6 * R[:, 7])
    s = np.minimum(np.minimum(R[:, 8], R[:, 9]), R[:, 10]) + 0.25 * np.minimum(R[:, 3], 10)
    return np.where(ok, s, -9.0)


def rand_x(rng, n):
    X = np.zeros((n, len(KEYS)))
    for r in range(n):
        u = rng.choice([0, 1])
        v = dict(unit=u, slA=rng.choice(SL[u]), trA=rng.choice(TR[u]), **{k: rng.choice(L) for k, L in XL.items()})
        if v["frac"] >= 1:
            v["tp2R"] = 0
        X[r] = [v[k] for k in KEYS]
    return X


def rand_e(rng, fam, base=None):
    G = {**EG[fam], **FILT}
    if base is None:
        return {k: rng.choice(v) for k, v in G.items()}
    return {**base, **{k: rng.choice(v) for k, v in G.items() if rng.random() < 0.3}}


def xlists(x):
    u = int(x[0])
    return dict(unit=[0, 1], slA=SL[u], trA=TR[u], **{k: sorted(set(v)) for k, v in XL.items()})


def climb(ctx, fam, tf, p, x, band, tmax):
    t0 = time.time()
    E = ctx.E(fam, tf, p)
    best = score_band(ctx.run(E, x[None]), band)[0]
    G = {**EG[fam], **{k: sorted(set(v)) for k, v in FILT.items()}}
    for _ in range(3):
        moved = False
        for j, k in enumerate(KEYS):
            vals = xlists(x)[k]
            XS = np.repeat(x[None], len(vals), 0); XS[:, j] = vals
            if k == "unit":
                for r, u in enumerate(vals):
                    XS[r, 1] = SL[int(u)][3]; XS[r, 7] = TR[int(u)][2]
            s = score_band(ctx.run(E, XS), band)
            if s.max() > best + 1e-9:
                best = s.max(); x = XS[int(s.argmax())].copy(); moved = True
        for k, vals in G.items():
            if time.time() - t0 > tmax:
                break
            for v in vals:
                if p.get(k) == v:
                    continue
                q = {**p, k: v}; E2 = ctx.E(fam, tf, q)
                if E2 is None or len(E2["i"]) < band[0]:
                    continue
                s = score_band(ctx.run(E2, x[None]), band)[0]
                if s > best + 1e-9:
                    best, p, E, moved = s, q, E2, True
        if not moved or time.time() - t0 > tmax:
            break
    # plateau: one-step exit neighbours
    pl = []
    for j, k in enumerate(KEYS[1:], 1):
        vals = xlists(x)[k]
        if x[j] not in vals:
            continue
        c = vals.index(x[j])
        for cc in (c - 1, c + 1):
            if 0 <= cc < len(vals):
                y = x.copy(); y[j] = vals[cc]; pl.append(y)
    ps = score_band(ctx.run(E, np.array(pl)), band) if pl else np.array([best])
    return p, x, best, float(np.median(ps)), float((ps > 0).mean())


def work(task):
    inst, fam, tf, t1, tc, seed = task
    ctx = get_ctx(inst); rng = random.Random(seed)
    top = {b: [] for b in range(3)}
    t0 = time.time(); sets = 0
    while time.time() - t0 < t1:
        bases = [z for b in range(3) for z in top[b][:2]]
        p = rand_e(rng, fam) if (not bases or rng.random() < 0.5) else rand_e(rng, fam, rng.choice(bases)[1])
        E = ctx.E(fam, tf, p); sets += 1
        if E is None or len(E["i"]) < 20:
            continue
        XS = rand_x(rng, 800); R = ctx.run(E, XS)
        for b, band in enumerate(BANDS):
            s = score_band(R, band)
            for r in np.argsort(-s)[:3]:
                if s[r] > -9:
                    top[b].append((float(s[r]), p, XS[r].copy()))
            top[b].sort(key=lambda z: -z[0]); top[b] = top[b][:10]
    rows = []
    for b, band in enumerate(BANDS):
        if not top[b]:
            continue
        sc0, p, x = top[b][0]
        p, x, sc, pmed, pok = climb(ctx, fam, tf, dict(p), x.copy(), band, tc)
        E = ctx.E(fam, tf, p); R = ctx.run(E, x[None])[0]
        rows.append(dict(inst=inst, fam=fam, tf=tf, band=b, score=round(sc, 3), plateau_med=round(pmed, 3), plateau_ok=round(pok, 2),
                         trades=int(R[0]), net=round(R[1]), dd=round(R[2]), nd=round(R[3], 2), ndA=round(R[8], 2), ndB=round(R[9], 2),
                         ndC=round(R[10], 2), yp=f"{int(R[6])}/{int(R[7])}", sets=sets,
                         entry=json.dumps(p, default=lambda o: o.item() if hasattr(o, "item") else str(o)),
                         exit=json.dumps(dict(zip(KEYS, map(float, x))))))
    return task, rows


if __name__ == "__main__":
    W = int(sys.argv[1]) if len(sys.argv) > 1 else 9
    t1 = float(sys.argv[2]) if len(sys.argv) > 2 else 100
    tc = float(sys.argv[3]) if len(sys.argv) > 3 else 50
    os.makedirs("hunt", exist_ok=True)
    done = set()
    for inst in INSTS:
        f = f"hunt/{inst}.csv"
        if os.path.exists(f):
            d = pd.read_csv(f); done |= set(zip(d.inst, d.fam, d.tf))
            if os.path.exists(f"hunt/{inst}_tasks.txt"):
                done |= {tuple(l.split(",")[:2]) + (int(l.split(",")[2]),) for l in open(f"hunt/{inst}_tasks.txt").read().split()}
    tasks = [(inst, fam, tf, t1, tc, zlib.crc32(f"{inst}{fam}{tf}".encode())) for inst in INSTS for fam in EG for tf in FAM_TF[fam]
             if (inst, fam, tf) not in done]
    print(len(tasks), "tasks", flush=True)
    out = {i: (pd.read_csv(f"hunt/{i}.csv").to_dict("records") if os.path.exists(f"hunt/{i}.csv") else []) for i in INSTS}
    t_all = time.time(); n = 0
    with mp.Pool(W) as pool:
        for task, rows in pool.imap_unordered(work, tasks, chunksize=1):
            n += 1; inst = task[0]
            out[inst] += rows
            pd.DataFrame(out[inst]).to_csv(f"hunt/{inst}.csv", index=False)
            with open(f"hunt/{inst}_tasks.txt", "a") as fh:
                fh.write(f"{task[0]},{task[1]},{task[2]}\n")
            best = max([r["score"] for r in rows], default=None)
            print(n, "/", len(tasks), task[:3], "rows", len(rows), "best", best, f"[{(time.time() - t_all) / 60:.0f} min]", flush=True)
