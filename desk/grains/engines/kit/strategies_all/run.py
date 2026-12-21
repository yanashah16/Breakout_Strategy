"""Run or SWEEP strategy yaml(s) from this folder.

    python run.py yaml/NKD/NKD_10m_flag.yaml                 one strategy -> summary + yearly + trades csv
    python run.py yaml/NKD/NKD_10m_flag.yaml --slip 1 --comm 0
    python run.py yaml/NKD                                    every yaml in a folder (or yaml/ for all) -> summary table
    python run.py my_sweep.yaml                               any value written as a LIST -> sweep (like the engines)

Sweep: write lists anywhere in the yaml, e.g.
    instrument: [NKD, YM]            one sweep per market
    timeframe: [3, 5, 10]
    pattern_settings: {setup: flag, pole_atr: [2.0, 3.0, 4.0]}
    exit: {sl_atr: [4, 6, 8], cap_pct: 0.7, tp1: [1.0, 1.5], ...}
    costs: {commission: 2.5, slippage_ticks: [0, 0.5, 1]}
Output per market: the top 5 by net profit and by net/DD (>= min_trades) on screen, and every combination in
bt/results/strategy_sweep_<name>_<INST>_<time>.csv (sorted by net profit). $ = R x risk_usd (default 1000).

Rules = breakout_study/strategy_sweep.py: one position at a time; stop = min(sl_atr x ATR, cap_pct % of the price);
TP1 partial; stop lock after TP1; trail the rest; time exit. Max DD = closed-trade drawdown.
Optional yaml keys:  fills: realistic   (stops / targets on ticks against you, gapped stops filled at the open; see
realistic.py)  |  pattern: orb / pdhl / fade (grain_search/custom_patterns.py), night_open_limit (grain_search/night_limit.py),
candle_dip (grain_candles/candle_dip.py), youtube (grain_breakout/yt_yaml.py)  |  pattern_settings side: 1 / -1.
"""
import argparse
import itertools
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "breakout_study"))
import strategy_sweep as ss             # noqa: E402
sys.path.insert(0, str(HERE / "grain_search"))
import custom_patterns as cp            # noqa: E402  orb / pdhl / fade
import realistic as rl                  # noqa: E402  fills: realistic

RESULTS = HERE.parent / "results"
EXIT_KEYS = ("sl_atr", "cap_pct", "tp1", "frac", "lock", "trail", "trail_v")
STAT_COLS = ["net_profit", "profit_factor", "max_drawdown", "net_to_dd", "trades", "win_rate", "avg_r"]
_CTX = {}


def ctx(inst, cfg):
    """one market's data, kept between runs; costs / min stop / settings are set per run"""
    if inst not in _CTX:
        _CTX.clear()
        _CTX[inst] = ss.Ctx(inst, cfg)
    cx = _CTX[inst]
    cx.cfg = cfg
    cx.cost_pts = 2 * float(cfg["commission"]) / cx.mk.pv + 2 * float(cfg["slippage_ticks"]) * cx.mk.tick
    cx.minstop = float(cfg["min_stop_ticks"]) * cx.mk.tick
    return cx


def make_cfg(y, slip=None, comm=None):
    cost = dict(y.get("costs") or {})
    ex = y["exit"]
    return {"commission": cost.get("commission", 2.5) if comm is None else comm,
            "slippage_ticks": cost.get("slippage_ticks", 0.5) if slip is None else slip,
            "min_stop_ticks": ex.get("min_stop_ticks", 4), "max_hold_min": ex.get("max_hold_min", 1440),
            "is_end": "2024-01-01"}      # engine internal only: results use the whole data (no IS / OOS split)


