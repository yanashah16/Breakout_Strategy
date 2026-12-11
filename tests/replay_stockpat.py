"""
Stock Patterns parity replay: the live StockDeployment vs the research engines, on the research's own regular-hours
1-minute data (nq_wae_backtest/data/<SYM>_1min.parquet - the same kind of candles the live 1-minute stream gives).

    python tests/replay_stockpat.py all 2025-11-01 2026-10-30 [--window 15] [--days 100]
    python tests/replay_stockpat.py tsla-active-flag-10m-long 2025-01-01 2026-10-30 --window 20
    python tests/replay_stockpat.py TSLA 2025-11-01 2026-10-30          (every strategy of one stock)

Three checks per strategy:
  path    a real StockDeployment (practice mode, $1,000 risk) fed minute by minute like the desk: every trade's entry
          bar, side, stop and each leg's exit bar + reason must equal the research simulate()'s.
  window  --window N: N signal bars recomputed from a rolling window of --days calendar days of 1-minute candles (what
          the live desk holds) must give the same entries as the full history (the indicators have settled).
  import  the research run with the imported settings (config/stock_patterns.json, $1,000 risk, the backtest's costs)
          must enter at the same minutes as the stored backtest trades (set15_v2.pkl) inside the period.
"""
from __future__ import annotations

import argparse
import json
import pickle
import random
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk import deployment as DEP  # noqa: E402
from desk import logic as L  # noqa: E402
from desk.bars import bucket, is_last_minute  # noqa: E402
from desk.logic.base import BarContext  # noqa: E402
from desk.logic.patterns import adapter as A  # noqa: E402
from desk.logic import flatzone as FZ  # noqa: E402
from desk.stockpat import catalog as cat  # noqa: E402
from desk.stockpat import deploy as SD  # noqa: E402
from desk.trade import Trade  # noqa: E402

DATA = ROOT.parent / "nq_wae_backtest" / "data"
SET15 = ROOT.parent / "nq_wae_backtest" / "stocks" / "nq5_opt" / "set15_v2.pkl"
NY = "America/New_York"
PCODE = {1: "stop", 2: "tp1", 3: "be", 4: "time", 5: "flat", 6: "open", 7: "trail", 8: "tp2"}
FCODE = {0: "tp1", 1: "stop", 2: "be", 3: "trail", 4: "open", 5: "tp2", 6: "lock", 7: "time"}
NAN = float("nan")


class FakeHub:
    def order_key(self, ref, account=None):
        return f"replay_{ref}"


class Settings:
    dry_run = True
    entry_wait_seconds = 60
    entry_max_age_minutes = 0
    entry_max_chase_r = 0


IBKR_DIR = None          # --data DIR: the desk's 1-minute cache (data/stock_bars/<SYM>.parquet) instead of research data


def load_m1(sym, lo, hi):
    if IBKR_DIR:
        m1 = pd.read_parquet(Path(IBKR_DIR) / f"{sym}.parquet")
        m1["t"] = pd.to_datetime(m1.t, utc=True)
        return m1[(m1.t >= lo) & (m1.t < hi)].reset_index(drop=True)
    import box_backtest as B
    B.BIG = DATA
    m1 = B.load_big(sym, False)
    return m1[(m1.t >= lo) & (m1.t < hi)].reset_index(drop=True)


class ReplayLogic:
    def __init__(self, logic, arrays):
        self.lg, self.a = logic, arrays
        self.index = {pd.Timestamp(x).value: k for k, x in enumerate(arrays["t"])}

    def __getattr__(self, k):
        return getattr(self.lg, k)

    def on_bar_close(self, ctx):
        j = self.index.get(pd.Timestamp(ctx.shared["bar_open"]).value)
        return [] if j is None else self.lg.plans_at(self.a, j)


# ------------------------------------------------------------------------------------------- references
def ref_patterns(logic, mk, start):
    p = dict(logic.p)
    cfg = {"data": {"htf_anchor": logic.anchor_cfg}, "backtest": {"start": str(start.tz_convert(NY).date())}, "costs": {"commission": 0}}
    _, T, _ = A.R.run_one(mk, p, cfg, True)
    t = mk.bars(logic.timeframe)[0]
    out = {}
    for r in T:
        sig, ebar, xbar, side, entry, stop, _, _, _, why, _, leg = r[:12]
        k = (pd.Timestamp(t[int(ebar)]).value, int(side))
        tr = out.setdefault(k, {"bar": t[int(ebar)], "side": int(side), "entry": float(entry), "stop": float(stop), "legs": {}})
        tr["legs"][int(leg)] = (pd.Timestamp(t[int(xbar)]), PCODE[int(why)])
    return out


