"""
The futures signals the SPX Options page trades on. Nothing here ever sends an order.

  * SignalDeployment   one strategy card (Strategies page) run on paper: the futures desk's own Deployment in practice mode, on
                       the ES / NQ bars and prices the engine reads anyway (engine.guests). It is independent of the rows on the
                       Strategies page: they may be on, off or have other quantities.
  * SignalMeanRev      the two mean reversion strategies of the options backtest (mr_signals.json, their settings of that test):
                       the Mean Reversion desk in practice mode with its own state folder, on the price data of that page.
  * SignalBook         one place to ask: .get(member) -> {"id", "side", "opened"} of its open futures trade, or None.

A signal runs only while a switched-on strategy of the page uses it or an open option trade depends on it.
"""
from __future__ import annotations

import copy
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Optional

import pandas as pd

from desk import logic as L
from desk import markets as mkts
from desk.bars import is_last_minute
from desk.deployment import Deployment, now_iso
from desk.logic.base import BarContext
from desk.meanrev.desk import MeanRevDesk
from desk.settings import ROOT
from desk.store import append_jsonl, read_json, write_json

log = logging.getLogger("desk.optcombo")
DIR = ROOT / "state" / "optcombo"
MR_FILE = Path(__file__).resolve().parent / "mr_signals.json"
MINUTE = pd.Timedelta(minutes=1)


def practice(settings):
    """a copy of the desk's settings that can never send an order"""
    s = copy.copy(settings)
    s.dry_run = True
    return s


class _NoHub:
    """what a practice-mode deployment asks of the hub: a name for its paper order"""
    @staticmethod
    def order_key(ref: str, account=None) -> str:
        return ref


class SignalDeployment(Deployment):
    """A card on paper. .pub = its open trade as the options see it (a new dict per trade, never changed afterwards)."""
    book = None                                         # the SignalBook
    _checked = False                                    # the minutes missed before this start were looked at

    def restore(self):
        self.path = DIR / "signals" / f"{self.card['id']}.json"
        self.pub: Optional[dict] = None
        super().restore()
        self._publish()

    @property
    def risk_usd(self) -> float:
        return 0.0                                      # the size of a paper trade means nothing

    def _publish(self):
        t, m = self.trade, self.meta
        if t is None or not t.is_open or m.get("entry_fill") is None:
            self.pub = None
        elif self.pub is None or self.pub["id"] != m.get("trade_id"):
            self.pub = {"id": m.get("trade_id"), "side": int(t.side), "opened": m.get("opened")}

    def save(self):
        self._publish()
        super().save()

    def drop(self):
        """nobody needs this signal any more: forget its paper trade"""
        self.plans, self.trade, self.meta, self.order, self.held, self.pending_exits = [], None, {}, None, 0, []
        self.pos_con_id = self.pos_expiry = self.pos_account = None
        self.save()

    def on_minute(self, row, contract: tuple):
        if not self._checked:
            self._checked = True
            if self.trade is not None and self.trade.is_open and self.book is not None:
                self._catch_up(row.t)
        super().on_minute(row, contract)
        if self.book is not None:
            self.book.seen[self.market.symbol] = row.t.isoformat()

    def _catch_up(self, upto: pd.Timestamp):
        """The desk was off with this trade open: run the missed minutes through its exit rules (a futures position would have
        been stopped by its order at IBKR; a paper trade has none)."""
        sym = self.market.symbol
        bars, last = self.book.engine.books.get(sym), self.book.seen_before.get(sym)
        start = max((pd.Timestamp(x) for x in (last, self.meta.get("opened")) if x), default=None)
        if bars is None or start is None or upto - start <= 2 * MINUTE:
            return
        miss = bars.window(upto)
        miss = miss[miss.t > start]
        if miss.empty:
            return
        log.info(f"[{self.id}] {len(miss)} minutes were missed with a trade open: checking its exits on them")
        for r in miss.itertuples(index=False):
            self._exits(self.trade.on_minute(r.open, r.high, r.low, r.close, r.t.isoformat(), self.rules))
            if self.trade.is_open and is_last_minute(r.t, self.logic.timeframe):
                bar = r.t + MINUTE - pd.Timedelta(minutes=self.logic.timeframe)
                kw = {}
                if hasattr(self.logic, "trade_bar_args"):
                    ctx = BarContext(symbol=sym, m1=bars.window(r.t + MINUTE), now_et=self.now().tz_convert("America/New_York")
                                     .tz_localize(None).to_pydatetime(), shared={})
                    kw = self.logic.trade_bar_args(self.trade, self.logic.bar_values(ctx))
                self._exits(self.trade.on_bar_close(r.close, self._bar_flat(bar), self.rules, (r.t + MINUTE).isoformat(), **kw))
            if not self.trade.is_open:
                break
        self.sync()

    def _journal_close(self):
        m, t = self.meta, self.trade
        px = [e.get("fill") for e in m.get("exits") or [] if e.get("fill") is not None]
        append_jsonl(DIR / "signals.jsonl", {"member": self.card["id"], "id": m.get("trade_id"), "side": t.side, "opened": m.get("opened"),
                                             "closed": now_iso(), "entry": m.get("entry_fill"), "exit": px[-1] if px else None})


