"""Strategy sweep: every basic pattern traded as a real strategy with ATR stop (% cap), partial TP1, stop lock, trail.

    python breakout_study/strategy_sweep.py                       (settings: breakout_study/strategy_sweep.yaml)
    python breakout_study/strategy_sweep.py other.yaml [YM ...]   (only these instruments)

Trade rules (per instrument x timeframe x pattern = one strategy, ONE position at a time, signals while in a trade are skipped):
  * entries = the pattern signals of mfe_study / sweep.py (stop-order patterns fill on the bar, line patterns at the close)
  * stop distance = min(sl_atr x ATR(signal bar), cap_pct % of the real (unadjusted) entry price); skip if < min_stop_ticks
  * TP1 at tp1 R: close frac of the position; the stop of the rest -> entry + lock R
  * the rest trails after TP1: atr = best price since entry - m x ATR, bars = lowest low (highest high) of the last N bars
  * time exit at the close max_hold_min minutes after the entry
  * bar order (worst case): stop first, then TP1; a moved stop / trail is active from the next bar
Results in R (R = stop distance, i.e. $ risk-based sizing). Costs: commission x 2 + slippage ticks x 2 per contract, in R.
IS = before is_end, OOS = after. Stage A = exit grid on the base entry; stage B = entry variants (sweep.yaml, one at a
time) with each strategy's best IS exit. Pick = best IS net/DD with >= min_is_trades.
Output (breakout_study/<out_dir>/): stageA.csv, stageB.csv, best.csv, best_trades/<inst>_<tf>m_<pattern>.csv, report.md
"""
import itertools
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from numba import njit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mfe_study as ms                  # noqa: E402
import sweep as sw                      # noqa: E402
pb = ms.pb

NS = 8      # stats per tag: n, wins, net, cost, pos, neg, maxdd, gross


@njit(cache=True)
def sim(EB, SD, F, AT, PX, ISB, o, h, l, c, kind, slk, cap, minstop, tp1, frac, lock, tmode, tval, maxhold, costpts,
        want_trades):
    """-> stats (3 tags IS/OOS/ALL x NS), trades (rows: entry bar, exit bar, side, net R, cost R, risk, is)"""
    n = len(EB); N = len(c)
    st = np.zeros((3, NS))
    eq = np.zeros(3); pk = np.zeros(3)
    tr = np.zeros((n if want_trades else 1, 7)); nt = 0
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
        start = i + 1 if kind == 2 else i
        last = min(N - 1, i + maxhold)
        open1 = True; w = 1.0; res = 0.0; ns = s
        best = f; done = False; jx = last
        for j in range(start, last + 1):
            s = ns
            if (sd == 1 and l[j] <= s) or (sd == -1 and h[j] >= s):
                res += w * (s - f) * sd / risk
                done = True; jx = j
                break
            fav = ((h[j] - f) if sd == 1 else (f - l[j])) / risk
            if open1 and fav >= tp1:
                res += frac * tp1; w = 1.0 - frac; open1 = False
                lk = f + sd * lock * risk
                ns = max(ns, lk) if sd == 1 else min(ns, lk)
                if w <= 1e-9:
                    done = True; jx = j
                    break
            if sd == 1:
                best = max(best, h[j])
            else:
                best = min(best, l[j])
            if not open1:
                if tmode == 1:
                    tl = best - sd * tval * a
                else:
                    nb = int(tval)
                    k0 = max(start, j - nb + 1)
                    tl = l[k0] if sd == 1 else h[k0]
                    for k in range(k0 + 1, j + 1):
                        if sd == 1:
                            tl = min(tl, l[k])
                        else:
                            tl = max(tl, h[k])
                ns = max(ns, tl) if sd == 1 else min(ns, tl)
        if not done:
            res += w * (c[last] - f) * sd / risk
        busy = jx
        cr = costpts / risk
        net = res - cr
        tg = 0 if ISB[t] else 1
        for g in (tg, 2):
            st[g, 0] += 1
            if net > 0:
                st[g, 1] += 1; st[g, 4] += net
            else:
                st[g, 5] += net
            st[g, 2] += net; st[g, 3] += cr; st[g, 7] += res
            eq[g] += net
            if eq[g] > pk[g]:
                pk[g] = eq[g]
            if pk[g] - eq[g] > st[g, 6]:
                st[g, 6] = pk[g] - eq[g]
        if want_trades:
            tr[nt, 0] = i; tr[nt, 1] = jx; tr[nt, 2] = sd; tr[nt, 3] = net; tr[nt, 4] = cr; tr[nt, 5] = risk
            tr[nt, 6] = 1.0 if ISB[t] else 0.0
            nt += 1
    return st, tr[:nt]


