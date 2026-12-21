"""Entry-parameter sweep: which settings of each pattern make its breakouts better than random?

    python breakout_study/sweep.py                         (settings: breakout_study/sweep.yaml)
    python breakout_study/sweep.py other.yaml [pattern ...] (only these patterns)

Same trade rules as mfe_study.py (one trade per pattern, overlaps allowed, worst case when a bar touches the stop).
Every variant = the basic pattern (study.yaml settings, all filters off) with ONE setting changed (one-at-a-time).
Score of a variant at target xR (fixed target, initial stop, nothing else):
    exp_R = P(reach xR before the stop) * x - P(stop first) - costs_R        (per trade, in R)
A random walk gives exp_R = 0 - costs, at every x. Costs = commission x 2 fills + slippage ticks, in R of each trade.
In-sample (IS) = up to is_end, out-of-sample (OOS) = after. Pick on IS, judge on OOS.
Output (breakout_study/<out_dir>/):
    raw.csv          one row per instrument x timeframe x pattern x variant: trades + hits at each x (IS and OOS)
    pooled.csv       the same summed over the instruments (per timeframe x pattern x variant) + exp_R per x
    best.txt         per pattern x timeframe: base vs the best variants (pooled), and the best per instrument
"""
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mfe_study as ms                  # noqa: E402
pb = ms.pb

TARGETS = [1.0, 1.5, 2.0, 3.0, 4.0, 5.0]


def signals(mk, name, s, tf, base):
    """mfe_study.pattern_signals + the trend filter (trend_ema etc. are allowed here) -> kind, LL, LS, LA, SL_, SS, SA, A, ok"""
    t, o, h, l, c, bstart = mk.bars(tf)
    ok = pb.bar_flags(t, tf, None, {})[0]
    if name == "box" or s.get("setup") == "box":
        A = pb.atr(h, l, c, int(s["atr_len"]))
        BA = pb.atr(h, l, c, int(s["box_atr_len"]))
        LL, LS, SL_, SS = ms.box_signals(h, l, c, A, BA, int(s["box_bars"]), float(s["max_box_atr"] or 0),
                                         float(s["break_buffer"]), float(s["sl_box_pct"]) / 100)
        if s.get("trend_ema"):
            tr = pb.htf_trend(mk.m1, t, tf, int(s.get("trend_tf", 60)), int(s["trend_ema"]), s.get("trend_slope", 3))
            LL = np.where((tr == 2) | (tr == 1), LL, np.nan); SL_ = np.where((tr == 2) | (tr == -1), SL_, np.nan)
        anc = np.arange(len(c), dtype=np.int64)
        return 2, LL, LS, anc, SL_, SS, anc, A, ok
    setup = s.get("setup", name)
    p = {**pb.COMMON, **pb.SETUP_KEYS[setup], **(pb.FLAG_EXTRA if setup == "flag" else {})}
    bad = [k for k in s if k not in p]
    if bad:
        raise SystemExit(f"{name}: unknown setting(s) {bad}")
    p.update(trend_ema=None)                     # basic = no trend filter unless the variant sets one
    p.update(s)
    p.update(setup=setup, timeframe=tf, direction="Both", reverse=False)
    if p.get("atr_reg_bars") == "auto":
        p["atr_reg_bars"] = 28800 // tf          # 20 sessions of bars
    LL, LS, LT, LA, SL_, SS, ST, SA, trend, A, ok2, *_ = pb.prepared(mk, p, {"data": {}, "costs": {}})
    trend = np.asarray(trend)
    LL = np.where((trend == 2) | (trend == 1), LL, np.nan)       # trend at the signal bar (LL is indexed by it)
    SL_ = np.where((trend == 2) | (trend == -1), SL_, np.nan)
    sl = float(p["sl_atr"])
    kind = 2 if setup in ms.LINE else 1
    return kind, LL, LS - sl * A, np.asarray(LA, np.int64), SL_, SS + sl * A, np.asarray(SA, np.int64), A, ok & ok2


