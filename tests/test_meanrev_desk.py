"""The whole Mean Reversion desk on a fake hub and a fake clock (see tests/test_grains_desk.py): warm-up from the stored data +
"IBKR" history in another price level, the worker process, orders, stops, fills, analysis; and how often the hub is asked.

    python tests/test_meanrev_desk.py [SYM ...] [from] [to]            (pytest runs a short one)
Nothing touches the real state, data or hub."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_grains_desk as TG  # noqa: E402
from desk import hub as H  # noqa: E402
from desk import markets as mkts  # noqa: E402
from desk.grains import desk as D  # noqa: E402
from desk.grains import series  # noqa: E402
from desk.meanrev import desk as M  # noqa: E402
from desk.meanrev import series as MS  # noqa: E402

BASE, NY, Clock = ROOT / "data" / "meanrev_base", TG.NY, TG.Clock


class Hub(TG.Hub):
    """prices under the traded name (MES) and the name whose bars the desk asks for (ES)"""

    def __init__(self, syms, start):
        self.m1, self.t0, self.asked = {}, start, Counter()
        for s in syms:
            d = pd.read_parquet(BASE / f"{s}.parquet"); d = d[d.t >= start - pd.Timedelta(days=125)].reset_index(drop=True); k = float((d.close_raw - d.close).iloc[-1]) + TG.SHIFT * mkts.get(s).tick
            self.m1[s] = self.m1[mkts.get(s).signal_symbol] = pd.DataFrame(dict(t=d.t, **{c: d[c] + k for c in ("open", "high", "low", "close")}, volume=d.volume))
        self.orders, self.n, self.ids, self.last_error, self.stops_sent = {}, 0, {}, "", 0

    def subscribe_bars(self, s, *a, **k): self.asked["stream", s] += 1; return True
    def bars(self, s): self.asked["bars", s] += 1; return super().bars(s)
    def history(self, *a, **k): return None
    def month_history(self, s, ex, size, dur, expiry, trading_class=None): self.asked["history", s] += 1; return super().month_history(s, ex, size, dur, expiry)


def go(syms, t0, t1):
    tmp = Path(tempfile.mkdtemp(prefix="meanrev_test_")); keep = (M.DIR, D.Hub, D.utcnow, series.DATA, D.HubBroker.STOP_POLL, D.HubBroker.STOP_MODIFY); G = None
    try:
        M.DIR = tmp / "state"; series.DATA = tmp; start, end = (pd.Timestamp(x).tz_localize(NY).tz_convert("UTC") for x in (t0, t1))
        Clock.t = start; hub = Hub(syms, start); D.utcnow = lambda: Clock.t; D.Hub = lambda *a: hub; D.HubBroker.STOP_POLL = D.HubBroker.STOP_MODIFY = 0.0
        (tmp / "meanrev_base").mkdir()
        for s in syms:                                  # the stored data ends 12 days before the start
            d = pd.read_parquet(BASE / f"{s}.parquet"); d[d.t < start - pd.Timedelta(days=12)].to_parquet(tmp / "meanrev_base" / f"{s}.parquet")
        G = M.MeanRevDesk(SimpleNamespace(s=SimpleNamespace(hub_url="", hub_api_key="", algo_id="t", account_id="DU0", dry_run=False))); G.TICK = 0; G.LATE_MINUTES = 30
        assert not any(r.on for r in G.runners.values())                                # everything starts switched off
        for s in syms:
            b = G._new_book(s); b.RETRY_WAIT = 0
            series.pd = SimpleNamespace(**{k: getattr(pd, k) for k in dir(pd) if not k.startswith("__")}); series.pd.Timestamp = type("T", (pd.Timestamp,), {"now": staticmethod(lambda tz=None: Clock.t)}); MS.pd = series.pd
            ok = b.warmup(hub); series.pd = MS.pd = pd; print(s, "warm-up", ok, b.problem, f"{len(b.hist) + len(b.df):,} rows", dict(hub.asked)); assert ok, b.problem
            x = (b.window().set_index("t").open - pd.read_parquet(BASE / f"{s}.parquet").set_index("t").open).dropna()
            assert x.round(4).nunique() == 1, x.round(4).value_counts().head(3).to_dict()
            G.books[s] = b
        warm = Counter(hub.asked); hub.asked.clear()
        for g in G.groups:
            if g["inst"] in syms:
                G.set_enabled(g["id"], True)
        G.running = True; lat = 0
        while Clock.t < end:
            hub.work(); G.cycle(); w0 = time.time()
            while any(w.pending for w in G.workers.values()) and time.time() - w0 < 60:
                time.sleep(0.002)
            lat = max(lat, time.time() - w0)
            if any(w.results for w in G.workers.values()):
                G.cycle()
            Clock.t += pd.Timedelta(seconds=15)
        G.save(); A = G.analysis("all", 0); json.dumps(A); json.dumps(G.state()); lo, hi = pd.Timestamp(t0), pd.Timestamp(t1); out = dict(bt=0, live=0, same=0); trips = D.analysis.round_trips(G.fills)
        for sid, r in G.runners.items():
            if r.inst not in syms:
                continue
            T = pd.read_csv(BASE / "trades" / f"{sid}.csv", parse_dates=["entry", "exit"]); T = T[(T.entry >= lo + pd.Timedelta(minutes=r.tf)) & (T.entry < hi - pd.Timedelta(minutes=2))]; L = [t for t in trips if t["sub"] == sid]
            same = sum(any(t["side"] == e.side and abs(pd.Timestamp(t["entry"]) - e.entry) <= pd.Timedelta(minutes=2) for t in L) for e in T.itertuples())
            out["bt"] += len(T); out["live"] += len(L); out["same"] += same
            if len(T) or len(L):
                print(f"  {sid:22s} backtest {len(T)} (${T[T.exit < hi].usd.sum():7,.0f})  live {len(L)} (${sum(t['pnl'] for t in L):7,.0f})  matched {same}  holding {r.st['pos']:+d} {r.st['note']}")
        held = sum(1 for r in G.runners.values() if r.st["pos"]); rest = sum(o["status"] == "PLACED" for o in hub.orders.values())
        need = sum(1 for r in G.runners.values() if r.st["pos"] and r.st["stop"] is not None)
        out.update(held=held, need=need, resting=rest, errors=[(r.id, r.st["note"]) for r in G.runners.values() if "error" in r.st["note"]], net=A["stats"]["net"], fills=len(G.fills), slowest=round(lat, 1),
                   minutes=int((end - start) / pd.Timedelta(minutes=1)), warm=dict(warm), asked=dict(hub.asked))
        print(out)
        G2 = M.MeanRevDesk(G)                            # a restart finds the same positions
        assert {k: r.st["pos"] for k, r in G2.runners.items()} == {k: r.st["pos"] for k, r in G.runners.items()}
        return out
    finally:
        if G is not None:
            G.running = False
            for w in G.workers.values():
                w.stop()
        M.DIR, D.Hub, D.utcnow, series.DATA, D.HubBroker.STOP_POLL, D.HubBroker.STOP_MODIFY = keep
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.skipif(not (BASE / "MES.parquet").exists(), reason="run tools/deploy_meanrev.py first")
def test_desk():
    o = go(["MNQ"], "2026-09-24 02:40", "2026-09-24 06:10")
    assert o["bt"] and o["same"] == o["bt"] == o["live"] and not o["errors"] and o["resting"] == o["need"]
    assert not o["asked"].get(("history", "NQ")) and set(k[1] for k in o["asked"]) == {"NQ"}        # no history after the warm-up; three strategies, one stream


def test_deployed():
    d = json.loads(M.DEPLOYED.read_text(encoding="utf-8")); subs = [s for g in d["groups"] for s in g["subs"]]
    assert len(subs) == 28 == len({s["id"] for s in subs}) and all(1 <= s["max_qty"] <= 3 for s in subs) and len({g["inst"] for g in d["groups"]}) == len(d["groups"]) == 13


def test_one_request_per_instrument(monkeypatch):
    """five desks that need ES: one answer per minute from the hub's stream, one history request to IBKR"""
    calls = Counter(); now = pd.Timestamp.now(tz="UTC").floor("min")

    def call(self, method, path, *a, **k):
        calls[path.split("?")[0]] += 1; time.sleep(0.05)
        return dict(bars=[dict(time=(now - pd.Timedelta(minutes=1)).isoformat(), open=1, high=1, low=1, close=1, volume=1)], current_price=1.0, expiry="202703")
    monkeypatch.setattr(H.Hub, "_call", call); hubs = [H.SharedHub("http://x", "", f"a{i}", "DU0") for i in range(5)]
    T = [threading.Thread(target=h.month_history, args=("ES", "CME", "1 min", "5 D", "202703")) for h in hubs]; [t.start() for t in T]; [t.join() for t in T]
    n = sum(calls.values()); assert n == 1, calls
    for h in hubs:
        h.bars("ES")
    assert sum(calls.values()) - n <= 2, calls           # 2: when the wall clock passes a minute in between