def ref_flatzone(logic, m1, start):
    cfg = {"data": {"instrument": logic.card["signal"]}, "backtest": {"start": str(start.tz_convert(NY).date())},
           "costs": {"commission": 0, "point_value": 1.0, "slippage_ticks": 0, "tick": 0.01}}
    p = dict(logic.p, qty_tiers=None)
    bars = FZ.F.Bars(m1, cfg)
    _, T, _ = FZ.F.run(bars, p, cfg, True)
    t = m1.t
    out = {}
    for r in T:
        k = (pd.Timestamp(t.iloc[int(r[0])]).value, int(r[2]))
        tr = out.setdefault(k, {"t": t.iloc[int(r[0])], "side": int(r[2]), "entry": float(r[3]), "rev": bool(r[9]), "legs": {}})
        tr["legs"][int(r[7])] = (pd.Timestamp(t.iloc[int(r[1])]), FCODE[int(r[6])], float(r[4]))
    # an entry already past its stop (a gap at the open): the research enters and is stopped in the same minute,
    # then reverses; the live desk never enters past the stop (Deployment._enter), so it takes neither. Over the
    # whole 2016-2026 backtest these entries made -126 R and their reverses +6 R (25 flat zone strategies).
    for k, tr in out.items():
        tr["gap"] = (not tr["rev"]) and all(v[0] == pd.Timestamp(tr["t"]) and v[1] == "stop" for v in tr["legs"].values())
    for k, tr in out.items():
        if tr["rev"] and any(o["gap"] and pd.Timestamp(o["t"]) == pd.Timestamp(tr["t"]) for o in out.values()):
            tr["gap"] = True
    return out, bars


# ------------------------------------------------------------------------------------------- live
def live(card, logic, arrays, m1, start, tmp):
    DEP.STATE = tmp
    SD.DIR = tmp
    SD.JOURNAL = tmp / "journal.jsonl"
    mkt = SD.StockMarket(card["stock"])
    cfg = {"id": "replay", "strategy": card["id"], "market": mkt.symbol, "qty": card["default_qty"], "enabled": True,
           "risk_usd": 1000.0}
    d = SD.StockDeployment(cfg, card, ReplayLogic(logic, arrays), mkt, FakeHub(), Settings())
    d.save = lambda: None
    clock = {"t": None}
    d.now = lambda: clock["t"]
    done = []
    pat = card["engine"] == "patterns"
    tf = logic.timeframe

    def rec(tr, m, still_open=False):
        if pat:
            legs = {e["leg"]: (bucket(pd.Timestamp(e["time"]) - pd.Timedelta(minutes=1 if e["reason"] in ("time", "flat") else 0), tf),
                               e["reason"]) for e in m.get("exits") or []}
            if still_open:
                for k in (1, 2):
                    if tr.open[k - 1]:
                        legs[k] = (bucket(rows.t.iloc[-1], tf), "open")
            done.append({"bar": bucket(pd.Timestamp(m["opened"]), tf), "side": tr.side, "entry": m["trigger"],
                         "stop": tr.stop0, "legs": legs, "q": list(tr.q), "risk": tr.risk})
        else:
            legs = {e["leg"]: (pd.Timestamp(e["time"]), e["reason"], e["level"]) for e in tr.exits}
            if still_open:
                for k in (1, 2):
                    if tr.open[k - 1]:
                        legs[k] = (rows.t.iloc[-1], "open", NAN)
            done.append({"t": pd.Timestamp(tr.skip_minute or tr.entry_minute), "side": tr.side, "entry": m.get("entry_fill"),
                         "rev": tr.is_rev, "legs": legs, "q": list(tr.q)})
    d._journal_close = lambda: rec(d.trade, d.meta)
    contract = (1, None)
    rows = m1[m1.t >= start - pd.Timedelta(days=1)].reset_index(drop=True)
    ob, closed, prev_close = None, None, None
    for row in rows.itertuples(index=False):
        b = bucket(row.t, tf)
        if ob is not None and b > ob and closed != ob:
            clock["t"] = b
            d.on_bar_close(ob, float(prev_close), BarContext("X", None, None, {"bar_open": ob}), contract)
            closed = ob
        clock["t"] = row.t + pd.Timedelta(minutes=1)
        d.on_minute(row, contract)
        ob, prev_close = b, row.close
        if is_last_minute(row.t, tf):
            d.on_bar_close(b, float(row.close), BarContext("X", None, None, {"bar_open": b}), contract)
            closed = b
    if d.trade:
        rec(d.trade, d.meta, still_open=True)
    if pat:
        return {(pd.Timestamp(x["bar"]).value, x["side"]): x for x in done}
    return {(x["t"].value, x["side"]): x for x in done}