def score(T, t, mk, cfg):
    """trade array -> dict of counts: IS / OOS trades, hits per target, summed cost in R"""
    is_end = pd.Timestamp(cfg["is_end"]).tz_localize(t.tz)
    et = t[T[:, 1].astype(np.int64)] if len(T) else t[:0]
    is_ = np.asarray(et < is_end)
    risk = T[:, 5]
    cost_pts = 2 * float(cfg["commission"]) / mk.pv + 2 * float(cfg["slippage_ticks"]) * mk.tick
    cost_r = np.where(risk > 0, cost_pts / np.maximum(risk, 1e-12), 0.0)
    mr = T[:, 7]
    out = {"trades": len(T)}
    for x in cfg["r_levels"]:                    # reach study: all trades, how many got to xR before the stop
        out[f"r{x:g}"] = int((mr >= x).sum())
    for tag, m in (("is", is_), ("oos", ~is_)):
        out[f"n_{tag}"] = int(m.sum())
        out[f"cost_{tag}"] = float(cost_r[m].sum())
        for x in TARGETS:
            out[f"h{x:g}_{tag}"] = int((mr[m] >= x).sum())
    return out


def variants(cfg, name):
    """[(param label, value label, settings)]: the base + one-at-a-time changes (common filters + the pattern's own)"""
    base = dict(cfg["patterns"][name] or {})
    out = [("base", "-", base)]
    is_box = name == "box"
    groups = dict(cfg["sweep"].get(name) or {})
    for k, v in (cfg["sweep"].get("common_box" if is_box else "common") or {}).items():
        if k not in groups:
            groups[k] = v
    for k, vals in groups.items():
        for v in vals:
            if isinstance(v, dict):              # several keys at once (e.g. trend_tf + trend_ema)
                lab = ",".join(f"{a}={b}" for a, b in v.items())
                out.append((k, lab, {**base, **v}))
            else:
                out.append((k, str(v), {**base, k: v}))
    return out


