"""Stock metadata and closing jobs must use the same announced closures as live quotes."""

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api import settings as settings_api
from app.forecasting.calendar import session_days
from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import preferences, trading_day


@pytest.fixture
def stock_jobs(monkeypatch, tmp_path):
    scheduler = Mock()
    monkeypatch.setattr(daily_pipeline, "AsyncIOScheduler", lambda **kw: scheduler)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: datetime(2027, 1, 1, 8, tzinfo=CN_TZ))
    monkeypatch.setattr(preferences, "get_instruments_schedule", lambda: dict(hour=9, minute=10))
    monkeypatch.setattr(preferences, "get_pipeline_schedule", lambda: dict(hour=15, minute=35))
    monkeypatch.setattr(trading_day, "is_trading_day", lambda *_: pytest.fail("network probe"))
    daily_pipeline.start_scheduler(SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)), None)
    return {
        c.kwargs["id"]: c.kwargs["trigger"]
        for c in scheduler.add_job.call_args_list
        if c.kwargs.get("id") in ("pre_market_instruments", "daily_pipeline")
    }


@pytest.mark.parametrize("job,hour,minute", [
    ("pre_market_instruments", 9, 10), ("daily_pipeline", 15, 35),
])
def test_scheduled_stock_sync_skips_announced_closures(stock_jobs, job, hour, minute):
    trigger = stock_jobs[job]
    opening = datetime(2027, 1, 4, hour, minute, tzinfo=CN_TZ)
    holiday = datetime(2027, 1, 1, 8, tzinfo=CN_TZ)
    before = datetime(2026, 12, 31, hour, minute, tzinfo=CN_TZ)
    assert trigger.get_next_fire_time(None, holiday.astimezone(UTC)) == opening
    assert trigger.get_next_fire_time(before, before) == opening
    assert trigger.get_next_fire_time(None, opening) == opening
    assert trigger.get_next_fire_time(opening, opening) == opening.replace(day=5)
    last = datetime(2027, 2, 4, hour, minute, tzinfo=CN_TZ)
    assert trigger.get_next_fire_time(last, last) == last.replace(day=15)


@pytest.mark.parametrize("job,update,setter,hour", [
    ("pre_market_instruments", "update_instruments_schedule", "set_instruments_schedule", 9),
    ("daily_pipeline", "update_pipeline_schedule", "set_pipeline_schedule", 16),
])
def test_editing_sync_time_preserves_holiday_filter(monkeypatch, job, update, setter, hour):
    scheduler = Mock()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scheduler=scheduler)))
    monkeypatch.setattr(preferences, setter, lambda h, m: dict(hour=h, minute=m))
    result = getattr(settings_api, update)(settings_api.PipelineScheduleIn(hour=hour, minute=12), request)
    assert result == {"hour": hour, "minute": 12}
    (call,) = scheduler.reschedule_job.call_args_list
    assert call.args == (job,)
    trigger = call.kwargs["trigger"]
    closed = datetime(2027, 10, 1, 8, tzinfo=CN_TZ)
    assert trigger.get_next_fire_time(None, closed) == closed.replace(day=8, hour=hour, minute=12)


def test_daily_jobs_match_every_announced_2027_session(stock_jobs):
    start = datetime(2027, 1, 1, tzinfo=CN_TZ)
    expected = session_days(date(2027, 1, 1), date(2027, 12, 31), start, {"XSHE", "XSHG"})
    assert len(expected) == 243
    for trigger in stock_jobs.values():
        current = trigger.get_next_fire_time(None, start)
        for day in expected:
            assert current.date() == day
            current = trigger.get_next_fire_time(current, current)
        assert current.year == 2028


def test_missing_calendar_does_not_cancel_weekday_sync(stock_jobs, monkeypatch):
    def unavailable():
        raise ImportError("calendar package unavailable")

    monkeypatch.setattr(trading_day, "announced_weekday_closures", unavailable)
    friday = datetime(2027, 1, 1, 15, 35, tzinfo=CN_TZ)
    trigger = stock_jobs["daily_pipeline"]
    assert trigger.get_next_fire_time(None, friday) == friday
    assert trigger.get_next_fire_time(friday, friday) == friday.replace(day=4)


def test_schedule_changes_return_saved_values_when_scheduler_is_offline(monkeypatch):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    for update, setter in (
        (settings_api.update_instruments_schedule, "set_instruments_schedule"),
        (settings_api.update_pipeline_schedule, "set_pipeline_schedule"),
    ):
        monkeypatch.setattr(preferences, setter, lambda h, m: dict(hour=h, minute=m))
        assert update(settings_api.PipelineScheduleIn(hour=9, minute=12), request) == {
            "hour": 9, "minute": 12,
        }
