"""The futures signals of the SPX Options page (desk/optcombo/signals.py) with the real strategy cards: they never touch an
order, follow the switches, survive a restart and catch up on minutes the desk missed.
(The signals themselves are compared with the backtest by tests/replay_optcombo.py.)"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk import deployment as DEP, engine as E, settings as S  # noqa: E402
from desk.optcombo import signals as SG  # noqa: E402

T0 = pd.Timestamp("2026-12-15 15:01", tz="UTC")
M = pd.Timedelta(minutes=1)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(SG, "DIR", tmp_path / "optcombo")
    for mod in (DEP, E):
        monkeypatch.setattr(mod, "STATE", tmp_path)
    monkeypatch.setattr(DEP, "JOURNAL", tmp_path / "journal.jsonl")
    for k in ("DEPLOYMENTS", "EVENTS", "ACCOUNT"):
        monkeypatch.setattr(E, k, tmp_path / f"{k}.json")

    def boot(members=None):
        s = S.load(); s.dry_run = False
        eng = E.Engine(s); eng.deps.clear()
        d = json.loads((ROOT / "desk/optcombo/strategies.json").read_text())
        return eng, SG.SignalBook(eng, members or [m for x in d for m in x["members"]], workers=False)
    return boot


class Bars:
    ready = True

    def __init__(self, df): self.df = df
    def window(self, upto=None): return self.df[self.df.t < upto].reset_index(drop=True)


def bars(prices, start=T0):
    return pd.DataFrame([dict(t=start + i * M, open=p, high=p + .25, low=p - .25, close=p, volume=1.0) for i, p in enumerate(prices)])


def open_trade(d, side=1, entry=7000.0, stop=6990.0):
    from desk.logic.base import Plan
    p = Plan(side=side, kind="market", level=entry, anchor="x", signal_time=T0.isoformat(), after=T0.isoformat(), stop_ref=stop, atr=5.0, target_ref=50.0)
    p.tp_r, p.tp2_r = 3.0, 5.0
    p.final, p.stop, p.entry_bar, p.valid_until = True, stop, T0.isoformat(), (T0 + 5 * M).isoformat()
    d.now = lambda: T0
    d.signal_px = d.trade_px = entry
    d._enter(p, entry, T0.isoformat(), (1, "202612")); d.sync()


def test_all_members_exist_and_nothing_can_send_an_order(world):
    eng, b = world()
    assert not b.missing and len(b.members) == 27 and len(b.cards) == 25 and len(eng.guests) == 25
    assert b.engine.s.dry_run is False and all(d.settings.dry_run for d in b.cards.values()) and b.mr.s.dry_run
    assert not any(hasattr(d.hub, k) for d in b.cards.values() for k in ("submit_batch", "submit", "cancel"))
    assert eng.active() == [] and not b.mr.running


def test_switches(world):
    eng, b = world(["sp-thrust-flag", "nq-steady-flag", "mr-es-10m"])
    b.want({"sp-thrust-flag", "mr-es-10m"})
    assert [d.card["id"] for d in eng.active()] == ["sp-thrust-flag"] and b.mr.runners["mr-es-10m"].on
    assert not eng.deps                                          # the Strategies page does not show it
    b.want(set())
    assert eng.active() == [] and not b.mr.runners["mr-es-10m"].on


def test_signal_restart_and_drop(world):
    eng, b = world(["sp-thrust-flag"]); d = b.cards["sp-thrust-flag"]; b.want({"sp-thrust-flag"})
    assert b.get("sp-thrust-flag") is None
    open_trade(d); p = b.get("sp-thrust-flag")
    assert p and p["side"] == 1 and p["id"] and p["opened"]
    d.save(); assert b.get("sp-thrust-flag") is p                # the same trade = the same signal
    eng, b = world(["sp-thrust-flag"]); q = b.get("sp-thrust-flag")
    assert q == p                                                # found again after a restart
    b.want(set()); assert b.get("sp-thrust-flag") is None and world(["sp-thrust-flag"])[1].get("sp-thrust-flag") is None


@pytest.mark.parametrize("dip,open_", [(6985.0, False), (6995.0, True)])
def test_minutes_missed_while_the_desk_was_off(world, dip, open_):
    """the stop was hit (or not) while the desk was off; the price is back above it now"""
    _, b = world(["sp-thrust-flag"]); b.want({"sp-thrust-flag"}); open_trade(b.cards["sp-thrust-flag"])
    b.seen["ES"] = T0.isoformat(); b.tick()
    eng, b = world(["sp-thrust-flag"]); b.want({"sp-thrust-flag"}); d = b.cards["sp-thrust-flag"]
    df = bars([7000.0] * 3 + [dip] * 2 + [7000.0] * 5); eng.books["ES"] = Bars(df); d.now = lambda: df.t.iloc[-1] + M; d.signal_px = d.trade_px = 7000.0
    d.on_minute(df.iloc[-1], (1, "202612"))
    assert bool(b.get("sp-thrust-flag")) is open_


def test_signals_read_the_data_of_the_original_strategies(world):
    """card signals: the very object the Strategies page reads. Mean reversion: the series of its page, minute for minute"""
    from types import SimpleNamespace
    from desk.meanrev.desk import MeanRevDesk
    eng, b = world(); df = bars([7000.0] * 5); eng.books["ES"] = Bars(df)
    assert all(d.book.engine.books is eng.books for d in b.cards.values())
    page = MeanRevDesk(eng, workers=False)
    if page not in eng.siblings: eng.siblings.append(page)
    assert b.mr.page() is page
    def load(price):
        o = page._new_book("MES"); o.df = bars([price] * 5); o.hist = bars([price - 1] * 50, T0 - 60 * M).assign(close_raw=price); o.adjust = [(T0, 2.0)]; o.ready = True; page.books["MES"] = o; return o
    o = load(7000.0); n = b.mr._new_book("MES")
    assert n.warmup(SimpleNamespace()) and n.window().equals(o.window()) and n.df is not o.df and n.path != o.path      # (no request to the hub)
    b.mr.books["MES"] = n; o = load(7100.0); b.mr._heal()                    # the page loaded the market again
    assert b.mr.books["MES"].window().equals(o.window())
    page.books["MES"].df = bars([7200.0] * 6); page.books["MES"].ready = True; k = b.mr.books["MES"]; o = load(7300.0); o.df = bars([7300.0] * 6); b.mr._heal()
    assert b.mr.books["MES"] is k, "one of the two is a minute ahead: not now, no bar close may be skipped"
