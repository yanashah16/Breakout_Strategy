"""
Finds the SPX strikes nearest a delta, and describes option contracts and quotes, for the Premium Breakout desk.

The hub's /chain would do it too, but one chain is ~360 contracts and 1-2 minutes of the hub's only chain builder,
right at the open when the Strategy Manager needs it. So only a handful of strikes are asked for: a few guesses, then a
straight line through their deltas (the normal score of the delta is nearly linear in the strike) gives the target.
"""
from __future__ import annotations

import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from statistics import NormalDist
from typing import Dict, List, Optional

log = logging.getLogger("desk.premium")
N = NormalDist()
STEP = 5.0
DELTA_MAX_AGE = 60.0             # seconds: an older greek is not used to pick a strike


def option(expiry: str, right: str, strike: float, con_id: Optional[int] = None) -> dict:
    """SPXW (PM settled) option. The full description always goes along with the con_id, so a restarted hub that
    forgot the con_id can still subscribe it."""
    c = {"symbol": "SPX", "sec_type": "OPT", "exchange": "SMART", "currency": "USD", "expiry": expiry,
         "strike": float(strike), "right": right, "multiplier": "100", "trading_class": "SPXW"}
    if con_id:
        c["con_id"] = int(con_id)
    return c


def num(x) -> Optional[float]:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def quote(p: Optional[dict]) -> Optional[dict]:
    """Hub price -> {bid, ask, mid, delta, ok}. ok = safe to trade on (same junk filter as the backtest:
    not stale, not crossed, spread at most $0.50 or 35 % of the price)."""
    if not p:
        return None
    bid, ask = num(p.get("bid")), num(p.get("ask"))
    d, age = num(p.get("delta")), num(p.get("delta_age"))
    q = {"bid": bid, "ask": ask, "mid": None, "delta": d, "ok": False,
         "delta_ok": d is not None and age is not None and age <= DELTA_MAX_AGE}
    if ask is None or ask <= 0:
        return q
    b = max(0.0, bid or 0.0)                          # no bid at all: worth next to nothing
    q["mid"] = mid = (b + ask) / 2
    q["ok"] = not p.get("stale") and ask >= b and (ask - b) <= max(0.5, 0.35 * mid) + 1e-9
    return q


def next_guess(pts: Dict[float, float], target: float) -> Optional[float]:
    """Strike where |delta| = target, from {strike: |delta|}: a line through the nearest point on each side of the
    target, or through the two nearest ones when all are on one side. (The two nearest alone could both lie far out on one side,
    1.4 and 1.1 delta for a target of 5: the guess then missed and the search ended there, 2026-12-29.)"""
    use = sorted((k for k, d in pts.items() if 0.01 < d < 0.99), key=lambda k: abs(pts[k] - target))
    over, under = [k for k in use if pts[k] >= target], [k for k in use if pts[k] < target]
    use = [over[0], under[0]] if over and under else use[:2]
    if len(use) < 2:
        return None
    a, b = use
    za, zb = N.inv_cdf(pts[a]), N.inv_cdf(pts[b])
    if abs(zb - za) < 1e-6:
        return None
    k = a + (N.inv_cdf(target) - za) * (b - a) / (zb - za)
    return max(min(pts) - 200, min(max(pts) + 200, k))   # never run away on two nearly equal deltas


def grid(x: float) -> float:
    return round(x / STEP) * STEP


class Finder:
    """Background search for one instance: fills .found[right] = {strike: con_id} around the target delta.
    Repeats until stop(), so the strikes follow the market up to the moment the prices are noted."""

    def __init__(self, hub, expiry: str, dte: int, target: float, every: float = 20.0):
        self.hub, self.expiry, self.dte, self.target, self.every = hub, expiry, dte, target, every
        self.found: Dict[str, Dict[float, int]] = {"C": {}, "P": {}}
        self.error = ""
        self.known: Dict[tuple, Optional[int]] = {}    # (right, strike) -> con_id, None = IBKR has no such strike
        self._spot: Optional[float] = None
        self._stop = threading.Event()

    def start(self) -> "Finder":
        threading.Thread(target=self._run, name="premium-strikes", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                s = self.spot()
                self.error = "" if s else "No SPX price from the hub yet"
                for r in "CP" if s else "":
                    self.search(r, s)
            except Exception as exc:  # noqa: BLE001
                self.error = f"No strikes yet: {type(exc).__name__}: {exc}"
                log.error("strike search failed", exc_info=True)
            self._stop.wait(3 if self.error else self.every)

    def spot(self) -> Optional[float]:
        """Only a starting point for the search (it corrects itself from the options' deltas), so the last 1-minute
        SPX candle is enough. The index is not streamed: some logins get no ticks for it, and a feed that never
        ticks looks frozen to the hub."""
        if not self._spot:
            bars = self.hub.history("SPX", "CBOE", "1 min", "1 D", sec_type="IND")
            self._spot = num(bars[-1].get("close")) if bars else None
        return self._spot

    def con_id(self, right: str, strike: float) -> Optional[int]:
        key = (right, strike)
        if key not in self.known:
            cid = self.hub.qualify(option(self.expiry, right, strike), attempts=1)
            if cid is None and "does not know" not in (self.hub.last_error or ""):
                return None                           # hub / IBKR did not answer: ask again later
            self.known[key] = cid
        return self.known[key]

    def deltas(self, right: str, strikes: List[float]) -> Dict[float, float]:
        new = [k for k in strikes if (right, k) not in self.known]
        if len(new) > 1:                              # IBKR needs about a second for one contract: ask for them together
            with ThreadPoolExecutor(5) as ex:
                list(ex.map(lambda k: self.con_id(right, k), new))
        have = {k: c for k in strikes if (c := self.con_id(right, k))}
        out: Dict[float, float] = {}
        for _ in range(4):                            # the first greek comes a moment after the first price
            px = self.hub.prices([option(self.expiry, right, k, c) for k, c in have.items()])
            for k, c in have.items():
                q = quote(px.get(c))
                if q and q["delta_ok"]:
                    out[k] = abs(q["delta"])
            if len(out) == len(have) or self._stop.wait(0.7):
                break
        return out

    def search(self, right: str, spot: float) -> bool:
        sgn = 1 if right == "C" else -1
        sig = 0.15 * math.sqrt((self.dte + 0.6) / 252)
        first = grid(spot * math.exp(-sgn * N.inv_cdf(self.target) * sig))
        want = {first, grid(spot), first + sgn * 15} | set(self.found[right])   # a repeat starts from the last answer
        pts: Dict[float, float] = {}
        for _ in range(6):
            if self._stop.is_set():
                return False
            pts.update(self.deltas(right, sorted(want - set(pts))))
            g = next_guess(pts, self.target)
            if g is None:
                want |= {grid(spot) - 10, grid(spot) + 10}
                continue
            near = {grid(g) + i * STEP for i in (-2, -1, 0, 1, 2)}
            if near <= want:                          # all of them were asked for already: done
                break
            want |= near
        best = sorted(pts, key=lambda k: abs(pts[k] - self.target))[:5]
        if best:
            self.found[right] = {k: self.known[(right, k)] for k in best}
        return bool(best)
