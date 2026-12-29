"""
Trading Hub client (HTTP). The desk never talks to IBKR directly.

Every call returns None on a transport / server failure, so callers can tell
"the hub did not answer" apart from "the answer is empty" (positions!).
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from typing import Dict, List, Optional

import requests

log = logging.getLogger("desk.hub")


class Hub:
    def __init__(self, url: str, api_key: str, algo_id: str, account_id: str):
        self.url = url.rstrip("/")
        self.algo_id = algo_id
        self.account_id = account_id
        self.s = requests.Session()
        if api_key:
            self.s.headers["X-API-Key"] = api_key
        self.last_ok = 0.0          # monotonic time of the last good answer
        self.last_error = ""
        self.features: Optional[set] = None   # /health "features"; None = not asked yet
        # requests made by this client, per kind (method + path without the symbol / order key):
        # [count, total seconds, max seconds, failures] - the Stock Patterns page and the heartbeat show them
        self.stats: dict = {}
        self.stats_since = time.time()

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _kind(method: str, path: str) -> str:
        parts = path.split("?")[0].split("/")
        if len(parts) > 2 and parts[1] in ("bars", "orders") and parts[2] not in ("subscribe", ""):
            parts = parts[:2] + ["*"] + parts[3:]
        return f"{method} {'/'.join(parts)}"

    def _count(self, kind: str, secs: float, ok: bool):
        st = self.stats.setdefault(kind, [0, 0.0, 0.0, 0])
        st[0] += 1
        st[1] += secs
        st[2] = max(st[2], secs)
        if not ok:
            st[3] += 1

    def _call(self, method: str, path: str, timeout: float = 10, quiet404: bool = False, **kw):
        t0 = time.monotonic()
        kind = self._kind(method, path)
        try:
            r = self.s.request(method, f"{self.url}{path}", timeout=timeout, **kw)
        except requests.RequestException as exc:
            self._count(kind, time.monotonic() - t0, False)
            self.last_error = f"hub not reachable ({type(exc).__name__})"
            log.debug(f"{method} {path}: {exc}")
            return None
        self._count(kind, time.monotonic() - t0, r.status_code == 200 or (r.status_code == 404 and quiet404))
        if r.status_code == 404 and quiet404:
            self.last_ok = time.monotonic()
            return {"_status": 404}
        if r.status_code != 200:
            self.last_error = f"{path}: {r.status_code} {r.text[:160]}"
            self._warn(method, path, r.status_code, r.text[:300])
            return {"_status": r.status_code, "_text": r.text[:500]}
        self.last_ok = time.monotonic()
        try:
            return r.json()
        except ValueError:
            return {}

    WARN_EVERY = 60.0               # seconds: the same hub failure is logged once per this, with a count

    def _warn(self, method: str, path: str, status: int, text: str):
        """One log line per kind of failure per minute (a hub outage used to write ~30 lines a second:
        every symbol, every poll). Kind = method + path without the symbol + status + message."""
        parts = path.split("/")
        kind_path = "/".join(parts[:2] + (["*"] if len(parts) > 2 and parts[1] == "bars" and parts[2] not in ("subscribe", "") else parts[2:]))
        key = (method, kind_path, status, text)
        now = time.monotonic()
        seen = getattr(self, "_warned", None)
        if seen is None:
            seen = self._warned = {}
        last, n = seen.get(key, (0.0, 0))
        if now - last >= self.WARN_EVERY:
            more = f"  (+{n} more like this in the last {self.WARN_EVERY:.0f}s)" if n else ""
            log.warning(f"{method} {path}: {status} {text}{more}")
            seen[key] = (now, 0)
        else:
            seen[key] = (last, n + 1)

    @staticmethod
    def ok(res) -> bool:
        return isinstance(res, dict) and "_status" not in res

    # ------------------------------------------------------------------ health
    def health(self) -> Optional[dict]:
        res = self._call("GET", "/health", timeout=5)
        if not self.ok(res):
            return None
        self.features = set(res.get("features") or [])
        return res

    def has_stop_orders(self) -> bool:
        """Does this hub rest STP orders? An older hub ignores order_type and would CHASE a limit order
        instead (= close the position at once), so a stop is never sent before the hub says it can."""
        if self.features is None:
            self.health()
        return "stop_orders" in (self.features or ())

    def register(self) -> bool:
        res = self._call("POST", "/algo/register",
                         json={"algo_id": self.algo_id, "description": "Pattern Desk"})
        return self.ok(res)

    # ------------------------------------------------------------------ bars
    def subscribe_bars(self, symbol: str, exchange: str, sec_type: str = "FUT") -> bool:
        res = self._call("POST", "/bars/subscribe", timeout=30, json={
            "algo_id": self.algo_id, "symbol": symbol, "exchange": exchange, "sec_type": sec_type,
            "currency": "USD", "duration": "1 D", "bar_size": "1 min", "what_to_show": "TRADES",
            "use_rth": False})
        return self.ok(res) and res.get("status") == "subscribed"

    def bars(self, symbol: str) -> Optional[dict]:
        t = time.time()
        res = self._call("GET", f"/bars/{requests.utils.quote(symbol)}", timeout=10, quiet404=True)
        res = res if self.ok(res) else None
        if res:
            Hub._bars_seen[(self.url, symbol)] = (t, res)      # SharedHub: another desk needs no request of its own
        return res

    _bars_seen: dict = {}                       # (hub, symbol) -> (when asked, answer), all desks of this process

    def history(self, symbol: str, exchange: str, bar_size: str, duration: str, sec_type: str = "FUT",
                use_rth: bool = False, trading_class: Optional[str] = None) -> Optional[list]:
        body = {"symbol": symbol, "exchange": exchange, "sec_type": sec_type, "currency": "USD",
                "bar_size": bar_size, "duration": duration, "what_to_show": "TRADES", "use_rth": use_rth}
        if trading_class:
            body["trading_class"] = trading_class       # SI vs SIL: IBKR needs it (an older hub ignores it)
        long = sec_type == "FUT" and self._long(duration)
        if long and self._busy():
            return None                                 # (a continuous contract cannot be asked for in parts: IBKR error 10339)
        res = self._call("POST", "/history", timeout=60 if long else 150, json=body)
        ok = self.ok(res) and bool(res.get("bars"))
        if long and not ok:
            Hub._busy_until[self.url] = time.monotonic() + self.BUSY_KEEP
        return res.get("bars") if self.ok(res) else None

    # IBKR sometimes stops answering long futures requests for many minutes while requests of up to 5 days still take a second
    # (seen 2026-12-29). For BUSY_KEEP seconds after an unanswered one, long requests are sent in parts or not at all.
    BUSY_KEEP = 600.0
    PART_DAYS = 5
    _busy_until: dict = {}

    def _busy(self) -> bool:
        return time.monotonic() < Hub._busy_until.get(self.url, -1e9)

    @classmethod
    def _long(cls, duration: str) -> bool:
        n, unit = (str(duration).split() + [""])[:2]
        return unit == "D" and int(n) > cls.PART_DAYS

    def month_parts(self, symbol: str, exchange: str, bar_size: str, days: int, expiry: str, trading_class: Optional[str] = None,
                    end: Optional[dt.datetime] = None, until: Optional[dt.datetime] = None) -> list:
        """One contract month in parts of a few sessions, newest first, going back `days` sessions or to `until`; what was
        received up to the first part without an answer. Oldest bar first."""
        out: list = []
        part = 2 if bar_size == "1 min" else self.PART_DAYS      # (older minutes come from IBKR's slow archive, the hub waits 30 s)
        for _ in range(-(-days // part)):
            body = {"symbol": symbol, "exchange": exchange, "sec_type": "FUT", "currency": "USD", "expiry": expiry, "bar_size": bar_size,
                    "duration": f"{part} D", "what_to_show": "TRADES", "use_rth": False}
            if trading_class:
                body["trading_class"] = trading_class
            if end is not None:
                body["end"] = end.astimezone(dt.timezone.utc).strftime("%Y%m%d-%H:%M:%S")
            res = self._call("POST", "/history", timeout=100, json=body)
            rows = (res.get("bars") or []) if self.ok(res) else []
            if not rows or str(res.get("expiry")) != str(expiry) or (end is not None and res.get("end") != body["end"]):
                break                                   # (an older hub does not know `expiry` / `end` and answers with other bars)
            first = dt.datetime.fromisoformat(str(rows[0]["time"]).replace("Z", "+00:00"))
            first = first if first.tzinfo else first.replace(tzinfo=dt.timezone.utc)
            if end is not None and first >= end:
                break
            have = {r["time"] for r in out[:2000]}
            out = [r for r in rows if r["time"] not in have] + out
            end = first
            if until is not None and first <= until:
                break
        return out

    def history_page(self, symbol: str, exchange: str, bar_size: str, duration: str, end: Optional[str] = None,
                     sec_type: str = "STK", use_rth: bool = True) -> Optional[dict]:
        """One history window ending at `end` (UTC 'YYYYMMDD-HH:MM:SS', None = now): the whole answer, so the caller
        can check the echoed "end" (an older hub ignores it and always answers up to now). None = no answer."""
        body = {"symbol": symbol, "exchange": exchange, "sec_type": sec_type, "currency": "USD",
                "bar_size": bar_size, "duration": duration, "what_to_show": "TRADES", "use_rth": use_rth}
        if end:
            body["end"] = end
        res = self._call("POST", "/history", timeout=150, json=body)
        return res if self.ok(res) else None

    def month_history(self, symbol: str, exchange: str, bar_size: str, duration: str,
                      expiry: str, trading_class: Optional[str] = None) -> Optional[dict]:
        """History of ONE contract month (hub /history with expiry). The answer echoes `expiry`; an older
        hub ignores the field and answers with the continuous contract - the caller must check the echo."""
        body = {"symbol": symbol, "exchange": exchange, "sec_type": "FUT", "currency": "USD", "expiry": expiry,
                "bar_size": bar_size, "duration": duration, "what_to_show": "TRADES", "use_rth": False}
        if trading_class:
            body["trading_class"] = trading_class
        long = self._long(duration)
        if not (long and self._busy()):
            res = self._call("POST", "/history", timeout=60 if long else 90, json=body)
            if not long or (self.ok(res) and res.get("bars")):
                return res if self.ok(res) else None
            Hub._busy_until[self.url] = time.monotonic() + self.BUSY_KEEP
        rows = self.month_parts(symbol, exchange, bar_size, int(duration.split()[0]), expiry, trading_class)
        return {"bars": rows, "expiry": expiry} if rows else None

    # ------------------------------------------------------------------ prices
    def prices(self, contracts: List[dict]) -> Dict[int, dict]:
        """{con_id: price dict} for contracts given with their con_id."""
        if not contracts:
            return {}
        body = {"algo_id": self.algo_id, "con_ids": [int(c["con_id"]) for c in contracts if c.get("con_id")],
                "contracts": contracts}
        res = self._call("POST", "/price", timeout=10, json=body)
        if not self.ok(res):
            return {}
        return {int(k): v for k, v in (res.get("prices") or {}).items()}

    def resolve(self, contract: dict) -> Optional[int]:
        """con_id of a contract (symbol + expiry) - the hub qualifies it on first sight."""
        want = str(contract.get("symbol", "")).upper()
        self.resolve_answered = False            # True = the hub / IBKR answered and did not know it
        for attempt in range(5):
            res = self._call("POST", "/price", timeout=15,
                             json={"algo_id": self.algo_id, "contracts": [contract]})
            if self.ok(res):
                self.resolve_answered = True
                for cid, d in (res.get("prices") or {}).items():
                    if not d.get("symbol") or str(d.get("symbol")).upper() == want:
                        return int(cid)
            elif res is None or res.get("_status") == 503:
                return None                      # hub down / IBKR not linked: asking again now cannot help
            time.sleep(1.0 + attempt)
        return None

    def qualify(self, contract: dict, attempts: int = 3) -> Optional[int]:
        """con_id straight from IBKR's contract lookup (hub /price/subscribe) - no quote needed.

        resolve() reads the con_id off a /price answer, and the hub leaves out every contract that has
        no quote yet: a stock outside regular hours, or one the account has no live data for, never
        "resolved" although IBKR knew it. /price/subscribe answers with the qualified con_id either way."""
        for attempt in range(attempts):
            res = self._call("POST", "/price/subscribe", timeout=30,
                             json={"algo_id": self.algo_id, "contracts": [contract]})
            if self.ok(res):
                for d in (res.get("results") or {}).values():
                    if isinstance(d, dict) and d.get("con_id"):
                        return int(d["con_id"])
                self.last_error = f"IBKR does not know {contract.get('symbol')} ({contract.get('sec_type')})"
                return None                          # the hub answered: IBKR has no such contract
            time.sleep(2.0 * (attempt + 1))
        return None

    # ------------------------------------------------------------------ orders
    def order_key(self, ref: str, account: Optional[str] = None) -> str:
        return f"{self.algo_id}_{account or self.account_id}_{ref}"

    def order(self, key: str, contract: dict, action: str, qty: int, exit_: bool,
              account: Optional[str] = None) -> dict:
        return {"order_key": key, "algo_id": self.algo_id, "account_id": account or self.account_id,
                "contract": contract, "action": action, "quantity": int(qty),
                "chase_bid_secs": 0, "chase_mid_secs": 0, "is_exit": bool(exit_)}

    def submit(self, key: str, contract: dict, action: str, qty: int, exit_: bool,
               account: Optional[str] = None) -> Optional[dict]:
        return self.submit_batch(key, [self.order(key, contract, action, qty, exit_, account)])

    def submit_batch(self, batch_key: str, orders: List[dict]) -> Optional[dict]:
        """Several orders in one call; the hub places them all at once (a contract roll's two legs)."""
        bad = self._stock_hard_cap(orders)
        if bad:
            log.error(f"ORDER REFUSED {batch_key}: {bad}")
            return {"rejected": 1, "accepted": 0, "errors": {batch_key: bad}}
        return self._call("POST", "/orders", timeout=15,
                          json={"batch_key": batch_key, "algo_id": self.algo_id, "orders": orders})

    # ------------------------------------------------------------------ the stock hard cap
    # The last line before IBKR, whatever any page setting, strategy or bug says: ONE stock order is never more
    # than HARD_STOCK_SHARES shares, and an opening stock order never more than HARD_STOCK_USD at the live price
    # (no live price = no opening order). Futures orders are not touched.
    HARD_STOCK_SHARES = 5_000
    HARD_STOCK_USD = 50_000.0

    def _stock_hard_cap(self, orders: List[dict]) -> str:
        for o in orders:
            c = o.get("contract") or {}
            if str(c.get("sec_type", "")).upper() != "STK":
                continue
            q, sym = abs(int(o.get("quantity") or 0)), c.get("symbol")
            if q > self.HARD_STOCK_SHARES:
                return (f"{o.get('action')} {q} {sym} is more than the hard cap of {self.HARD_STOCK_SHARES:,} shares "
                        f"per order - not sent")
            if o.get("is_exit"):
                continue
            px = self._hard_cap_price(c)
            if px is None:
                return f"{o.get('action')} {q} {sym}: no live price to check the ${self.HARD_STOCK_USD:,.0f} cap - not sent"
            if q * px > self.HARD_STOCK_USD:
                return (f"{o.get('action')} {q} {sym} = ${q * px:,.0f} at {px:g} is more than the hard cap of "
                        f"${self.HARD_STOCK_USD:,.0f} per order - not sent")
        return ""

    def _hard_cap_price(self, c: dict) -> Optional[float]:
        """The highest live price of the stock (last / bid / ask), None = none known."""
        try:
            got = self.prices([c])
        except Exception:  # noqa: BLE001
            return None
        q = got.get(int(c["con_id"])) if c.get("con_id") else (next(iter(got.values())) if len(got) == 1 else None)
        v = []
        for k in ("last", "bid", "ask", "close"):
            try:
                x = float((q or {}).get(k) or 0)
            except (TypeError, ValueError):
                continue
            if x > 0:
                v.append(x)
        return max(v) if v else None

    def stop_order(self, key: str, contract: dict, action: str, qty: int, stop_price: float,
                   account: Optional[str] = None) -> Optional[dict]:
        """A resting IBKR stop (STP, GTC) that closes `qty` when the traded contract reaches stop_price."""
        if not self.has_stop_orders():
            return {"_status": 501, "_text": "this Trading Hub cannot hold stop orders - update the hub"}
        o = self.order(key, contract, action, qty, True, account)
        for k in ("chase_bid_secs", "chase_mid_secs"):
            o.pop(k, None)                                 # a stop is never chased
        o.update(order_type="STP", stop_price=float(stop_price))
        return self.submit_batch(key, [o])

    def modify_stop(self, key: str, stop_price: Optional[float] = None,
                    qty: Optional[int] = None) -> Optional[dict]:
        """Move a working stop (new stop price and/or new total quantity). 409 = not now, ask again."""
        if qty is not None and int(qty) > self.HARD_STOCK_SHARES:
            log.error(f"STOP CHANGE REFUSED {key}: {qty} is more than the hard cap of {self.HARD_STOCK_SHARES:,}")
            return {"rejected": 1, "_status": 400, "_text": f"more than the hard cap of {self.HARD_STOCK_SHARES:,}"}
        body = {"algo_id": self.algo_id}
        if stop_price is not None:
            body["stop_price"] = float(stop_price)
        if qty is not None:
            body["quantity"] = int(qty)
        return self._call("POST", f"/orders/{key}/modify", timeout=10, json=body)

    def order_status(self, key: str) -> Optional[dict]:
        res = self._call("GET", f"/orders/{key}", timeout=10, quiet404=True)
        if res is None:
            return None
        if res.get("_status") == 404:
            return {"status": "NOT_FOUND"}
        return res if self.ok(res) else None

    def cancel(self, key: str) -> bool:
        res = self._call("DELETE", f"/orders/{key}", timeout=10, json={"algo_id": self.algo_id})
        return self.ok(res)

    # ------------------------------------------------------------------ account
    def positions(self, symbol: Optional[str] = None, account: Optional[str] = None,
                  sec_type: str = "FUT") -> Optional[list]:
        params = {"sec_type": sec_type, "account": account or self.account_id}
        if symbol:
            params["symbol"] = symbol
        res = self._call("GET", "/positions", timeout=15, params=params)
        return res.get("positions") if self.ok(res) else None

    def accounts(self) -> Optional[dict]:
        """{"managed": [ids], "accounts": [{account, net_liquidation, ...}]} - the accounts this IBKR login
        can trade. None = the hub could not say (never read that as "no accounts")."""
        res = self._call("GET", "/accounts", timeout=20)
        return res if self.ok(res) else None


class SharedHub(Hub):
    """The hub client of the Grains and Mean Reversion desks: market data another desk of this process has already
    fetched is not asked for again.
      bars            the answer any desk got in this same minute, once it holds the minute that just ended
      month_history   the same history request is sent once per HISTORY_KEEP seconds; a second desk waits for the first"""
    HISTORY_KEEP = 900.0
    _history: dict = {}
    _locks: dict = {}
    _guard = threading.Lock()

    def bars(self, symbol: str) -> Optional[dict]:
        t, res = Hub._bars_seen.get((self.url, symbol), (0.0, None))
        now = time.time()
        if res and int(t // 60) == int(now // 60) and self._has_minute(res, int(now // 60) * 60 - 60):
            return res
        return super().bars(symbol)

    @staticmethod
    def _has_minute(res: dict, epoch: int) -> bool:
        try:
            last = dt.datetime.fromisoformat(str(res["bars"][-1]["time"]).replace("Z", "+00:00"))
            last = last if last.tzinfo else last.replace(tzinfo=dt.timezone.utc)
            return last.timestamp() >= epoch
        except (KeyError, IndexError, ValueError):
            return False

    def month_history(self, symbol: str, exchange: str, bar_size: str, duration: str,
                      expiry: str, trading_class: Optional[str] = None) -> Optional[dict]:
        key = (self.url, symbol, exchange, bar_size, duration, expiry, trading_class)
        with SharedHub._guard:
            lock = SharedHub._locks.setdefault(key, threading.Lock())
        with lock:
            t, res = SharedHub._history.get(key, (-1e9, None))
            if res and time.monotonic() - t < self.HISTORY_KEEP:
                return res
            res = super().month_history(symbol, exchange, bar_size, duration, expiry, trading_class)
            if res and res.get("bars"):
                for k in [k for k, v in SharedHub._history.items() if time.monotonic() - v[0] > self.HISTORY_KEEP]:
                    SharedHub._history.pop(k, None)
                SharedHub._history[key] = (time.monotonic(), res)
            return res
