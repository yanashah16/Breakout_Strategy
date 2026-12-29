"""
Do the signals of the SPX Options page come at the backtest's times? The real engine with the signal-only strategies
(desk/optcombo/signals.py) runs minute by minute over past data with the live rolling window, and every signal is compared
with numba_backtest/{es,nq}_signals_spx/results/signals.csv (the list the options backtest traded).

    python tests/replay_optcombo.py ES 2026-10-05 2026-10-10
    python tests/replay_optcombo.py NQ 2026-10-05 2026-10-07 --part 0/2          # every second strategy
    python tests/replay_optcombo.py MR 2026-09-01 2026-10-10                      # the two mean reversion signals
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
NY = "America/New_York"
SIG = ROOT.parent / "numba_backtest"


def members(market):
    return sorted({m for d in json.loads((ROOT / "desk/optcombo/strategies.json").read_text()) if d["market"] == market for m in d["members"]})


def expected(market, name, a, b):
    d = pd.read_csv(SIG / f"{market.lower()}_signals_spx/results/signals.csv", parse_dates=["entry_time", "exit_time"])
    return d[(d.strategy == name) & (d.entry_time >= a) & (d.entry_time < b)]


def score(name, want, got, end):
    """entries within 2 minutes and on the same side; exits within 6 minutes (the backtest knows some exits only per bar)"""
    left, same, ex = list(got), 0, 0
    for w in want.itertuples():
        g = next((g for g in left if g[2] == w.side and abs(g[0] - w.entry_time) <= pd.Timedelta(minutes=2)), None)
        if g:
            left.remove(g); same += 1
            ex += (g[1] is None and w.exit_time >= end - pd.Timedelta(minutes=16)) or (g[1] is not None and abs(g[1] - w.exit_time) <= pd.Timedelta(minutes=6))
        else:
            print(f"      not seen live: {w.entry_time} {w.side:+d} -> {w.exit_time}")
    for g in left:
        print(f"      only live:     {g[0]} {g[2]:+d} -> {g[1]}")
    print(f"  {name:26s} backtest {len(want):3d}  live {len(got):3d}  same entry {same:3d}  same exit {ex:3d}", flush=True)
    return len(want), len(got), same, ex


def cards(market, t0, t1, part):
    import replay_box as RB                                             # (the backtest's IV files, no download)
    from desk import deployment as DEP, engine as E, settings as S
    from desk.optcombo import signals as SG
    tmp = Path(tempfile.mkdtemp(prefix="optcombo_replay_")); SG.DIR = tmp
    DEP.STATE = E.STATE = tmp; E.DEPLOYMENTS, E.EVENTS, E.ACCOUNT = tmp / "deployments.json", tmp / "events.jsonl", tmp / "account.json"
    s = S.load(); s.dry_run = True
    eng = E.Engine(s); eng.deps.clear()
    k, n = part; mem = [m for m in members(market) if not m.startswith("mr-")][k::n]
    book = SG.SignalBook(eng, mem, workers=False); assert not book.missing, book.missing
    a, b = (pd.Timestamp(x) for x in (t0, t1)); lo, hi = (x.tz_localize(NY).tz_convert("UTC") for x in (a, b))
    m1 = RB.load_m1(market, lo, hi, 95) if hasattr(RB, "load_m1") else None
    m1 = m1[["t", "open", "high", "low", "close", "volume"]]; m1 = m1[m1.t < hi].reset_index(drop=True)
    M = m1.t.dt.as_unit("ns")

    class Book:                                                         # the live rolling window
        ready, series_month, basis = True, None, {}
        def window(self, upto=None):
            z = int(M.searchsorted(upto)); return m1.iloc[int(M.searchsorted(upto - pd.Timedelta(days=90))):z].reset_index(drop=True)
    eng.books[market] = B = Book(); eng._contract_for = lambda d: (1, "202612")
    book.want(set(mem)); deps = list(book.cards.values()); clock = {}
    for d in deps:
        d.now = lambda: clock["t"]
    got, open_ = {m: [] for m in mem}, {}
    warm = lo - pd.Timedelta(hours=float(A[A.index("--warm") + 1]) if "--warm" in (A := sys.argv) else 24); rows = m1[m1.t >= warm]; secs = []
    for row in rows.itertuples(index=False):
        clock["t"] = row.t + pd.Timedelta(minutes=1); w = time.perf_counter()
        eng._minute(market, B, pd.Series(dict(zip(m1.columns, row))), deps); w = time.perf_counter() - w
        if w > .02:
            secs.append(w)
        t = row.t.tz_convert(NY).tz_localize(None)
        for m in mem:
            p = book.get(m); was = open_.get(m)
            if was and (p is None or p["id"] != was["id"]):
                if got[m]: got[m][-1][1] = t
                open_.pop(m)
            if p and p is not was and m not in open_:
                open_[m] = p
                if t >= a: got[m].append([t, None, p["side"]])
    print(f"{market}: {len(mem)} signals, {len(rows):,} minutes; a bar close takes {1000 * sum(secs) / max(1, len(secs)):.0f} ms on average, {1000 * max(secs):.0f} ms at most")
    for d in deps:
        assert not d.error, (d.id, d.error)
    return [score(m, expected(market, m, a, b), got[m], b) for m in mem]


def meanrev(t0, t1):
    from desk import markets as mkts
    from desk.grains.runner import Runner
    from desk.meanrev.evalcore import start as engine
    from desk.grains.sessions import bucket, is_open, next_minute
    from replay_grains import Sim
    from replay_meanrev import _close
    a, b = pd.Timestamp(t0), pd.Timestamp(t1); out, E, M1 = [], engine("meanrev"), pd.Timedelta(minutes=1).to_pytimedelta()
    for g in json.loads((ROOT / "desk/optcombo/mr_signals.json").read_text())["groups"]:
        inst, sub = g["inst"], g["subs"][0]; mk = mkts.get(inst); sim = Sim(mk.tick); fills = []
        r = Runner(sub, g, sim, dict(enabled_at=a.isoformat()), mk.point_value, lambda r, f: fills.append(f)); r.enabled = r.on = True
        m1 = pd.read_parquet(ROOT / "data/meanrev_base" / f"{inst}.parquet"); ny = m1.t.dt.tz_convert(NY).dt.tz_localize(None); T = ny.to_numpy(); px = m1[["open", "high", "low", "close"]].to_numpy(float)
        i, z = int(ny.searchsorted(a)), int(ny.searchsorted(b)); got, was, w = [], None, 0.0
        for k in range(i, z):
            t = pd.Timestamp(T[k]).to_pydatetime(); o, h, l, c = px[k]
            if not is_open(inst, t):
                continue
            for n, p in enumerate((o, h, l, c) if h - o <= o - l else (o, l, h, c)):
                sim.px = float(p); r.on_price(sim.px, sim.px, t + pd.Timedelta(seconds=5 + 15 * n).to_pytimedelta())
            now = t + M1; nx = pd.Timestamp(T[k + 1]).to_pydatetime() if k + 1 < z else next_minute(inst, now)
            full = bucket(inst, t, r.tf) != bucket(inst, nx, r.tf)
            if full or (r.st["pos"] and k % 5 == 4):
                asof = max(now, _close(inst, t, r.tf)) if full else now; q = time.perf_counter()
                x = E.run(inst, m1.iloc[max(0, k + 1 - 180000):k + 1], asof, [(r.id, sub["y"], 1.0, 0, r.st["key"], full)])[r.id]; w += time.perf_counter() - q
                assert "error" not in x, x
                r.on_snapshot(x, asof, asof + pd.Timedelta(seconds=2).to_pytimedelta())
            st = r.st; pub = f"{st['started']}|{st['side']}" if st["pos"] else None
            if pub != was:
                if was and got: got[-1][1] = pd.Timestamp(t)
                if pub: got.append([pd.Timestamp(t), None, int(st["side"])])
                was = pub
        print(f"{g['id']}: {w:.0f} s in the evaluator, {len(fills)} fills, contracts {sorted({abs(f['qty']) for f in fills})}")
        out.append(score(g["id"], expected("ES" if inst == "MES" else "NQ", f"mean-reversion-{r.tf}m", a, b), got, b))
    return out


if __name__ == "__main__":
    A = sys.argv; part = tuple(int(x) for x in A[A.index("--part") + 1].split("/")) if "--part" in A else (0, 1)
    R = meanrev(A[2], A[3]) if A[1] == "MR" else cards(A[1], A[2], A[3], part)
    print("total: backtest %d, live %d, same entry %d, same exit %d" % tuple(sum(x) for x in zip(*R)))