def period_filter(e, y):
    """data_period: all = every year | exclude = no entries in the years of exclude_years (those years are skipped)"""
    mode = str(y.get("data_period", "all")).strip().lower()
    if mode == "all":
        return e
    if mode != "exclude":
        raise SystemExit(f"data_period must be all or exclude, not {mode!r}")
    yrs = [int(v) for v in (y.get("exclude_years") or [])]
    if not yrs:
        return e
    t = e["bars"][0]
    keep = ~np.isin(np.asarray(t[e["EB"]].year), yrs)
    out = dict(e)
    for k in ("EB", "SD", "F", "AT", "PX", "ISB"):
        out[k] = e[k][keep]
    return out


def run_one(y, slip=None, comm=None, entries_cache=None):
    """y = a yaml with single values -> (stats dict, trades frame)"""
    cfg = make_cfg(y, slip, comm)
    if y["pattern"] == "candle_dip":               # candle patterns + volume sizing: own simulator
        sys.path.insert(0, str(HERE / "grain_candles"))
        import candle_dip
        return candle_dip.run(y, cfg, rl.stat_cols, entries_cache is None)
    if y["pattern"] == "index_dip":                # stock-index futures 4h, several markets in one run: own simulator
        sys.path.insert(0, str(HERE / "grain_candles"))
        import index_dip
        return index_dip.run(y, cfg, rl.stat_cols, entries_cache is None)
    if y["pattern"] == "wide_rule":                # chart-pattern rules on several markets (new_strategies): own simulator
        sys.path.insert(0, str(HERE / "wide_search"))
        import wide_rule
        return wide_rule.run(y, cfg, rl.stat_cols, entries_cache is None)
    if y["pattern"] == "youtube":                  # YouTube / NQ-Pine strategies (grain_breakout/yt_yaml.py): own simulator
        sys.path.insert(0, str(HERE / "grain_breakout"))
        import yt_yaml
        return yt_yaml.run(y, cfg, rl.stat_cols, entries_cache is None)
    cx = ctx(y["instrument"], cfg)
    if y["pattern"] == "night_open_limit":         # limit orders + clock exit on 1-minute bars: own simulator
        import night_limit
        return night_limit.run(y, cx, cfg, rl.stat_cols, entries_cache is None)
    tf = int(y["timeframe"])
    ps = dict(y["pattern_settings"])
    key = (tf, y["pattern"], json.dumps(ps, sort_keys=True, default=str), cfg["is_end"])
    if entries_cache is not None and key in entries_cache:
        e = entries_cache[key]
    else:
        e = entries(cx, tf, y["pattern"], ps)
        if entries_cache is not None:
            entries_cache.clear()                     # combos come grouped by entry settings
            entries_cache[key] = e
    e = period_filter(e, y)
    x = {k: y["exit"][k] for k in EXIT_KEYS}
    if str(y.get("fills", "exact")).lower() == "realistic":
        return run_realistic(cx, e, x, tf, entries_cache is None)
    st, tr = cx.run(e, x, tf, entries_cache is None)
    s = ss.stat_cols(st)
    td = None
    if entries_cache is None:
        t = e["bars"][0]
        td = pd.DataFrame(tr, columns=["entry_bar", "exit_bar", "side", "netR", "costR", "risk", "is"]).drop(columns="is")
        td.insert(0, "entry_time", t[td.entry_bar.astype(np.int64).to_numpy()].tz_localize(None))
        td.insert(1, "exit_time", t[td.exit_bar.astype(np.int64).to_numpy()].tz_localize(None))
        td["side"] = np.where(td.side > 0, "long", "short")
    return s, td


def entries(cx, tf, pattern, ps):
    """engine patterns + the grain patterns orb / pdhl / fade (grain_search/custom_patterns.py);
    pattern_settings side: 1 = longs only, -1 = shorts only (0 / missing = both)"""
    import xfilters as xf                  # xf_* keys: volume / ADX / volatility-rank / VIX filters (grain_search/xfilters.py)
    ps, xs = xf.split(ps)
    side = int(ps.pop("side", 0) or 0)
    if pattern in cp.PATTERNS:
        e = cp.entries(cx, tf, pattern, ps)
    else:
        e = cx.entries(tf, pattern, ps)
    e = xf.apply(cx, tf, e, xs)
    if side:
        keep = e["SD"] == side
        e = dict(e)
        for k in ("EB", "SD", "F", "AT", "PX", "ISB"):
            e[k] = e[k][keep]
    return e


