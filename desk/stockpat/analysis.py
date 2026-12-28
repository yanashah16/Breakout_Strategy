"""Trades and P&L of the Stock Patterns page, in the form of the Grains page (desk/grains/analysis.py): every closed trade of
state/stockpat/journal.jsonl + the open trades with the parts they have already sold.

An exit whose fill price IBKR did not report (a stop that filled while the desk was off: 2026-12-14 AAPL and MU, shown as $0 until
2026-12-28) counts at its stop / target level and is marked "est". The journal itself is never changed. Times: New York."""
from __future__ import annotations

from typing import Dict, List, Optional

import pandas as pd

from desk.grains import analysis as G
from desk.store import read_jsonl
from desk.trade import REASON

NY = "America/New_York"


def ny(t) -> Optional[str]:
    if not t:
        return None
    x = pd.Timestamp(t); x = x.tz_localize("UTC") if x.tzinfo is None else x
    return x.tz_convert(NY).strftime("%Y-%m-%dT%H:%M:%S")


def leg_px(e: dict) -> tuple:
    """(price, estimated?) of one exit"""
    if e.get("fill") is not None:
        return float(e["fill"]), bool(e.get("est"))
    v = e.get("level")
    return (float(v), True) if v is not None and v == v else (None, True)


def exits(legs: List[dict], entry, side: int) -> dict:
    pnl, n, cost, est, parts = 0.0, 0, 0.0, False, []
    for e in legs or []:
        px, guess = leg_px(e); q = int(e.get("qty") or 0)
        if px is None or entry is None or not q:
            continue
        p = (px - float(entry)) * side * q; pnl += p; n += q; cost += px * q; est |= guess
        parts.append(dict(t=ny(e.get("time")), qty=q, px=round(px, 4), pnl=round(p, 2), why=REASON.get(e.get("reason"), e.get("reason") or ""), est=guess))
    return dict(pnl=round(pnl, 2), out=n, avg_out=cost / n if n else None, est=est, parts=parts)


class Trades:
    """the journal, read again only when it has grown"""

    def __init__(self, path):
        self.path, self.sig, self.rows = path, None, []

    def closed(self) -> List[dict]:
        try:
            st = self.path.stat(); sig = (st.st_size, st.st_mtime_ns)
        except OSError:
            return []
        if sig != self.sig:
            self.rows = [self._row(r) for r in read_jsonl(self.path, 10 ** 9) if r.get("closed")]; self.sig = sig
        return self.rows

    @staticmethod
    def _row(r: dict) -> dict:
        side = 1 if r.get("side") == "Long" else -1; x = exits(r.get("legs"), r.get("entry"), side); q = int(r.get("shares") or 0)
        risk = float(r.get("risk_usd") or 0); pnl = x["pnl"] if x["parts"] else float(r.get("pnl") or 0)
        return dict(sub=r["deployment"], name=r.get("name") or r["deployment"], group=r["stock"], inst=r["stock"], side=side, qty=q, entry=ny(r.get("opened")), exit=ny(r["closed"]),
                    avg_in=r.get("entry"), avg_out=x["avg_out"] or r.get("exit"), pnl=round(pnl, 2), why=(r.get("result") or "") + (" · reverse trade" if r.get("reverse") else ""),
                    est=x["est"], parts=x["parts"], r=round(pnl / risk, 2) if risk > 0 else None, dry=bool(r.get("dry_run")))


def open_row(d) -> Optional[dict]:
    """an open trade: what it has sold so far is realised, the rest follows the live price"""
    m, tr = d.meta or {}, d.trade
    if not d.held or m.get("entry_fill") is None:
        return None
    side = 1 if d.held > 0 else -1; e = float(m["entry_fill"]); x = exits(m.get("exits"), e, side); px = d.trade_px
    risk = abs(tr.risk) if tr is not None and tr.risk > 0 else 0
    return dict(sub=d.id, name=d.name, group=d.market.symbol, inst=d.market.symbol, side=side, qty=abs(d.held) + x["out"], left=abs(d.held), entry=ny(m.get("opened")), exit=None, avg_in=e,
                avg_out=x["avg_out"], pnl=x["pnl"], why="", est=x["est"], parts=x["parts"], open=None if px is None else round((float(px) - e) * d.held, 2),
                r=None if px is None or not risk else round((float(px) - e) * side / risk, 2))


def realised_on(day: str, closed: List[dict], opened: List[dict]) -> Dict[str, float]:
    """sub -> money taken on that New York day, sold parts of open trades included"""
    out: Dict[str, float] = {}
    for t in closed + opened:
        for p in t["parts"]:
            if (p["t"] or t["exit"] or "")[:10] == day:
                out[t["sub"]] = out.get(t["sub"], 0.0) + p["pnl"]
    return out


def reference(bt: dict) -> dict:
    """the card's backtest ($1,000 risk per trade): dollars per trade mean nothing for another size, R does"""
    n = bt.get("trades") or 0
    return dict(trades=n, nd=bt.get("net_dd"), win=bt.get("win_pct"), pf=bt.get("pf"), since=str(bt.get("from") or ""), until=str(bt.get("to") or ""),
                r=round(float(bt.get("net_usd") or 0) / n / 1000, 2) if n else None)


def report(closed: List[dict], opened: List[dict], cards: Dict[str, dict], names: Dict[str, str], scope: str, days: int, now) -> dict:
    groups = []
    for s in sorted({c["stock"] for c in cards.values()}):
        groups.append(dict(id=s, name=s, ref={}, subs=[dict(id=i, name=names.get(i, i), ref=reference(c.get("backtest") or {}), y=None) for i, c in cards.items() if c["stock"] == s]))
    known = set(cards)
    T = [t for t in closed if t["sub"] in known] + opened
    return G.summary(T, groups, scope, days, now, {t["sub"]: t["open"] for t in opened}, {}, realised_on(now.date().isoformat(), closed, opened),
                     dict(all="All stock strategies", groups="Stocks", subs="Every strategy"))
