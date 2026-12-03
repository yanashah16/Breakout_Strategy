"""
One place to backtest every desk strategy with the research engines, with an optional stop-loss cap.

    python backtest/run.py                                    # all strategies, no cap, last 3 years
    python backtest/run.py --cap 0.5 0.6                      # + skip and tighten at 0.5 % and 0.6 % of the price
    python backtest/run.py --cap 0.5 --mode skip              # only skip at 0.5 %
    python backtest/run.py --cap 0.5 1 --skip-above 2         # + tighten to 0.5 % / 1 % but skip stops above 2 %
    python backtest/run.py --only nq box                      # strategies whose id / folder contains "nq" or "box"
    python backtest/run.py --start 2016-10-14 --slip 1 --comm 0.5

Strategies: backtest/strategies/<engine>/<id>.yaml (copies of the desk cards: edit them freely, the live desk reads
strategies/ and is not affected). Engines: backtest/engines/ (the research code + the cap, built by make_engines.py).
Data: ../nq_wae_backtest/data (box: ../nq_wae_backtest/box2/data), UNADJUSTED prices (the cap is % of the real price).

Stop cap (per scenario): cap = X % of the entry price.
  skip      a trade whose stop is wider than the cap is not taken
  tighten   its stop is moved to the cap; targets / trailing / break-even keep their original point distances
Dollars: card quantities (qty1 / qty2 / qty3 in `logic`), $ per MICRO contract (MNQ, MES, MYM, M2K, MGC, SIL, MCL;
Nikkei: NKD); cards sized by risk (risk_usd) keep the engine's $ (that risk per trade). No costs unless --comm / --slip.
A card's own `stop_cap: {pct: X, mode: skip | tighten}` (the setting the live desk uses, config/stop_caps.yaml)
runs as the extra scenario "card" (--no-card: not).
Output: printed tables + backtest/results/<time>_summary.csv and _trades.csv.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE / "engines"))

import box_backtest as BB  # noqa: E402
import box2_backtest as B2  # noqa: E402
import flatzone_backtest as FB  # noqa: E402
import lines_backtest as LB  # noqa: E402
import patterns_backtest as PB  # noqa: E402

DATA = ROOT.parent / "nq_wae_backtest" / "data"
BOX_DATA = ROOT.parent / "nq_wae_backtest" / "box2" / "data"
BB.BIG, BB.IVDIR = DATA, DATA / "iv"
B2.BIG, B2.IVDIR = BOX_DATA, BOX_DATA / "iv"
STRATS = HERE / "strategies"
OUT = HERE / "results"
NY = "America/New_York"
MODES = {"off": 0, "skip": 1, "tighten": 2}
FUT = {f["symbol"] if "symbol" in f else k: f for k, f in
       (lambda j: j.items() if isinstance(j, dict) else ((x["symbol"], x) for x in j))(
           json.loads((ROOT / "desk" / "futures.json").read_text()))}


def _clean(x):
    return None if isinstance(x, str) and x.strip().lower() in ("null", "none", "") else x


def micro_pv(card):
    pvs = [float(FUT[m]["point_value"]) for m in card["markets"] if m in FUT and "point_value" in FUT[m]]
    return min(pvs) if pvs else None


# =========================================================================== strategies
def load_strategies(only=None):
    cards = []
    for f in sorted(STRATS.glob("*/*.yaml")):
        c = yaml.safe_load(f.read_text(encoding="utf-8"))
        c["_file"] = f"{f.parent.name}/{f.name}"
        if only and not any(o.lower() in (c["id"] + " " + f.parent.name).lower() for o in only):
            continue
        cards.append(c)
    return cards


def params(card):
    """the card's logic on top of the engine defaults (what the desk's logic classes do)"""
    lg, eng = card["logic"], card["engine"]
    if eng == "patterns":
        s = lg["setup"]
        allowed = {**PB.COMMON, **PB.SETUP_KEYS.get(s, {}), **(PB.FLAG_EXTRA if s == "flag" else {})}
    elif eng == "lines":
        allowed = {**LB.COMMON, **LB.SETUP_KEYS[lg["setup"]]}
    elif eng == "flatzone":
        allowed = FB.DEFAULTS
    elif eng == "box":
        allowed = B2.DEFAULTS
    else:
        raise ValueError(f"engine {eng!r}")
    bad = [k for k in lg if k not in allowed]
    if bad:
        raise ValueError(f"unknown setting(s) {bad}")
    return {k: _clean(lg.get(k, v)) for k, v in allowed.items()}


# =========================================================================== engines -> trade lists
# one row per trade: t (entry, NY), exit_t, side, entry, stop_pts (original stop distance; nan = not reported),
# pnl (engine $), rev
class Data:
    """1-minute data and research Market objects, loaded once per instrument"""
    def __init__(self, start, end, comm, slip):
        self.start, self.end, self.comm, self.slip = start, end, comm, slip
        self.cache = {}

    def get(self, key, fn):
        if key not in self.cache:
            if len(self.cache) > 3:                       # memory: keep the last few markets only
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = fn()
        return self.cache[key]

    def m1(self, mod, inst, warm):
        lo = pd.Timestamp(self.start, tz=NY) - pd.Timedelta(days=warm)
        hi = pd.Timestamp(self.end, tz=NY) + pd.Timedelta(days=30)        # open trades may run past the end
        m = mod.load_big(inst, False)
        return m[(m.t >= lo) & (m.t < hi)].reset_index(drop=True)


def run_patterns(card, p, D, scen):
    R = LB if card["engine"] == "lines" else PB
    inst = card["signal"]
    anchor = (card.get("data") or {}).get("htf_anchor")
    cfg = {"data": {"htf_anchor": anchor, "back_adjust": False},
           "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "slippage_ticks": D.slip}}

    def mk():
        m = R.Market.__new__(R.Market)                    # the research Market on the window's minutes
        R._PREP.clear()
        m.inst = inst
        m.m1 = D.m1(BB, inst, 40)
        m.m1.attrs["htf_anchor"] = anchor
        m.mo, m.mh, m.ml, m.mc = (m.m1[k].to_numpy() for k in ("open", "high", "low", "close"))
        m.pv, m.tick = R.SPECS[inst]
        m.cache = {}
        return m
    market = D.get((card["engine"], inst, anchor), mk)
    t = market.bars(int(p["timeframe"]))[0]
    out = {}
    for name, (pct, mode, skp) in scen.items():
        q = dict(p, cap_pct=pct, cap_mode=mode, cap_skip=skp)
        _, T, _ = R.run_one(market, q, cfg, True)
        trs = {}
        for r in T:
            k = (int(r[1]), int(r[3]))
            tr = trs.setdefault(k, {"t": t[int(r[1])], "exit_t": t[int(r[2])], "side": int(r[3]), "entry": float(r[4]),
                                    "stop_pts": float(r[10]), "pnl": 0.0, "rev": False})
            tr["pnl"] += float(r[8])
            tr["exit_t"] = max(tr["exit_t"], t[int(r[2])])
        out[name] = list(trs.values())
    return out, market.pv


def run_flatzone(card, p, D, scen):
    inst = card["signal"]
    pv, tick = BB.SPECS[inst]
    cfg = {"data": {"instrument": inst}, "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "point_value": pv, "slippage_ticks": D.slip, "tick": tick}}
    bars = D.get(("flatzone", inst), lambda: FB.Bars(D.m1(BB, inst, 60), cfg))
    bars.cfg = cfg
    p = dict(p, qty_tiers=None)                           # the desk trades fixed quantities (no price tiers)
    mt = bars.m1.t.dt.tz_convert(NY)
    out = {}
    for name, (pct, mode, skp) in scen.items():
        _, T, _ = FB.run(bars, dict(p, cap_pct=pct, cap_mode=mode, cap_skip=skp), cfg, True)
        trs = {}
        for r in T:
            k = (int(r[0]), int(r[2]))
            tr = trs.setdefault(k, {"t": mt.iloc[int(r[0])], "exit_t": mt.iloc[int(r[1])], "side": int(r[2]),
                                    "entry": float(r[3]), "stop_pts": np.nan, "pnl": 0.0, "rev": bool(r[9])})
            tr["pnl"] += float(r[5])
            tr["exit_t"] = max(tr["exit_t"], mt.iloc[int(r[1])])
        out[name] = list(trs.values())
    return out, pv


def run_box(card, p, D, scen):
    inst = card["signal"]
    pv, tick = B2.SPECS[inst]
    cfg = {"data": {"instrument": inst}, "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "micro_commission": 0, "point_value": pv, "tick": tick,
                     "slippage_ticks": D.slip}}
    m1 = D.get(("box", inst), lambda: D.m1(B2, inst, 120))
    tf = int(p["timeframe"])
    t, o, h, l, c, bstart = B2.chart_bars(m1, tf)
    v = np.add.reduceat(m1.volume.to_numpy(float), bstart[:-1])
    ok, flat = B2.bar_flags(t, tf, p["flat_time"], cfg)
    tg = pd.DataFrame([p])
    tables, arrays, vr, iv, vmin, extra = B2.build(tg, h, l, c, v, p["box_edges"])
    eok, er = B2.hours_ok(t, p["skip_hours"]), B2.trend_er(t, c, int(p["er_days"]))
    ivl, ivr = B2.implied_vol(t, inst, int(p["ivr_days"]))
    FL, FS, fx = B2.filter_arrays(tg, t, o, h, l, c, v, tf, ivl)
    extra = extra + fx
    qty = tg[B2.QCOLS].to_numpy(float)
    mo, mh, ml, mc = (m1[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    path = B2.bar_path(bstart, mh, ml, mc)
    mt = m1.t.dt.tz_convert(NY)
    out = {}
    for name, (pct, mode, skp) in scen.items():
        _, T, E = B2.simulate(c, bstart, ok, flat, mo, mh, ml, mc, path, *tables, *[a[0] for a in arrays], vr, iv[0],
                              vmin[0], eok, er, ivl, ivr, FL, FS, B2.realc(m1, c, bstart), *[a[0] for a in extra], qty, float(D.comm), 0.0,
                              float(pv), float(tick), float(D.slip), True, float(pct), int(mode), float(skp))
        rev_rows = {int(e[0]) for e in E if e[4] > 0}
        trs = {}
        for r in T:
            k = (int(r[0]), int(r[2]))
            tr = trs.setdefault(k, {"t": mt.iloc[int(r[0])], "exit_t": mt.iloc[int(r[1])], "side": int(r[2]),
                                    "entry": float(r[3]), "stop_pts": np.nan, "pnl": 0.0, "rev": int(r[0]) in rev_rows})
            tr["pnl"] += float(r[5]) * qty[0, int(r[7])]          # T pnl is per qty unit -> x the leg's qty
            tr["exit_t"] = max(tr["exit_t"], mt.iloc[int(r[1])])
        out[name] = list(trs.values())
    return out, pv


RUN = {"patterns": run_patterns, "lines": run_patterns, "flatzone": run_flatzone, "box": run_box}


# =========================================================================== stats
def stats(trs, scale):
    if not trs:
        return {"trades": 0}
    df = pd.DataFrame(trs).sort_values("exit_t")
    usd = df.pnl * scale
    eq = usd.cumsum()
    dd = float((eq.cummax().clip(lower=0) - eq).max())
    net = float(usd.sum())
    gl = -usd[usd < 0].sum()
    return {"trades": len(df), "net": round(net), "max_dd": round(dd), "net_dd": round(net / dd, 2) if dd > 0 else np.nan,
            "win%": round(float((usd > 0).mean()) * 100, 1), "pf": round(usd[usd > 0].sum() / gl, 2) if gl > 0 else np.nan,
            "worst": round(float(usd.min())), "avg": round(net / len(df))}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", help="strategy id / folder contains any of these words")
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--cap", nargs="*", type=float, default=[], help="max stop in %% of the entry price, e.g. 0.5 0.6")
    ap.add_argument("--mode", nargs="*", default=["skip", "tighten"], choices=["skip", "tighten"])
    ap.add_argument("--comm", type=float, default=0.0, help="commission $ per contract per fill (engine contract)")
    ap.add_argument("--slip", type=float, default=0.0, help="slippage ticks on stop / market fills")
    ap.add_argument("--full", action="store_true", help="$ per full-size contract instead of micro")
    ap.add_argument("--skip-above", nargs="*", type=float, default=[],
                    help="+ scenarios: tighten to each --cap, but skip a stop wider than this %% (e.g. 2)")
    ap.add_argument("--no-card", action="store_true", help="ignore the cards' own stop_cap settings")
    a = ap.parse_args()

    scen = {"off": (0.0, 0, 0.0)}
    for pct in a.cap:
        for m in a.mode:
            scen[f"{m} {pct:g}%"] = (pct, MODES[m], 0.0)
            for sk in a.skip_above:                           # tighten to pct, but skip stops wider than sk %
                if m == "tighten" and sk > pct:
                    scen[f"tighten {pct:g}% skip>{sk:g}%"] = (pct, MODES[m], sk)
    cards = load_strategies(a.only)
    if not cards:
        raise SystemExit("no strategy matches")
    order = {"box": 0, "flatzone": 1, "lines": 2, "patterns": 3}
    cards.sort(key=lambda c: (c["signal"], order.get(c["engine"], 9), c["id"]))     # one market's data at a time
    D = Data(a.start, a.end, a.comm, a.slip)
    OUT.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    rows, all_tr = [], []
    print(f"{len(cards)} strategies, {a.start} -> {a.end}, scenarios: {', '.join(scen)}\n", flush=True)
    t_all = time.time()
    for card in cards:
        t0 = time.time()
        try:
            p = params(card)
            sc = dict(scen)
            own = card.get("stop_cap") or {}
            if own.get("pct") and not a.no_card:                   # the card's own cap setting
                if own.get("tighten_above"):                       # tighten to pct only the stops wider than this %
                    sc["card"] = (float(own["pct"]), 3, float(own["tighten_above"]))
                else:
                    sc["card"] = (float(own["pct"]), MODES[str(own.get("mode", "tighten"))], float(own.get("skip_above") or 0))
            res, pv = RUN[card["engine"]](card, p, D, sc)
        except Exception as exc:                                   # noqa: BLE001
            print(f"{card['id']:30} FAILED {type(exc).__name__}: {exc}", flush=True)
            continue
        sized = bool(p.get("risk_usd")) or bool(p.get("risk_trade_usd"))
        mpv = micro_pv(card)
        scale = 1.0 if (a.full or sized or not mpv) else mpv / pv
        unit = "full" if scale == 1.0 and not sized else ("risk-sized" if sized else "micro")
        line = []
        for name, trs in res.items():
            st = stats(trs, scale)
            rows.append({"id": card["id"], "name": card["name"], "market": card["signal"], "engine": card["engine"],
                         "scenario": name, "usd": unit, **st})
            all_tr += [{"id": card["id"], "scenario": name, **x, "usd": x["pnl"] * scale} for x in trs]
            line.append(f"{name} {st.get('trades', 0)}t ${st.get('net', 0):,} dd ${st.get('max_dd', 0):,}")
        print(f"{card['id']:30} " + " | ".join(line) + f"  ({time.time() - t0:.0f}s)", flush=True)

    df = pd.DataFrame(rows)
    df.to_csv(OUT / f"{stamp}_summary.csv", index=False)
    pd.DataFrame(all_tr).to_csv(OUT / f"{stamp}_trades.csv", index=False)
    if len(df):
        pd.set_option("display.width", 250)
        for col in ("net", "net_dd", "max_dd", "trades"):
            cols = list(scen) + (["card"] if "card" in set(df.scenario) else [])
            pv_ = df.pivot_table(index="id", columns="scenario", values=col, aggfunc="first")[cols]
            if col == "net":
                pv_ = pv_.sort_values("off", ascending=False)
                order_ids = pv_.index
            else:
                pv_ = pv_.reindex(order_ids)
            print(f"\n=== {col} ===")
            print(pv_.to_string())
        best = df.loc[df.groupby("id").net_dd.idxmax().dropna()][["id", "scenario", "net", "max_dd", "net_dd"]]
        print("\n=== best scenario per strategy (highest net / drawdown) ===")
        print(best.sort_values("net_dd", ascending=False).to_string(index=False))
    print(f"\n{time.time() - t_all:.0f}s. written: {OUT / (stamp + '_summary.csv')}  (+ _trades.csv)")


if __name__ == "__main__":
    main()
