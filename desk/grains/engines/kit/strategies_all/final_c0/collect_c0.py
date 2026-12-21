"""Final pick on KC CC SB ZC ZS, 2026-12-19: commission 0 + 1 tick slippage per fill, all data.
Every candidate from every engine is re-run at these costs, then a greedy pick per market with at most 15 % shared trades.

    python final_c0/collect_c0.py run            -> final_c0/cands.pkl  (stats + trade lists; done ones skipped on a re-run)
    python final_c0/collect_c0.py select [min]   -> final_c0/picks.csv + yaml/<INST>/final_c0/*.yaml   (min net/DD, default 10)

Engines: grain_search (chart patterns, orb, pdhl, fade, night_open) and youtube (pine, supertrend, weekly pivot, week open,
big candle) are re-run in run.py; bk (breakout engine) has no run.py pattern, so its trades come from bk.py itself (its own
fills: 1 tick slippage, commission from BK_COM) and its yaml is a description of the rule.
shared trades: a trade of A 'matches' when B has a trade on the same side entered within 60 minutes of it;
overlap(A, B) = max(matched A / trades A, matched B / trades B) <= 15 %.
Groups 800+, 400-799, 200-399 trades. Quality: trades in 7+ calendar years, 60 %+ of them in profit.
"""
import sys, os, json, glob, pickle, time
from pathlib import Path
import numpy as np, pandas as pd, yaml

HERE = Path(__file__).resolve().parent; ROOT = HERE.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT)
INSTS = ["ZS", "ZC", "KC", "CC", "SB"]
SOFTS = {"KC", "CC", "SB"}
CANDS = HERE / "cands.pkl"
BUCKETS = [(800, 10**9, "800+"), (400, 799, "400-799"), (200, 399, "200-399")]
PRE = {"800+": 5.0, "400-799": 6.0, "200-399": 7.0}      # search net/DD needed to be re-run (searches at other costs -> lower bar)
PER_CELL = 8
MAXOV = 0.15
COSTS = {"commission": 0.0, "slippage_ticks": 1}


def bucket(n):
    for lo, hi, nm in BUCKETS:
        if lo <= n <= hi: return nm
    return None


# ----------------------------------------------------------------------------- candidates
def grain_cands():
    out = []
    dirs = [d for d in glob.glob(str(ROOT / "grain_search" / "results*")) if "null" not in Path(d).name]
    for d in sorted(dirs):
        name = Path(d).name
        f05 = "slip" not in name                       # searched at 0.5 tick -> 1 tick costs ~20 % of net/DD
        fs = glob.glob(os.path.join(d, "cells", "*.csv"))
        if not fs: continue
        df = pd.concat([pd.read_csv(f) for f in fs], ignore_index=True)
        df = df[df.instrument.isin(INSTS) & (df.trades >= 200) & (df.netR > 0)]
        df["b"] = df.trades.map(bucket); df = df[df.b.notna()]
        df["need"] = df.b.map(PRE) * (1.2 if f05 else 1.0)
        df = df[df.net_dd >= df.need]
        df = df.sort_values("net_dd", ascending=False).groupby(["instrument", "tf", "pattern", "b"]).head(PER_CELL)
        for r in df.itertuples():
            y = {"name": f"{r.instrument}_{int(r.tf)}m_{r.pattern}", "instrument": r.instrument, "timeframe": int(r.tf), "pattern": r.pattern,
                 "fills": "realistic", "pattern_settings": json.loads(r.entry_settings),
                 "exit": {"sl_atr": float(r.sl_atr), "cap_pct": float(r.cap_pct), "tp1": float(r.tp1), "frac": float(r.frac), "lock": float(r.lock),
                          "trail": "atr", "trail_v": float(r.trail_v), "min_stop_ticks": int(r.min_stop_ticks), "max_hold_min": int(r.max_hold_min)},
                 "costs": dict(COSTS), "risk_usd": 1000, "min_trades": 50, "data_period": "all"}
            out.append(dict(src=f"grain:{name}", y=y, search_ndd=float(r.net_dd)))
    return out


YT_NAMES = dict(A="pine", B="supertrend", D="weekly_pivot", E="week_open", F="big_candle")
YT_REV = dict(
    A=dict(sess="session", maLen="ma_len", brk="breakout_bars", erMin="er_min", band="noise_band", stopK="stop_atr", trail="trail_atr"),
    B=dict(sess="session", rsiL="rsi_level", r1="pivot_r1", bbk="bb_k", exitm="exit_mode"),
    D=dict(N="std_len", kstd="std_k", pem="atr_k", V="valid_bars", slK="stop_atr", tgt="target_atr", maxb="max_bars", replace="replace"),
    E=dict(ref="week", N="high_bars", V="valid_bars", slK="stop_atr", trK="trail_atr", act="trail_after_r"),
    F=dict(mn="min_body_pct", mx="max_body_pct", rev="reverse"),
)