def compare(ref, got, pat, tick=0.01):
    ok, bad = 0, []
    skipped = 0
    for k in sorted(set(ref) | set(got)):
        r, g = ref.get(k), got.get(k)
        if g is None and r is not None and r.get("gap"):
            skipped += 1                       # entry past the stop at a gap: never taken live (see ref_flatzone)
            continue
        if r is None or g is None:
            bad.append(("only in " + ("live" if r is None else "backtest"), r or g))
            continue
        why = []
        if pat:
            if abs(r["entry"] - g["entry"]) > tick / 2:
                why.append(f"entry {r['entry']} vs {g['entry']}")
            if abs(r["stop"] - g["stop"]) > tick / 2:
                why.append(f"stop {r['stop']:.4f} vs {g['stop']:.4f}")
        elif g["entry"] is not None and abs(r["entry"] - g["entry"]) > tick / 2 and not r["rev"]:
            why.append(f"entry {r['entry']} vs {g['entry']}")
        for leg in sorted(set(r["legs"]) | set(g["legs"])):
            a, b = r["legs"].get(leg), g["legs"].get(leg)
            if a is None or b is None:
                # a leg with no shares (live) / qty 0 (research) never trades
                if (a is None and g["q"][leg - 1] == 0) or (b is None and g["q"][leg - 1] == 0):
                    continue
                why.append(f"leg {leg}: {a} vs {b}")
                continue
            if a[1] == "open" and b[1] == "open":
                continue
            if pd.Timestamp(a[0]) != pd.Timestamp(b[0]) or a[1] != b[1] or (not pat and a[1] != "open" and abs(a[2] - b[2]) > tick / 2):
                why.append(f"leg {leg}: {a[:2]} vs {b[:2]}")
        if why:
            bad.append(("; ".join(why), r))
        else:
            ok += 1
    compare.skipped = skipped
    return ok, bad


def sizes_ok(got, pat, logic):
    """$1,000 risk: shares = floor(1000 / risk) (flags) - never more than the risk allows, never 0 (a trade was taken)."""
    bad = 0
    for g in got.values():
        n = sum(g["q"])
        if n <= 0:
            bad += 1
        elif pat and g.get("risk") and g["risk"] > 0 and n * g["risk"] > 1000.0 + 1e-6 and not g.get("rev"):
            bad += 1
    return bad


# ------------------------------------------------------------------------------------------- checks
def window_check(logic, m1, arrays, n, days, pat, seed=1):
    t = arrays["t"]
    has = [j for j in range(len(t)) if logic.plans_at(arrays, j)]
    pick = random.Random(seed).sample(has, min(n, len(has)))
    same, diffs = 0, []
    for j in pick:
        end = t[j].tz_convert("UTC") + pd.Timedelta(minutes=logic.timeframe)
        w = m1[(m1.t < end) & (m1.t >= end - pd.Timedelta(days=days))]
        got = logic.on_bar_close(BarContext(logic.card["stock"], w.reset_index(drop=True), None, {}))
        want = logic.plans_at(arrays, j)
        key = (lambda ps: sorted((p.side, round(p.level, 6), round(p.stop_ref, 6)) for p in ps)) if pat else \
              (lambda ps: sorted((p.side, round(p.level, 6), round(p.stop, 6), p.boost) for p in ps))
        if key(got) == key(want):
            same += 1
        else:
            diffs.append((str(t[j]), key(want), key(got)))
    return same, len(pick), diffs


_B15 = None