class SignalMeanRev(MeanRevDesk):
    KEY, SUFFIX, TITLE, LOG = "x", "_optsignals", "SPX Options signals", "desk.optcombo"

    @staticmethod
    def files() -> tuple:
        d = DIR / "meanrev"
        return d, d / "config.json", d / "fills.jsonl", MR_FILE

    page = staticmethod(lambda: None)                   # -> the desk of the Mean Reversion page
    WAIT = 300.0                                        # seconds the page gets to load a market it needs too

    def _new_book(self, sym: str):
        b = super()._new_book(sym)
        b.path = b.path.with_name(f"optsignals_bars_{sym}.parquet")      # (the Mean Reversion page writes its own copy)
        load, until = b.warmup, time.monotonic() + self.WAIT

        def warmup(hub):
            while self.running and time.monotonic() < until and (p := self.page()) is not None and p.running and sym in p.warming:
                time.sleep(1)
            return self._same_data(sym, b) or load(hub)
        b.warmup = warmup
        return b

    def _same_data(self, sym: str, b) -> bool:
        """b gets exactly the price data the Mean Reversion page trades on; from then on both add the minutes of the same live
        stream. False = the page does not have this market loaded (none of its strategies is on): b loads it from the same sources."""
        p = self.page()
        if p is None or not p.lock.acquire(timeout=5):
            return False
        try:
            o = p.books.get(sym)
            if o is None or not o.ready:
                return False
            for k in ("hist", "df"):
                setattr(b, k, getattr(o, k).copy())
            for k in ("expiry", "exact_from", "current_price", "last_live", "series_month", "series_cand", "info"):
                setattr(b, k, getattr(o, k))
            b.adjust, b.gap, b.known, b.problem, b.ready, b.twin = list(o.adjust), list(o.gap), [], "", True, o
            return True
        finally:
            p.lock.release()

    def _heal(self):
        """the page loaded a market (again) after us: change over to its data, at a moment when both have seen the same minutes"""
        super()._heal()
        p = self.page()
        with self.lock:
            for s, b in list(self.books.items()):
                o = p.books.get(s) if p is not None else None
                if o is None or getattr(b, "twin", None) is o or not o.ready or not len(o.df) or not len(b.df) or o.df.t.iloc[-1] != b.df.t.iloc[-1]:
                    continue
                n = super()._new_book(s); n.path = b.path; n.last_fetch_minute = b.last_fetch_minute
                if self._same_data(s, n) and n.df.t.iloc[-1] == b.df.t.iloc[-1]:
                    self.books[s] = n
                    self._seen_book[s] = n
                    for k in [k for k in self._sent if k[1] == s]:
                        del self._sent[k]

    def pub(self, member: str) -> Optional[dict]:
        st = self.runners[member].st
        pos, side, t = int(st["pos"]), int(st["side"]), st["started"]
        return {"id": f"{t}|{side}", "side": side, "opened": t} if pos and side and t else None

    def drop(self, member: str):
        with self.lock:
            r = self.runners[member]
            if r.st["pos"]:
                r._booked(-int(r.st["pos"]), None, "signal not needed any more", pd.Timestamp.now(tz="America/New_York").tz_localize(None).to_pydatetime())
                self.save()


