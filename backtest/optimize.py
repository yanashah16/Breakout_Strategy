"""
Re-optimise a strategy's exits WITH a stop cap: can it keep its no-cap profit when its stop is never wider than
0.5 - 1 % of the price?

    python backtest/optimize.py --ids nikkei-box-breakout silver-box-breakout --n 120
    python backtest/optimize.py --ids nq-flatzone-10m --n 200 --seed 2 --start 2016-10-14

Per strategy: --n random variations of its EXIT / STOP settings (entries unchanged: the same signals), around the
card's own values (the card itself is variation 0). Each runs with the cap scenarios below over --start .. --end.
Target = the card as it is, no cap. A variation x cap "wins" when
  net >= --keep x target net, net / DD > target net / DD, and in EACH half (before / after --split) its
  net / DD >= 0.9 x the target's (no single lucky stretch).
Output: results/opt_<id>.csv (every variation x scenario) and a printed summary (best winner, best at 0.5 %).
"""
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run as RN  # noqa: E402

SCEN = {"tighten 0.5%": (0.5, 2, 0.0), "tighten 0.5% skip>2%": (0.5, 2, 2.0), "tighten 0.8%": (0.8, 2, 0.0),
        "tighten 1%": (1.0, 2, 0.0), "skip 1%": (1.0, 1, 0.0), "tighten 1% skip>2%": (1.0, 2, 2.0)}


BARS = {"rev_bars", "reverse_bars", "max_bars"}


def mul(*m):
    return ("mul", m)


SPACE = {   # per engine: setting -> ("mul", factors of the card's value) | ("set", values)
    "box": {"sl_box_pct": mul(0.4, 0.5, 0.6, 0.75, 1), "tp1_mult": mul(0.5, 0.75, 1, 1.5, 2),
            "tp3_mult": mul(0.5, 0.75, 1, 1.5, 2), "trail_pct": ("set", (20, 30, 40, 50, 60, 70, 80)),
            "reverse_bars": mul(0.5, 1, 2)},
    "flatzone": {"sl_atr": mul(0.4, 0.5, 0.6, 0.75, 1), "t1_atr": mul(0.5, 0.75, 1, 1.5, 2),
                 "t2_atr": mul(0.5, 0.75, 1, 1.5), "trail_atr": mul(0.5, 0.75, 1, 1.5),
                 "trail_act": mul(0.5, 1, 1.5), "be_atr": mul(0.5, 0.75, 1, 1.5), "be_lock": mul(0.5, 1, 2),
                 "rev_bars": mul(0, 1, 2)},
    "patterns": {"sl_atr": ("set", (0.0, 0.1, 0.2, 0.3, 0.5)), "tp_mm": mul(0.5, 0.75, 1, 1.25, 1.5),
                 "tp_r": mul(0.5, 0.75, 1, 1.5), "trail_r": mul(0.5, 0.75, 1, 1.5), "tp2_r": ("set", (10, 20, 30, 50))},
    "lines": {"stop_atr": mul(0.3, 0.4, 0.5, 0.6, 0.75, 1), "tp_r": mul(0.5, 0.75, 1, 1.5, 2, 3),
              "trail": ("set", (False, True)), "trail_r": ("set", (2, 3, 4, 6))},
}


WIDE = {    # --wide: entries too (box size / filters / size-up), not only the exits
    "box": {**SPACE["box"], "box_bars": ("set", (30, 45, 60, 90, 120)), "max_box_atr": ("set", (6, 8, 10, 12, 15, 20)),
            "break_buffer": ("set", (0.1, 0.3, 0.5, 0.75, 1.0)), "f_min_score": ("set", (3, 4, 5, 6, 7)),
            "size_up_mult": ("set", (1, 1.5, 2, 3)), "leg2_ema_len": ("set", (5, 20, 50, 100)),
            "reverse": ("set", (True, False)), "tp1_mult": ("set", (0.5, 0.75, 1, 1.5, 2, 3)),
            "tp3_mult": ("set", (4, 6, 8, 10, 15, 20)), "sl_box_pct": ("set", (40, 50, 60, 75, 100))},
}


