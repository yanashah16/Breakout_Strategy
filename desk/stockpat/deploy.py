"""
A stock pattern strategy running live = the futures desk's Deployment (plans, stop entries, both trade classes,
orders, IBKR stop orders - the code the futures strategies already trade with) on a stock instead of a contract:

  * StockMarket   $1 per share-point, 1 cent tick, a SMART-routed STK contract, no months / rolls
  * StockHub      the hub client, asking IBKR for STOCK positions (the futures client asks for FUT)
  * StockDeployment
      - sizing as the backtest: flags risk `risk_usd` between the fill and the stop; flat zones risk it between the
        breakout close and the stop, x vol_mult (2) on a volume-boost breakout. Whole shares, rounded down,
        split over the legs in the strategy's ratio. Capped by the desk's "max $ per trade" and the total exposure.
      - own state folder (state/stockpat/) and own trade journal (state/stockpat/journal.jsonl)
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import List, Optional

from desk.deployment import Deployment, now_iso
from desk.hub import Hub
from desk.logic.base import Plan
from desk.settings import STATE
from desk.store import append_jsonl
from desk.trade import REASON

log = logging.getLogger("desk.stockpat")
DIR = STATE / "stockpat"
JOURNAL = DIR / "journal.jsonl"


@dataclass(frozen=True)
class StockMarket:
    symbol: str
    point_value: float = 1.0
    tick: float = 0.01
    exchange: str = "SMART"
    currency: str = "USD"

    @property
    def name(self) -> str:
        return self.symbol

    @property
    def signal_symbol(self) -> str:
        return self.symbol

    @property
    def broker_symbol(self) -> str:
        return self.symbol.replace(".", " ")          # IBKR: BRK.B -> BRK B

    @property
    def is_micro(self) -> bool:
        return False

    def round_tick(self, px: float) -> float:
        return round(math.floor(px / self.tick + 0.5) * self.tick, 10)

    def contract(self, expiry=None, con_id: Optional[int] = None) -> dict:
        c = {"symbol": self.broker_symbol, "sec_type": "STK", "exchange": self.exchange, "currency": self.currency}
        if con_id:
            c["con_id"] = int(con_id)
        return c


class StockHub(Hub):
    def positions(self, symbol: Optional[str] = None, account: Optional[str] = None,
                  sec_type: str = "STK") -> Optional[list]:
        return super().positions(symbol, account, sec_type)


class StockDeployment(Deployment):
    """See the module doc. `desk` (set by the StockPatternDesk) gives the risk / caps / exposure."""

    desk = None                                    # the StockPatternDesk

    def restore(self):
        self.path = DIR / "deployments" / f"{self.id}.json"
        super().restore()

    @property
    def max_contracts(self) -> int:
        return 10 ** 9                             # shares: capped by $ instead (max_position_usd)

    @property
    def risk_usd(self) -> float:
        v = self.cfg.get("risk_usd")
        if v is None and self.desk is not None:
            v = self.desk.cfg.get("default_risk_usd")
        return max(0.0, float(v or 0.0))

    @property
    def can_open(self) -> bool:
        if not super().can_open:
            return False
        bk = self.desk.books.get(self.market.symbol) if self.desk is not None else None
        if bk is not None and bk.delayed:
            return False                           # 15-minute delayed data: no new trades
        return self.risk_usd > 0

    # ------------------------------------------------------------------ sizing and the $ limits
    # The limits set on the Stock Patterns page (max $ per trade, all open positions together, and the % of that
    # total ONE stock may take - all strategies of the stock together) are enforced at three points:
    #   1. sizing    the shares are cut to fit the limits at the worst price known (entry, signal, live)
    #   2. sending   right before an opening order goes out (also a stop-and-reverse, which is not sized
    #                again): the shares are cut to fit at the live price; nothing fits = no order
    #   3. filled    if the fill itself (slippage, gap) puts the position more than LIMIT_TOLERANCE over a
    #                limit, the extra shares are sold at once, back down to the limit
    LIMIT_TOLERANCE = 0.15

    def _enter(self, p: Plan, px: float, when: str, contract: tuple):
        self._plan, self._entry_px = p, px
        try:
            super()._enter(p, px, when, contract)
        finally:
            self._plan = self._entry_px = None

    def _worst_px(self) -> float:
        """The highest price the shares may cost now: the limits are checked at it."""
        b = self.desk.books.get(self.market.symbol) if self.desk is not None else None
        p = getattr(self, "_plan", None)
        c = [getattr(self, "_entry_px", None), p.level if p is not None else None, self.signal_px, self.trade_px,
             b.current_price if b is not None else None, (self.meta or {}).get("trigger"),
             self.trade.entry if self.trade else None]
        v = []
        for x in c:
            try:
                x = float(x)
            except (TypeError, ValueError):
                continue
            if x > 0 and not math.isnan(x):
                v.append(x)
        return max(v, default=0.0)

    def limit_shares(self, px: float, tolerance: float = 0.0) -> Optional[int]:
        """Most shares this strategy may hold at px under the page's limits (x (1 + tolerance)) and never more than
        the hard cap (Hub.HARD_STOCK_SHARES shares / Hub.HARD_STOCK_USD $, no tolerance)."""
        hard = self.hub.HARD_STOCK_USD if hasattr(self.hub, "HARD_STOCK_USD") else 50_000.0
        hard_n = int(getattr(self.hub, "HARD_STOCK_SHARES", 5_000))
        if px <= 0:
            return 0                                   # no price: the value cannot be checked - nothing bought
        top = min(hard_n, int(math.floor(hard / px + 1e-9)))   # the hard cap: never more, whatever the page says
        if self.desk is None:
            return top
        caps = []
        per = float(self.desk.cfg.get("max_position_usd") or 0)
        if per > 0:
            caps.append(per * (1 + tolerance))
        tot = float(self.desk.cfg.get("max_exposure_usd") or 0)
        if tot > 0:
            caps.append(tot * (1 + tolerance) - self.desk.exposure(exclude=self))
            pct = float(self.desk.cfg.get("max_stock_pct") or 0)
            if pct > 0:                                # every strategy of this stock together
                caps.append(tot * pct / 100 * (1 + tolerance) - self.desk.exposure(exclude=self, symbol=self.market.symbol))
        if not caps:
            return top
        return max(0, min(top, int(math.floor(min(caps) / px + 1e-9))))

    def _keep(self, n: int):
        """Cut the trade to n shares (leg 1 first, like a partial fill). n = 0 before any fill drops the trade."""
        tr = self.trade
        left, nq = n, []
        for qk in tr.q:
            take = min(qk, left)
            nq.append(take)
            left -= take
        tr.q = nq
        tr.open = [o and qk > 0 for o, qk in zip(tr.open, nq)]
        self.meta["qty"] = list(nq)
        if n == 0 and self.held == 0:
            self.trade = None
            self.meta = {}
            self.pos_con_id = self.pos_expiry = self.pos_account = None

    def _limit_event(self, text: str):
        log.warning(f"[{self.id}] {text}")
        try:
            self.notify(f"Stock Patterns {self.name}: {text}", "warn")
        except Exception:  # noqa: BLE001
            pass

    def opening_check(self, delta: int) -> int:
        """2. right before the opening order: never send more than the limits allow at the live price."""
        if not self.trade:
            return 0
        px = self._worst_px()
        m = self.limit_shares(px)
        want = abs(self.held) + abs(delta)
        if m is None or want <= m:
            return delta
        keep = max(m, abs(self.held))
        if keep == 0:
            self._limit_event(f"entry of {want} shares (${want * px:,.0f} at {px:g}) SKIPPED - over the $ limit")
        else:
            self._limit_event(f"entry cut from {want} to {keep} shares (${keep * px:,.0f} at {px:g}) by the $ limit")
        self._keep(keep)
        self.save()
        if not self.trade:
            return 0
        return int(math.copysign(keep - abs(self.held), delta))

    def order_guard(self, delta: int, reducing: bool) -> int:
        """Last look at every order: a closing order is never bigger than the shares held (it cannot flip into a
        new position); an opening one never more than the hard cap at the worst known price."""
        if reducing:
            if self.held == 0 or delta * self.held > 0:
                return 0
            return int(math.copysign(min(abs(delta), abs(self.held)), delta))
        m = self.limit_shares(self._worst_px())
        if abs(self.held) + abs(delta) > m:
            self._limit_event(f"order of {abs(delta)} shares refused: over the hard cap")
            return 0
        return delta

    def _filled(self, filled: int, avg, status: str):
        o = self.order or {}
        super()._filled(filled, avg, status)
        if o.get("opening") and filled and avg and self.trade and self.trade.is_open and self.held:
            self._trim_after_fill(float(avg))

    def _trim_after_fill(self, px: float):
        """3. the fill put the position more than LIMIT_TOLERANCE over a limit: sell the extra shares now."""
        n = abs(self.held)
        hard = self.limit_shares(px, self.LIMIT_TOLERANCE)
        if hard is None or n <= hard:
            return
        keep = min(n, self.limit_shares(px))
        extra = n - keep
        self._limit_event(f"filled {n} shares at {px:g} = ${n * px:,.0f}, more than {self.LIMIT_TOLERANCE:.0%} over "
                          f"the $ limit - selling {extra} back down to {keep}")
        self._keep(keep)
        self.meta["limit_trim"] = int(self.meta.get("limit_trim") or 0) + extra
        self.pending_exits.append({"leg": 0, "reason": "limit", "level": px, "time": self.now().isoformat(),
                                   "qty": extra})
        self.save()

    def risk_qty(self, q: List[int], risk_pts: float) -> List[int]:
        """Shares per leg. q = the strategy's leg ratio (x2 on a flat zone volume boost).
        1. sizing: cut to fit the page's $ limits at the worst price known."""
        p = getattr(self, "_plan", None)
        if self.card.get("engine") == "flatzone" and p is not None:
            # research: size = risk_usd / (units x rk), rk = breakout close - stop, x vol_mult on a boost
            rk = abs(float(p.level) - float(p.stop))
            base = self.logic.leg_qty(False)
            mult = (sum(q) / sum(base)) if sum(base) else 1.0       # 2 on a boost (q is already the boosted ratio)
            n = math.floor(self.risk_usd * mult / rk + 1e-9) if rk > 0 else 0
        else:
            n = math.floor(self.risk_usd / risk_pts + 1e-9) if risk_pts > 0 else 0
        px = self._worst_px()
        cap = float(self.desk.cfg.get("max_position_usd") or 0) if self.desk is not None else 0.0
        if cap > 0 and n * px > cap:
            m = int(math.floor(cap / px)) if px > 0 else 0
            log.info(f"[{self.id}] {n} shares (${n * px:,.0f}) capped at {m} by the max ${cap:,.0f} per trade")
            n = m
        if n < 1:
            log.info(f"[{self.id}] skipped: not even 1 share fits the ${self.risk_usd:,.0f} risk / ${cap:,.0f} cap")
            return [0, 0]
        m = self.limit_shares(px)                      # the total and the share of this stock
        if m is not None and n > m:
            if m < 1:
                log.info(f"[{self.id}] skipped: {n} shares (${n * px:,.0f}) - no room left in the total / this stock")
                return [0, 0]
            log.info(f"[{self.id}] {n} shares cut to {m} (${m * px:,.0f}) by the total / per-stock limit")
            n = m
        w = [max(0.0, float(x)) for x in q]
        if w[0] and w[1]:
            raw = [n * w[0] / sum(w), n * w[1] / sum(w)]
            out = [int(math.floor(x)) for x in raw]
            for k in sorted((0, 1), key=lambda k: (-(raw[k] - out[k]), k))[:n - sum(out)]:
                out[k] += 1
            return out
        return [n, 0] if w[0] else [0, n]

    # ------------------------------------------------------------------ journal
    def _journal_close(self):
        m, tr = self.meta, self.trade
        entry = m.get("entry_fill")
        pnl, legs = 0.0, []
        for e in m.get("exits") or []:
            fill = e.get("fill")
            guess = fill is None and e.get("level") is not None and e["level"] == e["level"]
            if guess:                                  # IBKR reported the fill without a price: the stop / target level
                fill = float(e["level"])
            if entry is not None and fill is not None:
                pnl += (fill - entry) * tr.side * e["qty"]
            legs.append({"leg": e["leg"], "qty": e["qty"], "reason": e["reason"], "level": e["level"],
                         "fill": fill, "time": e.get("time"), **({"est": True} if guess else {})})
        main = max(legs, key=lambda x: x["leg"])["reason"] if legs else "manual"
        shares = sum(m.get("qty") or tr.q) + int(m.get("limit_trim") or 0)
        exit_px = None
        q_out = sum(x["qty"] for x in legs if x.get("fill") is not None)
        if q_out:
            exit_px = sum(x["fill"] * x["qty"] for x in legs if x.get("fill") is not None) / q_out
        append_jsonl(JOURNAL, {
            "trade_id": m.get("trade_id"), "deployment": self.id, "strategy": self.card["id"], "name": self.name,
            "stock": self.market.symbol, "family": self.card.get("family"), "timeframe": self.card.get("timeframe"),
            "account": m.get("account") or self.trade_account, "side": "Long" if tr.side > 0 else "Short",
            "shares": shares, "opened": m.get("opened"), "closed": now_iso(), "entry": entry, "exit": exit_px,
            "stop": tr.stop0, "legs": legs, "result": REASON.get(main, main), "reverse": bool(m.get("reverse")),
            "pnl": round(pnl, 2), "risk_usd": round(tr.risk * shares, 2) if tr.risk > 0 else None,
            "r": round(pnl / (tr.risk * shares), 2) if tr.risk > 0 and shares else None,
            "dry_run": self.settings.dry_run})
        log.info(f"[{self.id}] trade closed: {REASON.get(main, main)}, P&L ${pnl:,.2f}")