class SignalBook:
    def __init__(self, engine, members, workers: bool = True):
        self.engine = engine
        self._run = False
        self.members = sorted(set(members))
        self.cards: Dict[str, SignalDeployment] = {}
        self.missing: list = []
        self.names: Dict[str, str] = {}
        self.seen: Dict[str, str] = read_json(DIR / "last_minutes.json") or {}      # market -> last minute the paper trades have seen
        self.seen_before = dict(self.seen)                                          # ... when the desk was stopped
        self._seen_at, self._written = 0.0, dict(self.seen)
        s = practice(engine.s)
        self.settings = s
        mr = {g["id"]: g for g in json.loads(MR_FILE.read_text(encoding="utf-8"))["groups"]}
        for m in self.members:
            if m in mr:
                self.names[m] = mr[m]["name"]
                continue
            card = engine.cards.get(m)
            if card is None:
                self.missing.append(m)
                continue
            self.names[m] = card["name"]
            cfg = {"id": f"signal_{m}", "strategy": m, "market": card["signal"], "qty": list(card.get("default_qty") or [0, 1]), "enabled": False}
            d = SignalDeployment(cfg, card, L.make(card), mkts.get(card["signal"]), _NoHub(), s)
            d.book = self
            d.price_of = lambda cid: engine.px.get(int(cid)) if cid else None
            self.cards[m] = d
            engine.guests[d.id] = d
        self.mr = SignalMeanRev(SimpleNamespace(s=s, rolls=getattr(engine, "rolls", None), siblings=getattr(engine, "siblings", [])),
                                workers) if any(m in mr for m in self.members) else None
        if self.mr:
            self.mr.page = lambda: next((x for x in getattr(engine, "siblings", []) if isinstance(x, MeanRevDesk) and x is not self.mr), None)

    # ------------------------------------------------------------------ what the options desk asks
    def get(self, member: str) -> Optional[dict]:
        d = self.cards.get(member)
        if d is not None:
            return d.pub
        return self.mr.pub(member) if self.mr and member in self.mr.runners else None

    def want(self, needed: set):
        """switch exactly these signals on"""
        for m, d in self.cards.items():
            on = m in needed
            if on == d.enabled and (on or d.trade is None):
                continue
            if self.engine.lock.acquire(timeout=0.2):               # the engine is busy at a bar close: next second
                try:
                    d.cfg["enabled"] = on
                    if not on:
                        d.drop()
                finally:
                    self.engine.lock.release()
        for m, r in (self.mr.runners.items() if self.mr else ()):
            on = m in needed
            if on and self._run and not self.mr.running:           # (its threads and price feeds only when they are needed)
                self.mr.start()
            if on != r.on:
                self.mr.set_enabled(m, on)
            if not on and r.st["pos"]:
                self.mr.drop(m)

    def tick(self):
        """remember up to which minute the paper trades were watched (see SignalDeployment._catch_up)"""
        if time.monotonic() - self._seen_at < 20:
            return
        self._seen_at = time.monotonic()
        if self.seen != self._written:
            self._written = dict(self.seen)
            write_json(DIR / "last_minutes.json", self._written)

    def problem(self, member: str) -> str:
        """why this signal cannot come right now ('' = it is watched)"""
        d = self.cards.get(member)
        if d is None:
            if self.mr and member in self.mr.runners:
                inst = self.mr.runners[member].inst
                p = self.mr.late.get(inst) or self.mr.problems.get(inst)
                return p or ("" if inst in self.mr.books else "loading price data")
            return "this strategy is not in the catalog any more"
        if d.error:
            return d.error
        b = self.engine.books.get(d.market.symbol)
        return "" if b is not None and b.ready else f"loading {d.market.symbol} price data"

    def start(self):
        self._run = True

    def stop(self):
        self._run = False
        if self.mr and self.mr.running:
            self.mr.stop()
