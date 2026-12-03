"""Market hours: CME Globex for futures, NYSE regular session (with holidays) for stocks."""
import datetime as dt

from desk import markets
from desk.stocks import hours

T = dt.datetime.fromisoformat


def test_nyse_holidays_and_early_closes():
    for d in ["2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25", "2026-06-19",
              "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25", "2027-03-26"]:
        assert not hours.is_trading_day(dt.date.fromisoformat(d)), d
    assert hours.is_trading_day(dt.date(2026, 12, 2))
    assert hours.close_time(dt.date(2026, 11, 27)) == dt.time(13, 0)       # day after Thanksgiving
    assert hours.close_time(dt.date(2026, 12, 24)) == dt.time(13, 0)
    assert hours.close_time(dt.date(2026, 12, 2)) == dt.time(16, 0)


def test_stock_session_window():
    assert not hours.minutes_open(T("2026-12-02 09:29:59"))
    assert hours.minutes_open(T("2026-12-02 09:30"))
    assert hours.minutes_open(T("2026-12-02 15:59:59")) and not hours.minutes_open(T("2026-12-02 16:00"))
    assert hours.minutes_open(T("2026-12-02 09:26"), before=5) and hours.minutes_open(T("2026-12-02 16:02"), after=3)
    assert not hours.minutes_open(T("2026-12-05 11:00"))                     # Saturday
    assert not hours.minutes_open(T("2026-12-25 11:00"))                     # Christmas
    assert not hours.minutes_open(T("2026-11-27 13:30"))                     # after the early close


def test_cme_session():
    assert markets.session_open(T("2026-12-01 16:59")) and not markets.session_open(T("2026-12-01 17:55"))
    assert markets.secs_since_open(T("2026-12-01 18:00:02")) == 2.0
    assert not markets.session_open(T("2026-12-04 17:01")) and not markets.session_open(T("2026-12-06 17:59"))
    assert markets.session_open(T("2026-12-06 18:05"))
