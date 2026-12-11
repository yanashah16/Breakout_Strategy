"""
Stock Patterns desk simulation: the real StockPatternDesk loop (book warm-up through the hub, the 1-minute stream,
bar closes, stop entries on the live price, exits, orders in practice mode, the journal) on real 1-minute candles,
with a simulated clock and a fake hub. Then every entry is compared with the research backtest of the same days.

    python tests/sim_stockpat_desk.py NVDA 2026-10-01 2026-10-30
    python tests/sim_stockpat_desk.py TSLA 2026-10-19 2026-10-30

The fake hub serves the research's regular-hours candles (nq_wae_backtest/data/<SYM>_1min.parquet): history before
the start (paged like IBKR), then a live stream: each minute's price is shown 3 times (open, first extreme, second
extreme - the order the research assumes inside a minute), the minute itself once it is complete.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp())

import desk.deployment as DEP  # noqa: E402
import desk.stockpat.book as BK  # noqa: E402
import desk.stockpat.deploy as SD  # noqa: E402
import desk.stockpat.desk as SPD  # noqa: E402

DEP.STATE = TMP
SD.DIR = TMP
SD.JOURNAL = TMP / "journal.jsonl"
SPD.DIR, SPD.CONFIG, SPD.JOURNAL = TMP, TMP / "config.json", SD.JOURNAL
BK.DATA = TMP


class NoWait:
    def wait(self):
        pass


SPD.PACER = NoWait()
NY = "America/New_York"


class S:
    hub_url = "http://127.0.0.1:1"; hub_api_key = ""; algo_id = "sim"; account_id = "DU0SIM"; dry_run = True
    tick_seconds = 2; reconcile_minutes = 5; entry_wait_seconds = 60; entry_max_age_minutes = 3
    entry_max_chase_r = 0.5; broker_stops = False


class Engine:
    s = S()
    hub_state = {"ok": True, "ibkr": True}

    def event(self, t, level="info"):
        print(f"  [event] {t}")


class FakeHub:
    def __init__(self, df):
        self.df = df
        self.clock = None
        self.last_error = ""
        self.account_id = "DU0SIM"

    def order_key(self, ref, account=None):
        return f"sim_{account or self.account_id}_{ref}"

    def qualify(self, spec):
        return 1

    resolve = qualify

    def subscribe_bars(self, *a, **k):
        return True

    def history_page(self, sym, exchange, bar_size, duration, end=None, sec_type="STK", use_rth=True):
        d = self.df[self.df.t < self.clock()]
        if end:
            d = d[d.t < pd.Timestamp(pd.to_datetime(end, format="%Y%m%d-%H:%M:%S"), tz="UTC")]
        days = sorted(set(d.t.dt.tz_convert(NY).dt.date))[-10:]
        d = d[d.t.dt.tz_convert(NY).dt.date.isin(days)]
        return {"end": end, "bars": rows(d)}

    def bars(self, sym):
        now = self.clock()
        day = now.tz_convert(NY).date()
        d = self.df[(self.df.t.dt.tz_convert(NY).dt.date == day) & (self.df.t <= now - pd.Timedelta(minutes=1))]
        cur = self.df[(self.df.t <= now) & (self.df.t > now - pd.Timedelta(minutes=1))]
        px = None
        if len(cur):
            r = cur.iloc[-1]
            sec = now.second
            up_first = (r.high - r.open) <= (r.open - r.low)
            px = r.open if sec < 20 else ((r.high if up_first else r.low) if sec < 40 else (r.low if up_first else r.high))
        elif len(d):
            px = d.close.iloc[-1]
        return {"current_price": float(px) if px is not None else None, "bars": rows(d)}


def rows(d):
    return [{"time": t.isoformat(), "open": o, "high": h, "low": l, "close": c, "volume": v}
            for t, o, h, l, c, v in d[["t", "open", "high", "low", "close", "volume"]].itertuples(index=False)]


def main():
    sym, a, b = sys.argv[1].upper(), sys.argv[2], sys.argv[3]
    start, end = pd.Timestamp(a, tz=NY).tz_convert("UTC"), pd.Timestamp(b, tz=NY).tz_convert("UTC") + pd.Timedelta(days=1)
    import box_backtest as B
    B.BIG = ROOT.parent / "nq_wae_backtest" / "data"
    df = B.load_big(sym, False)
    df = df[(df.t >= start - pd.Timedelta(days=130)) & (df.t < end)].reset_index(drop=True)
    eng = Engine()
    desk = SPD.StockPatternDesk(eng)
    hub = FakeHub(df)
    desk.hub = hub
    clock = {"t": start - pd.Timedelta(hours=1)}
    desk.clock = hub.clock = lambda: clock["t"]
    ids = [k for k, d in desk.deps.items() if d.market.symbol == sym]
    desk.set_limits(default_risk_usd=1000)
    desk.set_many(ids, True)
    for d in desk.deps.values():
        d.hub = hub
        d.now = desk.clock
    desk.cycle()                                   # starts the warm-up thread
    while sym not in desk.books:
        time.sleep(0.2)
        if sym in desk._failed:
            raise SystemExit(f"warm-up failed: {desk._failed[sym]}")
    print(f"{sym}: {len(ids)} strategies, book {len(desk.books[sym].df):,} candles from "
          f"{desk.books[sym].df.t.iloc[0].tz_convert(NY):%Y-%m-%d}")
    minutes = df[df.t >= start].t
    t0 = time.time()
    for k, m in enumerate(minutes):
        for sec in (5, 25, 45):
            clock["t"] = m + pd.Timedelta(seconds=sec)
            desk.cycle()
        if k % 390 == 389:
            print(f"  {m.tz_convert(NY):%Y-%m-%d} done, {time.time() - t0:.0f}s, open trades: "
                  f"{sum(1 for d in desk.deps.values() if d.trade)}", flush=True)
    clock["t"] = minutes.iloc[-1] + pd.Timedelta(minutes=1, seconds=5)
    desk.cycle()
    J = [json.loads(x) for x in SD.JOURNAL.read_text().splitlines()] if SD.JOURNAL.exists() else []
    print(f"\n{len(J)} closed trades in the journal, {sum(1 for d in desk.deps.values() if d.trade)} still open, "
          f"P&L ${sum(j['pnl'] for j in J):,.0f}")
    errs = {d.id: d.error for d in desk.deps.values() if d.error}
    if errs:
        print("ERRORS:", errs)
    # ---- the research's entries in the same days (full history before, entries from `start`)
    sys.argv = [sys.argv[0]]
    import tests.replay_stockpat as RP
    from desk import logic as L
    from desk.bars import bucket
    from desk.logic.patterns import adapter as A
    tot = hit = 0
    for i in ids:
        c = desk.cards[i]
        lg = L.make(c)
        if c["engine"] == "patterns":
            mk = A.LiveMarket(sym, df, lg.anchor_cfg)
            lg.cfg["backtest"] = {"start": str(start.tz_convert(NY).date())}
            ref = {(pd.Timestamp(x["bar"]).value, x["side"]) for x in RP.ref_patterns(lg, mk, start).values()}
            got = {(bucket(pd.Timestamp(j["opened"]), c["timeframe"]).value, 1 if j["side"] == "Long" else -1)
                   for j in J if j["strategy"] == i}
            d = desk.deps[i]
            if d.trade:
                got.add((bucket(pd.Timestamp(d.meta["opened"]), c["timeframe"]).value, d.trade.side))
        else:
            r, _ = RP.ref_flatzone(lg, df, start)
            ref = {(k[0], k[1]) for k, x in r.items() if not x["rev"]}
            got = {(pd.Timestamp(j["opened"]).floor("min").value, 1 if j["side"] == "Long" else -1)
                   for j in J if j["strategy"] == i and not j["reverse"]}
            d = desk.deps[i]
            if d.trade and not d.trade.is_rev:
                got.add((pd.Timestamp(d.meta["opened"]).floor("min").value, d.trade.side))
        both = len(ref & got)
        tot += len(ref | got)
        hit += both
        print(f"  {i:34s} research {len(ref):3d}  desk {len(got):3d}  same {both:3d}"
              + ("" if ref == got else "   <-- differs"))
    print(f"\nentries: {hit} of {tot} identical" + ("  DESK SIM OK" if hit == tot else ""))
    return 0 if hit == tot and not errs else 1


if __name__ == "__main__":
    sys.exit(main())
