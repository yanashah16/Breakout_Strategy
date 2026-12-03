"""What happened overnight? A summary of the Pattern Desk logs (desk/logsetup.py files).

    python tools/log_report.py                      yesterday + today (New York dates)
    python tools/log_report.py 2026-12-01           one day
    python tools/log_report.py 2026-11-30 2026-12-01
    python tools/log_report.py --since "2026-12-01 18:00"

Prints the report and saves it to logs/report-<first day>[_<last day>].md:
  1. process starts / stops and unclean stops (crash, kill, power loss, sleep)
  2. heartbeat: gaps (frozen / slept), hub or IBKR down periods, stale prices on open trades,
     memory, threads that disappeared
  3. errors and warnings grouped by message (numbers stripped), with first / last time and count
  4. crashes and tracebacks in full
  5. trades: entries, fills, exits, skips, cancels and the closed P&L
  6. rows that asked for attention
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections import OrderedDict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
LOGS = ROOT / "logs"
NY = ZoneInfo("America/New_York")
TRADE = re.compile(r"ENTER |REVERSE|filled @|stop filled|trade closed|entry SKIPPED|entry CANCELLED|exit leg|"
                   r"FLAG (LONG|SHORT)|BOX (LONG|SHORT)|EXIT ")
PNL = re.compile(r"P&L \$(-?[\d,]+\.?\d*)")


def days_between(a: str, b: str):
    d0, d1 = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    while d0 <= d1:
        yield d0.isoformat()
        d0 += dt.timedelta(days=1)


def read_jsonl(path: Path):
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def norm(msg: str) -> str:
    m = msg.splitlines()[0] if msg else ""
    m = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?", "<time>", m)
    m = re.sub(r"\b\d\d:\d\d(:\d\d)?\b", "<time>", m)
    m = re.sub(r"-?\d+(\.\d+)?", "#", m)
    return m[:220]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="*")
    ap.add_argument("--since", help='"YYYY-MM-DD HH:MM" New York time')
    ap.add_argument("--logs", default=str(LOGS))
    a = ap.parse_args()
    logs = Path(a.logs)
    today = dt.datetime.now(NY).date()
    since = a.since
    if since:
        first, last = since[:10], today.isoformat()
    elif len(a.days) == 1:
        first = last = a.days[0]
    elif len(a.days) >= 2:
        first, last = a.days[0], a.days[1]
    else:
        first, last = (today - dt.timedelta(days=1)).isoformat(), today.isoformat()
    days = list(days_between(first, last))

    ev = [e for d in days for e in read_jsonl(logs / f"events-{d}.jsonl")]
    hb = [h for d in days for h in read_jsonl(logs / f"heartbeat-{d}.jsonl")]
    if since:
        ev = [e for e in ev if e.get("t", "") >= since]
        hb = [h for h in hb if h.get("t", "") >= since]

    out = []
    p = out.append
    p(f"# Pattern Desk log report {first}" + (f" .. {last}" if last != first else "")
      + (f" (since {since})" if since else ""))
    p(f"_made {dt.datetime.now(NY):%Y-%m-%d %H:%M} New York - {len(ev)} log records, {len(hb)} heartbeats_\n")
    if not ev and not hb:
        p(f"No events-*.jsonl / heartbeat-*.jsonl for these days in {logs}.")

    # ---- 1. runs
    p("## 1. Process starts and stops")
    runs = [e for e in ev if e["logger"] == "desk.logs" and re.search(r"process st(art|op)|DID NOT STOP CLEANLY", e["msg"])]
    for e in runs:
        flag = "**" if e["level"] in ("ERROR", "CRITICAL") else ""
        p(f"- {e['t'][:19]} {flag}{e['msg']}{flag}")
    if not runs:
        p("- none in this period")

    # ---- 2. heartbeat
    p("\n## 2. Heartbeat")
    if hb:
        times = [dt.datetime.strptime(h["t"], "%Y-%m-%d %H:%M:%S") for h in hb]
        steps = [(times[i] - times[i - 1]).total_seconds() for i in range(1, len(times))]
        every = sorted(steps)[len(steps) // 2] if steps else 60
        gaps = [(times[i - 1], times[i], s) for i, s in zip(range(1, len(times)), steps) if s > 3 * every]
        p(f"- {len(hb)} heartbeats from {hb[0]['t']} to {hb[-1]['t']} (every ~{every:.0f} s)")
        p(f"- gaps (process frozen / killed / computer asleep): {len(gaps)}")
        for g0, g1, s in gaps:
            p(f"  - {g0:%m-%d %H:%M:%S} -> {g1:%m-%d %H:%M:%S}  ({s / 60:.1f} min)")
        # hub down periods
        p("- hub / IBKR down periods:")
        down, any_down = None, False
        for h in hb + [{"t": "9999", "hub": {"ok": True, "ibkr": True}}]:
            hub = h.get("hub") or {}
            bad = not (hub.get("ok") and hub.get("ibkr"))
            if bad and down is None:
                down = h
            elif not bad and down is not None:
                any_down = True
                end = h["t"] if h["t"] != "9999" else "end of log"
                p(f"  - {down['t']} -> {end}: {(down.get('hub') or {}).get('message')}")
                down = None
        if not any_down:
            p("  - none")
        # stale prices while a trade is open
        stale = OrderedDict()
        for h in hb:
            open_syms = {(r.get("id") or "").split("@")[-1].upper() for r in h.get("open") or []}
            for sym, age in (h.get("data_age_s") or {}).items():
                if age is not None and age > 120:
                    stale.setdefault(sym, []).append((h["t"], age, bool(open_syms)))
        p("- markets whose price was older than 120 s (count of heartbeats, max age):")
        for sym, v in stale.items():
            p(f"  - {sym}: {len(v)} x, max {max(a for _, a, _ in v)} s, first {v[0][0]}, last {v[-1][0]}")
        if not stale:
            p("  - none")
        mem = [h["mem_mb"] for h in hb if h.get("mem_mb")]
        if mem:
            p(f"- memory {min(mem):.0f} -> {mem[-1]:.0f} MB (max {max(mem):.0f})")
        names = set(hb[0].get("threads") or [])
        lost = [n for n in ("engine", "stocks", "heartbeat") if n in names and n not in (hb[-1].get("threads") or [])]
        if lost:
            p(f"- **threads gone by the end: {lost}**")
        stuck = [h for h in hb if (h.get("engine_cycle_age_s") or 0) > 60]
        if stuck:
            p(f"- **engine cycle older than 60 s in {len(stuck)} heartbeats** (first {stuck[0]['t']})")
        end = hb[-1]
        p(f"- at the end: open {len(end.get('open') or [])}, armed {len(end.get('armed') or [])}, "
          f"warming {end.get('warming')}, problems {len(end.get('problems') or [])}, "
          f"attention {len(end.get('attention') or [])}, summary {end.get('summary')}")
    else:
        p("- no heartbeat file")

    # ---- 3. errors / warnings grouped
    p("\n## 3. Errors and warnings (grouped)")
    groups = OrderedDict()
    for e in ev:
        if e["level"] in ("WARNING", "ERROR", "CRITICAL"):
            k = (e["level"], e["logger"], norm(e["msg"]))
            g = groups.setdefault(k, {"n": 0, "first": e["t"], "last": e["t"], "sample": e["msg"]})
            g["n"] += 1
            g["last"] = e["t"]
    order = {"CRITICAL": 0, "ERROR": 1, "WARNING": 2}
    rows = sorted(groups.items(), key=lambda kv: (order[kv[0][0]], -kv[1]["n"]))
    p(f"{sum(1 for k in groups if k[0] == 'CRITICAL')} critical, {sum(1 for k in groups if k[0] == 'ERROR')} error and "
      f"{sum(1 for k in groups if k[0] == 'WARNING')} warning kinds\n")
    p("| level | count | first | last | logger | message |")
    p("|---|---|---|---|---|---|")
    for (lvl, lg, _), g in rows[:80]:
        msg = g["sample"].splitlines()[0][:200].replace("|", "/")
        p(f"| {lvl} | {g['n']} | {g['first'][5:19]} | {g['last'][5:19]} | {lg} | {msg} |")
    if len(rows) > 80:
        p(f"\n... {len(rows) - 80} more kinds")

    # ---- 4. tracebacks
    p("\n## 4. Crashes and tracebacks")
    tbs = [e for e in ev if e.get("exc") or "Traceback (most recent call last)" in e["msg"]]
    seen = set()
    for e in tbs:
        body = e.get("exc") or e["msg"]
        key = norm(body.strip().splitlines()[-1] if body.strip() else body)
        if key in seen:
            continue
        seen.add(key)
        n = sum(1 for x in tbs if norm((x.get("exc") or x["msg"]).strip().splitlines()[-1]) == key)
        p(f"\n**{e['t'][:19]} {e['level']} {e['logger']}** ({n}x) - {e['msg'].splitlines()[0][:160]}")
        p("```")
        p("\n".join(body.strip().splitlines()[-25:]))
        p("```")
    if not tbs:
        p("- none")

    # ---- 5. trades
    p("\n## 5. Trades")
    tr = [e for e in ev if TRADE.search(e["msg"])]
    pnl = 0.0
    for e in tr:
        m = PNL.search(e["msg"])
        if m and "trade closed" in e["msg"]:
            pnl += float(m.group(1).replace(",", ""))
        p(f"- {e['t'][5:19]} {e['msg'][:200]}")
    if not tr:
        p("- none")
    p(f"\nClosed P&L in this period: **${pnl:,.2f}**")

    # ---- 6. attention
    p("\n## 6. Rows that asked for attention")
    att = OrderedDict()
    for h in hb:
        for a_ in h.get("attention") or []:
            att.setdefault(a_, [h["t"], h["t"]])[1] = h["t"]
        for s_ in (h.get("stocks") or {}).get("open") or []:
            if s_.get("attention"):
                k = f"{s_['id']}: {s_['attention']}"
                att.setdefault(k, [h["t"], h["t"]])[1] = h["t"]
    for k, (t0, t1) in att.items():
        p(f"- {t0} .. {t1}  {k}")
    if not att:
        p("- none")

    text = "\n".join(out)
    name = f"report-{first}" + (f"_{last}" if last != first else "") + ".md"
    (logs / name).write_text(text, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)
    print(f"\n(saved to {logs / name})")


if __name__ == "__main__":
    main()