def yt_yaml(inst, r, extra=None):
    c = r["code"]; ps = {"strategy": YT_NAMES[c], "side": r["d"]}
    for k, v in YT_REV[c].items():
        if k in r and r[k] == r[k]:
            v0 = r[k]; ps[v] = v0.item() if hasattr(v0, "item") else v0
    if c == "B":
        stp = r["stp"]; ps["st_atr"] = int(stp[0]); ps["st_mult"] = float(stp[1])
    if extra: ps.update(extra)
    ex = {}
    if c == "F":
        ex["target_r"] = float(r.get("tgt", 0) or 0); ex["part_frac"] = float(r.get("partF", 1) or 1)
    else:
        tr = r.get("tR", 0); ex["target_r"] = float(tr if tr == tr and tr is not None else 0)
        pf = r.get("pF", None); ex["part_frac"] = float(pf) if pf is not None and pf == pf else 1.0
    ms = r.get("minS", 0); ex["min_stop_ticks"] = float(ms if ms == ms and ms is not None else 0)
    vm = r.get("vm", 0); vm = float(vm if vm == vm and vm is not None else 0)
    y = {"name": f"{inst}_{int(r['tf'])}m_{YT_NAMES[c]}", "instrument": inst, "timeframe": int(r["tf"]), "pattern": "youtube",
         "pattern_settings": ps, "exit": ex, "sizing": {"mode": "risk", "volume_spike": vm} if vm else {"mode": "risk"},
         "costs": dict(COSTS), "risk_usd": 1000, "min_trades": 50, "data_period": "all"}
    return y


def yt_cands():
    out = []; R = ROOT / "grain_breakout" / "results"
    for inst in INSTS:
        fs = []
        for suf in ("", "_c0"):
            fs += [f"yt_{inst}_0_ABCDEF{suf}.pkl", f"yt_{inst}_0_ABDEF_fine{suf}.pkl", f"yt2_{inst}_0_ABDEF{suf}.pkl"]
        for f in fs:
            p = R / f
            if not p.exists(): continue
            d = pd.read_pickle(p); d = d[(d.n >= 200) & (d.code != "C") & (d.netR > 0)].copy()
            d["b"] = d.n.map(bucket); d = d[d.b.notna()]; d = d[d.rR >= d.b.map(PRE)]
            d = d.sort_values("rR", ascending=False).groupby(["code", "tf", "b"]).head(PER_CELL)
            for _, r in d.iterrows():
                out.append(dict(src=f"yt:{f}", y=yt_yaml(inst, r), search_ndd=float(r.rR)))
        for f in (f"F2_{inst}.parquet", f"F2_{inst}_c0.parquet"):
            p = R / f
            if not p.exists(): continue
            d = pd.read_parquet(p); d = d[(d.seed == 0) & (d.n >= 200) & d.filt.isin(["none", "notFri", "MonTue"]) & (d.netR > 0)].copy()
            d["b"] = d.n.map(bucket); d = d[d.b.notna()]; d = d[d.rR >= d.b.map(PRE)]
            d = d.sort_values("rR", ascending=False).groupby(["tf", "filt", "b"]).head(PER_CELL)
            for _, r in d.iterrows():
                r = dict(r); r["code"] = "F"; r["partF"] = 1.; r["rev"] = False
                ex = {"skip_days": "fri"} if r["filt"] == "notFri" else ({"skip_days": "wed,thu,fri"} if r["filt"] == "MonTue" else None)
                out.append(dict(src=f"yt:{f}", y=yt_yaml(inst, r, ex), search_ndd=float(r["rR"])))
    return out


def bk_rows():
    """top rows of the breakout engine at commission 0 (results/<inst>_0_c0.parquet)"""
    out = []; R = ROOT / "grain_breakout" / "results"
    for inst in INSTS:
        p = R / f"{inst}_0_c0.parquet"
        if not p.exists(): continue
        d = pd.read_parquet(p); d = d[(d.n >= 200) & (d.R > 0) & (d.yrs >= 7) & (d.up >= 0.6 * d.yrs)].copy()
        d["b"] = d.n.map(bucket); d = d[d.b.notna()]; d = d[d.ndd >= d.b.map(PRE)]
        d = d.sort_values("ndd", ascending=False).groupby(["rule", "b"]).head(PER_CELL)
        for r in d.itertuples():
            y = {"name": f"{inst}_bk_{r.rule}".replace(" ", "_").replace("/", "-"), "instrument": inst, "engine": "grain_breakout/bk.py",
                 "rule": r.rule, "filter": r.filter, "side": r.side, "stop": r.stop, "target": r.target, "hold_days": int(r.hold),
                 "costs": {"commission": 0.0, "slippage_ticks": 1}}
            out.append(dict(src="bk", y=y, search_ndd=float(r.ndd)))
    return out


