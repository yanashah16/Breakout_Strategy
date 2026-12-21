"""The whole Grains desk on a fake hub and a fake clock: warm-up from research data + "IBKR" history in another price
level, worker processes, market orders, resting stops, the fills file and the analysis. Compared with the backtest.

    python tests/test_grains_desk.py [SYM ...] [from YYYY-MM-DD] [to YYYY-MM-DD]        (pytest runs a short one)
Nothing touches the real state, data or hub.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk import markets as mkts  # noqa: E402
from desk.grains import desk as D  # noqa: E402
from desk.grains import series  # noqa: E402

NY = "America/New_York"
BASE = ROOT / "data" / "grains_base"
SHIFT = 12                                              # "IBKR's" month trades this many ticks above the research series


class Clock:
    t = pd.Timestamp("2026-01-01", tz="UTC")


class Hub:
    def __init__(self, syms, start):
        self.m1 = {}; self.t0 = start
        for s in syms:
            d = pd.read_parquet(BASE / f"{s}.parquet"); k = d.close_raw + SHIFT * mkts.get(s).tick - d.close
            self.m1[s] = pd.DataFrame(dict(t=d.t, open=d.open + k.iloc[-1], high=d.high + k.iloc[-1], low=d.low + k.iloc[-1], close=d.close + k.iloc[-1], volume=d.volume))
        self.orders, self.n, self.ids, self.last_error, self.stops_sent = {}, 0, {}, "", 0

    def _px(self, s):
        d = self.m1[s]; i = int(d.t.searchsorted(Clock.t.floor("min"), side="right")) - 1
        r = d.iloc[i]
        if r.t < Clock.t.floor("min"):
            return float(r.close)
        sec = Clock.t.second                            # inside the minute: open, then the extremes, then close
        path = (r.open, r.high, r.low, r.close) if r.high - r.open <= r.open - r.low else (r.open, r.low, r.high, r.close)
        return float(path[min(3, sec // 15)])

    def _rows(self, d):
        return [dict(time=t.isoformat(), open=o, high=h, low=l, close=c, volume=v) for t, o, h, l, c, v in d.itertuples(index=False)]

    def register(self): return True
    def subscribe_bars(self, *a, **k): return True
    def has_stop_orders(self): return True
    def _done(self, s): return self.m1[s].iloc[:int(self.m1[s].t.searchsorted(Clock.t.floor("min")))]

    def bars(self, s):
        return dict(bars=self._rows(self._done(s).tail(400 if not self.orders and Clock.t == self.t0 else 30)), current_price=self._px(s))

    def month_history(self, s, ex, size, dur, expiry, trading_class=None):
        d = self._done(s); d = d[d.t >= Clock.t - pd.Timedelta(days=int(dur.split()[0]))]; n = {"1 min": 1, "5 mins": 5, "30 mins": 30}[size]
        if n > 1:
            g = d.groupby(d.t.dt.floor(f"{n}min")); d = pd.DataFrame(dict(open=g.open.first(), high=g.high.max(), low=g.low.min(), close=g.close.last(), volume=g.volume.sum())).reset_index()
        return dict(bars=self._rows(d), expiry=expiry)

    def health(self): return True
    def qualify(self, c, attempts=1): return self.resolve(c)
    def resolve(self, c):
        return self.ids.setdefault((c["symbol"], c["expiry"]), 1000 + len(self.ids))

    def prices(self, contracts):
        front = {s: mkts.front_month(mkts.get(s), D.now_ny().date()) for s in self.m1}
        out = {}
        for c in contracts:
            p = self._px(c["symbol"]) + (0 if c["expiry"] == front[c["symbol"]] else 40 * mkts.get(c["symbol"]).tick)
            out[int(c["con_id"])] = dict(bid=p, ask=p, last=p)
        return out

    def order_key(self, r): return r
    def submit(self, key, c, side, q, exit_):
        t = mkts.get(c["symbol"]).tick; self.orders[key] = dict(status="FILLED", filled_qty=q, avg_fill_price=self._px(c["symbol"]) + (t if side == "BUY" else -t)); return {"accepted": 1}

    def stop_order(self, key, c, side, q, px):
        self.stops_sent += 1; self.orders[key] = dict(status="PLACED", stop=px, side=side, q=q, s=c["symbol"]); return {"accepted": 1}

    def modify_stop(self, key, stop_price): self.orders[key]["stop"] = stop_price; return {"accepted": 1}
    def cancel(self, key):
        if self.orders[key]["status"] == "PLACED":
            self.orders[key]["status"] = "CANCELLED"

    def ok(self, r): return bool(r)
    def _call(self, *a, **k): return dict(orders={k: 1 for k, o in self.orders.items() if o["status"] == "PLACED"}, ok=1)
    def order_status(self, key):
        o = self.orders[key]
        return o

    def work(self):                                     # resting stops trigger on the live price
        for o in self.orders.values():
            if o["status"] == "PLACED":
                p = self._px(o["s"]); t = mkts.get(o["s"]).tick
                if (p <= o["stop"]) if o["side"] == "SELL" else (p >= o["stop"]):
                    o.update(status="FILLED", filled_qty=o["q"], avg_fill_price=(min(p, o["stop"]) - t) if o["side"] == "SELL" else (max(p, o["stop"]) + t))


def go(syms, t0, t1, verbose=True):
    tmp = Path(tempfile.mkdtemp(prefix="grains_test_"))
    keep = (D.DIR, D.CONFIG, D.FILLS, D.VIX, D.Hub, D.utcnow, series.DATA, D.HubBroker.STOP_POLL, D.HubBroker.STOP_MODIFY)
    try:
        D.DIR = tmp / "state"; D.CONFIG = D.DIR / "config.json"; D.FILLS = D.DIR / "fills.jsonl"; D.VIX = tmp / "vix.csv"; series.DATA = tmp
        dep = json.loads(D.DEPLOYED.read_text(encoding="utf-8")); src = Path(dep["source"])
        shutil.copy(ROOT / "data/vix.csv" if (ROOT / "data/vix.csv").exists() else src.parent / "data/iv/VIX.csv", D.VIX)
        start, end = (pd.Timestamp(x).tz_localize(NY).tz_convert("UTC") for x in (t0, t1))
        Clock.t = start; hub = Hub(syms, start); D.utcnow = lambda: Clock.t; D.HubBroker.STOP_POLL = D.HubBroker.STOP_MODIFY = 0.0
        (tmp / "grains_base").mkdir()
        for s in syms:                                  # the stored research data ends 12 days before the start
            d = pd.read_parquet(BASE / f"{s}.parquet"); d[d.t < start - pd.Timedelta(days=12)].to_parquet(tmp / "grains_base" / f"{s}.parquet")
        real_now = pd.Timestamp.now
        D.Hub = lambda *a: hub
        G = D.GrainDesk(SimpleNamespace(s=SimpleNamespace(hub_url="", hub_api_key="", algo_id="t", account_id="DU0", dry_run=False)))
        G.TICK = 0
        for s in syms:
            m = mkts.get(s); b = series.GrainBook(s, m.exchange, G.front(s), m.tick); b.RETRY_WAIT = 0
            series.pd = SimpleNamespace(**{k: getattr(pd, k) for k in dir(pd) if not k.startswith("__")}); series.pd.Timestamp = type("T", (pd.Timestamp,), {"now": staticmethod(lambda tz=None: Clock.t)})
            b.DAYS = 430; ok = b.warmup(hub); series.pd = pd
            print(s, "warm-up", ok, b.problem, f"{len(b.hist) + len(b.df):,} rows"); assert ok
            W = b.window(); full = pd.read_parquet(BASE / f"{s}.parquet").set_index("t").open; x = (W.set_index("t").open - full).dropna()
            assert x.round(4).nunique() == 1, f"{s}: the joined series is not the research series moved by one constant: {x.round(4).value_counts().head(3).to_dict()}"
            G.books[s] = b
        G.LATE_MINUTES = 30                             # quiet minutes are missing in the research data
        assert pd.Timestamp.now is not None and real_now
        for g in G.groups:
            if g["inst"] in syms:
                G.set_enabled(g["id"], True)
        G.running = True; lat = 0
        while Clock.t < end:
            hub.work(); G.cycle(); w0 = time.time()
            while any(w.pending for w in G.workers.values()) and time.time() - w0 < 120:
                time.sleep(0.002)
            lat = max(lat, time.time() - w0)
            if any(w.results for w in G.workers.values()):
                G.cycle()
            Clock.t += pd.Timedelta(seconds=15)
            if not any(D.is_open(s, D.now_ny()) for s in syms):
                Clock.t = Clock.t.floor("min") + pd.Timedelta(minutes=1)
        G.save()
        A = G.analysis("all", 0); st = G.state(); json.dumps(A); json.dumps(st)
        lo, hi = pd.Timestamp(t0), pd.Timestamp(t1); out = dict(bt=0, live=0, same=0)
        trips = D.analysis.round_trips(G.fills)
        for sid, r in G.runners.items():
            if r.inst not in syms:
                continue
            T = pd.read_csv(src / "results/trades" / f"{sid}.csv", parse_dates=["entry", "exit"]); first = pd.Timedelta(minutes=r.tf)
            T = T[(T.entry >= lo + first) & (T.entry < hi - first)]; L = [t for t in trips if t["sub"] == sid]; used = set(); same = 0
            for e in T.itertuples():
                for i, t in enumerate(L):
                    gap = pd.Timestamp(t["entry"]) - e.entry
                    if i not in used and t["side"] == e.side and -pd.Timedelta(minutes=2) <= gap <= pd.Timedelta(minutes=r.tf + 2):
                        used.add(i); same += 1; break
            out["bt"] += len(T); out["live"] += len(L); out["same"] += same
            if verbose and (len(T) or len(L)):
                print(f"  {sid:30s} backtest {len(T):2d} (${T[T.exit < hi].usd.sum():7,.0f})  live {len(L):2d} (${sum(t['pnl'] for t in L):7,.0f})  matched {same}  holding {r.st['pos']:+d}  {r.st['note']}")
        held = sum(1 for r in G.runners.values() if r.st["pos"]); rest = sum(o["status"] == "PLACED" for o in hub.orders.values())
        out.update(held=held, resting=rest, stops_sent=hub.stops_sent, errors=[r.id for r in G.runners.values() if "error" in r.st["note"]], net=A["stats"]["net"],
                   file=len(D.analysis.read_fills(D.FILLS)), fills=len(G.fills), slowest=round(lat, 1))
        print(out)
        G2 = D.GrainDesk(G)                             # a restart finds the same positions
        assert {k: r.st["pos"] for k, r in G2.runners.items()} == {k: r.st["pos"] for k, r in G.runners.items()}
        G.running = False
        for w in G.workers.values():
            w.stop()
        return out
    finally:
        D.DIR, D.CONFIG, D.FILLS, D.VIX, D.Hub, D.utcnow, series.DATA, D.HubBroker.STOP_POLL, D.HubBroker.STOP_MODIFY = keep
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.skipif(not (BASE / "CC.parquet").exists(), reason="run tools/deploy_grains.py first")
def test_desk():
    o = go(["CC"], "2026-12-03 04:00", "2026-12-03 07:30")
    assert o["bt"] and not o["errors"] and o["resting"] == o["held"] and o["file"] == o["fills"] and o["same"] == o["bt"]



def test_add_to_a_trade_not_joined():
    """the backtest is long 4 (before the switch-on) and adds 2 at the next open: nothing is bought"""
    import datetime as dt
    from desk.grains.runner import Broker, Runner

    class B(Broker):
        def __init__(self): self.n = []
        def market(self, r, q, why): self.n.append(q); return q, 100.0
        def set_stop(self, *a): pass
        def stop_filled(self, r): return None
        def has_stop(self, r): return True
        def price(self, r): return 100.0
    t = dt.datetime(2026, 12, 21, 7, 15); g = dict(id="ZS_15m", inst="ZS", tf=15); book = dict(pos=4, side=1, key="2026-12-21T06:30|1", ep=99.5, dist=10, stop=89.5, started="2026-12-21T06:30", fresh=False, exits=[])
    for held, target, want in ((0, 6, []), (4, 6, [2]), (0, -3, [-3])):
        b = B(); r = Runner(dict(id="x"), g, b, dict(enabled_at="2026-12-21T07:06:52", pos=held, side=1 if held else 0, key=book["key"] if held else None, book_pos=held, avg=99.5 if held else None)); r.enabled = True
        r.on_snapshot(dict(book=book, held=None, entries=[], next=dict(target=target, stop=None, exits=[], key=None), replay=True), t, t + dt.timedelta(seconds=5))
        r.on_price(100.0, 100.0, t + dt.timedelta(seconds=8))
        assert b.n == want, (held, target, b.n)


def test_never_more_than_the_backtest():
    """a size above max_qty (entry or add) is cut to it, long and short; every deployed strategy has a limit"""
    import datetime as dt
    from desk.grains.runner import Broker, Runner

    class B(Broker):
        def market(self, r, q, why): return q, 100.0
        def set_stop(self, *a): pass
        def price(self, r): return 100.0
    t = dt.datetime(2026, 12, 21, 7, 15)
    for side in (1, -1):
        r = Runner(dict(id="x", max_qty=4), dict(id="ZS_15m", inst="ZS", tf=15), B(), {}); r._enter(side, 9, "k", 100.0 - 5 * side, [], "entry", t); assert r.st["pos"] == 4 * side
        r._go(6 * side, "add", t); assert r.st["pos"] == 4 * side
        r._go(0, "exit", t); assert r.st["pos"] == 0
    subs = [s for g in json.loads(D.DEPLOYED.read_text(encoding="utf-8"))["groups"] for s in g["subs"]]
    assert subs and all(s["max_qty"] >= 1 and s["qcap"] <= s["max_qty"] for s in subs)


if __name__ == "__main__":
    a = sys.argv[1:]; dates = [x for x in a if x[0].isdigit()] or ["2026-12-07 03:00", "2026-12-08 13:30"]
    go([x for x in a if not x[0].isdigit()] or ["SB"], *dates)
