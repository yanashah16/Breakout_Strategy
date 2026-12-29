"""REAL ORDERS on a PAPER account: the SPX Options desk with the real hub, real quotes and invented futures signals, one lot each.
Own state folder and hub name; the running Pattern Desk is not touched. Refuses any account that is not a DU... paper account.

    python tests/live_optcombo_check.py            (about 5 minutes, while SPX options trade)
At the end the account holds exactly what it held before, or the script says what is left."""
import datetime as dt
import sys
import tempfile
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from desk import settings as S  # noqa: E402
from desk.optcombo import desk as D  # noqa: E402
from desk.premium.strikes import option  # noqa: E402

s = S.load(); s.algo_id = "pd_livetest"; s.dry_run = False; s.reconcile_minutes = 5
if not str(s.account_id).startswith("DU"):
    sys.exit("not a paper account: stopped")
ACCT = s.account_id
D.DIR = Path(tempfile.mkdtemp(prefix="optcombo_live_")); (D.DIR / "defs.json").write_text(__import__("json").dumps([
    dict(id="sell", name="Sell", market="ES", kind="sell", members=["a", "b"], ref={}), dict(id="buy", name="Buy", market="ES", kind="buy", members=["a", "b"], ref={})]))
D.LIST = D.DIR / "defs.json"


class Signals:
    names, missing, now = {"a": "A", "b": "B"}, [], {}
    def __init__(self, *a, **k): pass
    def get(self, m): return Signals.now.get(m)
    def want(self, n): pass
    def tick(self): pass
    def problem(self, m): return ""
    start = stop = tick


D.SignalBook = Signals
T0 = time.time(); results = []


def say(*a): print(f"[{time.time() - T0:5.0f}s]", *a, flush=True)


ENG = SimpleNamespace(s=s, event=lambda t, l="info": say("   ", l, "|", t), _check_account=lambda a: a)
d = D.OptComboDesk(ENG)
HUB = d.hub


def pos(): return {int(p["con_id"]): sum(int(round(float(a["qty"]))) for a in p.get("accounts") or [] if a.get("account") == ACCT) for p in HUB.positions("SPX", account=ACCT, sec_type="OPT") or []}


def nz(x): return {k: v for k, v in x.items() if v}


def loop(until, secs=120):
    t = time.time()
    while time.time() - t < secs:
        d.cycle()
        if until(): return True
        time.sleep(0.7)
    return False


def check(name, ok, info=""): results.append((name, bool(ok))); say("PASS" if ok else "FAIL", name, info)
def signal(m, side): Signals.now[m] = dict(id=f"{m}{time.time()}", side=side, opened=d.clock().isoformat())
def full(u): return not u.st["order"] and u.qty("main") and (not u.sell or u.qty("hedge")) and not u.st["close"]
def of(c, m): return next((u for u in d.units if u.st["combo"] == c and u.st["member"] == m), None)
def same():                                     # IBKR's position against ours
    want = dict(BEFORE)
    for u in d.units:
        for x in u.legs(): want[x["con_id"]] = want.get(x["con_id"], 0) + x["qty"]
    for x in d.left: want[x["con_id"]] = want.get(x["con_id"], 0) + x["qty"]
    for _ in range(10):
        got = nz(pos())
        if got == nz(want): return True
        time.sleep(1)
    say("    IBKR", got, "desk", nz(want)); return False


