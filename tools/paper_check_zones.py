"""
Real-order check of the Zones & Boxes strategies (engines "flatzone" and "box") on the PAPER account,
through the real engine + hub, every order verified against the IBKR position.

    python tools/paper_check_zones.py                      # all 15 cards
    python tools/paper_check_zones.py dow-box-breakout nq-flatzone-15m

Per card (on the market the desk uses: the micro contract, Nikkei NKD), 1 contract per leg:
  A. entry       market entry through Deployment._enter -> the logic's own make_trade() (BoxTrade / FlatTrade)
  B. TP1         a minute that touches TP1 -> leg 1 closes; box: stop moves to the entry (stage 1);
                 flatzone with be_after_t1: after the next bar close leg 2's stop is the entry
  C. leg 2       box only: the leg 2 rule (EMA close, or TP2 when the card has one) -> leg 2 closes,
                 leg 3 trails
  D. stop        a minute through the (moved) stop -> the rest closes; journal reasons checked
  E. reverse     cards with stop-and-reverse: a new trade, a minute through the initial stop -> the engine
                 closes it and opens the same size the other way; then closed by hand
For B-E the trade's levels are moved (Trade.shift, as on a contract roll) so the target / stop sits just
inside the live price: the real ticks trigger the exit through the engine's own loop and real paper orders.
Only the leg 2 EMA close is a simulated bar close. Signals themselves are checked by tests/replay_box.py and
tests/replay_flatzone.py (live code vs backtest, trade for trade).

The test deployments are switched on but their signal generator is disconnected: no real signal trades.
Own state folder (state/_paper_check_zones) and order tag (pattern_desk_test): never touches the desk's
trades. Refuses to run unless the account is a paper account (DU...).
"""
from __future__ import annotations

import argparse
import math
import sys
import time
import traceback
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk import catalog  # noqa: E402
from desk import deployment as DEP  # noqa: E402
from desk import engine as E  # noqa: E402
from desk import markets as mkts  # noqa: E402
from desk import settings as S  # noqa: E402
from desk.logic.base import Plan  # noqa: E402
from desk.store import read_jsonl, write_json  # noqa: E402

TEST_STATE = S.STATE / "_paper_check_zones"
MICROS = {"MES", "MNQ", "MYM", "M2K", "SIL"}
RESULTS = []


class Fail(Exception):
    pass


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def check(ok, msg):
    if not ok:
        raise Fail(msg)


def wait(cond, secs, what):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            return
        time.sleep(1)
    raise Fail(f"timed out waiting for {what}")


def now_min() -> str:
    return pd.Timestamp.now(tz="UTC").floor("min").isoformat()


def broker_qty(hub, symbol, con_id, account):
    pos = hub.positions(symbol, account=account)
    if pos is None:
        return None
    for p in pos:
        if int(p.get("con_id") or 0) == int(con_id):
            a = [x for x in p.get("accounts") or [] if x.get("account") == account]
            return int(round(float(a[0]["qty"]))) if a else 0
    return 0


