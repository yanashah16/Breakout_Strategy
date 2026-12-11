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

    # ------------------------------------------------------------------ sizing
    def _enter(self, p: Plan, px: float, when: str, contract: tuple):
        self._plan = p
        try:
            super()._enter(p, px, when, contract)
        finally:
            self._plan = None

    def risk_qty(self, q: List[int], risk_pts: float) -> List[int]:
        """Shares per leg. q = the strategy's leg ratio (x2 on a flat zone volume boost)."""
        p = getattr(self, "_plan", None)
        if self.card.get("engine") == "flatzone" and p is not None:
            # research: size = risk_usd / (units x rk), rk = breakout close - stop, x vol_mult on a boost
            rk = abs(float(p.level) - float(p.stop))
            base = self.logic.leg_qty(False)
            mult = (sum(q) / sum(base)) if sum(base) else 1.0       # 2 on a boost (q is already the boosted ratio)
            n = math.floor(self.risk_usd * mult / rk + 1e-9) if rk > 0 else 0
        else:
            n = math.floor(self.risk_usd / risk_pts + 1e-9) if risk_pts > 0 else 0
        px = float(p.level) if p is not None else (self.signal_px or 0.0)
        cap = float(self.desk.cfg.get("max_position_usd") or 0) if self.desk is not None else 0.0
        if cap > 0 and px > 0 and n * px > cap:
            m = int(math.floor(cap / px))
            log.info(f"[{self.id}] {n} shares (${n * px:,.0f}) capped at {m} by the max ${cap:,.0f} per trade")
            n = m
        if n < 1:
            log.info(f"[{self.id}] skipped: not even 1 share fits the ${self.risk_usd:,.0f} risk / ${cap:,.0f} cap")
            return [0, 0]
        if self.desk is not None and not self.desk.room(n * px):
            log.info(f"[{self.id}] skipped: {n} shares (${n * px:,.0f}) would take the open stock value over the limit")
            return [0, 0]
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
            if entry is not None and fill is not None:
                pnl += (fill - entry) * tr.side * e["qty"]
            legs.append({"leg": e["leg"], "qty": e["qty"], "reason": e["reason"], "level": e["level"],
                         "fill": fill, "time": e.get("time")})
        main = max(legs, key=lambda x: x["leg"])["reason"] if legs else "manual"
        shares = sum(m.get("qty") or tr.q)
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