def run_instrument(args):
    inst, cfg, pats = args
    t0 = time.time()
    mk = pb.Market(inst, {"data": {"back_adjust": True}, "costs": {}})
    raw = None
    rows = []
    for tf in cfg["timeframes"]:
        t = mk.bars(tf)[0]
        for name in pats:
            setup = (cfg["patterns"][name] or {}).get("setup")
            use = mk
            if setup == "triangle" and mk.bars(tf)[3].min() <= 0:
                raw = raw or pb.Market(inst, {"data": {"back_adjust": False}, "costs": {}})
                use = raw
            ut, uo, uh, ul, uc = use.bars(tf)[:5]
            t1 = time.time()
            for par, val, s in variants(cfg, name):
                try:
                    kind, LL, LS, LA, SL_, SS, SA, A, ok = signals(use, name, dict(s), tf, cfg)
                except SystemExit as e:
                    print(f"  {inst} {tf}m {name} {par}={val}: {e}", flush=True)
                    continue
                T = ms.walk(kind, uo, uh, ul, uc, A, ok, LL, LS, LA, SL_, SS, SA, 1440 // tf, 0)
                rows.append({"instrument": inst, "tf": tf, "pattern": name, "param": par, "value": val,
                             **score(T, ut, use, cfg)})
            print(f"  {inst:4s} {tf:2d}m {name:16s} {len(variants(cfg, name)):3d} variants {time.time() - t1:6.1f} s", flush=True)
            pb._PREP.clear()
    print(f"{inst} done in {(time.time() - t0) / 60:.1f} min", flush=True)
    return rows


def add_exp(df, min_x=None):
    for tag in ("is", "oos"):
        n = df[f"n_{tag}"].clip(lower=1)
        for x in TARGETS:
            h = df[f"h{x:g}_{tag}"]
            df[f"g{x:g}_{tag}"] = ((h * x - (df[f"n_{tag}"] - h)) / n).round(3)        # gross: vs random = 0
            df[f"e{x:g}_{tag}"] = (df[f"g{x:g}_{tag}"] - df[f"cost_{tag}"] / n).round(3)
    return df


def pick(g):
    """best target on IS (after costs) -> best_x, e_is, e_oos (after costs), g_is, g_oos (before costs), cost_R"""
    ecols = [f"e{x:g}_is" for x in TARGETS]
    g = g.copy()
    g["best_x"] = g[ecols].idxmax(axis=1).str[1:-3].astype(float)
    for c in ("e_is", "e_oos", "g_is", "g_oos"):
        g[c] = [r[f"{c[0]}{x:g}_{c[2:]}"] for x, (_, r) in zip(g.best_x, g.iterrows())]
    g["cost_R"] = (g.cost_is / g.n_is.clip(lower=1)).round(3)
    return g


def report(raw, cfg, out):
    key = ["tf", "pattern", "param", "value"]
    num = [c for c in raw.columns if c.startswith(("n_", "cost_", "h"))]
    pooled = add_exp(raw.fillna({"value": "-"}).groupby(key, sort=False, dropna=False)[num].sum().reset_index())
    pooled.to_csv(out / "pooled.csv", index=False)
    per = add_exp(raw.copy())
    lines = ["exp_R = average R per trade with a fixed target best_x (picked on IS) and the initial stop. "
             "g_ = before costs (random walk = 0), e_ = after costs, cost_R = average cost per trade in R."]
    yrs_is = (pd.Timestamp(cfg["is_end"]) - pd.Timestamp(cfg.get("data_start", "2016-10-01"))).days / 365.25
    cols = ["param", "value", "n_is", "n_oos", "best_x", "g_is", "g_oos", "cost_R", "e_is", "e_oos"]
    for (tf, pat), g in pooled.groupby(["tf", "pattern"], sort=False):
        g = pick(g[g.n_is >= cfg["min_trades_pooled"]])
        base = g[g.param == "base"]
        lines.append(f"\n=== {pat}  {tf}m  (pooled over {raw.instrument.nunique()} markets) ===")
        lines.append(pd.concat([base, g[g.param != "base"].sort_values("e_is", ascending=False).head(cfg["top"])])[cols]
                     .to_string(index=False))
        p = per[(per.tf == tf) & (per.pattern == pat) & (per.n_is >= cfg["min_trades_market_per_year"] * yrs_is)]
        if len(p):
            p = pick(p)
            p = p[p.n_oos >= 30].sort_values("e_is", ascending=False).head(cfg["top"])
            lines.append("  best single market + variant (IS pick, OOS check):")
            lines.append(p[["instrument"] + cols].to_string(index=False))
    (out / "best.txt").write_text("\n".join(lines))
    print("\n".join(lines))


def reach_tables(raw, cfg, out):
    """reach/<pattern>_<tf>m.csv: one row per variant x instrument (+ ALL = the 10 summed): trades, % reaching each R"""
    lv = [f"r{x:g}" for x in cfg["r_levels"]]
    raw = raw.fillna({"value": "-"})
    key = ["tf", "pattern", "param", "value"]
    allm = raw.groupby(key, sort=False, dropna=False)[["trades"] + lv].sum().reset_index()
    allm.insert(0, "instrument", "ALL")
    d = pd.concat([raw[["instrument"] + key + ["trades"] + lv], allm], ignore_index=True)
    for c in lv:
        d[c] = (100 * d[c] / d.trades.clip(lower=1)).round(1)
    d = d.rename(columns={c: c[1:] + "R" for c in lv})
    d["variant"] = np.where(d.param == "base", "base", d.param + " = " + d.value.astype(str))
    cols = ["instrument", "variant", "trades"] + [c[1:] + "R" for c in lv]
    (out / "reach").mkdir(exist_ok=True)
    d.to_csv(out / "reach_all.csv", index=False, columns=["tf", "pattern"] + cols)
    order = {m: i for i, m in enumerate(["ALL"] + list(cfg["instruments"]))}
    for (tf, pat), g in d.groupby(["tf", "pattern"], sort=False):
        g = g.assign(_o=g.instrument.map(order)).sort_values(["_o"], kind="stable")
        g.to_csv(out / "reach" / f"{pat}_{tf}m.csv", index=False, columns=cols)
    print(f"reach tables -> {out / 'reach'}")


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].endswith(".yaml") else HERE / "sweep.yaml"
    cfg = yaml.safe_load(path.read_text())
    study = yaml.safe_load((HERE / cfg["base"]).read_text())
    cfg["patterns"] = study["patterns"]
    pats = [a for a in sys.argv[1:] if not a.endswith(".yaml")] or list(cfg["patterns"])
    out = HERE / cfg["out_dir"]
    out.mkdir(parents=True, exist_ok=True)
    pb.low_priority()
    t0 = time.time()
    jobs = [(i, cfg, pats) for i in cfg["instruments"]]
    rows = []
    with ProcessPoolExecutor(max(1, min(int(cfg["workers"]), len(jobs)))) as ex:
        for r in ex.map(run_instrument, jobs):
            rows += r
    raw = pd.DataFrame(rows)
    raw.to_csv(out / "raw.csv", index=False)
    reach_tables(raw, cfg, out)
    if cfg.get("score_report"):
        report(raw, cfg, out)
    print(f"\n-> {out}  ({(time.time() - t0) / 60:.1f} min)")


if __name__ == "__main__":
    main()
