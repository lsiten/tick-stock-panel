"""Refresh the next-session plan after the daily snapshot is available."""

import asyncio
import logging
from collections.abc import Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger
from starlette.datastructures import State

from app.forecasting.calendar import CalendarUnavailableError
from app.market_time import cn_now
from app.tickflow.repository import KlineRepository

from .market import StudyUnavailableError
from .reminders import send_reminder
from .service import WatchlistActions

logger = logging.getLogger(__name__)
JOB_ID = "watchlist_actions_generate"


def register_jobs(
    scheduler: AsyncIOScheduler,
    repo: KlineRepository,
    app_state: Callable[[], State | None],
) -> None:
    service = WatchlistActions(repo)

    async def generate() -> None:
        study = service.store.study()
        if not study or study.paused:
            return
        try:
            plan = await asyncio.to_thread(service.run, cn_now())
        except (StudyUnavailableError, CalendarUnavailableError) as err:
            logger.debug("Watchlist plan waiting: %s", err)
            return
        current = service.store.study()
        if current and current.id == study.id and not current.paused:
            try:
                await send_reminder(
                    service.store.scope(current), current, plan, app_state(), cn_now()
                )
            except Exception as err:  # noqa: BLE001 — notification failure does not invalidate the archived plan
                logger.warning("Watchlist reminder failed: %s", type(err).__name__)

    scheduler.add_job(
        generate,
        OrTrigger(
            [
                CronTrigger(
                    day_of_week="mon-fri",
                    hour="8,16-23",
                    minute="0,15,30,45",
                    timezone="Asia/Shanghai",
                ),
                CronTrigger(day_of_week="mon-fri", hour=9, minute=0, timezone="Asia/Shanghai"),
                CronTrigger(day_of_week="mon-fri", hour=15, minute=45, timezone="Asia/Shanghai"),
            ]
        ),
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
        misfire_grace_time=600,
    )
