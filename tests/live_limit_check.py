"""
LIVE check of the Stock Patterns $ limits on the IBKR PAPER account: one real entry per stock, through the real
desk code (StockDeployment sizing -> opening_check -> hub order -> fill -> trim after fill), all on the same "candle"
like Friday's burst.

Each stock gets a long entry at the live price with a TIGHT stop (0.3%), so the $ risk sizing wants far more shares
than the limits allow (as on Friday). The limits must cut every entry:
    every position  <= max $ per trade                       x 1.15
    one stock       <= max_stock_pct % of the limit for all  x 1.15  (all its strategies together)
    all of them     <= limit for all open                    x 1.15

    python tests/live_limit_check.py                         # check only: prices + the shares it WOULD buy, no order
    python tests/live_limit_check.py --place                 # place the orders, wait for the fills, verify at IBKR
    python tests/live_limit_check.py --place --close         # ... then close the test positions again
    python tests/live_limit_check.py --close-only            # close what an earlier --place run left open

Limits: from state/stockpat/config.json (the page), --per / --total override them for this run only.
Refuses a non-paper account (DU...) and placing outside regular hours. Its own state folder: the desk's files are
not touched. Keep the desk itself stopped while this runs (its position check would see these shares as new).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import desk.deployment as DEP  # noqa: E402
import desk.stockpat.deploy as SD  # noqa: E402
from desk import logic as L  # noqa: E402
from desk import settings as SETTINGS  # noqa: E402
from desk.logic.base import Plan  # noqa: E402
from desk.stockpat import catalog as cat  # noqa: E402
from desk.stockpat.desk import StockPatternDesk  # noqa: E402
from desk.stocks import hours  # noqa: E402
from desk.store import read_json  # noqa: E402

NY = "America/New_York"
STATE = ROOT / "state" / "live_limit_check"
TOL = SD.StockDeployment.LIMIT_TOLERANCE


def say(t=""):
    print(t, flush=True)


def build(args):
    s = SETTINGS.load()
    if not str(s.account_id).upper().startswith("DU"):
        raise SystemExit(f"account {s.account_id} is not a paper account (DU...) - refusing")
    if s.dry_run:
        raise SystemExit("config/settings.yaml has dry_run: true - no order would reach IBKR")
    STATE.mkdir(parents=True, exist_ok=True)
    SD.DIR = STATE                                        # own state: the desk's deployment files are untouched
    SD.JOURNAL = STATE / "journal.jsonl"
    DEP.STATE = STATE
    page = read_json(ROOT / "state" / "stockpat" / "config.json") or {}
    per = float(args.per if args.per is not None else page.get("max_position_usd") or 0)
    tot = float(args.total if args.total is not None else page.get("max_exposure_usd") or 0)
    hub = SD.StockHub(s.hub_url, s.hub_api_key, s.algo_id, s.account_id)
    if not hub.health():
        raise SystemExit(f"the Trading Hub at {s.hub_url} does not answer - start it (and TWS / IB Gateway) first")
    pct = float(args.stock_pct if args.stock_pct is not None else
                (page.get("max_stock_pct") if page.get("max_stock_pct") is not None else 50))
    desk = SimpleNamespace(cfg={"default_risk_usd": float(args.risk), "max_position_usd": per,
                                "max_exposure_usd": tot, "max_stock_pct": pct}, books={}, deps={})
    desk.exposure = lambda exclude=None, symbol=None: StockPatternDesk.exposure(desk, exclude, symbol)
    desk.room = lambda n, exclude=None: StockPatternDesk.room(desk, n, exclude)
    cards, _ = cat.load()
    stocks = sorted({c["stock"] for c in cards.values()})
    if args.stocks:
        stocks = [x.upper() for x in args.stocks.split(",")]
    stack = {}
    for x in (args.stack or "").split(","):
        if "=" in x:
            stack[x.split("=")[0].strip().upper()] = int(x.split("=")[1])
    stocks = sorted(stocks, key=lambda x: (-stack.get(x, 1), x))   # the stacked stock first: it meets its own cap
    for sym in stocks:
        ids = [k for k, c in sorted(cards.items()) if c["stock"] == sym and c["engine"] == "patterns"]
        for cid in ids[:max(1, stack.get(sym, 1))]:
            c = cards[cid]
            d = SD.StockDeployment({"id": f"limitcheck-{cid}", "strategy": cid, "market": sym,
                                    "qty": c["default_qty"], "enabled": True, "risk_usd": float(args.risk)},
                                   c, L.make(c), SD.StockMarket(sym), hub, s)
            d.desk = desk
            d.notify = lambda t, level="info": say(f"    [{level}] {t}")
            d.others_held = (lambda dd=d: sum(o.held for o in desk.deps.values()
                                              if o is not dd and o.market.symbol == dd.market.symbol))
            desk.deps[d.id] = d
    return s, hub, desk, per, tot


def live_price(hub, d):
    spec = d.market.contract()
    con_id = hub.qualify(spec)
    if not con_id:
        return None, None
    for _ in range(5):
        q = hub.prices([d.market.contract(con_id=con_id)]).get(int(con_id)) or {}
        v = q.get("last")
        if (not v or v <= 0) and q.get("bid") and q.get("ask"):
            v = (float(q["bid"]) + float(q["ask"])) / 2
        if v and v > 0 and not q.get("stale"):
            return int(con_id), float(v)
        time.sleep(1.5)
    return int(con_id), None


def ibkr_shares(hub, d):
    pos = hub.positions(d.market.broker_symbol, account=d.trade_account) or []
    n = 0
    for p in pos:
        if int(p.get("con_id") or 0) == int(d.pos_con_id or -1):
            a = [x for x in p.get("accounts") or [] if x.get("account") == d.trade_account]
            n = int(round(float(a[0]["qty"]))) if a else int(round(float(p.get("total_qty") or p.get("qty") or 0)))
    return n


def wait_orders(deps, secs):
    end = time.time() + secs
    while time.time() < end and any(d.order or (d.trade and d.held != d.target()) for d in deps):
        for d in deps:
            d.sync()
        time.sleep(2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--place", action="store_true", help="send the orders (paper account only)")
    ap.add_argument("--close", action="store_true", help="after --place: close the test positions")
    ap.add_argument("--close-only", action="store_true", help="close the positions an earlier run left open")
    ap.add_argument("--per", type=float, help="max $ per trade for this run (default: the page's)")
    ap.add_argument("--total", type=float, help="limit for all open positions for this run (default: the page's)")
    ap.add_argument("--stock-pct", type=float, help="most %% of the total in one stock (default: the page's, 50)")
    ap.add_argument("--risk", type=float, default=1000.0, help="$ risk per trade (default 1000, the backtest's)")
    ap.add_argument("--stop-pct", type=float, default=0.3, help="stop distance %% (tight = many shares wanted)")
    ap.add_argument("--stocks", help="comma list (default: every stock of the Stock Patterns page)")
    ap.add_argument("--stack", help="several strategies on one stock at once, e.g. TSLA=3 (tests the per-stock limit)")
    ap.add_argument("--anytime", action="store_true", help="allow placing outside regular hours (pre-market prices)")
    args = ap.parse_args()
    s, hub, desk, per, tot = build(args)
    deps = list(desk.deps.values())
    now_et = pd.Timestamp.now(tz=NY).tz_localize(None).to_pydatetime()
    rth = bool(hours.minutes_open(now_et))
    say(f"account {s.account_id} (paper) | New York {now_et:%a %H:%M} {'(market open)' if rth else '(MARKET CLOSED)'}")
    say(f"limits: max $ per trade {per:,.0f} | all open together {tot:,.0f} (0 = none) | one stock "
        f"{desk.cfg['max_stock_pct']:g}% of that | tolerance {TOL:.0%} | "
        f"risk ${args.risk:,.0f}, stop {args.stop_pct}%")
    if args.close_only:
        return close_left(hub, desk)
    if args.place and not rth and not args.anytime:
        raise SystemExit("placing is for regular hours (9:30-16:00 New York): the desk never trades outside them "
                         "(--anytime: pre-market, 4:00-9:30)")

    # ---- 1. the same candle for every stock: sizing (each sees the entries decided before it)
    say(f"\n{'stock':6} {'price':>9} {'wanted':>7} {'sized':>6} {'$ sized':>10}  note")
    when = pd.Timestamp.now(tz="UTC").isoformat()
    for d in deps:
        cid, px = live_price(hub, d)
        if not cid:
            say(f"{d.market.symbol:6} {'-':>9}  IBKR does not know it ({hub.last_error})")
            continue
        if px is None:
            say(f"{d.market.symbol:6} {'-':>9}  no live price (market data) - skipped")
            continue
        d.signal_px = d.trade_px = px
        d.pos_con_id = cid
        held_before = ibkr_shares(hub, d)
        d.pos_con_id = None
        d._before = held_before - sum(o.held for o in deps if o is not d and o.market.symbol == d.market.symbol)
        side = -1 if held_before < 0 else 1
        stop = d.market.round_tick(px * (1 - side * args.stop_pct / 100))
        wanted = math.floor(args.risk / abs(px - stop))
        p = Plan(side=side, kind="market", level=px, anchor=f"limitcheck-{uuid.uuid4().hex[:8]}", signal_time=when,
                 after=when, stop=stop, final=True, session=int(time.time() // 86400), tp_mode="r", tp_r=2.0)
        d._enter(p, px, when, (cid, None))
        n = sum(d.trade.q) if d.trade else 0
        note = "SKIPPED: no room left (total / this stock)" if not n else ("cut by the limits" if n < wanted else "")
        say(f"{d.market.symbol:6} {px:9.2f} {wanted:7d} {n * side:6d} {n * px:10,.0f}  {note}"
            f"{'  (account holds ' + str(held_before) + ')' if held_before else ''}")
    say(f"total sized: ${StockPatternDesk.exposure(desk):,.0f}")
    if not args.place:
        say("\ncheck only - nothing was sent. Add --place (market hours) to send these orders to the paper account.")
        return

    # ---- 2. the orders (opening_check runs right before each one), the fills, the trim after a fill
    live = [d for d in deps if d.trade]
    say(f"\nsending {len(live)} orders to {s.account_id} ...")
    for d in live:
        d.sync()
    wait_orders(live, s.entry_wait_seconds + 30)
    time.sleep(3)

    # ---- 3. verify at IBKR
    say(f"\n{'stock':6} {'shares':>6} {'IBKR':>6} {'fill':>9} {'value':>10} {'limit+tol':>10}  result")
    bad, total = [], 0.0
    for d in deps:
        if not d.pos_con_id and not d.held:
            continue
        fill = (d.meta or {}).get("entry_fill") or d.trade_px or 0.0
        v = abs(d.held) * fill
        total += v
        at_ibkr = ibkr_shares(hub, d) - getattr(d, "_before", 0) - d.others_held()   # this strategy's own
        hard = per * (1 + TOL) if per > 0 else float("inf")
        ok = v <= hard + 1e-6
        if not ok:
            bad.append(d.market.symbol)
        say(f"{d.market.symbol:6} {d.held:6d} {at_ibkr:6d} {fill:9.2f} {v:10,.0f} {hard:10,.0f}  "
            f"{'OK' if ok else 'OVER THE LIMIT'}{'' if at_ibkr >= d.held else '  (IBKR shows fewer - check TWS)'}"
            f"{'  ' + d.error if d.error else ''}")
    pct = float(desk.cfg.get("max_stock_pct") or 0)
    if tot > 0 and pct > 0:
        hard_stk = tot * pct / 100 * (1 + TOL)
        for sym in sorted({d.market.symbol for d in deps}):
            v = sum(abs(d.held) * ((d.meta or {}).get("entry_fill") or d.trade_px or 0.0)
                    for d in deps if d.market.symbol == sym)
            if v > hard_stk + 1e-6:
                bad.append(f"{sym} (stock)")
            if sum(1 for d in deps if d.market.symbol == sym) > 1:
                say(f"{sym} all its strategies together ${v:,.0f} vs {pct:g}% of the total + tolerance "
                    f"${hard_stk:,.0f}: {'OK' if v <= hard_stk + 1e-6 else 'OVER THE LIMIT'}")
    hard_tot = tot * (1 + TOL) if tot > 0 else float("inf")
    if total > hard_tot + 1e-6:
        bad.append("TOTAL")
    say(f"total ${total:,.0f} vs limit+tolerance ${hard_tot:,.0f}: {'OK' if total <= hard_tot + 1e-6 else 'OVER THE LIMIT'}")
    json.dump({k: {"con_id": d.pos_con_id, "held": d.held} for k, d in desk.deps.items() if d.held},
              open(STATE / "open_positions.json", "w"), indent=1)
    say("\nRESULT: " + ("PASS - every position and the total inside the limits" if not bad
                        else f"FAIL - over the limit: {', '.join(bad)}"))
    if args.close:
        close(live)


def close(deps):
    say("\nclosing the test positions ...")
    for d in deps:
        if d.trade and d.held:
            d.close_now("manual")
    wait_orders(deps, 90)
    for d in deps:
        if d.held:
            say(f"  {d.market.symbol}: still {d.held} shares - close it in TWS")
    say("closed." if not any(d.held for d in deps) else "")


def close_left(hub, desk):
    left = read_json(STATE / "open_positions.json") or {}
    if not left:
        say("nothing recorded as left open")
        return
    for k, v in left.items():
        d = desk.deps[k]
        sym, n = d.market.symbol, int(v["held"])
        d.pos_con_id = int(v["con_id"])
        key = hub.order_key(f"limitcheck_close_{uuid.uuid4().hex[:8]}", d.trade_account)
        res = hub.submit(key, d.market.contract(con_id=d.pos_con_id), "SELL" if n > 0 else "BUY", abs(n),
                         exit_=True, account=d.trade_account)
        say(f"  {sym}: {'SELL' if n > 0 else 'BUY'} {abs(n)} -> {res}")
    (STATE / "open_positions.json").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
