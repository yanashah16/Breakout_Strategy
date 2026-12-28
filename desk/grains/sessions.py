"""Trading sessions of the Grains and Mean Reversion page markets (New York clock) and the chart-bar grid the backtests use."""
from __future__ import annotations

import datetime as dt

CBOT = ((1200, 1965), (570, 860))                     # 20:00 -> 08:45 (next day), 09:30 -> 14:20
SESSIONS = {**{s: CBOT for s in ("ZS", "ZC", "ZW", "ZL", "ZM")},
            "KC": ((255, 810),), "CC": ((285, 810),), "SB": ((210, 780),)}     # ICE softs: day session only
GLOBEX = ("MES", "MNQ", "MYM", "M2K", "MGC", "MCL", "NKD")            # 18:00 -> 17:00 (next day)
SESSIONS.update({s: ((1080, 2460),) for s in GLOBEX})
OPEN = {**{s: 1200 for s in ("ZS", "ZC", "ZW", "ZL", "ZM")}, "KC": 255, "CC": 285, "SB": 210,   # bar grid anchor
        **{s: 1080 for s in GLOBEX}}
MIN = dt.timedelta(minutes=1)


def segments(inst: str, day: dt.date):
    """[(start, end)] of the sessions that START on this calendar day (naive New York)."""
    d0 = dt.datetime.combine(day, dt.time())
    wd = day.weekday()
    out = []
    for a, b in SESSIONS[inst]:
        night = b > 1440
        if (wd in (6, 0, 1, 2, 3)) if night else (wd <= 4):
            out.append((d0 + a * MIN, d0 + b * MIN))
    return sorted(out)


def _around(inst: str, t: dt.datetime, back: int = 1, fwd: int = 5):
    out = []
    for k in range(-back, fwd + 1):
        out += segments(inst, t.date() + dt.timedelta(days=k))
    return out


def is_open(inst: str, t: dt.datetime) -> bool:
    return any(a <= t < b for a, b in _around(inst, t, 1, 0))


def next_minute(inst: str, t: dt.datetime) -> dt.datetime:
    """The first trading minute at or after t (minute open time)."""
    t = t.replace(second=0, microsecond=0)
    for a, b in _around(inst, t):
        if t < a:
            return a
        if t < b:
            return t
    raise ValueError(f"no session of {inst} after {t}")


def _day_key(t: dt.datetime, inst: str = "ZS") -> dt.date:
    return (t + dt.timedelta(hours=6 if inst in GLOBEX else 4)).date()         # the CBOT trading day starts at 20:00, Globex 18:00


def bucket(inst: str, t: dt.datetime, tf: int):
    """Identity of the chart bar that holds minute t (bars are counted from the session open, cut at the pause)."""
    if tf >= 1440:
        return _day_key(t, inst)
    m = t.hour * 60 + t.minute
    rel = (m - OPEN[inst]) % 1440
    seg = next((a for a, b in _around(inst, t, 1, 0) if a <= t < b), None)
    return (seg, _day_key(t, inst) if inst in ("ZS", "ZC", "ZW", "ZL", "ZM", *GLOBEX) else t.date(), rel // tf)


def last_boundary(inst: str, now: dt.datetime, tf: int, look: int = 12) -> dt.datetime | None:
    """The end of the newest chart bar that is complete at `now` (= the minute after its last trading minute)."""
    now = now.replace(second=0, microsecond=0)
    segs = [(a, b) for a, b in _around(inst, now, look, 0) if a < now]
    for a, b in reversed(segs):
        end = min(now, b)
        t = end
        while t > a:
            prev = t - MIN
            nxt = next_minute(inst, t)
            if bucket(inst, prev, tf) != bucket(inst, nxt, tf):
                return t
            t -= MIN
    return None
