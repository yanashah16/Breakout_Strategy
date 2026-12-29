"""REAL ORDERS on a PAPER account: the whole SPX Options page (real futures signals, real engine, real hub, the web page on port 8077),
all seven strategies on, one lot per signal, at most 3 lots each. Own state folder; none of the desk's other strategies runs.
    python tests/live_optcombo_full.py [minutes]        everything is closed at the end"""
import collections, json, shutil, sys, tempfile, threading, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
import requests, uvicorn
from desk import bars as B, deployment as DEP, engine as E, rollrule as RR, settings as S
from desk.grains import series as GS
from types import SimpleNamespace
import pandas as pd
from desk import logic as L
from desk.logic.base import Plan
from desk.meanrev import desk as M
from desk.optcombo import desk as D, signals as SG
from desk.web.api import build


def main():
    s = S.load(); s.algo_id = "pd_livefull"; s.dry_run = False
    if not str(s.account_id).startswith("DU"): sys.exit("not a paper account: stopped")
    import socket
    with socket.socket() as k:                      # a second copy would trade the same signals again under the same name
        if k.connect_ex(("127.0.0.1", 8077)) == 0: sys.exit("already running (port 8077): stopped")
    tmp = Path(tempfile.mkdtemp(prefix="optcombo_full_"))
    for n in ("contract_months.json", "desk_settings.json"):
        if (ROOT / "state" / n).exists(): shutil.copy(ROOT / "state" / n, tmp / n)
    RR.MONTHS_FILE, RR.SETTINGS_FILE = tmp / "contract_months.json", tmp / "desk_settings.json"
    DEP.STATE = E.STATE = tmp; DEP.JOURNAL = tmp / "journal.jsonl"; E.DEPLOYMENTS, E.EVENTS, E.ACCOUNT = tmp / "deployments.json", tmp / "events.jsonl", tmp / "account.json"
    (tmp / "bars").mkdir(); [shutil.copy(f, tmp / "bars") for f in (ROOT / "data/bars").glob("??.parquet")]     # as the real desk starts: with its own stored minutes
    B.DATA = GS.DATA = tmp; D.DIR = SG.DIR = tmp / "optcombo"
    T0 = time.time()
    def say(*a): print(time.strftime("%H:%M:%S"), *a, flush=True)
    eng = E.Engine(s); eng.deps.clear()          # (an empty state folder starts with the example strategies: out, before anything runs)
    ev = eng.event; eng.event = lambda t, level="info": (say(level, "|", t), ev(t, level))[1]
    # the original strategies next to the signals, in practice mode: both must see the same prices and find the same entries
    M.DIR = tmp / "meanrev"; quiet = SG.practice(s)
    page = M.MeanRevDesk(SimpleNamespace(s=quiet, rolls=getattr(eng, "rolls", None), siblings=eng.siblings))
    d = D.OptComboDesk(eng); acct = s.account_id
    orig = {}
    for m, g in d.signals.cards.items():
        o = DEP.Deployment({**g.cfg, "id": f"orig_{m}", "enabled": True}, g.card, L.make(g.card), g.market, SG._NoHub(), quiet)
        o.price_of = g.price_of; orig[m] = eng.guests[o.id] = o
    for k in ("MES", "MNQ"): page.set_enabled(k, True)
    def look(x): return ([(p.side, p.kind, p.level, p.stop, p.anchor) for p in x.plans], x.closed_bar, x.trade and (x.trade.side, x.meta.get("entry_fill"), x.meta.get("opened", "")[:16]), x.last_anchor)
    forced = {}; cmp = collections.Counter()
    def compare():
        with eng.lock:
            for m, g in d.signals.cards.items():
                if m in forced or not d.signals.seen.get(g.market.symbol): continue
                same = look(g) == look(orig[m]); cmp["cards same" if same else "cards DIFFERENT"] += 1; cmp["entry plans seen"] += len(g.plans); cmp["open trades seen"] += g.trade is not None
                if not same: say("DIFFERENT", m, look(g), look(orig[m]))
        for sym in ("MES", "MNQ"):
            a, b = page.books.get(sym), d.signals.mr.books.get(sym)
            if a and b:
                x, y = a.window(), b.window(); t = min(x.t.iloc[-1], y.t.iloc[-1]); x, y = (w[w.t <= t].reset_index(drop=True) for w in (x, y))
                same = len(x) == len(y) and bool((x.drop(columns="t").to_numpy(float) == y.drop(columns="t").to_numpy(float)).all()) and x.t.equals(y.t); cmp[f"{sym} same" if same else f"{sym} DIFFERENT"] += 1
    def force(m, side, dist):
        """a futures trade made up in one signal, at the live price: from here on everything is real"""
        g = d.signals.cards[m]
        with eng.lock:
            px, now = g.trade_px, pd.Timestamp.now(tz="UTC")
            p = Plan(side=side, kind="market", level=px, anchor=f"test{now}", signal_time=now.isoformat(), after=now.isoformat(), stop_ref=px - side * dist, atr=dist / 2, target_ref=dist * 5)
            p.tp_r, p.tp2_r, p.final, p.stop, p.entry_bar, p.valid_until = 3.0, 5.0, True, px - side * dist, now.isoformat(), (now + pd.Timedelta(minutes=5)).isoformat()
            con = (g.trade and None) or next((k for k, v in eng.px.items() if v == px), 1)
            g._enter(p, px, now.isoformat(), (con, "202703")); g.sync(); forced[m] = time.time()
        say("made up futures trade:", g.name, side, px, "->", d.signals.get(m))
    ready_at = None
    def pos(): return {int(p["con_id"]): n for p in d.hub.positions("SPX", account=acct, sec_type="OPT") or [] if (n := sum(int(round(float(a["qty"]))) for a in p.get("accounts") or [] if a.get("account") == acct))}
    before = pos(); assert not eng.deps, "other strategies would run"; eng.start(); page.start(); d.start(); app = build(eng, optcombo=d); srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8077, log_level="error")); threading.Thread(target=srv.run, daemon=True).start(); time.sleep(3)
    U = "http://127.0.0.1:8077/api/spx-options/"
    for r in requests.get(U + "state", timeout=20).json()["rows"]:
        a = requests.post(U + f"rows/{r['id']}", json={"max_lots": 3}, timeout=20).json(); b = requests.post(U + f"rows/{r['id']}/enable", json={"on": True}, timeout=20).json(); say(r["name"], a, b)
    last = 0; seen = {}; slow = 0
    try:
        while time.time() - T0 < 60 * float(sys.argv[1] if len(sys.argv) > 1 else 20):
            time.sleep(2)
            if ready_at is None and all(d.signals.problem(m) == "" for m in d.signals.members): ready_at = time.time(); say("all signals have their data")
            if ready_at and not forced and time.time() - ready_at > 240: force("sp-thrust-flag", 1, 22); force("nq-steady-flag", -1, 85); force("es-zone-retest-reverse", 1, 22); force("nq-big-move-flag", -1, 85)      # (all seven strategies get a trade)
            for m, at in forced.items():
                if at and time.time() - at > 420: forced[m] = 0; say("made up trade ends:", m); eng.lock.acquire(); d.signals.cards[m].drop(); eng.lock.release()
            t = time.time(); st = requests.get(U + "state", timeout=60).json(); slow = max(slow, time.time() - t)
            if time.time() - last > 60:
                last = time.time(); compare(); say("signals against the original strategies:", dict(cmp)); P = collections.Counter(m["problem"] for r in st["rows"] for m in r["members"]); H = pos(); W = collections.Counter(before)
                with d.lock:
                    for u in d.units:
                        for x in u.legs(): W[x["con_id"]] += x["qty"]
                    for x in d.left: W[x["con_id"]] += x["qty"]
                    busy = any(u.st["order"] for u in d.units)
                say(f"{st['now']} open {sum(len(r['units']) for r in st['rows'])} | signals without data: {dict((k or 'none', v) for k, v in P.items())} | IBKR = desk: {'order working' if busy else H == {k: v for k, v in W.items() if v}} | futures trades now {[m for m in d.signals.members if d.signals.get(m)]} | slowest answer {slow:.1f} s")
                for r in st["rows"]:
                    for u in r["units"]: say("    ", r["name"], "/", u["signal"], u["side"], u["status"]["text"], [(x["what"], x["qty"], x["entry"], x["now"], x["delta"]) for x in u["legs"]], u["pnl"], u["error"], u["attention"])
    finally:
        say("closing"); requests.post(U + "close-all", timeout=30); t = time.time()
        while d.units and time.time() - t < 180: time.sleep(2)
        for x in list(d.left):
            o = d.hub.order(d.hub.order_key(f"left{x['con_id']}{int(time.time())}", acct), D.option(x["expiry"], x["right"], x["strike"], x["con_id"]), "SELL", x["qty"], True, acct); d.hub.submit_batch(o["order_key"], [o])
        time.sleep(10); say("not closed:", [u.name for u in d.units], "| account compared with before:", {k: v - before.get(k, 0) for k, v in pos().items() if v != before.get(k, 0)} or "the same")
        for r in d.history(): say(r["name"], r["signal"], r["what"], r["rounds"], r["result"], r["pnl"])
        d.stop(); page.stop(); eng.stop(); say("signals against the original strategies:", dict(cmp))
        for a in ("pd_livefull", "pd_livefull_spxopt", "pd_livefull_optsignals", page.algo_id): d.hub._call("POST", "/algo/deregister", timeout=5, json={"algo_id": a})


if __name__ == "__main__":                      # (the engine's helper process imports this file again)
    main()