_BK = {}


def bk_trades(y):
    """re-simulate one bk rule -> stats + trade arrays (NY local entry / exit times)"""
    inst = y["instrument"]
    if inst not in _BK:
        os.environ["BK_COM"] = "0"
        if inst in SOFTS: os.environ["BK_INST"] = inst
        else: os.environ.pop("BK_INST", None)
        import importlib
        sys.path.insert(0, str(ROOT / "grain_breakout")); sys.path.insert(0, str(ROOT.parent / "breakout_study"))
        import bk; bk = importlib.reload(bk)                       # module constants depend on BK_INST
        P = bk.prep(inst); S = {s["name"]: s for s in bk.families(P)}
        _BK.clear(); _BK[inst] = (bk, P, S)
    bk, P, S = _BK[inst]
    s = S[y["rule"]]
    _, EN, _ = bk.run_spec(P, s, 1, 3, 1); keep = EN >= 0
    s = {**s, **{q: s[q][keep] for q in ("k", "sd", "lvl", "ws", "we", "rrisk", "pre", "mode")}}
    F = bk.filters(P, s)[bk.FILT.index(y["filter"])]
    side = {"long": 1, "short": -1, "both": 0}[y["side"]]
    R, EN, EX = bk.run_spec(P, s, bk.STOPS.index(y["stop"]), bk.TGS.index(y["target"]), bk.HOLDS.index(y["hold_days"]))
    order = np.argsort(EN, kind="stable"); m = F & ((s["sd"] == side) if side else True); o2 = order[m[order]]
    q = bk.trades(o2, EN, EX)
    t0 = np.datetime64("2000-01-01T00:00")
    E = t0 + (P["mi"][EN[q]] + 1080).astype("timedelta64[m]"); X = t0 + (P["mi"][EX[q]] + 1080).astype("timedelta64[m]")
    r = R[q]; eq = np.cumsum(r); dd = float((np.maximum.accumulate(np.r_[0, eq]) - np.r_[0, eq]).max())
    pos, neg = r[r > 0].sum(), r[r < 0].sum()
    st = dict(n=len(r), netR=float(r.sum()), dd=dd, ndd=float(r.sum() / dd) if dd > 0 else 0., win=float(100 * (r > 0).mean()) if len(r) else 0.,
              pf=float(pos / -neg) if neg < 0 else np.nan)
    return st, dict(E=E.astype("datetime64[us]"), X=X.astype("datetime64[us]"), S=s["sd"][q].astype(int), R=r)


def key(y): return json.dumps(y, sort_keys=True, default=str)


def run_all():
    import run as RUN
    have = pickle.loads(CANDS.read_bytes()) if CANDS.exists() else {}
    cands = grain_cands() + yt_cands() + bk_rows()
    todo = [c for c in cands if key(c["y"]) not in have]
    todo.sort(key=lambda c: (c["y"]["instrument"], c["src"] == "bk", c["y"].get("pattern") == "youtube", c["y"].get("timeframe", 0)))
    print(f"{len(cands)} candidates, {len(todo)} to run", flush=True)
    t0 = time.time()
    for i, c in enumerate(todo):
        try:
            if c["src"] == "bk":
                st, tr = bk_trades(c["y"])
                rec = dict(n=st["n"], ndd=st["ndd"], netR=st["netR"], dd=st["dd"], win=st["win"], pf=st["pf"], **tr)
            else:
                s, td = RUN.run_one(dict(c["y"]))
                rec = dict(n=int(s["n_all"]), ndd=float(s["ndd_all"]), netR=float(s["netR_all"]), dd=float(s["dd_all"]), win=float(s["win%_all"]),
                           pf=float(s["pf_all"]), E=pd.to_datetime(td.entry_time).to_numpy(), X=pd.to_datetime(td.exit_time).to_numpy(),
                           S=np.where(td.side.astype(str) == "long", 1, -1), R=td.netR.to_numpy(float))
        except (Exception, SystemExit) as e:
            print("FAIL", c["y"]["name"], repr(e)[:200], flush=True); continue
        have[key(c["y"])] = dict(src=c["src"], y=c["y"], search_ndd=c["search_ndd"], **rec)
        if i % 50 == 49:
            CANDS.write_bytes(pickle.dumps(have)); print(f"{i + 1}/{len(todo)} {time.time() - t0:.0f}s", flush=True)
    CANDS.write_bytes(pickle.dumps(have)); print("run done", len(have), flush=True)


# ----------------------------------------------------------------------------- overlap + pick
WIN = np.timedelta64(60, "m")


