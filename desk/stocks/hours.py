"""
US stock market hours (NYSE / Nasdaq regular session), New York time.

  * open 09:30-16:00 Monday-Friday
  * closed on the NYSE holidays (rules below, no yearly list to keep up to date)
  * 13:00 close on the day after Thanksgiving, Christmas Eve and July 3 (when they are weekdays)

The stock desk only asks the hub for stock bars and quotes around these hours, so a closed market
(night, weekend, holiday, IBKR down) produces no hub calls, no 503 warnings and no "data behind" alarms.
"""
from __future__ import annotations

import datetime as dt
from functools import lru_cache
from typing import Optional

OPEN = dt.time(9, 30)
CLOSE = dt.time(16, 0)
EARLY_CLOSE = dt.time(13, 0)


def _easter(y: int) -> dt.date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = (h + l_ - 7 * m + 114) % 31 + 1
    return dt.date(y, month, day)


def _nth(y: int, month: int, weekday: int, n: int) -> dt.date:
    """n-th weekday (0 = Monday) of a month; n = -1 is the last one."""
    if n > 0:
        d = dt.date(y, month, 1)
        d += dt.timedelta(days=(weekday - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)
    d = (dt.date(y + (month == 12), month % 12 + 1, 1) - dt.timedelta(days=1))
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: dt.date) -> dt.date:
    """Saturday holiday -> Friday, Sunday holiday -> Monday."""
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


@lru_cache(maxsize=None)
def holidays(y: int) -> frozenset:
    days = {
        _nth(y, 1, 0, 3),                          # Martin Luther King Jr. Day
        _nth(y, 2, 0, 3),                          # Presidents' Day
        _easter(y) - dt.timedelta(days=2),         # Good Friday
        _nth(y, 5, 0, -1),                         # Memorial Day
        _observed(dt.date(y, 7, 4)),               # Independence Day
        _nth(y, 9, 0, 1),                          # Labor Day
        _nth(y, 11, 3, 4),                         # Thanksgiving
        _observed(dt.date(y, 12, 25)),             # Christmas
    }
    ny = dt.date(y, 1, 1)
    if ny.weekday() != 5:                          # NYSE does not move a Saturday New Year to Friday
        days.add(_observed(ny))
    if y >= 2022:
        days.add(_observed(dt.date(y, 6, 19)))     # Juneteenth
    return frozenset(days)


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def close_time(d: dt.date) -> Optional[dt.time]:
    """The session's closing time on day d, None when the market is closed all day."""
    if not is_trading_day(d):
        return None
    early = {_nth(d.year, 11, 3, 4) + dt.timedelta(days=1), dt.date(d.year, 12, 24), dt.date(d.year, 7, 3)}
    return EARLY_CLOSE if d in early else CLOSE


def minutes_open(now_ny: dt.datetime, before: float = 0.0, after: float = 0.0) -> bool:
    """Is the regular session on at this New York time, widened by `before` minutes before the open and
    `after` minutes after the close?"""
    close = close_time(now_ny.date())
    if close is None:
        return False
    m = now_ny.hour * 60 + now_ny.minute + now_ny.second / 60
    return OPEN.hour * 60 + OPEN.minute - before <= m < close.hour * 60 + close.minute + after


def close_minute(d: dt.date) -> int:
    """Minute of the day the session closes (960 normally, 780 on an early-close day, 0 when closed)."""
    c = close_time(d)
    return 0 if c is None else c.hour * 60 + c.minute