def import_check(card, start, end):
    """Research with the imported settings + the backtest's sizing / costs -> entry minutes vs set15_v2's trades."""
    global _B15
    if _B15 is None:
        B = pickle.load(open(SET15, "rb")).reset_index(drop=True)
        _B15 = {cat.make_id(r.sym, r.strat, int(r.tf), str(r.direction)): r for r in B.itertuples()}
    row = _B15.get(card["id"])
    if row is None:
        return None
    # in its own interpreter in the research folder: the research engines, not the desk's vendored copies
    import subprocess
    code = ("import sys,json,core; a=json.load(sys.stdin); "
            "core.flag_cfg = lambda: {'data': {'stock': True, 'back_adjust': False, 'htf_anchor': a['anchor']}, "
            "'backtest': {'start': core.START, 'end': core.END}, 'costs': dict(core.COSTS)}; "
            "ev=core.Evaluator(a['sym'], a['eng']); "
            "t=ev.trades(a['logic']); print(json.dumps([str(x) for x in t.time]))")
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT.parent / "nq_wae_backtest" / "stocks" / "nq5_opt"),
                         input=json.dumps({"sym": card["stock"], "logic": card["logic"], "anchor": card["data"]["htf_anchor"],
                                           "eng": "flag" if card["engine"] == "patterns" else "flatzone"}),
                         capture_output=True, text=True, timeout=1800)
    if res.returncode:
        print("   import check failed:", res.stderr[-400:])
        return None
    tr = pd.DataFrame({"time": pd.to_datetime(json.loads(res.stdout.strip().splitlines()[-1]))})
    lo, hi = start.tz_convert(NY).tz_localize(None), end.tz_convert(NY).tz_localize(None)
    mine = set(pd.to_datetime(tr.time[(tr.time >= lo) & (tr.time < hi)]).astype("int64"))
    st = row.trades
    theirs = set(pd.to_datetime(st.t[(st.t >= lo) & (st.t < hi)]).astype("int64"))
    return len(mine & theirs), len(theirs), len(mine ^ theirs)


def run(card, start, end, window_n, days, do_import):
    logic = L.make(card)
    pat = card["engine"] == "patterns"
    m1 = load_m1(card["stock"], start - pd.Timedelta(days=max(days, 120) + 10), end + pd.Timedelta(days=1))
    t0 = time.time()
    if pat:
        mk = A.LiveMarket(card["stock"], m1, logic.anchor_cfg)
        logic.cfg["backtest"] = {"start": str(start.tz_convert(NY).date())}
        ref = ref_patterns(logic, mk, start)
        arrays = logic.arrays(mk)
    else:
        ref, bars = ref_flatzone(logic, m1, start)
        arrays = logic.arrays(bars)
    Trade.STRICT_ENTRY_MINUTE = pat
    with tempfile.TemporaryDirectory() as td:
        got = live(card, logic, arrays, m1, start, Path(td))
    n_ok, bad = compare(ref, got, pat)
    res = {"id": card["id"], "backtest": len(ref), "live": len(got), "match": n_ok, "gap_skip": compare.skipped,
           "diff": len(bad),
           "size_bad": sizes_ok(got, pat, logic)}
    if window_n:
        if pat:
            logic.cfg["backtest"] = {}
        s, n, diffs = window_check(logic, m1, arrays, window_n, days, pat)
        res["window"] = f"{s}/{n}"
        res["window_bad"] = n - s
        for x in diffs[:2]:
            print("   window diff", x)
    if do_import:
        r = import_check(card, start, end)
        if r:
            res["import"] = f"{r[0]}/{r[1]}"
            res["import_bad"] = r[2]
    res["secs"] = round(time.time() - t0, 1)
    print(res, flush=True)
    for why, x in bad[:5]:
        tt = pd.Timestamp(x.get("bar", x.get("t")))
        print(f"   {tt.tz_convert(NY):%Y-%m-%d %H:%M} {'L' if x['side'] > 0 else 'S'}: {why}")
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("which", help="a strategy id, a stock (TSLA) or all")
    ap.add_argument("start")
    ap.add_argument("end")
    ap.add_argument("--window", type=int, default=0)
    ap.add_argument("--days", type=int, default=100)
    ap.add_argument("--no-import", action="store_true")
    ap.add_argument("--data", help="1-minute cache folder of the desk (IBKR data) instead of the research data")
    a = ap.parse_args()
    global IBKR_DIR
    IBKR_DIR = a.data
    cards, problems = cat.load()
    if problems:
        print("catalog problems:", problems)
    if a.which == "all":
        ids = sorted(cards)
    elif a.which.upper() in {c["stock"] for c in cards.values()}:
        ids = sorted(k for k, c in cards.items() if c["stock"] == a.which.upper())
    else:
        ids = [a.which]
    start = pd.Timestamp(a.start, tz=NY).tz_convert("UTC")
    end = pd.Timestamp(a.end, tz=NY).tz_convert("UTC")
    out = [run(cards[i], start, end, a.window, a.days, not a.no_import) for i in ids]
    df = pd.DataFrame(out)
    if len(out) > 1:
        pd.set_option("display.width", 250)
        print(df.to_string(index=False))
    bad = int(df["diff"].sum() + df["size_bad"].sum() + df.get("window_bad", pd.Series([0])).sum()
              + df.get("import_bad", pd.Series([0])).fillna(0).sum())
    print("PARITY OK" if bad == 0 else f"PARITY: {bad} difference(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
