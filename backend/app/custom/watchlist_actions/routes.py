"""Management entry points and read-only study evidence."""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.auth import require_management
from app.forecasting.calendar import CalendarUnavailableError
from app.market_time import cn_now

from .holdout import (
    HoldoutPlan,
    HoldoutRequest,
    HoldoutSummary,
    list_holdouts,
    read_holdout,
    run_holdout,
    seal,
)
from .jobs import JOB_ID
from .market import StudyUnavailableError
from .models import Arm, Config, Plan, Preview, Study
from .reminders import ReminderRequest
from .reminders import configure as configure_reminder
from .reminders import settings as reminder_settings
from .replay import run_replay, saved_replay
from .replay_inputs import ReplayRequest
from .service import LOCK, WatchlistActions

router = APIRouter(prefix="/api/custom/watchlist-actions", tags=["watchlist-actions"])


class PauseRequest(BaseModel):
    paused: bool


@router.get("")
def dashboard(
    request: Request,
    day: date | None = None,
    study: str | None = Query(None, pattern=r"^[a-f0-9]{12}$"),
) -> dict:
    try:
        result = WatchlistActions(request.app.state.repo).dashboard(day, study)
        scheduler = getattr(request.app.state, "scheduler", None)
        active = result["study"]
        job = (
            scheduler.get_job(JOB_ID)
            if scheduler
            and scheduler.running
            and active
            and not active.archived_at
            and not active.paused
            else None
        )
        result["next_run"] = job.next_run_time if job else None
        config = (
            reminder_settings(WatchlistActions(request.app.state.repo).store.scope(active))
            if active and not active.archived_at
            else {}
        )
        result["reminder"] = {
            "enabled": bool(config.get("enabled")),
            "origin": config.get("origin"),
        }
        return result
    except StudyUnavailableError as err:
        raise HTTPException(404, str(err)) from err


@router.get("/attribution")
def attribution(
    request: Request, arm: Arm, study: str | None = Query(None, pattern=r"^[a-f0-9]{12}$")
) -> dict:
    try:
        return WatchlistActions(request.app.state.repo).attribution(arm, study)
    except StudyUnavailableError as err:
        raise HTTPException(404, str(err)) from err


@router.post("/archive", dependencies=[Depends(require_management)])
def archive(request: Request) -> Study:
    try:
        return WatchlistActions(request.app.state.repo).archive()
    except StudyUnavailableError as err:
        raise HTTPException(409, str(err)) from err


@router.put("/reminder", dependencies=[Depends(require_management)])
def reminder(config: ReminderRequest, request: Request) -> dict:
    with LOCK:
        store = WatchlistActions(request.app.state.repo).store
        current = store.study()
        if current is None:
            raise HTTPException(409, "请先启用自选对照实验")
        try:
            return configure_reminder(store.scope(current), config, request.app.state)
        except StudyUnavailableError as err:
            raise HTTPException(409, str(err)) from err


@router.post("/preview")
def preview(config: Config, request: Request) -> Preview:
    try:
        return WatchlistActions(request.app.state.repo).preview(config, cn_now())
    except StudyUnavailableError as err:
        raise HTTPException(404, str(err)) from err


@router.post("/start", dependencies=[Depends(require_management)])
def start(config: Config, request: Request) -> Study:
    try:
        return WatchlistActions(request.app.state.repo).start(config)
    except StudyUnavailableError as err:
        raise HTTPException(409, str(err)) from err


@router.post("/pause", dependencies=[Depends(require_management)])
def pause(body: PauseRequest, request: Request) -> Study:
    try:
        return WatchlistActions(request.app.state.repo).pause(body.paused)
    except StudyUnavailableError as err:
        raise HTTPException(409, str(err)) from err


@router.post("/generate", dependencies=[Depends(require_management)])
def generate(request: Request) -> Plan:
    try:
        return WatchlistActions(request.app.state.repo).run(cn_now())
    except (StudyUnavailableError, CalendarUnavailableError) as err:
        raise HTTPException(409, str(err)) from err


@router.post("/replays", dependencies=[Depends(require_management)])
def replay(config: ReplayRequest, request: Request) -> dict:
    try:
        return run_replay(request.app.state.repo, config, cn_now())
    except (ValueError, CalendarUnavailableError) as err:
        raise HTTPException(409, str(err)) from err


@router.get("/replays/{key}")
def replay_result(key: UUID, request: Request) -> dict:
    try:
        return saved_replay(request.app.state.repo, key)
    except StudyUnavailableError as err:
        raise HTTPException(404, str(err)) from err


@router.post("/replays/{key}/rerun", dependencies=[Depends(require_management)])
def replay_again(key: UUID, request: Request) -> dict:
    try:
        return run_replay(request.app.state.repo, None, cn_now(), source=key)
    except (ValueError, CalendarUnavailableError) as err:
        raise HTTPException(409, str(err)) from err


@router.post("/holdouts", dependencies=[Depends(require_management)])
def seal_replay_holdout(config: HoldoutRequest, request: Request) -> HoldoutPlan:
    try:
        return seal(request.app.state.repo, config, cn_now())
    except (StudyUnavailableError, CalendarUnavailableError) as err:
        raise HTTPException(409, str(err)) from err


@router.get("/holdouts")
def replay_holdout_list(development_id: UUID, request: Request) -> list[HoldoutSummary]:
    return list_holdouts(request.app.state.repo, development_id, at=cn_now())


@router.get("/holdouts/{key}")
def replay_holdout_plan(key: UUID, request: Request) -> HoldoutPlan:
    try:
        return read_holdout(request.app.state.repo, key)
    except StudyUnavailableError as err:
        raise HTTPException(404, str(err)) from err


@router.post("/holdouts/{key}/run", dependencies=[Depends(require_management)])
def execute_replay_holdout(key: UUID, request: Request) -> dict:
    try:
        return run_holdout(request.app.state.repo, key, cn_now())
    except (ValueError, CalendarUnavailableError) as err:
        raise HTTPException(409, str(err)) from err