class Card:
    def __init__(self, eng, did, account):
        self.eng, self.d, self.account = eng, eng.deps[did], account
        self.spec = self.d.market
        self.base = None
        self.cid = None

    def broker(self):
        return broker_qty(self.eng.hub, self.spec.broker_symbol, self.cid, self.account)

    def expect(self, ours, step):
        """IBKR must hold the outside position + exactly our open quantity."""
        b = None
        for _ in range(10):                        # the hub's position view can lag the fill by a moment
            b = self.broker()
            if b == self.base + ours:
                break
            time.sleep(1)
        check(b == self.base + ours, f"{step}: IBKR holds {b:+d}, expected {self.base:+d} outside + {ours:+d} ours")
        return b

    def settled(self, held, secs=90, what="fill"):
        d = self.d
        wait(lambda: d.held == held and not d.order and not d.pending_exits, secs, f"{what} (held {held:+d})")

    # -------------------------------------------------------------- one test trade
    def enter(self, side, anchor):
        d, eng = self.d, self.eng
        with eng.lock:
            d.cfg["enabled"] = True
            px = d.signal_px
            check(px is not None and not math.isnan(px), "no live price for the signal market")
            tk = self.spec.tick
            dist = max(8, round(px * 0.004 / tk)) * tk          # 0.4 % of the price: no real tick reaches it in the test
            stop = px - side * dist
            p = Plan(side=side, kind="market", level=px, anchor=anchor, signal_time=DEP.now_iso(),
                     after=DEP.now_iso(), final=True, session=-1, stop=stop, stop_ref=stop, atr=dist,
                     target_ref=dist, entry_bar=now_min(), valid_until=DEP.now_iso(), note="paper check")
            d._enter(p, px, DEP.now_iso(), self.eng.contracts[self.spec.symbol])
            check(d.trade is not None, f"entry refused: {d.error}")
            q = sum(d.trade.q)
            d.sync()
        self.settled(side * q, what="entry fill")
        self.cid = int(d.pos_con_id)
        tr = d.trade
        say(f"   ENTRY {'LONG' if side > 0 else 'SHORT'} {q} {d.meta.get('contract')} filled @ {d.meta.get('entry_fill')} "
            f"| stop {tr.stop[0]:g}  TP1 {tr.tp1:g}" + (f"  TP3 {tr.tp2:g}" if not math.isnan(tr.tp2) else ""))
        self.expect(side * q, "entry")
        return tr

    def minute(self, o, h, l, c):
        """A synthetic completed minute fed to the trade's rules, then the orders it causes."""
        d = self.d
        with self.eng.lock:
            out = d.trade.on_minute(o, h, l, c, now_min(), d.rules)
            d._exits(out)
            d.sync()
        return out

    def bar_close(self, close, **kw):
        d = self.d
        with self.eng.lock:
            out = d.trade.on_bar_close(close, False, d.rules, DEP.now_iso(), **kw)
            d._exits(out)
            d.sync()
        return out

    def last_journal(self):
        rows = [r for r in read_jsonl(DEP.JOURNAL) if r.get("deployment") == self.d.id or r.get("id") == self.d.id]
        return rows[-1] if rows else read_jsonl(DEP.JOURNAL)[-1]


def place(c, level, want):
    """Move every level of the open trade by the same amount (Trade.shift, as on a contract roll) so that
    `level` sits at `want`. The real ticks then decide - the engine's own loop sends the exit."""
    with c.eng.lock:
        c.d.trade.shift(want - level)
        c.d.save()


def exits_of(tr):
    return [(e["leg"], e["reason"]) for e in tr.exits]


def follow_reverse(c, s, q2, old):
    """The rules reversed at the stop: the engine closes, then opens the same size the other way (market)."""
    d = c.d
    wait(lambda: d.trade is not None and d.trade is not old and d.trade.side == -s and d.held == -s * q2
         and not d.order, 120, "the reverse entry")
    c.expect(-s * q2, "reverse")
    rv = d.trade
    fill = d.meta.get("entry_fill")
    say(f"   REVERSE -> {'LONG' if -s > 0 else 'SHORT'} {q2} filled @ {fill}; its stop {rv.stop[0]:g} is "
        f"{abs(rv.entry - rv.stop[0]):g} from its entry {rv.entry:g} (the first trade risked {abs(old.entry - old.stop0):g})  ok")
    with c.eng.lock:
        d.close_now("manual")
        d.sync()
    c.settled(0, what="close of the reverse")
    c.expect(0, "reverse close")
    check(d.trade is None, "reverse trade not closed in the desk")
    say("   reverse closed by hand - flat  ok")


