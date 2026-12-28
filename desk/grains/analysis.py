"""P&L analysis of the Grains page: every real fill (state/grains/fills.jsonl) -> round-trip trades -> the performance of
one sub-strategy, one combined strategy, or everything together. Money = real fill prices x $ per point; commissions are
not known here and not taken off."""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("desk.grains")


def read_fills(path: Path) -> List[dict]:
    out = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                log.warning("fills.jsonl: a broken line is ignored")
    return out


def round_trips(fills: List[dict]) -> List[dict]:
    """flat -> flat per sub-strategy; the last one can still be open (exit None)"""
    cur: Dict[str, dict] = {}; out = []
    for f in fills:
        s = f["sub"]; t = cur.get(s)
        if t is None:
            t = cur[s] = dict(sub=s, group=f["group"], inst=f["inst"], side=1 if f["qty"] > 0 else -1, qty=0, entry=f["t"], exit=None, pnl=0.0,
                              _in=0.0, _out=0.0, _nout=0, why="", how=f["why"])
            out.append(t)
        if (f["qty"] > 0) == (t["side"] > 0):
            t["qty"] += abs(f["qty"]); t["_in"] += abs(f["qty"]) * (f["px"] or 0.0)
        else:
            t["_out"] += abs(f["qty"]) * (f["px"] or 0.0); t["_nout"] += abs(f["qty"])
        t["pnl"] += f["real"]; t["why"] = f["why"]
        if f["pos"] == 0:
            t["exit"] = f["t"]; del cur[s]
    for t in out:
        i, o, n = t.pop("_in"), t.pop("_out"), t.pop("_nout")
        t["avg_in"] = i / t["qty"] if t["qty"] else None; t["avg_out"] = o / n if n else None; t["pnl"] = round(t["pnl"], 2)
    return out


def _hours(t: dict) -> float:
    return (dt.datetime.fromisoformat(t["exit"]) - dt.datetime.fromisoformat(t["entry"])).total_seconds() / 3600


def stats(T: List[dict]) -> dict:
    """closed trades in exit order"""
    p = [t["pnl"] for t in T]; win = [x for x in p if x > 0]; los = [x for x in p if x < 0]
    eq = peak = dd = 0.0
    for x in p:
        eq += x; peak = max(peak, eq); dd = max(dd, peak - eq)
    days: Dict[str, float] = {}
    for t in T:
        days[t["exit"][:10]] = days.get(t["exit"][:10], 0.0) + t["pnl"]
    n = len(p); mean = lambda v: round(sum(v) / len(v), 2) if v else None                    # noqa: E731
    return dict(trades=n, net=round(sum(p), 2), win=round(100 * len(win) / n, 1) if n else None, pf=round(sum(win) / -sum(los), 2) if los else None,
                avg=mean(p), avg_win=mean(win), avg_loss=mean(los), best=max(p) if p else None, worst=min(p) if p else None, dd=round(dd, 2),
                nd=round(sum(p) / dd, 2) if dd > 0 else None, long=round(sum(t["pnl"] for t in T if t["side"] > 0), 2),
                short=round(sum(t["pnl"] for t in T if t["side"] < 0), 2), n_long=sum(t["side"] > 0 for t in T), hours=mean([_hours(t) for t in T]),
                days=len(days), days_up=sum(v > 0 for v in days.values()), best_day=round(max(days.values()), 2) if days else None,
                worst_day=round(min(days.values()), 2) if days else None)


def report(fills: List[dict], groups: List[dict], scope: str, days: int, now: dt.datetime, open_pl: Dict[str, Optional[float]],
           enabled_since: Dict[str, Optional[str]], words: Optional[dict] = None) -> dict:
    """scope: all | group:<id> | sub:<id>. days: only trades closed in the last N days (0 = everything)."""
    today: Dict[str, float] = {}
    for f in fills:
        if f["t"][:10] == now.date().isoformat():
            today[f["sub"]] = today.get(f["sub"], 0.0) + f["real"]
    T = round_trips(fills)
    for t in T:
        if not t["exit"]:
            t["open"] = open_pl.get(t["sub"])
    return summary(T, groups, scope, days, now, open_pl, enabled_since, today, words)


def summary(T: List[dict], groups: List[dict], scope: str, days: int, now: dt.datetime, open_pl: Dict[str, Optional[float]],
            enabled_since: Dict[str, Optional[str]], today: Dict[str, float], words: Optional[dict] = None) -> dict:
    """the page's panel from round-trip trades (also used by the Stock Patterns page)"""
    words = words or dict(all="All combined strategies", groups="Combined strategies", subs="Every strategy")
    kind, _, key = scope.partition(":")
    G = {g["id"]: g for g in groups}; subs = {s["id"]: (s, g) for g in groups for s in g["subs"]}
    if kind == "all":
        ids, title, ref = list(subs), words["all"], None
    elif kind == "group" and key in G:
        ids, title, ref = [s["id"] for s in G[key]["subs"]], G[key]["name"], G[key]["ref"]
    elif kind == "sub" and key in subs:
        ids, title, ref = [key], subs[key][0].get("name", key), subs[key][0]["ref"]
    else:
        raise KeyError(scope)
    want = set(ids); since = (now - dt.timedelta(days=days)).isoformat() if days else ""
    T = [t for t in T if t["sub"] in want]; mean_r = lambda C: (lambda v: round(sum(v) / len(v), 2) if v else None)([t["r"] for t in C if t.get("r") is not None])   # noqa: E731
    closed = sorted((t for t in T if t["exit"] and t["exit"] >= since), key=lambda t: t["exit"])
    curve, eq = [], 0.0
    for t in closed:
        eq += t["pnl"]; curve.append([t["exit"], round(eq, 2), t["pnl"], t["sub"]])

    def row(id_, name, members, r):
        c = [t for t in closed if t["sub"] in members]; s = stats(c)
        o = [open_pl.get(m) for m in members if open_pl.get(m) is not None]
        return dict(id=id_, name=name, trades=s["trades"], net=s["net"], win=s["win"], pf=s["pf"], avg=s["avg"], dd=s["dd"], open=round(sum(o), 2) if o else None,
                    bt_avg=r.get("avg"), bt_win=r.get("win"), bt_pf=r.get("pf"), bt_month=r.get("m3_net"),
                    today=round(sum(today.get(m, 0.0) for m in members), 2), r=mean_r(c), bt_r=r.get("r"))
    by_group = [row(f"group:{g['id']}", g["name"], {s["id"] for s in g["subs"]}, g["ref"]) for g in groups] if kind == "all" else []
    by_sub = [row(f"sub:{i}", subs[i][0].get("name", i), {i}, subs[i][0]["ref"]) for i in ids] if kind != "sub" else []
    for L in (by_group, by_sub):
        L.sort(key=lambda r: (-(r["net"] + (r["open"] or 0.0)), -r["trades"], r["name"]))
    ons = [enabled_since.get(i) for i in ids if enabled_since.get(i)]
    op = [open_pl[i] for i in ids if open_pl.get(i) is not None]
    return dict(scope=scope, title=title, days=days, stats=stats(closed), open_pl=round(sum(op), 2) if op else None, open_trades=sum(not t["exit"] for t in T), curve=curve,
                by_group=by_group, by_sub=by_sub, ref=ref, since=min(ons) if ons else None, trades=closed[::-1][:200],
                open_list=sorted((t for t in T if not t["exit"]), key=lambda t: t["entry"] or "", reverse=True), today=round(sum(today.get(i, 0.0) for i in ids), 2),
                words=words, avg_r=mean_r(closed),
                rules=subs[key][0]["y"] if kind == "sub" else None)
