"""Entry on the chart-bar CLOSE (today) vs on the first 1-minute close inside the bar (experiment), for the 4 "lines"
strategies (backtest/strategies/lines) and the 2 Phase Oscillator strategies (../strategies/po).

    python backtest/run_entry1m_lines_po.py                     # all 6, 2023-10-14 -> 2026-10-14, no costs
    python backtest/run_entry1m_lines_po.py --only nq --slip 1
    python backtest/run_entry1m_lines_po.py --validate          # + switch-off check against the unmodified engines

Engines: backtest/engines_1m/lines_backtest.py and po_backtest.py (built by engines_1m/make_lines_po_1m.py, rules
there). Variants: close (today), 1m, 1m+X atr (the intrabar check needs X x ATR more past the level; PO: the same
in price, converted to oscillator points). Lines run with each card's own stop_cap (the live setting); PO cards have
none (their hard_stop_pct is in the logic). Output: tables + results/<time>_entry1m_lines_po_summary.csv / _trades.csv.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE / "engines_1m"))
import box2_backtest as B2x  # noqa: E402,F401  (1m copies first: run.py then uses them)
import lines_backtest as LB1  # noqa: E402
import po_backtest as PO1  # noqa: E402

sys.path.insert(0, str(HERE))
import run as R  # noqa: E402

assert R.LB is LB1, "run.py did not pick up the 1m lines engine"
NY = R.NY
EXTRA = [0.25, 0.5, 1.0]
VARIANTS = {"close": (0, 0.0), "1m": (1, 0.0), **{f"1m+{x:g}atr": (1, x) for x in EXTRA}}
PO_DIR = ROOT / "strategies" / "po"


def _load(name, path):
    """the original engine as module `name`, compiled WITHOUT numba's file cache (a cache written under another
    module name breaks the next normal import of that file)"""
    src = Path(path).read_text(encoding="utf-8").replace("@njit(cache=True)", "@njit(cache=False)")
    mod = type(sys)(name)
    mod.__file__ = str(path)
    sys.modules[name] = mod
    exec(compile(src, str(path), "exec"), mod.__dict__)
    return mod


# =========================================================================== lines
def lines_market(card, D, mod):
    inst = card["signal"]
    anchor = (card.get("data") or {}).get("htf_anchor")

    def mk():
        m = mod.Market.__new__(mod.Market)
        mod._PREP.clear()
        m.inst = inst
        m.m1 = D.m1(R.BB, inst, 40)
        m.m1.attrs["htf_anchor"] = anchor
        m.mo, m.mh, m.ml, m.mc = (m.m1[k].to_numpy() for k in ("open", "high", "low", "close"))
        m.pv, m.tick = mod.SPECS[inst]
        m.cache = {}
        return m
    return D.get(("lines", mod.__name__, inst, anchor), mk)


def lines_cfg(D):
    return {"data": {"back_adjust": False}, "backtest": {"start": D.start, "end": D.end},
            "costs": {"commission": D.comm, "slippage_ticks": D.slip}}


def card_cap(card):
    own = card.get("stop_cap") or {}
    if not own.get("pct"):
        return (0.0, 0, 0.0), "no cap"
    if own.get("tighten_above"):
        return (float(own["pct"]), 3, float(own["tighten_above"])), f"cap {own['pct']}% tighten>{own['tighten_above']}"
    return ((float(own["pct"]), R.MODES[str(own.get("mode", "tighten"))], float(own.get("skip_above") or 0)),
            f"cap {own['pct']}% {own.get('mode', 'tighten')}" + (f" skip>{own['skip_above']}%" if own.get("skip_above") else ""))


def run_lines(card, p, D):
    market = lines_market(card, D, LB1)
    t = market.bars(int(p["timeframe"]))[0]
    mt = market.m1.t.dt.tz_convert(NY)
    (pct, mode, skp), cap = card_cap(card)
    out = {}
    for name, (e1, x) in VARIANTS.items():
        q = dict(p, cap_pct=pct, cap_mode=mode, cap_skip=skp, e1m=e1, e1m_x=x)
        _, T, _ = LB1.run_one(market, q, lines_cfg(D), True)
        trs = {}
        for r in T:
            k = (int(r[1]), int(r[3]))
            em = int(r[13])
            tr = trs.setdefault(k, {"t": t[int(r[1])], "fill_t": mt.iloc[em] + pd.Timedelta(minutes=1),
                                    "exit_t": t[int(r[2])], "side": int(r[3]), "entry": float(r[4]),
                                    "stop_pts": float(r[10]), "pnl": 0.0, "bar": int(r[1]), "row": em,
                                    "intrabar": em != int(market.bars(int(p["timeframe"]))[5][int(r[1]) + 1]) - 1})
            tr["pnl"] += float(r[8])
            tr["exit_t"] = max(tr["exit_t"], t[int(r[2])])
        out[name] = list(trs.values())
    return out, market.pv, cap


def validate_lines(card, p, D):
    """switch off (e1m=0) vs the unmodified engines/lines_backtest.py: identical trade rows"""
    LB0 = sys.modules.get("lines_orig") or _load("lines_orig", HERE / "engines" / "lines_backtest.py")
    sys.modules["lines_orig"] = LB0
    m1 = lines_market(card, D, LB1)
    m0 = LB0.Market.__new__(LB0.Market)
    LB0._PREP.clear()
    m0.inst, m0.m1, m0.mo, m0.mh, m0.ml, m0.mc, m0.pv, m0.tick = m1.inst, m1.m1, m1.mo, m1.mh, m1.ml, m1.mc, m1.pv, m1.tick
    m0.cache = {}
    (pct, mode, skp), _ = card_cap(card)
    for cp in ((0.0, 0, 0.0), (pct, mode, skp)):
        q = dict(p, cap_pct=cp[0], cap_mode=cp[1], cap_skip=cp[2])
        _, T0, _ = LB0.run_one(m0, q, lines_cfg(D), True)
        _, T1, _ = LB1.run_one(m1, dict(q, e1m=0, e1m_x=0.0), lines_cfg(D), True)
        same = T0.shape[0] == T1.shape[0] and np.array_equal(T0, T1[:, :13], equal_nan=True)
        print(f"  validate {card['id']} cap {cp}: original {len(T0)} legs ${T0[:, 8].sum():,.0f} | "
              f"1m copy (off) {len(T1)} legs ${T1[:, 8].sum():,.0f} -> {'IDENTICAL' if same else 'DIFFERENT'}", flush=True)
        assert same, card["id"]
    del m0
    LB0._PREP.clear()


def spot_lines(card, p, D, trs, n=3):
    market = lines_market(card, D, LB1)
    tf = int(p["timeframe"])
    t, o, h, l, c, bstart = market.bars(tf)
    q = dict(p, e1m=1, e1m_x=0.0)
    sig, A = LB1.signals(market, q)
    mt = market.m1.t.dt.tz_convert(NY)
    for tr in [x for x in trs if x["intrabar"]][:n]:
        i, sd = tr["bar"], tr["side"]
        ssd = -sd if p.get("reverse") else sd                 # the signal's own side (reverse = trade the other way)
        s = sig[("i", ssd)]
        lv = s[6][i]
        print(f"  {card['id']} {'LONG' if sd > 0 else 'SHORT'} bar {t[i]:%Y-%m-%d %H:%M} fill {tr['fill_t']:%H:%M} @ "
              f"{tr['entry']:.2f}  level(signal side {ssd:+d}) {lv:.2f}  ATR[i-1] {A[i - 1]:.2f}  bar close {c[i]:.2f}  "
              f"pnl {tr['pnl']:,.0f}")
        for j in range(bstart[i], bstart[i + 1]):
            mark = "  <- signal" if j == tr["row"] else ""
            print(f"      {mt.iloc[j]:%H:%M}  o {market.mo[j]:.2f} h {market.mh[j]:.2f} l {market.ml[j]:.2f} "
                  f"c {market.mc[j]:.2f}{mark}")
        assert abs(market.mc[tr["row"]] + sd * D.slip * market.tick - tr["entry"]) < 1e-9


# =========================================================================== PO
def po_params(card):
    lg = card["logic"]
    bad = [k for k in lg if k not in PO1.DEFAULTS]
    if bad:
        raise ValueError(f"unknown setting(s) {bad}")
    return {k: R._clean(lg.get(k, v)) for k, v in PO1.DEFAULTS.items()}


def session_minutes(m1, session):
    """desk/logic/po.session_minutes (real prices: adj = 0)"""
    m1 = m1[["t", "open", "high", "low", "close", "volume"]].reset_index(drop=True).copy()
    m1["adj"] = 0.0
    tny = m1.t.dt.tz_convert(NY)
    mod = (tny.dt.hour * 60 + tny.dt.minute).to_numpy(np.int64)
    if session == "rth":
        keep = (mod >= 570) & (mod < 960) & (tny.dt.weekday < 5).to_numpy()
        m1, tny, mod = m1[keep].reset_index(drop=True), tny[keep].reset_index(drop=True), mod[keep]
        day = (tny.dt.tz_localize(None).dt.normalize() - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = mod - 570, 570
    else:
        day = (tny.dt.tz_localize(None) + pd.Timedelta(hours=6)).dt.normalize()
        day = (day - pd.Timestamp(0)) // pd.Timedelta(days=1)
        minsess, s0 = (mod - 1080) % 1440, 1080
    return m1, np.asarray(day, np.int64), minsess, s0


def po_setup(card, D, mod):
    p = po_params(card)
    inst = card["signal"]
    pv, tick = R.B2.SPECS[inst]
    cfg = {"data": {"instrument": inst}, "backtest": {"start": D.start, "end": D.end},
           "costs": {"commission": D.comm, "point_value": pv, "tick": tick, "slippage_ticks": D.slip}}
    m1 = D.get(("box", inst), lambda: D.m1(R.B2, inst, 120))
    mm, day, minsess, s0 = session_minutes(m1, p["session"])
    Dp = mod.Data(mm, day, minsess, s0, int(p["timeframe"]), p["session"])
    return p, cfg, Dp, pv


def po_trades(T, Dp):
    tt = Dp.time.tz_localize(NY) if Dp.time.tz is None else Dp.time.tz_convert(NY)
    mt = Dp.m1.t.dt.tz_convert(NY)
    trs = {}
    for r in T:
        if int(r[7]) == 7:                       # still open at the end of the data (as backtest/portfolio.py)
            continue
        k = (int(r[0]), int(r[2]))
        em = int(r[8]) if len(r) > 8 else -1
        tr = trs.setdefault(k, {"t": tt[int(r[0])], "fill_t": mt.iloc[em] if em >= 0 else pd.NaT,
                                "exit_t": tt[int(r[1])], "side": int(r[2]), "entry": float(r[4]),
                                "stop_pts": np.nan, "pnl": 0.0, "bar": int(r[0]), "row": em,
                                "intrabar": em >= 0 and em != int(Dp.bstart[int(r[0])])})
        tr["pnl"] += float(r[6])
        tr["exit_t"] = max(tr["exit_t"], tt[int(r[1])])
    return list(trs.values())


def run_po(card, D):
    p, cfg, Dp, pv = po_setup(card, D, PO1)
    (rows, diffs) = PO1.intrabar(Dp, dict(p, e1m=1, e1m_x=0.0), cfg, check=True)
    worst = max(v[0] for v in diffs.values())
    print(f"  partial-bar check (last minute vs the bar's own values): max rel. diff {worst:.2e}, "
          f"nan mismatches {sum(v[1] for v in diffs.values())}  {diffs}", flush=True)
    out = {}
    for name, (e1, x) in VARIANTS.items():
        _, T = PO1.run(Dp, dict(p, e1m=e1, e1m_x=x), cfg, True, True)
        out[name] = po_trades(T, Dp)
    return out, pv, "no cap (hard_stop_pct in logic)", (p, cfg, Dp)


def validate_po(card, D):
    """switch off vs the research engine desk/logic/patterns/research/po_backtest.py (the backtest/portfolio.py path)"""
    P0 = sys.modules.get("po_orig") or _load("po_orig", ROOT / "desk" / "logic" / "patterns" / "research" / "po_backtest.py")
    sys.modules["po_orig"] = P0
    p, cfg, D0, _ = po_setup(card, D, P0)
    _, T0 = P0.run(D0, p, cfg, True, True)
    p, cfg, D1, _ = po_setup(card, D, PO1)
    _, T1 = PO1.run(D1, dict(p, e1m=0), cfg, True, True)
    same = T0.shape[0] == T1.shape[0] and np.array_equal(T0, T1[:, :8], equal_nan=True)
    print(f"  validate {card['id']}: research engine {len(T0)} legs ${T0[:, 6].sum():,.0f} | 1m copy (off) {len(T1)} "
          f"legs ${T1[:, 6].sum():,.0f} -> {'IDENTICAL' if same else 'DIFFERENT'}", flush=True)
    assert same, card["id"]


def spot_po(card, info, trs, n=3):
    p, cfg, Dp = info
    mo, mh, ml, mc = (Dp.m1[k].to_numpy() for k in ("open", "high", "low", "close"))
    mt = Dp.m1.t.dt.tz_convert(NY)
    for tr in [x for x in trs if x["intrabar"]][:n]:
        i, sd = tr["bar"], tr["side"]
        q = PO1.side_params(p, sd)
        e, a, m, s = int(q["ema_len"]), int(q["atr_len"]), float(q["atr_mult"]), int(q["smooth_len"])
        po, at = Dp.po(e, a, m, s)
        piv = PO1.ema(Dp.c, e)
        print(f"  {card['id']} {'LONG' if sd > 0 else 'SHORT'} bar {Dp.time[i]:%Y-%m-%d %H:%M} fill {tr['fill_t']:%H:%M} "
              f"@ {tr['entry']:.2f}  po[i-1] {po[i - 1]:.1f} -> po[i] at the bar close {po[i]:.1f} (level "
              f"{PO1.LEVELS[q['signal']]:g}), pnl {tr['pnl']:,.0f}")
        hh, ll = -np.inf, np.inf
        for j in range(Dp.bstart[i], Dp.bstart[i + 1]):
            hh, ll = max(hh, mh[j]), min(ll, ml[j])
            trp = max(hh - ll, abs(hh - Dp.c[i - 1]), abs(ll - Dp.c[i - 1]))
            atp = at[i - 1] + (trp - at[i - 1]) / a
            raw = (mc[j] - (piv[i - 1] + 2 / (e + 1) * (mc[j] - piv[i - 1]))) / (m * atp) * 100
            pop = po[i - 1] + 2 / (s + 1) * (raw - po[i - 1])
            mark = "  <- signal (fill at the next minute's open)" if j == tr["row"] - 1 else ""
            print(f"      {mt.iloc[j]:%H:%M}  o {mo[j]:.2f} h {mh[j]:.2f} l {ml[j]:.2f} c {mc[j]:.2f}  "
                  f"po(partial) {pop:7.1f}{mark}")
        co = cfg["costs"]
        assert abs(mo[tr["row"]] + sd * co["slippage_ticks"] * co["tick"] - tr["entry"]) < 1e-6


# =========================================================================== compare close vs 1m
def pair(close, one, window_min=60):
    """1m trade <-> close trade of the same side whose fill is at most window_min minutes later (nearest first)"""
    c = sorted(close, key=lambda x: x["fill_t"])
    used = set()
    pairs, only1 = [], []
    for tr in sorted(one, key=lambda x: x["fill_t"]):
        best = None
        for k, x in enumerate(c):
            if k in used or x["side"] != tr["side"]:
                continue
            d = (x["fill_t"] - tr["fill_t"]) / pd.Timedelta(minutes=1)
            if 0 <= d <= window_min and (best is None or d < best[1]):
                best = (k, d)
        if best is None:
            only1.append(tr)
        else:
            used.add(best[0])
            pairs.append((c[best[0]], tr, best[1]))
    onlyc = [x for k, x in enumerate(c) if k not in used]
    return pairs, only1, onlyc


def compare(cid, res, scale, tick_name=""):
    pairs, only1, onlyc = pair(res["close"], res["1m"])
    same = [x for x in res["1m"] if not x["intrabar"]]
    row = {"id": cid, "both": len(pairs), "1m_intrabar_fills": sum(x["intrabar"] for x in res["1m"]),
           "1m_barclose_fills": len(same)}
    if pairs:
        mins = np.array([d for _, _, d in pairs])
        better = np.array([(c_["entry"] - o_["entry"]) * o_["side"] for c_, o_, _ in pairs])   # + = 1m price better
        row.update({"both_min_earlier_mean": round(mins.mean(), 1), "both_min_earlier_median": float(np.median(mins)),
                    "both_same_fill": int((mins == 0).sum()),
                    "both_price_better_n": int((better > 0).sum()), "both_price_worse_n": int((better < 0).sum()),
                    "both_price_diff_pts_mean": round(float(better.mean()), 2),
                    "both_pnl_close": round(sum(c_["pnl"] for c_, _, _ in pairs) * scale),
                    "both_pnl_1m": round(sum(o_["pnl"] for _, o_, _ in pairs) * scale)})
    row.update({"only_1m_n": len(only1), "only_1m_pnl": round(sum(x["pnl"] for x in only1) * scale),
                "only_close_n": len(onlyc), "only_close_pnl": round(sum(x["pnl"] for x in onlyc) * scale)})
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--comm", type=float, default=0.0)
    ap.add_argument("--slip", type=float, default=0.0)
    ap.add_argument("--validate", action="store_true", help="check the switch-off results against the original engines")
    ap.add_argument("--spot", type=int, default=2, help="1m trades per strategy printed against the 1-minute bars")
    a = ap.parse_args()
    cards = [c for c in R.load_strategies(["lines"]) if c["engine"] == "lines"]
    cards += [yaml.safe_load(f.read_text(encoding="utf-8")) for f in sorted(PO_DIR.glob("*.yaml"))]
    if a.only:
        cards = [c for c in cards if any(o.lower() in c["id"].lower() for o in a.only)]
    cards.sort(key=lambda c: (c["signal"], c["engine"], c["id"]))
    D = R.Data(a.start, a.end, a.comm, a.slip)
    rows, all_tr, cmp_rows = [], [], []
    print(f"{len(cards)} strategies, {a.start} -> {a.end}, slip {a.slip:g} ticks, comm {a.comm:g}\n", flush=True)
    t_all = time.time()
    for card in cards:
        t0 = time.time()
        print(f"{card['id']}", flush=True)
        if card["engine"] == "lines":
            p = R.params(card)
            if a.validate:
                validate_lines(card, p, D)
            res, pv, cap = run_lines(card, p, D)
            sized = bool(p.get("risk_usd"))
            tf = p["timeframe"]
        else:
            if a.validate:
                validate_po(card, D)
            res, pv, cap, info = run_po(card, D)
            sized = False
            tf = card["logic"]["timeframe"]
        mpv = R.micro_pv(card)
        scale = 1.0 if (sized or not mpv) else mpv / pv
        line = []
        for name, trs in res.items():
            st = R.stats(trs, scale)
            rows.append({"id": card["id"], "engine": card["engine"], "market": card["signal"], "tf": tf, "cap": cap,
                         "usd": "risk-sized" if sized else "micro", "entry": name,
                         "intrabar_fills": sum(x["intrabar"] for x in trs), **st})
            all_tr += [{"id": card["id"], "mode": name, **x, "usd": x["pnl"] * scale} for x in trs]
            line.append(f"{name}: {st.get('trades', 0)}t ${st.get('net', 0):,} dd ${st.get('max_dd', 0):,}")
        print("  " + " | ".join(line) + f"  ({time.time() - t0:.0f}s)", flush=True)
        cmp_rows.append(compare(card["id"], res, scale))
        if a.spot:
            if card["engine"] == "lines":
                spot_lines(card, p, D, res["1m"], a.spot)
            else:
                spot_po(card, info, res["1m"], a.spot)

    df = pd.DataFrame(rows)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    R.OUT.mkdir(exist_ok=True)
    df.to_csv(R.OUT / f"{stamp}_entry1m_lines_po_summary.csv", index=False)
    pd.DataFrame(all_tr).to_csv(R.OUT / f"{stamp}_entry1m_lines_po_trades.csv", index=False)
    cdf = pd.DataFrame(cmp_rows)
    cdf.to_csv(R.OUT / f"{stamp}_entry1m_lines_po_compare.csv", index=False)
    pd.set_option("display.width", 260)
    pd.set_option("display.max_columns", 40)
    cols = ["id", "entry", "cap", "trades", "intrabar_fills", "net", "max_dd", "net_dd", "win%", "pf", "avg"]
    print("\n" + df[[c for c in cols if c in df]].to_string(index=False))
    print("\nclose vs plain 1m (pairs = same side, 1m fill 0-60 min before the close fill):")
    print(cdf.T.to_string(header=False))
    print(f"\n{time.time() - t_all:.0f}s. written: {R.OUT / (stamp + '_entry1m_lines_po_summary.csv')} "
          f"(+ _trades.csv, _compare.csv)")


if __name__ == "__main__":
    main()