def test_last_day_of_the_month(monkeypatch, tmp_path):
    """a position is closed on the last day its contract month may be held, not before, and the engine is told of positions"""
    import datetime as dt
    monkeypatch.setattr(M, "DIR", tmp_path); monkeypatch.setattr(D, "Hub", lambda *a: SimpleNamespace(last_error=""))
    e = SimpleNamespace(s=SimpleNamespace(hub_url="", hub_api_key="", algo_id="t", account_id="DU0", dry_run=False), siblings=[]); G = M.MeanRevDesk(e, workers=False); assert e.siblings == [G]
    r = next(r for r in G.runners.values() if r.inst == "MES"); r.st.update(pos=2, side=1, expiry="202703"); G.books["MES"] = object(); sent = []
    monkeypatch.setattr(G, "_guard", lambda r, f, *a: sent.append((r.id, *a[:2])))
    last = mkts.last_hold_day(mkts.get("MES"), 2027, 3)
    for d, n in ((last - dt.timedelta(days=1), 0), (last, 1), (last, 1)):          # tried again only after 5 minutes
        monkeypatch.setattr(D, "now_ny", lambda d=d: dt.datetime.combine(d, dt.time(10, 0))); G._last_day(); assert len(sent) == n
    assert sent[0][1] == 0 and G.roll_symbols() == {"MES"}


if __name__ == "__main__":
    a = sys.argv[1:]; dates = [x for x in a if x[0].isdigit()]
    go([x for x in a if not x[0].isdigit()], *dates)