def same_trades(a, b):
    """share of a's trades with a trade of b on the same side entered within 60 minutes of it"""
    m = 0
    for sd in (1, -1):
        ea = a["E"][a["S"] == sd]; eb = np.sort(b["E"][b["S"] == sd])
        if not len(ea) or not len(eb): continue
        j = np.searchsorted(eb, ea); lo = eb[np.maximum(j - 1, 0)]; hi = eb[np.minimum(j, len(eb) - 1)]
        m += int((np.minimum(np.abs(ea - lo), np.abs(hi - ea)) <= WIN).sum())
    return m / max(len(a["S"]), 1)


def overlap(a, b): return max(same_trades(a, b), same_trades(b, a))


def years(c):
    s = pd.Series(c["R"], pd.DatetimeIndex(c["E"]).year).groupby(level=0).sum()
    return int((s > 0).sum()), len(s), " ".join(f"{y}:{v:+.0f}" for y, v in s.items())


def select(min_ndd):
    have = pickle.loads(CANDS.read_bytes())
    C = [c for c in have.values() if c["n"] >= 200 and c["netR"] > 0]
    for c in C: c["b"] = bucket(c["n"])
    order = {"800+": 0, "400-799": 1, "200-399": 2}
    C = [c for c in C if c["b"] and c["ndd"] >= min_ndd]
    C = [c for c in C if years(c)[1] >= 7 and years(c)[0] >= 0.6 * years(c)[1]]
    C.sort(key=lambda c: (order[c["b"]], -c["ndd"]))
    picks = {i: [] for i in INSTS}; rows = []
    for c in C:
        inst = c["y"]["instrument"]
        ov = [overlap(c, p) for p in picks[inst]]
        if ov and max(ov) > MAXOV: continue
        picks[inst].append(c)
        yu, ya, by = years(c)
        rows.append(dict(inst=inst, group=c["b"], name=None, ndd=round(c["ndd"], 2), trades=c["n"], netR=round(c["netR"], 1), ddR=round(c["dd"], 1),
                         win=round(c["win"], 1), pf=round(c["pf"], 2), years_up=f"{yu}/{ya}", max_overlap=round(max(ov) if ov else 0, 2),
                         src=c["src"], by_year=by, c=c))
    out = ROOT / "yaml"
    for inst in INSTS:
        d = out / inst / "final_c0"; d.mkdir(parents=True, exist_ok=True)
        for f in d.glob("*.yaml"): f.unlink()
    seen = {}
    for r in rows:
        c = r.pop("c"); y = dict(c["y"]); base = y["name"]; seen[base] = seen.get(base, 0) + 1
        y["name"] = name = f"{base}_{chr(96 + seen[base])}"
        r["name"] = name
        bk_ = c["src"] == "bk"
        head = [f"# {name} - final pick 2026-12-19 ({r['group']} trades group), commission 0 + 1 tick slippage per fill, all data.",
                f"# trades {r['trades']}, win {r['win']}%, net {r['netR']:+.1f}R, max DD {r['ddR']}R, net/DD {r['ndd']}, PF {r['pf']}",
                f"#   years in profit {r['years_up']}; by year (net R): {r['by_year']}",
                f"#   shares at most {int(r['max_overlap'] * 100)}% of its trades with any other {r['inst']} pick. Found by: {r['src']}",
                ("# Breakout-engine rule (grain_breakout/bk.py, its own fills) - not a run.py yaml; re-run with final_c0/collect_c0.py bk_trades()"
                 if bk_ else f"# Run (from bt\\strategies_all):  python run.py yaml\\{r['inst']}\\final_c0\\{name}.yaml"), ""]
        (out / r["inst"] / "final_c0" / f"{name}.yaml").write_text("\n".join(head) + yaml.safe_dump(y, sort_keys=False, default_flow_style=None, width=140), encoding="utf-8")
        r["yaml"] = f"yaml\\{r['inst']}\\final_c0\\{name}.yaml"
    P = pd.DataFrame(rows); P.to_csv(HERE / "picks.csv", index=False)
    pd.set_option("display.width", 250); pd.set_option("display.max_rows", 500)
    if len(P):
        print(P.drop(columns=["by_year", "yaml"]).to_string(index=False))
        print(P.groupby(["inst", "group"]).size().unstack(fill_value=0))
    # also: how many candidates clear each bar (to see what a lower bar would give)
    for lo in (20, 15, 12, 10, 8):
        print(f"candidates with net/DD >= {lo} (after the years rule, before overlap):",
              sum(1 for c in have.values() if c["n"] >= 200 and c["ndd"] >= lo and years(c)[1] >= 7 and years(c)[0] >= 0.6 * years(c)[1]))


if __name__ == "__main__":
    if sys.argv[1] == "run": run_all()
    else: select(float(sys.argv[2]) if len(sys.argv) > 2 else 10.0)
