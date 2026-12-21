"""The Grains desk alone against the REAL Trading Hub (paper account only), without the other desks.

    python tests/live_grains_check.py data                      contracts, quotes, history of every market; no orders
    python tests/live_grains_check.py orders [SYM ...]          1 contract per open market: buy, rest a stop, move it, exit, check IBKR
    python tests/live_grains_check.py run <minutes> [GROUP ...] the strategies themselves, switched on; at the end everything is
                                                                closed and compared with the account
State goes to state/grains_check (not the page's own). Refuses an account that does not start with DU.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from desk import markets as mkts  # noqa: E402
from desk import settings  # noqa: E402
from desk.grains import desk as D  # noqa: E402
from desk.grains.runner import Runner  # noqa: E402
from desk.grains.sessions import is_open  # noqa: E402


def make():
    s = settings.load()
    D.DIR = ROOT / "state" / "grains_check"; D.CONFIG = D.DIR / "config.json"; D.FILLS = D.DIR / "fills.jsonl"
    G = D.GrainDesk(SimpleNamespace(s=s))
    a = G.hub.accounts() or {}
    if not s.account_id.startswith("DU") or a.get("managed") != [s.account_id]:
        sys.exit(f"not a paper account, or not the only one: settings {s.account_id}, IBKR {a.get('managed')}")
    print(f"account {s.account_id} (paper), dry_run {s.dry_run}")
    return G


def account_qty(G, syms):
    pos = G.hub.positions() or []
    out = {}
    for p in pos:
        if p["symbol"] in syms:
            out[p["symbol"], str(p["expiry"])[:6]] = out.get((p["symbol"], str(p["expiry"])[:6]), 0) + p["total_qty"]
    return {k: v for k, v in out.items() if v}


def calls(G):
    n = sum(v[0] for v in G.hub.stats.values())
    print(f"hub calls: {n}  " + "  ".join(f"{k} {v[0]} (avg {1000 * v[1] / v[0]:.0f} ms{f', {v[3]} failed' if v[3] else ''})" for k, v in sorted(G.hub.stats.items(), key=lambda kv: -kv[1][0])))


def syms_of(G):
    return sorted({g["inst"] for g in G.groups})


def warm(G, syms):
    for s in syms:
        t0 = time.time(); m = mkts.get(s); e = G.front(s); c = G.contract(s, e)
        if not c:
            print(f"  {s}: IBKR does not know {mkts.label(s, e)} on {m.exchange}"); continue
        b = D.GrainBook(s, m.exchange, e, m.tick); ok = b.warmup(G.hub)
        if not ok:
            print(f"  {s}: NOT READY - {b.problem}"); continue
        G.books[s] = b; G._quotes([s]); G._quotes([s]); w = b.window(); last = w.t.iloc[-1].tz_convert(D.NY)
        gaps = w.t.diff().dt.total_seconds().div(3600); jump = (w.open - w.close.shift()).abs() / w.close_raw * 100
        print(f"  {s} {mkts.label(s, e)} con_id {c['con_id']}: {len(w):,} rows from {w.t.iloc[0]:%Y-%m-%d}, last minute {last:%m-%d %H:%M}, longest gap {gaps.max():.0f} h, "
              f"largest bar-to-bar jump in 30 days {jump[w.t >= w.t.iloc[-1] - D.pd.Timedelta(days=30)].max():.1f}%, quote {G._quote(s, e)}, stream {b.current_price}, series {b.series_month}, {time.time() - t0:.0f}s", flush=True)


def orders(G, syms):
    bad = 0
    for s in syms:
        now = D.now_ny()
        if not is_open(s, now):
            print(f"  {s}: market closed now"); continue
        if s not in G.books:
            bad += 1; continue
        G._quotes([s]); m = mkts.get(s); g = next(x for x in G.groups if x["inst"] == s)
        r = Runner(dict(id=f"check-{s}", max_day=9), g, G.broker, {}, m.point_value); G.runners[r.id] = r; r.enabled = r.on = True
        before = account_qty(G, [s]); px = G.price(s); log = []
        ok = r._enter(1, 1, "check", px - 60 * m.tick, [], "check buy", now); log.append(f"buy {r.st['avg']}")
        time.sleep(3); G.broker._active_at = -1e9; st = G.stops.get(r.id) or {}; o = G.hub.order_status(st.get("key", "")) if st else {}
        log.append(f"stop {st.get('px')} {(o or {}).get('status')}"); placed = (o or {}).get("status") == "PLACED"
        r.st["stop"] = px - 80 * m.tick; st["moved"] = 0.0; r._sync_stop(); time.sleep(2); o = G.hub.order_status(st["key"]) if st.get("key") else {}
        moved = abs(float((o or {}).get("stop_price") or 0) - (px - 80 * m.tick + G.basis(s, r.st["expiry"]))) <= m.tick + 1e-9; log.append(f"moved to {(o or {}).get('stop_price')}")
        key = st.get("key"); done = r._go(0, "check exit", D.now_ny())
        for _ in range(3):
            if r.st["pos"] == 0:
                break
            time.sleep(2); done = r._go(0, "check exit again", D.now_ny())
        time.sleep(3); after = account_qty(G, [s]); left = (G.hub.order_status(key) or {}).get("status") if key else None
        log.append(f"sold, P&L ${r.st['real']:.2f}; stop now {left}; account {before} -> {after}")
        good = ok and placed and moved and done and r.st["pos"] == 0 and left == "CANCELLED" and before == after
        bad += not good; print(f"  {s} {'OK  ' if good else 'FAIL'} " + " | ".join(log) + (f"  note: {r.st['note']}" if r.st["note"] else ""), flush=True)
        del G.runners[r.id]
    print("all good" if not bad else f"{bad} market(s) failed")


def run(G, minutes, groups):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    start_qty = account_qty(G, syms_of(G)); G.running = True; G.hub.register()
    import threading
    for fn in (G._vix_loop, G._warm_loop, G._run):
        threading.Thread(target=fn, daemon=True).start()
    for g in G.groups:
        G.set_enabled(g["id"], not groups or g["id"] in groups)
    end = time.time() + 60 * minutes; stopf = D.DIR / "STOP"
    n0 = 0
    while time.time() < end and not stopf.exists():
        time.sleep(60)
        n = sum(v[0] for v in G.hub.stats.values()); held = {k: r.st["pos"] for k, r in G.runners.items() if r.st["pos"]}
        notes = {k: r.st["note"] for k, r in G.runners.items() if r.st["note"]}
        print(f"--- {D.now_ny():%H:%M:%S} ready {sorted(G.books)} warming {G.warming} problems { {k: v for k, v in G.problems.items() if v} } | {len(held)} held, {sum(1 for r in G.runners.values() if r.st['entries'])} armed, "
              f"{len(G.fills)} fills | {n - n0} hub calls/min | eval {G.eval_secs} | notes {notes}", flush=True); n0 = n
    stopf.unlink(missing_ok=True)
    print("closing everything", flush=True); G.close_all(); time.sleep(5)
    G.stop(); calls(G)
    left = {k: r.st["pos"] for k, r in G.runners.items() if r.st["pos"]}; end_qty = account_qty(G, syms_of(G))
    work = [k for k in (G.hub._call("GET", "/orders/active") or {}).get("orders", {}) if "_grains_" in k]
    print(f"left in the desk {left}; account before {start_qty}, after {end_qty}; grain orders still working {work}")
    A = G.analysis("all", 0); print(json.dumps(A["stats"])); [print("  ", t["sub"], t["side"], t["qty"], t["entry"][11:], t["exit"][11:], t["avg_in"], t["avg_out"], t["pnl"], t["how"], "->", t["why"]) for t in A["trades"]]


if __name__ == "__main__":
    what = sys.argv[1]; G = make(); a = sys.argv[2:]
    if what == "run":
        run(G, float(a[0]), a[1:])
    else:
        S = [x for x in a if x in syms_of(G)] or syms_of(G); warm(G, S)
        if what == "orders":
            orders(G, S)
        calls(G)