def exit_grid(cfg):
    g = cfg["grid"]
    out = []
    for slk, cap, tp1, frac, lock, (tm, tv) in itertools.product(
            g["sl_atr"], g["cap_pct"], g["tp1"], g["frac"], g["lock"],
            [(1, v) for v in g["trail_atr"]] + [(2, v) for v in g["trail_bars"]]):
        if lock >= tp1:
            continue
        out.append(dict(sl_atr=slk, cap_pct=cap, tp1=tp1, frac=frac, lock=lock,
                        trail=("atr" if tm == 1 else "bars"), trail_v=tv))
    return out


def stat_cols(st):
    d = {}
    for gi, tag in enumerate(("is", "oos", "all")):
        n, wn, net, cost, pos, neg, dd, gross = st[gi]
        d.update({f"n_{tag}": int(n), f"win%_{tag}": round(100 * wn / max(n, 1), 1), f"netR_{tag}": round(net, 2),
                  f"avgR_{tag}": round(net / max(n, 1), 3), f"grossavg_{tag}": round(gross / max(n, 1), 3),
                  f"cost_{tag}": round(cost / max(n, 1), 3), f"dd_{tag}": round(dd, 2),
                  f"pf_{tag}": round(pos / -neg, 2) if neg < 0 else np.nan,
                  f"ndd_{tag}": round(net / dd, 2) if dd > 0 else np.nan})
    return d