def run_realistic(cx, e, x, tf, want):
    """fills: realistic -> stop / TP1 / lock / trail on ticks against the trader, gapped stops filled at the open"""
    if x["trail"] != "atr":
        raise SystemExit("fills: realistic supports trail: atr only")
    t, o, h, l, c = e["bars"]
    tr = rl.sim(e["EB"], e["SD"], e["F"], e["AT"], e["PX"], o, h, l, c, e["kind"], float(x["sl_atr"]), float(x["cap_pct"]),
                cx.minstop, float(x["tp1"]), float(x["frac"]), float(x["lock"]), float(x["trail_v"]),
                int(cx.cfg["max_hold_min"]) // tf, cx.cost_pts, cx.mk.tick, True)
    s = rl.stat_cols(tr[:, 2])
    td = None
    if want:
        k = tr[:, 0].astype(np.int64)
        td = pd.DataFrame({"entry_bar": e["EB"][k], "exit_bar": tr[:, 1].astype(np.int64),
                           "side": np.where(e["SD"][k] > 0, "long", "short"), "netR": tr[:, 2], "costR": tr[:, 3],
                           "risk": tr[:, 4]})
        td.insert(0, "entry_time", t[td.entry_bar.to_numpy()].tz_localize(None))
        td.insert(1, "exit_time", t[td.exit_bar.to_numpy()].tz_localize(None))
    return s, td


def show(path, y, s, td):
    per = str(y.get("data_period", "all"))
    per = "all years" if per == "all" else f"excluding {y.get('exclude_years')}"
    print(f"\n=== {y.get('name', Path(path).stem)}   ({path})   data: {per}")
    for tag, lab in (("all", "ALL 2016-26"),):
        print(f"  {lab:16s} trades {s[f'n_{tag}']:5d}  win {s[f'win%_{tag}']:5.1f}%  net {s[f'netR_{tag}']:8.2f}R  "
              f"avg {s[f'avgR_{tag}']:+.3f}R  maxDD {s[f'dd_{tag}']:6.2f}R  net/DD {s[f'ndd_{tag}']:6.2f}  PF {s[f'pf_{tag}']}")
    if "usd" in td:
        e = np.r_[0, td.usd.cumsum()]
        dd = (np.maximum.accumulate(e) - e).max()
        print(f"  in dollars       net ${td.usd.sum():,.0f}  maxDD ${dd:,.0f}  net/DD {td.usd.sum() / dd:.2f}  contracts {td.contracts.min()} to {td.contracts.max()}  worst trade ${td.usd.min():,.0f}")
    if len(td):
        yr = td.groupby(td.entry_time.dt.year).netR.agg(["count", "sum"]).round(2)
        print("  by year (trades, net R): " + "  ".join(f"{i}: {int(r['count'])}/{r['sum']:+.1f}" for i, r in yr.iterrows()))
        if td.netR.sum() > 0:
            print(f"  top 10 trades = {100 * td.netR.nlargest(10).sum() / td.netR.sum():.0f}% of net")


# ----------------------------------------------------------------------------- sweep
def swept_keys(y):
    """[(section, key, values)] for every list in the yaml (section None = top level)"""
    out = []
    for k in ("instrument", "timeframe", "pattern", "data_period"):
        if isinstance(y.get(k), list):
            out.append((None, k, y[k]))
    for sec in ("pattern_settings", "exit", "sizing", "costs"):
        for k, v in (y.get(sec) or {}).items():
            if isinstance(v, list) and k not in ("patterns", "filters"):
                out.append((sec, k, v))
    return out


def col_name(sec, k, all_keys):
    clash = sum(1 for s_, k_, _ in all_keys if k_ == k) > 1
    return f"{sec}.{k}" if (clash and sec) else k


def n_jobs(n_combos):
    """parallel workers for a sweep: 80% of the CPU cores (small sweeps run in this process - starting workers costs more)"""
    if n_combos < 40:
        return 1
    return max(1, min(int((os.cpu_count() or 1) * 0.8), n_combos))


def sweep_chunk(args, combos, progress=None):
    """run a list of combinations in this process -> result rows (used directly or by each parallel worker)"""
    y, inst, entry_first, names, risks, slip, comm = args
    ss.pb.low_priority()
    rows, cache = [], {}
    step = max(1, len(combos) // 10)
    for n, vals in enumerate(combos):
        yy = json.loads(json.dumps(y, default=str))
        yy["instrument"] = inst
        for (sec, k, _), v in zip(entry_first, vals):
            if sec is None:
                yy[k] = v
            else:
                yy[sec][k] = v
        try:
            s, _ = run_one(yy, slip, comm, cache)
        except SystemExit as ex:
            print(f"  skipped {dict(zip(names, vals))}: {ex}")
            continue
        for risk_usd in risks:
            rows.append({**dict(zip(names, vals)), **({"risk_usd": risk_usd} if len(risks) > 1 else {}),
                         "net_profit": round(s["netR_all"] * risk_usd, 0), "profit_factor": s["pf_all"],
                         "max_drawdown": round(s["dd_all"] * risk_usd, 0), "net_to_dd": s["ndd_all"],
                         "trades": s["n_all"], "win_rate": s["win%_all"], "avg_r": s["avgR_all"]})
        if progress and ((n + 1) % step == 0 or n + 1 == len(combos)):
            el = time.time() - progress[0]
            print(f"  {n + 1:,}/{len(combos):,}  {el / 60:.1f} min, ~{el / (n + 1) * (len(combos) - n - 1) / 60:.1f} min left",
                  flush=True)
    return rows


def run_sweep(path, y, slip, comm):
    sw_all = swept_keys(y)
    insts = y["instrument"] if isinstance(y["instrument"], list) else [y["instrument"]]
    sw = [t for t in sw_all if t[1] != "instrument" or t[0] is not None]
    # entry settings change slowest (the pattern is detected once), exits / costs fastest
    entry_first = [t for t in sw if t[0] in (None, "pattern_settings")] + [t for t in sw if t[0] in ("exit", "sizing", "costs")]
    entry_first = [t for t in entry_first if not (t[0] is None and t[1] == "instrument")]
    names = [col_name(s_, k, entry_first) for s_, k, _ in entry_first]
    combos = list(itertools.product(*(v for _, _, v in entry_first)))
    ru = y.get("risk_usd", 1000)
    risks = [float(v) for v in (ru if isinstance(ru, list) else [ru])]   # a list -> one row per $ risk (R results are the same)
    if len(risks) > 1:
        names = names + ["risk_usd"]
    min_tr = int(y.get("min_trades", 300))
    print(f"{len(combos):,} combinations per market" + (f" x {len(insts)} markets" if len(insts) > 1 else ""))
    RESULTS.mkdir(exist_ok=True)
    jobs = n_jobs(len(combos))
    if jobs > 1:
        print(f"using {jobs} CPU cores in parallel (80% of {os.cpu_count()})")
    for inst in insts:
        t0 = time.time()
        args = (y, inst, entry_first, names, risks, slip, comm)
        if jobs == 1:
            rows = sweep_chunk(args, combos, progress=(t0, len(combos)))
        else:
            # contiguous chunks keep combos with the same entry settings together (the entry cache works per chunk)
            nch = min(len(combos), jobs * 8)
            bounds = np.linspace(0, len(combos), nch + 1).astype(int)
            chunks = [combos[bounds[i]:bounds[i + 1]] for i in range(nch)]
            parts, done = [None] * nch, 0
            with ProcessPoolExecutor(jobs) as ex:
                futs = {ex.submit(sweep_chunk, args, ch): i for i, ch in enumerate(chunks)}
                step = max(1, nch // 10)
                for k, f in enumerate(as_completed(futs)):
                    parts[futs[f]] = f.result()
                    done += len(chunks[futs[f]])
                    if (k + 1) % step == 0 or k + 1 == nch:
                        el = time.time() - t0
                        print(f"  {done:,}/{len(combos):,}  {el / 60:.1f} min, ~{el / done * (len(combos) - done) / 60:.1f} min left",
                              flush=True)
            rows = [r for p in parts for r in p]
        df = pd.DataFrame(rows).sort_values("net_profit", ascending=False)
        show_cols = names + STAT_COLS
        pd.set_option("display.width", 250); pd.set_option("display.max_columns", 60)
        print(f"\n=== {inst} {len(df)} combinations, {time.time() - t0:.0f}s")
        print("\nTop 5 by net profit:")
        print(df[show_cols].head(5).round(3).to_string(index=False))
        dd = df[(df.net_profit > 0) & (df.trades >= min_tr)].sort_values("net_to_dd", ascending=False)
        print(f"\nTop 5 by net profit / max DD (profitable, >= {min_tr} trades):")
        print(dd[show_cols].head(5).round(3).to_string(index=False) if len(dd) else "  (none)")
        out = RESULTS / f"strategy_sweep_{y.get('name', Path(path).stem)}_{inst}_{datetime.now():%Y%m%d_%H%M%S}.csv"
        df.to_csv(out, index=False)
        print(f"\n-> {out}")


# ----------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="a yaml file or a folder of yamls")
    ap.add_argument("--slip", type=float, default=None, help="slippage ticks per fill (overrides the yaml)")
    ap.add_argument("--comm", type=float, default=None, help="commission $ per contract per fill (overrides the yaml)")
    ap.add_argument("--out", default=None, help="folder mode: summary csv path")
    a = ap.parse_args()
    tgt = Path(a.target)
    ss.pb.low_priority()
    if tgt.is_file():
        y = yaml.safe_load(tgt.read_text())
        if swept_keys(y):
            run_sweep(tgt, y, a.slip, a.comm)
            return
        s, td = run_one(y, a.slip, a.comm)
        show(tgt, y, s, td)
        (HERE / "results").mkdir(exist_ok=True)
        out = HERE / "results" / f"{tgt.stem}_trades.csv"
        td.to_csv(out, index=False)
        print(f"  trades -> {out}")
        return
    files = sorted(tgt.rglob("*.yaml"), key=lambda p: (p.parent.name, p.name))
    rows = []
    for f in files:
        y = yaml.safe_load(f.read_text())
        if swept_keys(y):
            print(f"  {f.name}: has lists -> run it alone to sweep it (skipped here)")
            continue
        s, _ = run_one(y, a.slip, a.comm)
        rows.append({"strategy": y.get("name", f.stem), "trades": s["n_all"], "win%": s["win%_all"], "netR": s["netR_all"],
                     "avgR": s["avgR_all"], "maxDD_R": s["dd_all"], "net/DD": s["ndd_all"], "PF": s["pf_all"]})
        print(f"  {rows[-1]['strategy']:32s} {s['n_all']:5d} tr  win {s['win%_all']:5.1f}%  net/DD {s['ndd_all']:6.2f}",
              flush=True)
    if rows:
        df = pd.DataFrame(rows).sort_values("net/DD", ascending=False)
        out = Path(a.out) if a.out else HERE / "results" / "summary.csv"
        out.parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(out, index=False)
        print(f"\n-> {out}")


if __name__ == "__main__":
    main()
