"""Calendar reuse must never leak a later announcement into an earlier forecast."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest

from app.forecasting import calendar
from app.market_time import CN_TZ

FIRST = date(2027, 1, 1)
OPEN = date(2027, 1, 4)
KNOWN = datetime(2026, 12, 24, tzinfo=CN_TZ)


@pytest.fixture(autouse=True)
def clear_compiled():
    calendar._compiled.cache_clear()
    yield
    calendar._compiled.cache_clear()


def test_repeated_query_reuses_compilation_but_rechecks_knowledge_time(monkeypatch):
    compile_calls = Mock(wraps=calendar.compile_calendar)
    monkeypatch.setattr(calendar, "compile_calendar", compile_calls)
    venues = {"XSHE", "XSHG"}
    assert calendar.session_days(FIRST, OPEN, KNOWN, venues) == (OPEN,)
    assert calendar.session_days(FIRST, OPEN, KNOWN + timedelta(hours=1), venues) == (OPEN,)
    assert compile_calls.call_count == 2
    with pytest.raises(calendar.CalendarUnavailableError):
        calendar.session_days(FIRST, OPEN, KNOWN - timedelta(seconds=1), venues)
    assert calendar.session_days(FIRST, OPEN, KNOWN, venues) == (OPEN,)
    assert compile_calls.call_count == 2


def test_new_preset_and_different_intervals_are_not_cache_hits(monkeypatch):
    catalog = calendar.installed_calendar_presets()
    compile_calls = Mock(wraps=calendar.compile_calendar)
    monkeypatch.setattr(calendar, "compile_calendar", compile_calls)
    a, b = date(2026, 12, 30), date(2026, 12, 31)
    assert calendar.session_days(a, b, KNOWN, {"XSHG"}) == (a, b)
    assert calendar.session_days(b, b, KNOWN, {"XSHG"}) == (b,)
    monkeypatch.setattr(calendar, "installed_calendar_presets", lambda: catalog[1:])
    assert calendar.session_days(a, b, KNOWN, {"XSHG"}) == (a, b)
    assert compile_calls.call_count == 3
    with pytest.raises(calendar.CalendarUnavailableError):
        calendar.session_days(FIRST, OPEN, KNOWN, {"XSHG"})


def test_concurrent_knowledge_checks_remain_isolated():
    def read(known):
        at = KNOWN if known else KNOWN - timedelta(hours=1)
        try:
            return calendar.session_days(FIRST, OPEN, at, {"XSHE"})
        except calendar.CalendarUnavailableError:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(read, [True, False] * 6)) == [(OPEN,), None] * 6