class Ctx:
    """one instrument: adjusted + raw markets, cached entries per (tf, pattern, settings)"""
    def __init__(self, inst, cfg):
        self.inst, self.cfg = inst, cfg
        self.mk = pb.Market(inst, {"data": {"back_adjust": True}, "costs": {}})
        self.raw = pb.Market(inst, {"data": {"back_adjust": False}, "costs": {}})
        self.cost_pts = 2 * float(cfg["commission"]) / self.mk.pv + 2 * float(cfg["slippage_ticks"]) * self.mk.tick
        self.minstop = float(cfg["min_stop_ticks"]) * self.mk.tick

    def entries(self, tf, name, s):
        setup = (s or {}).get("setup")
        use = self.mk
        # v2: the triangle slope is scaled by the REAL price (triangle_backtest._roll_off), so it runs on the
        # back-adjusted bars like everything else (before: raw bars when the adjusted prices went below 0)
        t, o, h, l, c = use.bars(tf)[:5]
        rc = self.raw.bars(tf)[4]
        if len(rc) != len(c):
            raise SystemExit(f"{self.inst} {tf}m: raw / adjusted bars differ")
        off = c - rc                                          # adjustment at each bar (0 on the raw series)
        kind, LL, LS, LA, SL_, SS, SA, A, ok = sw.signals(use, name, dict(s), tf, None)
        T = ms.walk(kind, o, h, l, c, A, ok, LL, LS, LA, SL_, SS, SA, 1, 1440 // tf)
        EB = T[:, 1].astype(np.int64); SB = T[:, 0].astype(np.int64)
        F = T[:, 3]; SD = T[:, 2].astype(np.int64)
        AT = A[SB]; PX = F - off[EB]
        ISB = np.asarray(t[EB] < pd.Timestamp(self.cfg["is_end"]).tz_localize(t.tz))
        return dict(kind=kind, EB=EB, SD=SD, F=F, AT=AT, PX=PX, ISB=ISB, bars=(t, o, h, l, c))

    def run(self, e, x, tf, want=False):
        t, o, h, l, c = e["bars"]
        return sim(e["EB"], e["SD"], e["F"], e["AT"], e["PX"], e["ISB"], o, h, l, c, e["kind"], float(x["sl_atr"]),
                   float(x["cap_pct"]), self.minstop, float(x["tp1"]), float(x["frac"]), float(x["lock"]),
                   1 if x["trail"] == "atr" else 2, float(x["trail_v"]), int(self.cfg["max_hold_min"]) // tf,
                   self.cost_pts, want)


def pick_best(rows, cfg):
    ok = [r for r in rows if r["n_is"] >= cfg["min_is_trades"] and r["dd_is"] > 0]
    if not ok:
        return None
    return max(ok, key=lambda r: (r["netR_is"] / r["dd_is"]))


def drop_variant(par):
    return par in ("sl_atr", "sl_box_pct", "stop_atr")       # only move the pattern stop, which is not used here


def run_instrument(args):
    inst, cfg = args
    t0 = time.time()
    cx = Ctx(inst, cfg)
    grid = exit_grid(cfg)
    A_rows, B_rows, best_rows, trades = [], [], [], {}
    for tf in cfg["timeframes"]:
        for name in cfg["patterns"]:
            t1 = time.time()
            base = dict(cfg["patterns"][name] or {})
            try:
                e = cx.entries(tf, name, base)
            except SystemExit as ex:
                print(f"  {inst} {tf}m {name}: {ex}", flush=True)
                continue
            head = {"instrument": inst, "tf": tf, "pattern": name}
            rowsA = []
            for x in grid:
                st, _ = cx.run(e, x, tf)
                rowsA.append({**head, "entry": "base", **x, **stat_cols(st)})
            A_rows += rowsA
            bx = pick_best(rowsA, cfg)
            if bx is None:
                print(f"  {inst:4s} {tf:2d}m {name:16s} too few trades", flush=True)
                pb._PREP.clear()
                continue
            x = {k: bx[k] for k in ("sl_atr", "cap_pct", "tp1", "frac", "lock", "trail", "trail_v")}
            rowsB = [dict(bx)]
            for par, val, s in sw.variants(cfg, name)[1:]:
                if drop_variant(par):
                    continue
                try:
                    ev = cx.entries(tf, name, s)
                except SystemExit:
                    continue
                st, _ = cx.run(ev, x, tf)
                rowsB.append({**head, "entry": f"{par} = {val}", **x, **stat_cols(st)})
            B_rows += rowsB
            bb = pick_best(rowsB, cfg)
            # final: re-run the pick for the trade list
            s = base
            if bb["entry"] != "base":
                for par, val, sv in sw.variants(cfg, name):
                    if f"{par} = {val}" == bb["entry"]:
                        s = sv
                        break
            ev = cx.entries(tf, name, s)
            st, tr = cx.run(ev, x, tf, True)
            t_ = ev["bars"][0]
            td = pd.DataFrame(tr, columns=["entry_bar", "exit_bar", "side", "netR", "costR", "risk", "is"])
            td.insert(0, "entry_time", t_[td.entry_bar.astype(np.int64).to_numpy()].tz_localize(None))
            td.insert(1, "exit_time", t_[td.exit_bar.astype(np.int64).to_numpy()].tz_localize(None))
            trades[f"{inst}_{tf}m_{name}"] = td
            yr = td.groupby(td.entry_time.dt.year).netR.sum()
            top = td.netR.nlargest(10).sum()
            best_rows.append({**bb, "years_up": int((yr > 0).sum()), "years": len(yr),
                              "top10_share%": round(100 * top / td.netR.sum(), 0) if td.netR.sum() > 0 else np.nan,
                              "base_exit_ndd_is": bx["ndd_is"], "base_exit_ndd_oos": bx["ndd_oos"]})
            print(f"  {inst:4s} {tf:2d}m {name:16s} {len(e['EB']):7,} signals  IS {bb['ndd_is']:6.2f}  OOS {bb['ndd_oos']:6.2f}"
                  f"  {time.time() - t1:6.1f} s", flush=True)
            pb._PREP.clear()
    print(f"{inst} done in {(time.time() - t0) / 60:.1f} min", flush=True)
    return A_rows, B_rows, best_rows, trades


def main():
    args = sys.argv[1:]
    path = Path(args.pop(0)) if args and args[0].endswith(".yaml") else HERE / "strategy_sweep.yaml"
    cfg = yaml.safe_load(path.read_text())
    cfg["patterns"] = yaml.safe_load((HERE / cfg["base"]).read_text())["patterns"]
    if cfg.get("only_patterns"):
        cfg["patterns"] = {k: v for k, v in cfg["patterns"].items() if k in cfg["only_patterns"]}
    cfg["sweep"] = yaml.safe_load((HERE / cfg["entry_sweep"]).read_text())["sweep"]
    insts = args or cfg["instruments"]
    out = HERE / cfg["out_dir"]
    (out / "best_trades").mkdir(parents=True, exist_ok=True)
    pb.low_priority()
    t0 = time.time()
    A, B, best = [], [], []
    jobs = [(i, cfg) for i in insts]
    w = max(1, min(int(cfg["workers"]), len(jobs)))
    with ProcessPoolExecutor(w) as ex:
        for a, b, bs, trd in ex.map(run_instrument, jobs):
            A += a; B += b; best += bs
            for k, v in trd.items():
                v.to_csv(out / "best_trades" / f"{k}.csv", index=False)
    pd.DataFrame(A).to_csv(out / "stageA.csv", index=False)
    pd.DataFrame(B).to_csv(out / "stageB.csv", index=False)
    pd.DataFrame(best).to_csv(out / "best.csv", index=False)
    print(f"\n-> {out}  ({(time.time() - t0) / 60:.1f} min)")


if __name__ == "__main__":
    main()