def tests():
    global d
    now = d.clock(); say("New York", now, "| SPX options open:", D.market_open(now, True))
    d._link(True); d._expiry_list(); check("hub link and expiry list", d.linked and d.registered and d.expiries, d.expiries[:3])
    for c in ("sell", "buy"): d.set_enabled(c, True)
    t = time.time(); signal("a", 1)
    ok = loop(lambda: all((u := of(c, "a")) and full(u) for c in ("sell", "buy")), 150)
    u, b = of("sell", "a"), of("buy", "a"); check("bullish: sell = put + hedge, buy = call", ok and u.right == "P" and b.right == "C", f"{time.time() - t:.0f} s")
    if not ok: return
    m, h = u.st["main"], u.st["hedge"]
    check("strikes", 40 <= m["delta"] <= 60 and 2 <= h["delta"] <= 10 and h["strike"] < m["strike"] and 40 <= b.st["main"]["delta"] <= 60 and m["expiry"] == h["expiry"] == d.expiry_after(D.session_day(d.clock()), 1),
          f"put {m['strike']:g} ({m['delta']}), hedge {h['strike']:g} ({h['delta']}), call {b.st['main']['strike']:g} ({b.st['main']['delta']}), expiry {m['expiry']}")
    check("quantities and IBKR positions", (m["qty"], h["qty"], b.st["main"]["qty"]) == (-1, 1, 1) and same())
    check("P&L on the page", u.pnl() is not None and abs(u.pnl()) < 500, u.pnl()); d._reconcile(); check("position check finds no fault", not u.st["attention"] and not b.st["attention"])
    # restart in the middle
    d.save(); d = D.OptComboDesk(ENG); loop(lambda: False, 4); u, b = of("sell", "a"), of("buy", "a")
    check("restart: same trades, no new order", u and b and full(u) and full(b) and same())
    # decay: pretend the option was opened at ten times its price
    old = u.st["main"]["con_id"], u.st["hedge"]["con_id"]; u.st["main"]["entry"] *= 10; t = time.time(); n = u.st["segs"]
    loop(lambda: d.units and of("sell", "a").st["segs"] > n and full(of("sell", "a")), 150); u = of("sell", "a")
    check("85 % decay: closed and opened again", u.st["segs"] == n + 1 and full(u) and same(), f"{time.time() - t:.0f} s")
    # the short signal while the long one is on; the position nets at IBKR when the same option is used
    signal("b", -1); ok = loop(lambda: all((x := of(c, "b")) and full(x) for c in ("sell", "buy")), 150)
    check("bearish: sell = call + hedge above, buy = put", ok and of("sell", "b").right == "C" and of("sell", "b").st["hedge"]["strike"] > of("sell", "b").st["main"]["strike"] and of("buy", "b").right == "P" and same())
    # hedge worth next to nothing: stays
    x = of("sell", "b"); x.st["hedge"]["entry"] *= 100; Signals.now.pop("b"); ok = loop(lambda: not of("sell", "b") and not of("buy", "b"), 120)
    check("signal ends: short bought back, decayed hedge left without an order", ok and len(d.left) == 1 and same())
    # an order that waits is cancelled when its signal ends
    d.edit("buy", dict(own_secs=200, mid_secs=0, cross=False)); signal("b", 1); ok = loop(lambda: (y := of("buy", "b")) and y.st["order"] and y.st["order"]["acked"], 60)
    Signals.now.pop("b"); ok2 = loop(lambda: not of("buy", "b") and not of("sell", "b"), 90); check("waiting limit order is cancelled when the signal ends", ok and ok2 and same()); d.edit("buy", D.DEFAULTS | {})
    # 1 DTE -> next expiry: the option's expiry day is pretended by the clock
    b = of("buy", "a"); e = b.st["main"]["expiry"]; b.st["close"] = "expiry"; b.st["main"] and None
    ok = loop(lambda: of("buy", "a") and of("buy", "a").st["segs"] == 2 and full(of("buy", "a")), 120); check("roll on the expiry day: close, then open", ok and same())
    # somebody closes the position in TWS
    x = of("buy", "a").st["main"]; o = HUB.order(HUB.order_key(f"byhand{int(time.time())}", ACCT), option(x["expiry"], x["right"], x["strike"], x["con_id"]), "SELL", 1, True, ACCT); HUB.submit_batch(o["order_key"], [o])
    time.sleep(6); d.forget_broker(); n = len(list(d.fills.read_text().splitlines())); d.set_enabled("buy", False, "close_now"); loop(lambda: (y := of("buy", "a")) and y.st["attention"], 40)
    y = of("buy", "a"); check("closed by hand in TWS: no order, asks", y and y.st["attention"] and len(d.fills.read_text().splitlines()) == n)
    if y: d.resolve_attention(y.st["id"], "closed_by_hand")
    check("'I closed it by hand'", not of("buy", "a") and same())
    # stop button: close now; hedge at once
    d.set_enabled("sell", False, "close_now"); t = time.time(); ok = loop(lambda: not d.units, 90); check("stop with 'close now'", ok and same(), f"{time.time() - t:.0f} s")
    check("history", len(d.history()) == 4, [(r["name"], r["what"], r["result"], r["pnl"]) for r in d.history()])


BEFORE = nz(pos()); say("before:", BEFORE)
try:
    tests()
except Exception:  # noqa: BLE001
    traceback.print_exc(); check("no exception", False)
finally:                                        # back to where the account was
    Signals.now.clear(); d.close_all(); loop(lambda: not d.units, 100)
    for x in list(d.left):
        o = HUB.order(HUB.order_key(f"left{x['con_id']}{int(time.time())}", ACCT), option(x["expiry"], x["right"], x["strike"], x["con_id"]), "SELL", x["qty"], True, ACCT); HUB.submit_batch(o["order_key"], [o])
    time.sleep(8); rest = {k: v - BEFORE.get(k, 0) for k, v in pos().items() if v != BEFORE.get(k, 0)}
    say("after, compared with before:", rest or "nothing left"); d._deregister()
    bad = [n for n, ok in results if not ok]; say(f"{len(results) - len(bad)} of {len(results)} passed", bad or "")
