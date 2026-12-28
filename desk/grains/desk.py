"""
GrainDesk: the combined strategies of FINAL_STRATEGIES (desk/grains/deployed.json, written by tools/deploy_grains.py) on
the Grains page, next to the futures engine: same process, hub, account and practice-mode setting, but its own thread,
lock and hub algo id ("<algo_id>_grains"), so its orders and positions never mix with the Strategies page.

A combined strategy (one market + timeframe) is one switch. Every sub-strategy in it keeps its own position, stop,
targets and fills (runner.py), so the P&L of each can be followed (analysis.py). At IBKR they add up to one net position.

Each cycle (2 s): prices and new minutes -> runners' on_price; chart bars that closed -> evaluation jobs for the worker
processes (worker.py / evalcore.py: the research engines themselves) -> their answers -> runners' on_snapshot.

Config: state/grains/config.json {"groups": {id: {enabled, risk_usd}}, "subs": {id: {off}}}
State:  state/grains/runners.json, stops.json;  every fill ever: fills.jsonl
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import threading
import time
import traceback
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import requests

from desk import markets as mkts
from desk.engine import Engine
from desk.grains import analysis
from desk.grains.runner import Broker, Runner
from desk.grains.series import GrainBook
from desk.grains.sessions import is_open, last_boundary
from desk.grains.worker import Worker
from desk.hub import SharedHub as Hub
from desk.settings import DATA, ROOT
from desk.store import read_json, write_json

log = logging.getLogger("desk.grains")
NY = "America/New_York"
DIR = ROOT / "state" / "grains"
CONFIG, FILLS = DIR / "config.json", DIR / "fills.jsonl"
DEPLOYED = Path(__file__).resolve().parent / "deployed.json"
VIX = DATA / "vix.csv"
VIX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
MINUTE = dt.timedelta(minutes=1)


def utcnow() -> pd.Timestamp:                       # the desk's only clock (tests replace it)
    return pd.Timestamp.now(tz="UTC")


def now_ny() -> dt.datetime:
    return utcnow().tz_convert(NY).tz_localize(None).to_pydatetime()


class HubBroker(Broker):
    """Market orders and resting IBKR stops through the Trading Hub. A position keeps the contract month it was opened in;
    stops are moved from the signal series to that month by the live difference of the two (desk.basis)."""
    FILL_WAIT = 30.0
    STOP_RETRY, STOP_MODIFY, STOP_POLL = 60.0, 30.0, 4.0

    def __init__(self, desk: "GrainDesk"):
        self.d = desk
        self.n = 0
        self._no_stop: Dict[str, float] = {}           # sub -> when a stop was refused last
        self._active, self._active_at = None, -1e9

    def _key(self, r: Runner, what: str) -> str:
        self.n += 1
        return self.d.hub.order_key(f"{self.d.KEY}_{r.id}_{what}_{int(time.time())}_{self.n}")

    def price(self, r: Runner) -> Optional[float]:
        return self.d.price(r.inst)

    def has_stop(self, r: Runner) -> bool:
        s = self.d.stops.get(r.id)
        return bool(s and s.get("key"))

    # ------------------------------------------------------------------ market orders
    def market(self, r: Runner, qty: int, why: str):
        st = r.st; exp = st["expiry"] if st["pos"] else self.d.front(r.inst)
        if self.d.s.dry_run:
            px = self.d.real_price(r.inst, exp)
            if px is None:
                return None
            st["expiry"] = exp
            return qty, px
        c = self.d.contract(r.inst, exp)
        if not c:
            log.error(f"[{r.id}] no {r.inst} contract {exp} - order not sent")
            return None
        exit_ = bool(st["pos"]) and (st["pos"] > 0) != (qty > 0)
        if exit_ and not self._pull_stop(r):
            return None                                  # the stop is filling right now: it is the exit
        st["expiry"] = exp
        key = self._key(r, "mkt")
        res = self.d.hub.submit(key, c, "BUY" if qty > 0 else "SELL", abs(qty), exit_)
        if not res or res.get("rejected") or res.get("_status"):
            log.error(f"[{r.id}] order rejected: {res}")
            self.d.event(f"{r.id}: order {qty:+d} {r.inst} rejected - {str((res or {}).get('errors') or res)[:160]}", "warn")
            if not st["pos"]:
                st["expiry"] = None
            return None
        t0 = time.monotonic()
        while time.monotonic() - t0 < self.FILL_WAIT:
            o = self.d.hub.order_status(key) or {}
            if str(o.get("status", "")).upper() in ("FILLED", "CANCELLED", "REJECTED", "INACTIVE") or int(o.get("filled_qty") or 0) >= abs(qty):
                break
            time.sleep(0.25)
        else:
            log.warning(f"[{r.id}] {why}: {qty:+d} not filled in {self.FILL_WAIT:.0f}s - cancelling")
            self.d.hub.cancel(key)
            time.sleep(1.0)
            o = self.d.hub.order_status(key) or {}
        n = int(o.get("filled_qty") or 0)
        if not n:
            if not st["pos"]:
                st["expiry"] = None
            return None
        return (n if qty > 0 else -n), float(o.get("avg_fill_price") or 0) or self.d.real_price(r.inst, exp)

    # ------------------------------------------------------------------ the resting stop
    def _pull_stop(self, r: Runner) -> bool:
        """take the resting stop away before an exit order (else both could fill); False = it has just filled itself"""
        s = self.d.stops.get(r.id)
        if not s or not s.get("key"):
            return True
        self.d.hub.cancel(s["key"])
        for _ in range(40):                              # IBKR confirms a cancel after 1 to 5 seconds
            q = str((self.d.hub.order_status(s["key"]) or {}).get("status", "")).upper()
            if q == "FILLED":
                s["polled"] = 0.0                        # stop_filled() books it on the next cycle
                return False
            if q in ("CANCELLED", "REJECTED", "INACTIVE"):
                self.d.stops[r.id] = None
                return True
            time.sleep(0.25)
        log.warning(f"[{r.id}] the stop order is not confirmed cancelled - the exit order waits")
        return False

    def set_stop(self, r: Runner, qty: int, level: Optional[float]):
        s = self.d.stops.get(r.id)
        if not qty or level is None:
            if s and s.get("key"):
                self.d.hub.cancel(s["key"])
            self.d.stops[r.id] = None
            return
        if self.d.s.dry_run:
            return                                       # practice: the desk watches the stop level itself
        tick = mkts.get(r.inst).tick; x = (level + self.d.basis(r.inst, r.st["expiry"])) / tick
        px = round((math.floor(x + 1e-6) if qty < 0 else math.ceil(x - 1e-6)) * tick, 6)       # rounded away from the market
        now = time.monotonic()
        if s and s.get("key") and s["qty"] == qty:
            if abs(s["px"] - px) > 1e-9 and now - s.get("moved", 0.0) >= self.STOP_MODIFY:
                res = self.d.hub.modify_stop(s["key"], stop_price=px)
                if res and not res.get("rejected") and not res.get("_status"):
                    s.update(px=px, moved=now)
            return
        if now - self._no_stop.get(r.id, -1e9) < self.STOP_RETRY:
            return
        if s and s.get("key") and not self._pull_stop(r):
            return
        c = self.d.contract(r.inst, r.st["expiry"])
        if not c or not self.d.hub.has_stop_orders():
            self._no_stop[r.id] = now
            return
        key = self._key(r, "stp")
        res = self.d.hub.stop_order(key, c, "BUY" if qty > 0 else "SELL", abs(qty), px)
        if res and not res.get("rejected") and not res.get("_status"):
            self.d.stops[r.id] = dict(key=key, qty=qty, px=px, moved=now, polled=now)
        else:
            self._no_stop[r.id] = now; self.d.stops[r.id] = None
            log.error(f"[{r.id}] stop order not placed (the desk watches the stop itself): {res}")

    def _working(self) -> set:
        """keys of the orders the hub has working: one call for all stops, at most every STOP_POLL seconds"""
        now = time.monotonic()
        if now - self._active_at >= self.STOP_POLL:
            self._active_at = now
            res = self.d.hub._call("GET", "/orders/active", timeout=10)
            self._active = set(res.get("orders") or {}) if self.d.hub.ok(res) else None
        return self._active

    def stop_filled(self, r: Runner):
        s = self.d.stops.get(r.id)
        if not s or not s.get("key") or time.monotonic() - s.get("polled", 0.0) < self.STOP_POLL:
            return None
        s["polled"] = time.monotonic()
        work = self._working()
        if work is None or s["key"] in work:             # hub not answering, or still working: nothing to ask
            return None
        o = self.d.hub.order_status(s["key"]) or {}; q = str(o.get("status", "")).upper()
        s["lost"] = s.get("lost", 0) + 1 if q == "NOT_FOUND" else 0
        if s["lost"] >= 5:
            self.d.stops[r.id] = None
            self.d.event(f"{r.id}: the hub does not know its stop order any more - check the working orders in TWS", "warn")
            return None
        if q == "FILLED":
            self.d.stops[r.id] = None
            n = int(o.get("filled_qty") or abs(s["qty"]))
            return (n if s["qty"] > 0 else -n), float(o.get("avg_fill_price") or s["px"])
        if q in ("CANCELLED", "REJECTED", "INACTIVE"):     # e.g. IBKR's limit of 15 working orders per side
            self._no_stop[r.id] = time.monotonic(); self.d.stops[r.id] = None
            log.warning(f"[{r.id}] the stop order is {q} at IBKR - the desk watches the stop itself")
        return None


class GrainDesk:
    # what another desk built on this one changes (desk/meanrev/desk.py)
    KEY, SUFFIX, TITLE, LOG = "g", "_grains", "Grains", "desk.grains"
    MINUTELY = ("grains",)            # engines that manage an open trade every minute, not only at the bar close
    WORDS = None                                       # the panel's titles (None: "combined strategies")
    USES_VIX = True

    @staticmethod
    def files() -> tuple:             # state folder, config, fills, deployment list
        return DIR, CONFIG, FILLS, DEPLOYED

    TICK = 2.0
    GRACE = 8.0                       # seconds after a bar's end to wait for its last minute
    SERIES_CONFIRM, SERIES_CONFIRM_BACK = Engine.SERIES_CONFIRM, Engine.SERIES_CONFIRM_BACK
    _series = Engine._series                                       # the futures desk's contract-month logic

    def __init__(self, engine, workers: bool = True):
        self.s = s = engine.s
        self.hub = Hub(s.hub_url, s.hub_api_key, f"{s.algo_id}{self.SUFFIX}", s.account_id)
        self.lock = threading.RLock()
        self.dir, self.config, self.fills_file, deployed = self.files()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.groups: List[dict] = json.loads(deployed.read_text(encoding="utf-8"))["groups"]
        self.cfg = read_json(self.config, {})
        self.cfg = dict(groups=self.cfg.get("groups") or {}, subs=self.cfg.get("subs") or {})
        self.books: Dict[str, GrainBook] = {}
        self.warming: List[str] = []
        self.problems: Dict[str, str] = {}
        self.stops: Dict[str, Optional[dict]] = {k: v and dict(v, moved=0.0, polled=0.0) for k, v in read_json(self.dir / "stops.json", {}).items()}
        self.fills = analysis.read_fills(self.fills_file)
        self.broker = HubBroker(self)
        st = read_json(self.dir / "runners.json", {})
        self.runners: Dict[str, Runner] = {}
        self.group_of: Dict[str, dict] = {}
        for g in self.groups:
            for x in g["subs"]:
                self.runners[x["id"]] = Runner(x, g, self.broker, st.get(x["id"], {}), mkts.get(g["inst"]).point_value, self._on_fill)
                self.group_of[x["id"]] = g
        self.orphans = [k for k, v in st.items() if k not in self.runners and v.get("pos")]
        self.px: Dict[int, float] = {}                               # con_id -> live price
        self.contracts: Dict[str, tuple] = {}; self._month_tried: Dict[tuple, float] = {}
        self.month_ids: Dict[str, int] = read_json(self.dir / "contracts.json", {})       # "ZS 202703" -> con_id: looked up at IBKR once, ever
        self._retry: Dict[str, tuple] = {}                           # market -> (failed warm-ups, not before)
        self.deps: dict = {}; self._shared: dict = {}
        self.vix_ok, self.vix_date = True, None
        self._slow_at = -1e9
        self.late: Dict[str, str] = {}                               # market -> why its prices are not live (no new trades)
        self.use_workers = workers
        self.workers: Dict[str, Worker] = {}
        self._sent: Dict[tuple, object] = {}                         # (engine, market) -> which worker / series it has
        self._warmed: set = set()                                    # (engine, market) compiled in this run
        self._asked: Dict[str, dt.datetime] = {}                     # sub -> asof of its last evaluation job
        self._bounds: Dict[tuple, tuple] = {}
        self.eval_secs: Dict[str, float] = {}
        self.running, self.last_cycle, self._last_save = False, None, ""
        self.events: List[dict] = []
        self._apply()
        if hasattr(engine, "siblings"):
            engine.siblings.append(self)                             # its broker check counts what this desk holds

    def held_on(self, con_id: int, account: Optional[str] = None) -> int:
        """contracts this desk holds on con_id: IBKR shows one net position for every page together"""
        if self.s.dry_run or (account and str(account) != str(self.hub.account_id)):
            return 0
        return sum(int(r.st["pos"]) for r in self.runners.values()
                   if r.st["pos"] and int(self.month_ids.get(f"{r.inst} {r.st['expiry']}") or 0) == int(con_id))

    def roll_symbols(self) -> set:
        """markets whose contract month comes from the engine's daily volume rule"""
        return set()

    # ------------------------------------------------------------------ config
    def _apply(self):
        """switches + VIX check -> which runners may open trades"""
        for sid, r in self.runners.items():
            on = bool(self.cfg["groups"].get(self.group_of[sid]["id"], {}).get("enabled")) and not self.cfg["subs"].get(sid, {}).get("off")
            r.on = on
            r.enabled = on and (self.vix_ok or not self._uses_vix(r)) and not self.late.get(r.inst)

    @staticmethod
    def _uses_vix(r: Runner) -> bool:
        return any(k.startswith("xf_vix") and v is not None for k, v in (r.sub["y"].get("pattern_settings") or {}).items())

    def risk(self, sid: str) -> float:
        g = self.group_of[sid]
        return float(self.cfg["groups"].get(g["id"], {}).get("risk_usd") or g.get("risk_usd") or 1000.0)

    def save(self):
        blob = dict(runners={k: r.st for k, r in self.runners.items()}, stops=self.stops)
        text = json.dumps(blob, sort_keys=True, default=str)
        if text != self._last_save:
            write_json(self.dir / "runners.json", blob["runners"]); write_json(self.dir / "stops.json", self.stops)
            self._last_save = text

    def event(self, text: str, level: str = "info"):
        self.events = (self.events + [dict(t=now_ny().isoformat(timespec="seconds"), text=text, level=level)])[-100:]
        getattr(logging.getLogger(self.LOG), "warning" if level != "info" else "info")(text)

    def _on_fill(self, r: Runner, f: dict):
        rec = dict(f, sub=r.id, group=r.group["id"], inst=r.inst)
        self.fills.append(rec)
        with open(self.fills_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        self.event(f"{r.id}: {f['qty']:+d} {r.inst} @ {f['px']} ({f['why']}), holding {f['pos']:+d}" + (f", P&L ${f['real']:,.0f}" if f["real"] else ""))

    # ------------------------------------------------------------------ prices and contract months
    def front(self, sym: str) -> str:
        return mkts.front_month(mkts.get(sym), now_ny().date())

    def _month_id(self, sym: str, expiry: str) -> Optional[int]:
        key = f"{sym} {expiry}"
        if key in self.month_ids:
            return self.month_ids[key]
        if time.monotonic() - self._month_tried.get(key, -1e9) < 600:
            return None
        self._month_tried[key] = time.monotonic()
        cid = self.hub.qualify(mkts.get(sym).contract(expiry), attempts=2)
        if cid:
            self.month_ids[key] = int(cid); write_json(self.dir / "contracts.json", self.month_ids)
        else:
            log.warning(f"[{sym}] {mkts.label(sym, expiry)}: contract not found ({self.hub.last_error})")
        return cid

    def contract(self, sym: str, expiry: Optional[str]) -> Optional[dict]:
        expiry = expiry or self.front(sym); cid = self._month_id(sym, expiry)
        return mkts.get(sym).contract(expiry, cid) if cid else None

    def _quote(self, sym: str, expiry: Optional[str]) -> Optional[float]:
        cid = self._month_id(sym, expiry) if expiry else None
        return self.px.get(int(cid)) if cid else None

    def basis(self, sym: str, expiry: Optional[str]) -> float:
        """contract month - signal series (0 while they are the same month)"""
        b = self.books.get(sym); sm = b.series_month if b else None; expiry = expiry or self.front(sym)
        if sm is None or sm == expiry:
            return 0.0
        a, c = self._quote(sym, expiry), self._quote(sym, sm); m = mkts.get(sym)
        if a and c:
            x = m.round_tick(a - c)
            b.basis = {**getattr(b, "basis", {}), expiry: 0.0 if abs(x) <= 2 * m.tick + 1e-9 else x}
        return getattr(b, "basis", {}).get(expiry, 0.0)

    def price(self, sym: str) -> Optional[float]:
        """live price on the signal series"""
        q = self._quote(sym, self.front(sym))
        if q:
            return q - self.basis(sym, self.front(sym))
        b = self.books.get(sym)
        return b.current_price if b else None

    def real_price(self, sym: str, expiry: Optional[str]) -> Optional[float]:
        q = self._quote(sym, expiry or self.front(sym)); p = None if q else self.price(sym)
        return q or (p + self.basis(sym, expiry) if p else None)

    def _quotes(self, syms):
        want = []
        for s in syms:
            m = mkts.get(s); months = {self.front(s)}
            b = self.books[s]; q, c = self._quote(s, self.front(s)), b.current_price
            if q and c and abs(q - c) <= 4 * m.tick and b.series_month in (None, self.front(s)):
                b.series_month = self.front(s)                     # the bar stream is on the traded month: one quote is enough
            elif q and c:
                months |= set(mkts.expiries(m, now_ny().date(), 2))
            months |= {r.st["expiry"] for r in self.runners.values() if r.inst == s and r.st["pos"] and r.st["expiry"]}
            want += [c for c in (self.contract(s, e) for e in months) if c]
        got = {}
        for cid, d in self.hub.prices(want).items():
            bid, ask, last = (d.get(k) for k in ("bid", "ask", "last"))
            mid = (bid + ask) / 2 if bid and ask and bid > 0 and ask > 0 else None
            p = last if last and last > 0 and (mid is None or bid <= last <= ask) else mid
            if p:
                got[int(cid)] = float(p)
        self.px = got

    # ------------------------------------------------------------------ VIX (public Cboe file, once per 6 hours)
    def _vix_loop(self):
        while self.running:
            try:
                res = requests.get(VIX_URL, timeout=30)
                if res.status_code == 200 and res.text.startswith("DATE,") and res.text.count("\n") > 5000:
                    tmp = VIX.with_suffix(".tmp"); tmp.write_text(res.text, encoding="utf-8"); tmp.replace(VIX)
                else:
                    log.warning(f"VIX file not updated: HTTP {res.status_code}")
            except Exception as exc:  # noqa: BLE001
                log.warning(f"VIX file not updated: {exc}")
            self._vix_check()
            for _ in range(6 * 720):
                if not self.running:
                    return
                time.sleep(5)

    def _vix_check(self):
        try:
            last = pd.to_datetime(VIX.read_text(encoding="utf-8").strip().splitlines()[-1].split(",")[0]).date()
            ok = len(pd.bdate_range(last, now_ny().date())) <= 4                # the day itself + a holiday + yesterday's file being late
        except Exception:  # noqa: BLE001
            last, ok = None, False
        if ok != self.vix_ok:
            self.event(f"VIX data {'is up to date again' if ok else f'is old (last {last}): strategies with a VIX filter open no new trades'}", "info" if ok else "warn")
        with self.lock:
            self.vix_ok, self.vix_date = ok, str(last)
            self._apply()

    # ------------------------------------------------------------------ warm-up (one market after the other: IBKR pacing)
    def _new_book(self, sym: str) -> GrainBook:
        m = mkts.get(sym)
        return GrainBook(sym, m.exchange, self.front(sym), m.tick)

    def _want_book(self, sym: str):
        if sym not in self.books and sym not in self.warming:
            self.warming.append(sym)

    def _warm_loop(self):
        while self.running:
            t = time.monotonic()
            sym = next((s for s in self.warming if self._retry.get(s, (0, 0.0))[1] <= t), None)
            if not sym:
                time.sleep(1)
                continue
            ok = False
            try:
                self._month_id(sym, self.front(sym))
                book = self._new_book(sym); ok = book.warmup(self.hub)
                self.problems[sym] = "" if ok else book.problem
            except Exception:  # noqa: BLE001
                self.problems[sym] = "warm-up failed - see the log"
                log.error(f"[{self.TITLE} {sym}] warm-up failed:\n" + traceback.format_exc())
            with self.lock:
                self.warming.remove(sym)
                if ok:
                    self.books[sym] = book
                    self.event(f"{sym} market data ready ({len(book.hist) + len(book.df):,} rows)")
                    self._retry.pop(sym, None)
                else:                                                           # again after 1, 5, 15, then every 30 minutes (IBKR limits history)
                    n = self._retry.get(sym, (0, 0.0))[0]
                    self._retry[sym] = (n + 1, time.monotonic() + 60 * (1, 5, 15, 30)[min(n, 3)]); self.warming.append(sym)

    # ------------------------------------------------------------------ loop
    def start(self):
        self.hub.register()
        self.running = True
        if self.orphans:
            self.event(f"open trades of strategies that are not deployed any more: {', '.join(self.orphans)} - close them at IBKR", "warn")
        for fn, name in ((self._vix_loop, "vix"), (self._warm_loop, "warm"), (self._run, "run")):
            if name != "vix" or self.USES_VIX:
                threading.Thread(target=fn, name=f"{self.TITLE.lower().replace(' ', '')}-{name}", daemon=True).start()

    def stop(self):
        self.running = False
        with self.lock:
            self.save()
            for b in self.books.values():
                b._save_cache(force=True)
        for w in self.workers.values():
            w.stop()

    def _run(self):
        while self.running:
            t0 = time.monotonic()
            try:
                self.cycle()
            except Exception:  # noqa: BLE001
                log.error(f"{self.TITLE} cycle failed:\n" + traceback.format_exc())
            time.sleep(max(0.2, self.TICK - (time.monotonic() - t0)))

    def cycle(self, now: Optional[dt.datetime] = None):
        with self.lock:
            active = [r for r in self.runners.values() if r.on or r.st["pos"]]
            syms = sorted({r.inst for r in active})
            for s in syms:
                self._want_book(s)
            live = [s for s in syms if s in self.books]
            if live:
                slow = time.monotonic() - self._slow_at >= 60                    # no live quotes there: the hub waits 2 s for each
                self._slow_at = time.monotonic() if slow else self._slow_at
                self._quotes([s for s in live if slow or not self.late.get(s)])
            now = now or now_ny()
            self._freshness(live, now)
            for s in live:
                mine = [r for r in active if r.inst == s]
                self._feed(s, self.books[s], mine, now)
            self._results(now_ny())
            for s in live:
                self._ask(s, self.books[s], [r for r in active if r.inst == s], now)
            self.last_cycle = now.isoformat(timespec="seconds")
            self.save()

    def _feed(self, sym: str, book: GrainBook, mine: List[Runner], now: dt.datetime):
        n_adj = len(book.adjust)
        new = book.update(self.hub, utcnow()) if book.due(now) else []
        if new:
            new = self._series(sym, book, [], new)
            if len(book.adjust) > n_adj:                             # the stream moved to the next month
                j = book.adjust[-1][1]
                for r in mine:
                    self._guard(r, r.shift, j)
                for k in [k for k in self._sent if k[1] == sym]:
                    del self._sent[k]
            for (e, s), w in list(self._sent.items()):
                if s == sym and self.workers.get(e) is w:
                    w.send("data", sym, book.last_rows(len(new) + 4), False)
        for row in new:                                              # what happened between two price polls
            t = row.t.tz_convert(NY).tz_localize(None).to_pydatetime()
            for r in mine:
                ref = max((dt.datetime.fromisoformat(x) for x in (r.st["asof"], r.st["live_t"]) if x), default=now)
                if t >= ref:                                         # a minute that began before the last action says nothing
                    self._guard(r, r.on_price, float(row.high), float(row.low), now)
        px = self.price(sym)
        if px:
            for r in mine:
                self._guard(r, r.on_price, px, px, now)
        for r in mine:
            if r.st["pos"]:
                self._guard(r, r._sync_stop)

    LATE_MINUTES = 4

    def _freshness(self, syms: List[str], now: dt.datetime):
        """prices that come late (exchange without a live-data subscription: 15 minutes) or stopped: no new trades.
        Checked once the session is open for 6 minutes; the stops at IBKR keep working."""
        for s in syms:
            b = self.books[s]; why = self.late.get(s, "")
            if is_open(s, now) and is_open(s, now - 6 * MINUTE) and len(b.df):
                age = (utcnow() - b.df.t.iloc[-1]).total_seconds() / 60 - 1
                why = f"prices are {age:.0f} minutes late (live market data subscription?) - no new trades" if age > self.LATE_MINUTES else ""
            if why.split(" are ")[0] != self.late.get(s, "").split(" are ")[0]:
                self.event(f"{s}: {why or 'live prices are back'}", "warn" if why else "info")
            self.late[s] = why
        self._apply()

    def _bound(self, sym: str, tf: int, now: dt.datetime):
        m = now.replace(second=0, microsecond=0); got = self._bounds.get((sym, tf))
        if not got or got[0] != m:
            got = self._bounds[(sym, tf)] = (m, last_boundary(sym, now, tf))
        return got[1]

    def _ask(self, sym: str, book: GrainBook, mine: List[Runner], now: dt.datetime):
        """evaluation jobs: every bar that has closed; grains-engine trades also every minute"""
        if not self.use_workers or self.late.get(sym):
            return
        have = book.df.t.iloc[-1].tz_convert(NY).tz_localize(None).to_pydatetime() if len(book.df) else None
        for eng in {r.sub["engine"] for r in mine if r.on}:
            if (eng, sym) not in self._warmed:
                self._worker(eng, sym, book)                         # starts the engine and compiles it before it is needed
        jobs: Dict[tuple, list] = {}
        minute = now.replace(second=0, microsecond=0)
        for r in mine:
            b = self._bound(sym, r.tf, now); eng = r.sub["engine"]
            if b is None:
                continue
            last = self._asked.get(r.id) or (dt.datetime.fromisoformat(r.st["asof"]) if r.st["asof"] else None)
            if last is None and not r.st["pos"]:
                self._asked[r.id] = b                                # just switched on: from the next bar close
                continue
            ready = lambda t: (have is not None and have >= t - MINUTE) or (now - t).total_seconds() >= self.GRACE    # noqa: E731
            full = last is None or b > last
            if full and r.tf == 1 and not r.st["pos"] and b.minute % 15:
                full = False                                         # the pivot rule's levels change once a day
            if full:
                if not ready(b):
                    continue
                if not r.st["pos"] and now - b > dt.timedelta(minutes=5):
                    self._asked[r.id] = b; r.st["entries"], r.st["next"] = [], None      # the desk was off at that close: wait for the next one
                    continue
                jobs.setdefault((eng, b), []).append((r, True)); self._asked[r.id] = b
            elif eng in self.MINUTELY and r.st["pos"] and minute > last and is_open(sym, minute - MINUTE) and ready(minute):
                jobs.setdefault((eng, minute), []).append((r, False)); self._asked[r.id] = minute
        for (eng, asof), lst in jobs.items():
            w = self._worker(eng, sym, book)
            if w is None:
                for r, _ in lst:
                    self._asked.pop(r.id, None)
                continue
            w.send("eval", sym, asof, [(r.id, r.sub["y"], self.risk(r.id), r.sub["qcap"], r.st["key"], full) for r, full in lst])

    def _worker(self, eng: str, sym: str, book: GrainBook) -> Optional[Worker]:
        w = self.workers.get(eng)
        if w is not None and w.dead:
            self.problems[sym] = f"the {eng} engine does not start - see the log"
            return None
        if w is None or not w.alive():
            if w is not None:
                if time.monotonic() - w.started < 60:
                    return None
                self.event(f"the {eng} engine process stopped - started again", "warn")
            w = self.workers[eng] = Worker(eng, VIX)
        if self._sent.get((eng, sym)) is not w:
            if not w.send("data", sym, book.window(), True):
                return None
            self._sent[(eng, sym)] = w
            if (eng, sym) not in self._warmed:
                self._warmed.add((eng, sym)); a = last_boundary(sym, now_ny(), 5)
                mine = [r for r in self.runners.values() if r.inst == sym and r.sub["engine"] == eng and r.on]
                if a and mine:
                    w.send("warm", sym, a, [(r.id, r.sub["y"], 1000.0, r.sub["qcap"], None, True) for r in mine])
        return w

    def _results(self, now: dt.datetime):
        for eng, w in self.workers.items():
            for sym, asof, res, secs in w.poll():
                self.eval_secs[f"{eng} {sym}"] = round(secs, 1)
                if secs > 20:
                    log.warning(f"[{eng} {sym}] evaluating {len(res)} strategies took {secs:.0f}s")
                for sid, x in res.items():
                    r = self.runners.get(sid)
                    if r is not None and (r.on or r.st["pos"]):
                        self._guard(r, r.on_snapshot, x, asof, now)

    def _guard(self, r: Runner, fn, *a):
        try:
            return fn(*a)
        except Exception:  # noqa: BLE001
            r.st["note"] = "error - see the log"
            log.error(f"[{r.id}] {getattr(fn, '__name__', fn)} failed:\n" + traceback.format_exc())
            return None

    # ------------------------------------------------------------------ page actions
    def _switched(self, r: Runner):
        if r.on and not r.st["pos"]:
            r.st["enabled_at"] = now_ny().isoformat(timespec="seconds")
            self._asked.pop(r.id, None); r.st["asof"] = None
        if not r.on:
            r.st["entries"] = []
            if not r.st["pos"]:
                r.st["next"] = None

    def _group(self, gid: str) -> dict:
        g = next((g for g in self.groups if g["id"] == gid), None)
        if g is None:
            raise KeyError(gid)
        return g

    def set_enabled(self, gid: str, on: bool):
        with self.lock:
            g = self._group(gid); before = {s["id"]: self.runners[s["id"]].on for s in g["subs"]}
            self.cfg["groups"].setdefault(gid, {})["enabled"] = bool(on); self._apply()
            for sid, was in before.items():
                if self.runners[sid].on != was:
                    self._switched(self.runners[sid])
            held = sum(1 for s in g["subs"] if self.runners[s["id"]].st["pos"])
            self.event(f"{g['name']} switched {'on' if on else 'off'}" + (f" - its {held} open trade(s) finish by their own rules" if held and not on else ""))
            write_json(self.config, self.cfg); self.save()

    def set_all(self, on: bool):
        for g in self.groups:
            if bool(self.cfg["groups"].get(g["id"], {}).get("enabled")) != on:
                self.set_enabled(g["id"], on)

    def set_sub(self, sid: str, on: bool):
        with self.lock:
            r = self.runners[sid]; was = r.on
            self.cfg["subs"][sid] = {"off": not on}; self._apply()
            if r.on != was:
                self._switched(r)
            self.event(f"{sid} switched {'on' if on else 'off'} inside {r.group['name']}")
            write_json(self.config, self.cfg); self.save()

    def set_risk(self, gid: str, usd: Optional[float]):
        self._group(gid)
        with self.lock:
            self.cfg["groups"].setdefault(gid, {})["risk_usd"] = float(usd) if usd else None
            write_json(self.config, self.cfg)

    def close(self, gid: str):
        """switch it off and close every open trade in it at market"""
        self.set_enabled(gid, False)
        with self.lock:
            for s in self._group(gid)["subs"]:
                r = self.runners[s["id"]]
                if r.st["pos"]:
                    r.st["live_t"] = now_ny().isoformat()
                    r._go(0, "closed from the page", now_ny())
                    if r.st["pos"]:
                        self.event(f"{r.id}: could not be closed, still holding {r.st['pos']:+d}", "warn")
            self.save()

    def close_all(self):
        for g in self.groups:
            if self.cfg["groups"].get(g["id"], {}).get("enabled") or any(self.runners[s["id"]].st["pos"] for s in g["subs"]):
                self.close(g["id"])

    # ------------------------------------------------------------------ page state
    def _open_pl(self, r: Runner) -> Optional[float]:
        if not r.st["pos"] or r.st["avg"] is None:
            return None
        px = self.real_price(r.inst, r.st["expiry"]) if r.inst in self.books else None
        return None if px is None else (px - r.st["avg"]) * r.st["pos"] * r.pv

    def state(self) -> dict:
        with self.lock:
            rows, net, today = [], {}, now_ny().date().isoformat()
            day: Dict[str, float] = {}; tot: Dict[str, float] = {}
            for f in self.fills:
                tot[f["sub"]] = tot.get(f["sub"], 0.0) + f["real"]
                if f["t"][:10] == today:
                    day[f["sub"]] = day.get(f["sub"], 0.0) + f["real"]
            for g in self.groups:
                subs = []
                for x in g["subs"]:
                    r = self.runners[x["id"]]; st = r.st
                    if st["pos"]:
                        net[g["inst"]] = net.get(g["inst"], 0) + st["pos"]
                    subs.append(dict(id=x["id"], tag=x["tag"], tf=r.tf, qty_max=x.get("max_qty"), direction=x["direction"], on=r.on, blocked="VIX data is old" if r.on and not self.vix_ok and self._uses_vix(r) else self.late.get(g["inst"], "") if r.on else "", pos=st["pos"], avg=st["avg"],
                                     stop=st["stop"], at_ibkr=self.broker.has_stop(r), exits=st["exits"], entries=st["entries"], next_open=st["next"],
                                     book=(st["book"] or {}).get("pos") if st["book"] else 0, note=st["note"], asof=st["asof"], pl=self._open_pl(r),
                                     real=round(tot.get(x["id"], 0.0), 2), today=round(day.get(x["id"], 0.0), 2), off=bool(self.cfg["subs"].get(x["id"], {}).get("off"))))
                c = self.cfg["groups"].get(g["id"], {}); pls = [s["pl"] for s in subs if s["pl"] is not None]
                rows.append(dict(id=g["id"], name=g["name"], family=g["family"], inst=g["inst"], tf=g["tf"], pine=g["pine"], enabled=bool(c.get("enabled")),
                                 risk_usd=c.get("risk_usd"), risk_default=g.get("risk_usd") or 1000, pl=sum(pls) if pls else None, real=round(sum(s["real"] for s in subs), 2),
                                 today=round(sum(s["today"] for s in subs), 2), subs=subs, ref=g["ref"]))
            books = {}
            for s in sorted({g["inst"] for g in self.groups}):
                b = self.books.get(s)
                books[s] = dict(ready=bool(b), price=self.price(s) if b else None, warming=s in self.warming, problem=self.late.get(s) or self.problems.get(s, ""), net=net.get(s, 0),
                                open=is_open(s, now_ny()), contract=mkts.label(s, self.front(s)))
            return dict(rows=rows, books=books, dry_run=self.s.dry_run, account=self.s.account_id, events=self.events[-30:], last_cycle=self.last_cycle,
                        vix=dict(ok=self.vix_ok, date=self.vix_date), eval_secs=self.eval_secs, orphans=self.orphans)

    def analysis(self, scope: str, days: int) -> dict:
        with self.lock:
            op = {k: self._open_pl(r) for k, r in self.runners.items() if r.st["pos"]}
            on = {k: r.st["enabled_at"] for k, r in self.runners.items()}
            return analysis.report(list(self.fills), self.groups, scope, days, now_ny(), op, on, self.WORDS)
