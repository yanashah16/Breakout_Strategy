"""
StockPatternDesk: the 88 stock pattern strategies (flags + flat zones on AAPL CRM INTC MU NVDA PLTR SNDK TSLA, 1-15 minute
charts) next to the futures engine, in the same process, with the same hub, account and practice-mode settings.
Its own thread and lock.

Data: ONE 1-minute IBKR stream per stock (desk/stockpat/book.py). Every chart timeframe and filter is built from it.
Each cycle (tick_seconds):
  1. bars    stocks with something armed / open: every cycle (their live price watches stops and stop entries);
             the others once a minute, a few seconds after it ends. New completed minutes -> exits / entries in the
             current bar; chart-bar closes -> signals (the research code on the 1-minute window).
  2. orders  each strategy works its own order (regular hours only).
  3. checks  every few minutes: do IBKR's stock positions match the strategies' own shares?

Config: state/stockpat/config.json
  {"rows": {id: {"enabled": bool, "risk_usd": float|null}}, "default_risk_usd": float|null,
   "max_position_usd": float, "max_exposure_usd": float, "max_stock_pct": float}
  max_stock_pct: all the strategies of ONE stock together hold at most this % of max_exposure_usd (default 50)
  default_risk_usd / max_position_usd: empty or 0 = $10,000 (DEFAULT_USD). On top of every setting, one stock order
  is never more than 5,000 shares or $50,000 (desk/hub.py HARD_STOCK_SHARES / HARD_STOCK_USD).
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
import traceback
from typing import Dict, List, Optional

import pandas as pd

from desk import describe as D
from desk.bars import bucket, is_last_minute
from desk.logic import make as make_logic
from desk.logic.base import BarContext
from desk.stockpat import analysis
from desk.stockpat import catalog as cat
from desk.stockpat.book import NY, PACER, StockBook
from desk.stockpat.deploy import DIR, JOURNAL, StockDeployment, StockHub, StockMarket
from desk.stocks import hours
from desk.store import read_json, write_json

log = logging.getLogger("desk.stockpat")
CONFIG = DIR / "config.json"
DEFAULT_USD = 10_000.0        # empty "risk per trade" / "max $ per trade" = this (a value set on the page is kept)


def now_ny() -> dt.datetime:
    return pd.Timestamp.now(tz=NY).tz_localize(None).to_pydatetime()


class StockPatternDesk:
    PRICE_MAX_AGE = 20.0          # seconds: an older stream price is no price (stops / entries wait)

    def __init__(self, engine, legacy=None):
        self.engine = engine
        self.legacy = legacy                       # the old stock desk (closing out its last positions)
        s = engine.s
        self.s = s
        self.hub = StockHub(s.hub_url, s.hub_api_key, s.algo_id, s.account_id)
        self.lock = threading.RLock()
        self.cards, self.problems = cat.load()
        self.cfg = self._load_cfg()
        self.books: Dict[str, StockBook] = {}
        self._warming: set = set()
        self._failed: Dict[str, str] = {}
        self._book_state: Dict[str, StockBook] = {}   # warming books (progress for the page)
        self.deps: Dict[str, StockDeployment] = {}
        self.open_bucket: Dict[tuple, pd.Timestamp] = {}
        self.closed_bucket: Dict[tuple, pd.Timestamp] = {}
        self._shared: Dict[tuple, dict] = {}
        self._outside: Dict[tuple, int] = {}
        self._mismatch: Dict[tuple, int] = {}
        self._next_reconcile = 0.0
        self.running = False
        self.last_cycle_wall = 0.0
        self.clock = lambda: pd.Timestamp.now(tz="UTC")     # replaced by the desk simulation test
        self.perf = {"cycles": 0, "cycle_sum": 0.0, "cycle_max": 0.0, "closes": 0, "close_sum": 0.0, "close_max": 0.0}
        self.trades = analysis.Trades(JOURNAL)
        for cid, c in self.cards.items():
            self._build(c)

    # ================================================================== config
    def _load_cfg(self) -> dict:
        c = read_json(CONFIG) or {}
        rows = c.get("rows") or {}
        out = {"rows": {k: {"enabled": bool((rows.get(k) or {}).get("enabled")),
                            "risk_usd": (float(rows[k]["risk_usd"]) if (rows.get(k) or {}).get("risk_usd") else None)}
                        for k in self.cards},
               "default_risk_usd": float(c["default_risk_usd"]) if c.get("default_risk_usd") else DEFAULT_USD,
               "max_position_usd": float(c.get("max_position_usd") or 0) or DEFAULT_USD,
               "max_exposure_usd": float(c.get("max_exposure_usd") or 0),
               "max_stock_pct": float(c["max_stock_pct"]) if c.get("max_stock_pct") is not None else 50.0}
        write_json(CONFIG, out)
        return out

    def save_cfg(self):
        write_json(CONFIG, self.cfg)

    def _build(self, c: dict):
        row = self.cfg["rows"][c["id"]]
        dcfg = {"id": c["id"], "strategy": c["id"], "market": c["stock"], "qty": c["default_qty"],
                "enabled": row["enabled"], "risk_usd": row["risk_usd"]}
        d = StockDeployment(dcfg, c, make_logic(c), StockMarket(c["stock"]), self.hub, self.s)
        d.desk = self
        d.notify = self.engine.event
        d.others_held = (lambda dd=d: self._others_held(dd))
        self.deps[c["id"]] = d

    @property
    def account(self) -> str:
        return self.engine.s.account_id

    def room(self, notional: float, exclude=None) -> bool:
        cap = float(self.cfg.get("max_exposure_usd") or 0)
        if cap <= 0:
            return True
        return self.exposure(exclude) + notional <= cap

    def exposure(self, exclude=None, symbol: Optional[str] = None) -> float:
        """$ value of every stock position, counting trades whose entry order has not filled yet: many strategies
        can enter on the same candle close, and each must see the others' shares before they fill.
        exclude: one deployment left out (the one asking how much room is left for itself); symbol: one stock only."""
        tot = 0.0
        for d in self.deps.values():
            if d is exclude or (symbol is not None and d.market.symbol != symbol):
                continue
            want = d.target() if d.trade and d.trade.is_open else 0
            n = max(abs(d.held), abs(want))
            if n:
                b = self.books.get(d.market.symbol)
                m = d.meta or {}
                px = (b.current_price if b else None) or m.get("entry_fill") or m.get("trigger") or 0.0
                tot += n * float(px)
        return tot

    # ================================================================== controls (API)
    def set_enabled(self, did: str, on: bool, mode: str = "after_trade"):
        with self.lock:
            d = self.deps[did]
            if on and d.risk_usd <= 0:
                raise ValueError("Enter the risk per trade first (this row's Risk $ or the default at the top)")
            self.cfg["rows"][did]["enabled"] = bool(on)
            d.cfg["enabled"] = bool(on)
            self.save_cfg()
            if not on:
                d.plans = []
                if mode == "close_now":
                    d.close_now("shutdown")
                d.save()

    def set_many(self, ids: List[str], on: bool):
        """Switch several rows on / off (one stock, one family, everything). Off = let open trades finish."""
        with self.lock:
            bad = [i for i in ids if i not in self.deps]
            if bad:
                raise KeyError(bad[0])
            if on:
                miss = [i for i in ids if self.deps[i].risk_usd <= 0]
                if miss:
                    raise ValueError("Enter the risk per trade first (the default at the top, or the rows' Risk $)")
            for i in ids:
                self.cfg["rows"][i]["enabled"] = bool(on)
                self.deps[i].cfg["enabled"] = bool(on)
                if not on:
                    self.deps[i].plans = []
            self.save_cfg()
            self.engine.event(f"Stock Patterns: {len(ids)} strateg{'y' if len(ids) == 1 else 'ies'} switched "
                              f"{'on' if on else 'off'}")

    def set_risk(self, did: str, usd: Optional[float]):
        if did not in self.deps:
            raise KeyError(did)
        if usd is not None and not 10 <= float(usd) <= 100_000:
            raise ValueError("the risk per trade must be between $10 and $100,000")
        with self.lock:
            v = None if usd is None else float(usd)
            self.cfg["rows"][did]["risk_usd"] = v
            self.deps[did].cfg["risk_usd"] = v
            self.save_cfg()

    def set_limits(self, default_risk_usd=None, max_position_usd=None, max_exposure_usd=None, max_stock_pct=None):
        with self.lock:
            if default_risk_usd is not None:
                v = float(default_risk_usd)
                if v and not 10 <= v <= 100_000:
                    raise ValueError("the risk per trade must be between $10 and $100,000")
                self.cfg["default_risk_usd"] = v or DEFAULT_USD
            if max_position_usd is not None:
                if float(max_position_usd) < 0:
                    raise ValueError("the limit cannot be negative")
                self.cfg["max_position_usd"] = float(max_position_usd) or DEFAULT_USD   # never "no limit"
            if max_exposure_usd is not None:
                if float(max_exposure_usd) < 0:
                    raise ValueError("the limit cannot be negative (0 = no limit)")
                self.cfg["max_exposure_usd"] = float(max_exposure_usd)
            if max_stock_pct is not None:
                if not 0 <= float(max_stock_pct) <= 100:
                    raise ValueError("the share of one stock must be between 0 and 100 % (0 = no limit)")
                self.cfg["max_stock_pct"] = float(max_stock_pct)
            self.save_cfg()

    def close_trade(self, did: str):
        with self.lock:
            self.deps[did].close_now("manual")

    def close_all(self):
        with self.lock:
            for k in self.cfg["rows"]:
                self.cfg["rows"][k]["enabled"] = False
                self.deps[k].cfg["enabled"] = False
            self.save_cfg()
            for d in self.deps.values():
                d.close_now("manual")
            self.engine.event("Stock Patterns: everything switched off and every position is being closed", "warn")

    def resolve_attention(self, did: str, how: str):
        with self.lock:
            d = self.deps[did]
            if how == "closed_by_hand":
                d.trade = None
                d.meta = {}
                d.held = 0
                d.order = None
                d.pending_exits = []
                d.plans = []
                d.bstops.legs = {}
                d.pos_con_id = d.pos_expiry = d.pos_account = None
            d.attention = ""
            d.save()
            b = self.books.get(d.market.symbol)
            cids = {int(x) for x in (d.pos_con_id, b.con_id if b else None) if x}
            for k in [k for k in list(self._mismatch) + list(self._outside) if k[1] in cids]:
                self._mismatch.pop(k, None)
                self._outside.pop(k, None)       # the next check takes IBKR's position as the new baseline

    # ================================================================== loop
    def start(self):
        self.running = True
        threading.Thread(target=self._run, name="stockpat", daemon=True).start()

    def stop(self):
        self.running = False
        with self.lock:
            for b in self.books.values():
                b.close()

    def _run(self):
        while self.running:
            t0 = time.monotonic()
            try:
                with self.lock:
                    self.cycle()
            except Exception:  # noqa: BLE001
                log.error("stock patterns cycle failed:\n" + traceback.format_exc())
            self.last_cycle_wall = time.time()
            took = time.monotonic() - t0
            pf = self.perf
            pf["cycles"] += 1
            pf["cycle_sum"] += took
            pf["cycle_max"] = max(pf["cycle_max"], took)
            if took > 30:
                log.warning(f"stock patterns cycle took {took:.0f} s")
            time.sleep(max(0.3, self.s.tick_seconds - took))

    def active(self) -> List[StockDeployment]:
        return [d for d in self.deps.values()
                if d.enabled or d.trade or d.held or d.order or d.bstops.legs]

    def _linked(self) -> bool:
        hs = self.engine.hub_state
        return bool(hs.get("ok")) and bool(hs.get("ibkr", True))

    def cycle(self):
        if not self._linked():
            for d in self.deps.values():
                d.signal_px = d.trade_px = None
            return
        self.hub.account_id = self.account
        act = self.active()
        syms = sorted({d.market.symbol for d in act})
        for sym in syms:
            self._book(sym)
        now = self.clock()
        now_et = now.tz_convert(NY).tz_localize(None).to_pydatetime()
        in_rth = hours.minutes_open(now_et)
        if hours.minutes_open(now_et, before=1, after=2):
            for sym in syms:
                book = self.books.get(sym)
                if book is None or not book.ready:
                    continue
                deps = [d for d in act if d.market.symbol == sym]
                hot = any(d.plans or d.trade or d.held or d.order for d in deps)
                if not (hot or book.due(now_et)):
                    continue
                try:
                    rows = book.poll(self.hub, now)
                except Exception:  # noqa: BLE001
                    log.error(f"[{sym}] bar update failed:\n" + traceback.format_exc())
                    continue
                for row in rows:
                    self._minute(sym, book, row, deps)
                fresh = book.current_price if time.monotonic() - book.price_at <= self.PRICE_MAX_AGE else None
                px = fresh if in_rth else None              # rules act in regular hours only
                for d in deps:
                    d.signal_px = d.trade_px = px
                    if px is not None:
                        self._guard(d, d.on_price, px, now, (book.con_id, None))
        else:
            for d in act:
                d.signal_px = d.trade_px = None
        # orders: regular hours (+1 minute, so an exit decided at the 15:59 close is still sent at once)
        if hours.minutes_open(now_et, after=1):
            for d in act:
                self._guard(d, d.sync)
        if time.monotonic() >= self._next_reconcile:
            self._reconcile()

    def _guard(self, d: StockDeployment, fn, *a):
        try:
            fn(*a)
        except Exception as exc:  # noqa: BLE001
            d.error = f"{type(exc).__name__}: {exc}"
            log.error(f"[{d.id}] {fn.__name__} failed:\n" + traceback.format_exc())

    # ------------------------------------------------------------------ data
    def _book(self, sym: str):
        if sym in self.books or sym in self._warming:
            return
        days = max(60, min(200, int(getattr(self.s, "stock_history_days", 100) or 100)))
        book = StockBook(sym, days=days, min_days=int(days * 0.85))
        self._warming.add(sym)
        self._book_state[sym] = book

        def warm():
            ok = False
            try:
                spec = {"symbol": book.contract()["symbol"], "sec_type": "STK", "exchange": "SMART", "currency": "USD"}
                book.con_id = self.hub.qualify(spec) or self.hub.resolve(spec)
                if not book.con_id:
                    book.error = self.hub.last_error or "contract not found"
                else:
                    ok = book.warmup(self.hub, PACER, now=self.clock())
                    if ok:
                        self.hub.subscribe_bars(sym, "SMART", sec_type="STK")
            except Exception:  # noqa: BLE001
                log.error(f"[{sym}] warm-up failed:\n" + traceback.format_exc())
                book.error = book.error or "warm-up failed (see the log)"
            if ok:
                with self.lock:
                    self.books[sym] = book
                    self._failed.pop(sym, None)
                    last = book.df.t.iloc[-1]
                    for tf in {d.logic.timeframe for d in self.deps.values() if d.market.symbol == sym}:
                        self.open_bucket[(sym, tf)] = bucket(last, tf)
                self.engine.event(f"Stock Patterns: {sym} 1-minute data ready")
            else:
                self._failed[sym] = book.error or "not ready"
                log.warning(f"[{sym}] not ready ({book.error}) - trying again in a minute")
                time.sleep(60)
            self._warming.discard(sym)
        threading.Thread(target=warm, name=f"warm-stk-{sym}", daemon=True).start()

    def _minute(self, sym: str, book: StockBook, row, deps: List[StockDeployment]):
        tfs = sorted({d.logic.timeframe for d in deps})
        for tf in tfs:                     # a bar whose last minute never printed closes when the next bar starts
            ob = self.open_bucket.get((sym, tf))
            b = bucket(row.t, tf)
            if ob is not None and b > ob and self.closed_bucket.get((sym, tf)) != ob:
                self._bar_close(sym, book, tf, ob, upto=b, deps=deps)
        contract = (book.con_id, None)
        for d in deps:
            self._guard(d, d.on_minute, row, contract)
        for tf in tfs:
            b = bucket(row.t, tf)
            self.open_bucket[(sym, tf)] = b
            if is_last_minute(row.t, tf):
                self._bar_close(sym, book, tf, b, upto=row.t + pd.Timedelta(minutes=1), deps=deps)

    def _bar_close(self, sym, book, tf, bar_open, upto, deps):
        self.closed_bucket[(sym, tf)] = bar_open
        mine = [d for d in deps if d.logic.timeframe == tf]
        if not mine:
            return
        m1 = book.window(upto)
        if m1.empty:
            return
        key = (sym, upto)
        if key not in self._shared:
            self._shared = {k: v for k, v in self._shared.items() if k[0] != sym}
            self._shared[key] = {}
        ctx = BarContext(symbol=sym, m1=m1, now_et=now_ny(), shared=self._shared[key])
        close = float(m1.close.iloc[-1])
        t0 = time.monotonic()
        for d in mine:
            self._guard(d, d.on_bar_close, bar_open, close, ctx, (book.con_id, None))
        took = time.monotonic() - t0
        pf = self.perf
        pf["closes"] += 1
        pf["close_sum"] += took
        pf["close_max"] = max(pf["close_max"], took)
        if took > 5:
            log.warning(f"[{sym}] {tf}-minute bar close took {took:.1f}s for {len(mine)} strategies")

    # ------------------------------------------------------------------ broker check
    def _legacy_held(self, sym: str) -> int:
        """Shares the old stock copies (box / flag 10m, closing out) still hold in this stock."""
        lg = self.legacy
        if lg is None:
            return 0
        try:
            return sum(int(b.held or 0) for b in lg.bots.values() if b.sym == sym)
        except Exception:  # noqa: BLE001
            return 0

    def _others_held(self, d: StockDeployment) -> int:
        if not d.pos_con_id:
            return 0
        cid, acct = int(d.pos_con_id), d.trade_account
        n = sum(o.held for o in self.deps.values()
                if o is not d and o.pos_con_id and int(o.pos_con_id) == cid and o.trade_account == acct)
        return n + self._legacy_held(d.market.symbol)

    def _reconcile(self):
        self._next_reconcile = time.monotonic() + 60 * self.s.reconcile_minutes
        if self.s.dry_run:
            return
        by_key: Dict[tuple, List[StockDeployment]] = {}
        for d in self.deps.values():
            if d.pos_con_id and (d.held or d.trade):
                by_key.setdefault((d.trade_account, int(d.pos_con_id)), []).append(d)
        for key, deps in by_key.items():
            account, cid = key
            for d in deps:
                if d.bstops.on and d.bstops.legs:
                    self._guard(d, d.bstops.poll, True)
            if any(d.order or d.bstops.busy for d in deps):
                self._next_reconcile = time.monotonic() + 15
                continue
            sym = deps[0].market.symbol
            pos = self.hub.positions(deps[0].market.broker_symbol, account=account)
            if pos is None:
                continue
            broker = 0
            for p in pos:
                if int(p.get("con_id") or 0) == cid:
                    a = [x for x in p.get("accounts") or [] if x.get("account") == account]
                    broker = int(round(float(a[0]["qty"]))) if a else int(round(float(p.get("total_qty") or p.get("qty") or 0)))
            ours = sum(d.held for d in deps)
            rest = broker - self._legacy_held(sym)
            before = self._outside.get(key)
            out = rest - ours
            if before is None or out == before:
                if before is None and out:
                    self.engine.event(f"Stock Patterns: {sym}: account {account} also holds {out:+d} share(s) these "
                                      f"strategies did not buy - left alone")
                self._outside[key] = out
                self._mismatch.pop(key, None)
                continue
            self._mismatch[key] = self._mismatch.get(key, 0) + 1
            if self._mismatch[key] < 2:
                self._next_reconcile = time.monotonic() + 30
                continue
            names = ", ".join(f"{d.name} {d.held:+d}" for d in deps)
            msg = (f"IBKR shows {broker:+d} {sym} in {account}, the stock pattern strategies' own shares add up to "
                   f"{ours:+d} ({names}; other shares seen before: {before:+d}). Orders for {sym} are paused until you check it.")
            for d in deps:
                if not d.attention:
                    d.attention = msg
                    d.save()
            self.engine.event(msg, "warn")

    # ================================================================== views
    def _book_pnl(self) -> tuple:
        """(closed trades, open trades, sub -> realised today, sub -> [realised in all, closed trades])"""
        closed = [t for t in self.trades.closed() if t["dry"] == bool(self.s.dry_run)]
        opened = [t for t in (analysis.open_row(d) for d in self.deps.values()) if t]
        tot: Dict[str, list] = {}
        for t in closed + opened:
            x = tot.setdefault(t["sub"], [0.0, 0]); x[0] += t["pnl"]; x[1] += bool(t["exit"])
        return closed, opened, analysis.realised_on(now_ny().date().isoformat(), closed, opened), tot

    def analysis(self, scope: str, days: int) -> dict:
        with self.lock:
            closed, opened, _, _ = self._book_pnl()
            return analysis.report(closed, opened, self.cards, {k: d.name for k, d in self.deps.items()}, scope, days, now_ny())

    def _row(self, d: StockDeployment, book: tuple) -> dict:
        c = d.card
        b = self.books.get(d.market.symbol)
        st = D.status(d, bool(b and b.ready))
        if d.enabled and d.risk_usd <= 0:
            st = {"tone": "warn", "text": "Enter the risk per trade"}
        if b and b.delayed and d.enabled and not (d.trade or d.held):
            st = {"tone": "warn", "text": "Data delayed - no new trades"}
        st["text"] = st["text"].replace("contracts", "shares").replace("contract", "share")
        bt = c.get("backtest") or {}
        return {"id": d.id, "name": d.name, "stock": c["stock"], "family": c["family"], "tf": c["timeframe"],
                "direction": c["direction"], "engine": c["engine"], "enabled": d.enabled,
                "risk_usd": self.cfg["rows"][d.id]["risk_usd"], "risk_eff": d.risk_usd, "status": st,
                "has_trade": bool(d.trade or d.held), "attention": d.attention,
                "pl": next((t["open"] for t in book[1] if t["sub"] == d.id), None), "today": round(book[2].get(d.id, 0.0), 2),
                "real": round(book[3].get(d.id, (0.0, 0))[0], 2), "closed": book[3].get(d.id, (0.0, 0))[1],
                "bt": {k: bt.get(k) for k in ("trades", "per_year", "win_pct", "pf", "net_usd", "dd_usd", "net_dd",
                                              "years_positive")}}

    def _position(self, d: StockDeployment) -> Optional[dict]:
        r = D.live_row(d)
        if r is None:
            return None
        for k in ("state", "next"):
            r[k] = (r.get(k) or "").replace("contracts", "shares").replace("contract", "share")
        r["stock"] = d.market.symbol
        r["tf"] = d.card["timeframe"]
        r["error"] = d.error
        m = d.meta or {}
        r["risk_usd"] = round(d.trade.risk * abs(d.held), 2) if d.trade and d.trade.risk > 0 and d.held else None
        r["reverse"] = bool(m.get("reverse"))
        r["value"] = round(abs(d.held) * float(d.trade_px or m.get("entry_fill") or 0), 2)
        return r

    def snapshot(self) -> dict:
        with self.lock:
            book = self._book_pnl()
            rows = [self._row(d, book) for d in self.deps.values()]
            pos = [p for p in (self._position(d) for d in self.deps.values()) if p]
            armed = [a for a in (D.armed_row(d) for d in self.deps.values()) if a]
            for a in armed:                          # the logic's leg ratio is no share count: shares come at the entry
                for p in a["plans"]:
                    p.pop("qty", None)
                a["stock"] = a.pop("market")
            books = {}
            want = sorted({d.market.symbol for d in self.active()} | {d.market.symbol for d in self.deps.values() if d.enabled})
            for s in sorted({c["stock"] for c in self.cards.values()}):
                b = self.books.get(s) or self._book_state.get(s)
                books[s] = {"ready": bool(b and b.ready), "needed": s in want,
                            "price": b.current_price if b else None,
                            "candles": len(b.df) if b is not None else 0,
                            "from": (b.df.t.iloc[0].tz_convert(NY).strftime("%Y-%m-%d") if b is not None and len(b.df) else None),
                            "last": (b.df.t.iloc[-1].tz_convert(NY).strftime("%a %H:%M") if b is not None and len(b.df) else None),
                            "error": (b.error if b else "") or self._failed.get(s, ""),
                            "progress": b.progress if b and not b.ready else "", "calls": b.calls if b else 0}
            legacy = []
            if self.legacy is not None:
                try:
                    legacy = [p for p in self.legacy.snapshot()["positions"] if p.get("held") or p.get("side") or p.get("attention")]
                except Exception:  # noqa: BLE001
                    legacy = []
            mins = max(1e-9, (time.time() - self.hub.stats_since) / 60)
            api = {k: {"count": v[0], "per_min": round(v[0] / mins, 2), "avg_ms": round(1000 * v[1] / max(1, v[0]), 1),
                       "max_ms": round(1000 * v[2], 1), "failed": v[3]} for k, v in sorted(self.hub.stats.items())}
            perf = {"cycle_ms_avg": round(self.perf["cycle_sum"] * 1000 / max(1, self.perf["cycles"]), 1),
                    "cycle_ms_max": round(self.perf["cycle_max"] * 1000, 1), "cycles": self.perf["cycles"],
                    "bar_close_ms_avg": round(self.perf["close_sum"] * 1000 / max(1, self.perf["closes"]), 1),
                    "bar_close_ms_max": round(self.perf["close_max"] * 1000, 1), "bar_closes": self.perf["closes"]}
            return {"rows": rows, "positions": pos, "armed": armed, "books": books, "legacy": legacy,
                    "api": api, "api_minutes": round(mins, 1), "perf": perf,
                    "settings": {k: self.cfg[k] for k in ("default_risk_usd", "max_position_usd", "max_exposure_usd",
                                                              "max_stock_pct")},
                    "exposure": round(self.exposure(), 2), "account": self.account, "dry_run": self.s.dry_run,
                    "problems": self.problems, "today": round(sum(book[2].values()), 2),
                    "real": round(sum(v[0] for v in book[3].values()), 2), "closed": sum(v[1] for v in book[3].values())}

    def about(self, did: str) -> dict:
        c = self.cards[did]
        return {"id": did, "name": self.deps[did].name, **cat.describe(c), "backtest": c.get("backtest"),
                "origin": c.get("origin")}

    def history(self, limit: int = 500) -> list:
        """closed trades, newest first (missing fill prices repaired, New York times)"""
        return self.trades.closed()[::-1][:limit]