def variations(card, n, seed, wide=False):
    lg = card["logic"]
    space = (WIDE if wide else SPACE)[card["engine"]]
    rnd = random.Random(seed)
    out, seen = [{}], {()}
    for _ in range(n * 20):
        if len(out) > n:
            break
        v = {}
        for k, (kind, vals) in space.items():
            base = lg.get(k)
            if kind == "mul":
                if base is None or isinstance(base, bool):
                    continue
                f = rnd.choice(vals)
                x = base * f
                v[k] = int(round(x)) if k in BARS else round(float(x), 3)     # only bar counts stay whole
            else:
                v[k] = rnd.choice(vals)
        if card["engine"] == "box" and not v.get("tp1_mult", lg["tp1_mult"]) < v.get("tp3_mult", lg["tp3_mult"]):
            continue
        key = tuple(sorted(v.items()))
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def scored(trs, scale, split):
    if not trs:
        return {"trades": 0, "net": 0.0, "max_dd": 0.0, "net_dd": 0.0, "h1": 0.0, "h2": 0.0}
    df = pd.DataFrame(trs)
    df["exit_t"] = pd.to_datetime(df.exit_t, utc=True)
    df = df.sort_values("exit_t")
    usd = df.pnl * scale

    def ndd(u):
        eq = u.cumsum()
        dd = float((eq.cummax().clip(lower=0) - eq).max()) if len(u) else 0.0
        return (u.sum() / dd if dd > 0 else (99.0 if u.sum() > 0 else 0.0)), dd
    nd, dd = ndd(usd)
    before = (df.exit_t < split).to_numpy()
    return {"trades": len(df), "net": round(float(usd.sum())), "max_dd": round(dd), "net_dd": round(nd, 2),
            "h1": round(ndd(usd[before])[0], 2), "h2": round(ndd(usd[~before])[0], 2),
            "win%": round(float((usd > 0).mean()) * 100, 1), "worst": round(float(usd.min()))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", nargs="+", required=True)
    ap.add_argument("--n", type=int, default=120)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--start", default="2016-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--split", default="2021-10-14")
    ap.add_argument("--keep", type=float, default=0.95)
    ap.add_argument("--wide", action="store_true", help="also vary the entry settings (box engine)")
    ap.add_argument("--tag", default="", help="suffix of the output file (parallel runs)")
    a = ap.parse_args()
    cards = {c["id"]: c for c in RN.load_strategies()}
    D = RN.Data(a.start, a.end, 0.0, 0.0)
    split = pd.Timestamp(a.split, tz="America/New_York")
    summary = []
    for cid in a.ids:
        card = cards[cid]
        eng = card["engine"]
        run = RN.RUN[eng]
        p0 = RN.params(card)
        sized = bool(p0.get("risk_usd")) or bool(p0.get("risk_trade_usd"))
        t0 = time.time()
        rows = []
        for k, v in enumerate(variations(card, a.n, a.seed, a.wide)):
            p = dict(p0, **v)
            sc = dict(SCEN, off=(0.0, 0, 0.0)) if k == 0 else SCEN
            try:
                res, pv = run(card, p, D, sc)
            except Exception as exc:                               # noqa: BLE001
                print(f"  {cid} variation {k} failed: {exc}", flush=True)
                continue
            mpv = RN.micro_pv(card)
            scale = 1.0 if (sized or not mpv) else mpv / pv
            for name, trs in res.items():
                rows.append({"var": k, "scenario": name, **v, **scored(trs, scale, split)})
            if k % 20 == 0:
                pd.DataFrame(rows).to_csv(RN.OUT / f"opt_{cid}{a.tag}.csv", index=False)      # partial save
                print(f"  {cid}: {k} variations ({time.time() - t0:.0f}s)", flush=True)
        df = pd.DataFrame(rows)
        df.to_csv(RN.OUT / f"opt_{cid}{a.tag}.csv", index=False)
        tgt = df[(df["var"] == 0) & (df.scenario == "off")].iloc[0]
        win = df[(df.scenario != "off") & (df.net >= a.keep * tgt.net) & (df.net_dd > tgt.net_dd)
                 & (df.h1 >= 0.9 * tgt.h1) & (df.h2 >= 0.9 * tgt.h2)]
        card_cap = df[(df["var"] == 0) & (df.scenario != "off")]
        cc = card_cap.loc[card_cap.net.idxmax()]
        r = {"id": cid, "target_net": tgt.net, "target_ndd": tgt.net_dd, "target_dd": tgt.max_dd,
             "card+cap_best": cc.scenario, "card+cap_net": cc.net, "card+cap_ndd": cc.net_dd, "winners": len(win)}
        if len(win):
            b = win.loc[win.net_dd.idxmax()]
            r.update({"best": b.scenario, "best_var": int(b["var"]), "best_net": b.net, "best_dd": b.max_dd,
                      "best_ndd": b.net_dd, "best_h1": b.h1, "best_h2": b.h2,
                      "best_settings": {k: b[k] for k in (WIDE if a.wide else SPACE)[eng] if k in b and pd.notna(b[k])}})
            w5 = win[win.scenario.str.startswith("tighten 0.5%")]
            if len(w5):
                b5 = w5.loc[w5.net_dd.idxmax()]
                r.update({"best0.5": b5.scenario, "best0.5_net": b5.net, "best0.5_ndd": b5.net_dd,
                          "best0.5_settings": {k: b5[k] for k in SPACE[eng] if k in b5 and pd.notna(b5[k])}})
        else:                                                       # closest: the highest net among the capped
            c = df[df.scenario != "off"]
            b = c.loc[c.net.idxmax()]
            r.update({"best": "(none) top net: " + b.scenario, "best_var": int(b["var"]), "best_net": b.net,
                      "best_dd": b.max_dd, "best_ndd": b.net_dd, "best_h1": b.h1, "best_h2": b.h2,
                      "best_settings": {k: b[k] for k in SPACE[eng] if k in b and pd.notna(b[k])}})
        summary.append(r)
        print(f"{cid}: target ${tgt.net:,.0f} nd {tgt.net_dd} | card+cap ${cc.net:,.0f} ({cc.scenario}) | "
              f"{len(win)} winners | best {r.get('best')} ${r.get('best_net', 0):,.0f} nd {r.get('best_ndd')} "
              f"{r.get('best_settings')}  ({time.time() - t0:.0f}s)", flush=True)
    out = RN.OUT / f"opt_summary_{'_'.join(a.ids)[:60]}.csv"
    pd.DataFrame(summary).to_csv(out, index=False)
    print(f"\nwritten: {out}")


if __name__ == "__main__":
    main()
