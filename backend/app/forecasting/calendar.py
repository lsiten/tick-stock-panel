"""Read installed exchange calendars, with the configured provider as fallback."""

from datetime import date, datetime, timedelta
from functools import lru_cache

from tivelo_contracts.errors import TiveloError
from tivelo_market_cn.calendar import CNCalendar
from tivelo_market_cn.presets import CalendarPreset, compile_calendar, installed_calendar_presets

from app.data_providers import custom


class CalendarUnavailableError(RuntimeError):
    pass


def calendar_coverage() -> dict[str, tuple[int, ...]]:
    years: dict[str, set[int]] = {}
    for preset in installed_calendar_presets():
        for item in preset.contents.years:
            years.setdefault(item.venue_id, set()).add(item.year)
    return {venue: tuple(sorted(values)) for venue, values in sorted(years.items())}


@lru_cache(maxsize=16)
def _compiled(preset: CalendarPreset, venue: str, start: date, end: date) -> CNCalendar:
    """Only cache immutable inputs. The caller still checks each date against its own as_of."""
    return CNCalendar(compile_calendar(preset, venue_id=venue, start=start, end=end))


def session_days(start: date, end: date, as_of: datetime, venues: set[str]) -> tuple[date, ...]:
    """Intersect verified sessions and allow adjacent years from different presets."""
    if start > end or not venues:
        return ()
    presets = installed_calendar_presets()
    markets = []
    for venue in sorted(venues):
        days: set[date] = set()
        for year in range(start.year, end.year + 1):
            left, right = max(start, date(year, 1, 1)), min(end, date(year, 12, 31))
            for preset in presets:
                if not any(
                    item.year == year and item.venue_id == venue for item in preset.contents.years
                ):
                    continue
                try:
                    version = _compiled(preset, venue, left, right)
                    days.update(
                        day.trading_date for day in version.trading_days(left, right, as_of=as_of)
                    )
                except TiveloError:
                    continue
                break
            else:
                raise CalendarUnavailableError(f"本机交易日历未覆盖 {venue} {year}，请更新日历数据")
        markets.append(days)
    return tuple(sorted(set.intersection(*markets)))


def previous_session(day: date, at: datetime, venues: set[str]) -> date | None:
    if day.weekday() >= 5:
        return None
    start = day - timedelta(days=14)
    try:
        sessions = session_days(start, day, at, venues)
    except CalendarUnavailableError:
        if day > at.date() or not custom.is_custom_provider("fuyao"):
            raise
        provider = custom.get_provider("fuyao")
        published = provider.trading_days() if provider else set()
        if day not in published:
            raise CalendarUnavailableError("数据源尚未确认当日开市") from None
        sessions = tuple(sorted(d for d in published if start <= d <= day))
    if not sessions or sessions[-1] != day:
        return None
    if len(sessions) < 2:
        raise CalendarUnavailableError("无法确认上一个共同交易日")
    return sessions[-2]


def training_sessions(start: date, end: date, at: datetime, venue: str) -> tuple[date, ...]:
    try:
        return session_days(start, end, at, {venue})
    except CalendarUnavailableError:
        if end > at.date() or not custom.is_custom_provider("fuyao"):
            raise
        provider = custom.get_provider("fuyao")
        published = provider.trading_days() if provider else set()
        if not published or min(published) > start or end not in published:
            raise
        return tuple(sorted(day for day in published if start <= day <= end))


def next_session(at: datetime, venues: set[str]) -> tuple[date, date]:
    # Verify each candidate rather than requiring holiday coverage beyond the first session.
    for offset in range(1, 15):
        day = at.date() + timedelta(days=offset)
        previous = previous_session(day, at, venues)
        if previous is not None:
            return day, previous
    raise CalendarUnavailableError("无法确认下一交易日")
