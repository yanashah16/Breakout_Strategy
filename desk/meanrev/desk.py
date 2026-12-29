"""
MeanRevDesk: the mean reversion strategies (desk/meanrev/deployed.json, written by tools/deploy_meanrev.py) on their own page.
It is the Grains desk (desk/grains/desk.py: same orders, resting stops, fills file, P&L analysis) with its own thread,
lock, state folder (state/meanrev), worker process and hub algo id "<algo_id>_meanrev", so nothing mixes with other pages.

One switch per market; every strategy in it keeps its own position, stop, target and fills.

Market data: one book per market, whatever the number of strategies on it (MES: the ES stream the futures page uses).
Contract months: grains as the Grains page; the others from the engine's daily volume rule, like the futures page.
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

from desk import markets as mkts
from desk.grains import desk as G
from desk.grains.sessions import GLOBEX, is_open
from desk.meanrev.series import MeanRevBook
from desk.settings import ROOT

DIR = ROOT / "state" / "meanrev"
DEPLOYED = Path(__file__).resolve().parent / "deployed.json"


class MeanRevDesk(G.GrainDesk):
    KEY, SUFFIX, TITLE, LOG = "m", "_meanrev", "Mean Reversion", "desk.meanrev"
    MINUTELY = ("meanrev",)
    USES_VIX = False
    WORDS = dict(all="All mean reversion strategies", groups="Markets", subs="Every strategy")
    LATE_MINUTES = 9                  # NKD and the micros have quiet minutes at night; delayed data is 15 minutes late

    @staticmethod
    def files() -> tuple:
        return DIR, DIR / "config.json", DIR / "fills.jsonl", DEPLOYED

    def __init__(self, engine, workers: bool = True):
        self.rolls = getattr(engine, "rolls", None)
        self._seen_book: dict = {}
        super().__init__(engine, workers)

    def front(self, sym: str) -> str:
        if self.rolls is None or sym not in GLOBEX:
            return super().front(sym)
        return self.rolls.month(sym, G.now_ny().date())

    def roll_symbols(self) -> set:
        return {r.inst for r in list(self.runners.values()) if r.inst in GLOBEX and (r.on or r.st["pos"])}

    def _new_book(self, sym: str) -> MeanRevBook:
        b = MeanRevBook(sym, self.front(sym))
        b.known = list(getattr(self.books.get(sym), "gap", None) or [])
        return b

    def cycle(self, now=None):
        self._heal()
        super().cycle(now)
        self._last_day()

    def _heal(self):
        """Minutes were lost while running (hub or internet off for more than a day): load the market again in the background.
        The old series stays until the new one is ready; no new trades in between. And when the hub was down at the start, do
        not wait the full 30 minutes after it is back."""
        with self.lock:
            for s, b in self.books.items():
                if getattr(b, "gap", None) and s not in self.warming:
                    self.event(f"{s}: price data is missing since {b.gap[0][0].tz_convert(G.NY):%d %b %H:%M} - loading it again", "warn")
                    self._retry.pop(s, None)
                    self.warming.append(s)
            t = time.monotonic()
            for s, (n, at) in list(self._retry.items()):
                if at - t > 60 and "Trading Hub" in self.problems.get(s, ""):
                    self._retry[s] = (0, t + 60)
            for s in list(self.books):                                  # a new series: the worker needs all of it
                b = self.books[s]
                if self._seen_book.get(s) is not b:
                    self._seen_book[s] = b
                    for k in [k for k in self._sent if k[1] == s]:
                        del self._sent[k]

    def _freshness(self, syms, now):
        super()._freshness(syms, now)
        for s in syms:
            if getattr(self.books[s], "gap", None) and not self.late.get(s):
                self.late[s] = "missing price data is being loaded - no new trades"
            elif not getattr(self.books[s], "gap", None) and self.late.get(s, "").startswith("missing price data"):
                self.late[s] = ""
        self._apply()

    def state(self) -> dict:
        out = super().state()
        for s, x in out["books"].items():
            x["data"] = getattr(self.books.get(s), "info", None) or None
        return out

    def _last_day(self):
        """a position whose contract month ends (delivery / expiry) is closed, whatever its strategy says"""
        now = G.now_ny()
        with self.lock:
            for r in self.runners.values():
                e = r.st["expiry"]
                if not r.st["pos"] or not e or r.inst not in self.books or not is_open(r.inst, now) or r.st.get("last_try", "") > (now - dt.timedelta(minutes=5)).isoformat():
                    continue
                if now.date() >= mkts.last_hold_day(mkts.get(r.inst), int(e[:4]), int(e[4:6])):
                    r.st["last_try"] = r.st["live_t"] = now.isoformat()
                    self.event(f"{r.id}: {mkts.label(r.inst, e)} is on its last day - its position is closed", "warn")
                    self._guard(r, r._go, 0, "contract month ends", now)