def run_card(eng, card, did, account, side):
    c = Card(eng, did, account)
    d = c.d
    tk = c.spec.tick
    is_box = card["engine"] == "box"
    wait(lambda: d.signal_px is not None and eng.contracts.get(c.spec.symbol, (None,))[0], 900, "live price + contract")
    c.cid = int(eng.contracts[c.spec.symbol][0])
    c.base = c.broker()
    check(c.base is not None, "hub /positions did not answer")
    say(f"== {card['name']} on {c.spec.symbol}  (account holds {c.base:+d} outside this test)")
    steps = []
    s = side
    inside = 3 * tk                                   # a level this far inside the live price is hit by the next tick

    # ---- A. entry
    tr = c.enter(side, f"paper-{did}-A")
    q = list(tr.q)
    steps.append("entry")

    # ---- B. TP1 at the live price: the real ticks close leg 1
    place(c, tr.tp1, d.signal_px - s * inside)
    wait(lambda: not tr.open[0], 60, "TP1 from the live price")
    check(exits_of(tr)[0] == (1, "tp1"), f"first exit {exits_of(tr)}")
    left = sum(k for k, o in zip(tr.q, tr.open) if o) if tr.is_open else 0
    c.settled(s * left, what="TP1 exit")
    c.expect(s * left, "TP1")
    if is_box:
        wait(lambda: tr.stage >= 1 or not tr.is_open, 75, "the minute close that moves the stop")
        if tr.is_open:
            check(abs(tr.stop_px - tr.entry) < 1e-9 or tr.stage == 2, f"box stop after TP1: stage {tr.stage}, stop {tr.stop_px:g} (entry {tr.entry:g})")
        say(f"   TP1 leg 1 closed by the live price; stop moved to the entry {tr.stop_px:g}  ok")
    elif tr.is_open and tr.be_t1:
        c.bar_close(d.signal_px)
        check(s * (tr.stop[1] - tr.entry) >= -1e-9, f"flatzone stop after TP1 + bar close: {tr.stop[1]:g} (entry {tr.entry:g})")
        say(f"   TP1 leg 1 closed by the live price; after the bar close leg 2's stop = entry {tr.stop[1]:g} (break-even)  ok")
    else:
        say(f"   TP1 leg 1 closed by the live price; leg 2 keeps its stop {tr.stop[1]:g} (no break-even after TP1 on this card)  ok")
    steps.append("tp1")

    # ---- C. box leg 2: the EMA close (simulated bar close) or TP2 at the live price
    if is_box and tr.is_open and tr.open[1]:
        if math.isnan(tr.x_tp2):
            px = d.signal_px
            out = c.bar_close(px, ema2=px + s * tk)          # the bar closes on the wrong side of the leg 2 EMA
            check(any(e.leg == 2 and e.reason == "ema" for e in out), f"EMA bar close gave {[(e.leg, e.reason) for e in out]}")
            why = "the EMA close"
        else:
            place(c, tr.tps[1], d.signal_px - s * inside)
            wait(lambda: not tr.open[1], 60, "TP2 from the live price")
            check((2, "tp2") in exits_of(tr), f"exits {exits_of(tr)}")
            why = "TP2 (live price)"
        left = tr.open_qty() if tr.is_open else 0
        c.settled(s * left, what="leg 2 exit")
        c.expect(s * left, "leg 2")
        wait(lambda: tr.stage == 2 or not tr.is_open, 75, "the minute close that starts the leg 3 trail")
        say(f"   LEG 2 closed on {why}; leg 3 trails, stop {tr.stop_px:g}  ok")
        steps.append("leg2")

    # ---- D. the rest: its stop at the live price
    if tr.is_open:
        st = tr.stop_px if is_box else (tr.stop[1] if tr.open[1] else tr.stop[0])
        place(c, st, d.signal_px + s * inside)
        wait(lambda: not tr.is_open, 60, "the stop from the live price")
    reasons = [r for _, r in exits_of(tr)][1:]
    reversed_ = bool(tr.reverse_ready)
    if reversed_:
        wait(lambda: d.trade is not tr, 60, "the stop exit")
    else:
        c.settled(0, what="stop exit")
        c.expect(0, "stop")
        check(d.trade is None, "trade not closed in the desk")
    row = c.last_journal()
    say(f"   REST closed ({', '.join(reasons)}). Journal: {row.get('result')}, legs {exits_of(tr)}, P&L ${row.get('pnl', 0):,.2f}"
        + (" - the rules reverse here (runner on the initial stop, inside the reverse bars)" if reversed_ else " - flat"))
    steps.append("stop")
    if reversed_:
        follow_reverse(c, s, sum(q), tr)
        steps.append("reverse")
        return steps

    # ---- E. stop-and-reverse: a new trade, its initial stop at the live price
    rev = bool(d.logic.p.get("reverse")) if is_box else int(d.logic.p.get("rev_bars") or 0) > 0
    if rev:
        tr = c.enter(side, f"paper-{did}-E")
        place(c, tr.stop_px if is_box else tr.stop[0], d.signal_px + s * inside)
        wait(lambda: not tr.is_open, 60, "the initial stop from the live price")
        check(tr.reverse_ready, f"initial stop gave {exits_of(tr)}, no reverse")
        follow_reverse(c, s, sum(tr.q), tr)
        steps.append("reverse")
    return steps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cards", nargs="*")
    ap.add_argument("--account", default=None)
    a = ap.parse_args()

    s = S.load()
    s.dry_run = False
    s.algo_id = "pattern_desk_test"
    s.warmup_days = 30
    account = a.account or s.account_id
    if not str(account).startswith("DU"):
        say(f"FAIL: {account} is not a paper account - this check only runs on paper (DU...)")
        return 1

    cards, _ = catalog.load()
    ids = a.cards or sorted(k for k, c in cards.items() if c.get("engine") in ("box", "flatzone"))
    TEST_STATE.mkdir(parents=True, exist_ok=True)
    for f in list(TEST_STATE.rglob("*.json")) + list(TEST_STATE.rglob("*.jsonl")) + list(TEST_STATE.glob("*.log")):
        f.unlink()
    import logging
    logging.basicConfig(filename=TEST_STATE / "check.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    E.DEPLOYMENTS = TEST_STATE / "deployments.json"
    E.EVENTS = TEST_STATE / "events.jsonl"
    DEP.STATE = TEST_STATE
    DEP.JOURNAL = TEST_STATE / "journal.jsonl"
    from desk import rollrule
    rollrule.MONTHS_FILE = TEST_STATE / "contract_months.json"
    rollrule.SETTINGS_FILE = TEST_STATE / "desk_settings.json"

    cfgs, plan = [], []
    for i, cid in enumerate(ids):
        c = cards[cid]
        m = next((x for x in c["markets"] if x in MICROS), c["markets"][0])
        n = len(c.get("default_qty") or [0, 1])
        did = f"check-{cid}@{m.lower()}"
        cfgs.append({"id": did, "strategy": cid, "market": m, "qty": [1] * n, "enabled": True,
                     "stop_after_trade": False, "added": DEP.now_iso(), "expiry": "auto", "account": account})
        plan.append((c, did, 1 if i % 2 == 0 else -1))
    write_json(E.DEPLOYMENTS, cfgs)
    eng = E.Engine(s)
    for d in eng.deps.values():
        # the test deployments stay switched on (so they get prices and can reverse, as live) but their signal
        # generator is cut: no real signal can open a trade in the test state
        d.logic.on_bar_close = lambda ctx: []
    eng.start()
    say(f"engine started with {len(cfgs)} test deployments on {account} (tag {s.algo_id}); loading market data…")
    try:
        for c, did, side in plan:
            try:
                steps = run_card(eng, c, did, account, side)
                RESULTS.append((c["name"], eng.deps[did].market.symbol, "PASS", " > ".join(steps)))
            except Exception as exc:                                  # noqa: BLE001
                msg = str(exc) if isinstance(exc, Fail) else f"{type(exc).__name__}: {exc}"
                say(f"   FAIL: {msg}")
                if not isinstance(exc, Fail):
                    traceback.print_exc()
                RESULTS.append((c["name"], eng.deps[did].market.symbol, "FAIL", msg))
                d = eng.deps[did]
                with eng.lock:                                        # never leave a test position behind
                    d.cfg["enabled"] = False
                    if d.trade and d.trade.is_open:
                        d.close_now("manual")
                        d.sync()
                try:
                    wait(lambda: d.held == 0 and not d.order, 90, "the clean-up close")
                except Fail as e2:
                    say(f"   CLEAN-UP: {e2} - check {d.market.symbol} in TWS")
    finally:
        left = [(d.id, d.held) for d in eng.deps.values() if d.held]
        eng.stop()
    print()
    print(f"{'strategy':34} {'market':6} result  steps / problem")
    for n, m, r, x in RESULTS:
        print(f"{n:34} {m:6} {r:6}  {x}")
    if left:
        print("STILL HOLDING (close in TWS):", left)
    bad = sum(r[2] != "PASS" for r in RESULTS)
    print("\nALL CARDS PASSED" if not bad and not left else f"\n{bad} card(s) failed")
    return 1 if bad or left else 0


if __name__ == "__main__":
    sys.exit(main())
