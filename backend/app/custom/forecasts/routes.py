"""Management and readback endpoints for the daily forecast workbench."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.auth import require_management
from app.forecasting.calendar import calendar_coverage
from app.forecasting.jobs import (
    FORECAST_JOB,
    SETTLE_JOB,
    ForecastRunResult,
    feishu_destination,
    run_forecast,
    run_settlement,
)
from app.forecasting.models import ForecastSettings
from app.forecasting.service import WRITE_LOCK, allowed_symbols
from app.forecasting.store import ForecastStore
from app.market_time import cn_today
from app.services import watchlist

router = APIRouter(prefix="/api/forecasts", tags=["forecasts"])


@router.get("")
def dashboard(request: Request, limit: Annotated[int, Query(ge=1, le=60)] = 60) -> dict:
    repo = request.app.state.repo
    store = ForecastStore(repo.store.data_dir)
    result = store.dashboard(cn_today(), limit=limit)
    result["feishu"], _ = feishu_destination(store, request.app.state)
    scheduler = getattr(request.app.state, "scheduler", None)
    upcoming = {}
    if scheduler:
        for key, job_id in (("forecast", FORECAST_JOB), ("settle", SETTLE_JOB)):
            job = scheduler.get_job(job_id)
            upcoming[key] = job.next_run_time if job else None
    result["scheduled"] = upcoming
    result["calendar_years"] = calendar_coverage()
    symbols = set(result["settings"].symbols)
    for record in result["records"]:
        symbols.update(record["forecast"].stocks)
        symbols.update(record["forecast"].skipped)
    watch_symbols = [item["symbol"] for item in watchlist.list_symbols()]
    available = allowed_symbols(repo, watch_symbols)
    names = repo.get_name_map(list(symbols | available)) if symbols or available else {}
    result["names"] = names
    result["watchlist"] = [
        {"symbol": symbol, "name": names.get(symbol, symbol)} for symbol in watch_symbols if symbol in available
    ]
    return result


@router.put("/settings", dependencies=[Depends(require_management)])
def save_settings(settings: ForecastSettings, request: Request) -> ForecastSettings:
    repo = request.app.state.repo
    unsupported = set(settings.symbols) - allowed_symbols(repo, settings.symbols)
    if unsupported:
        raise HTTPException(400, f"仅支持本机标的库中的 A 股股票：{'、'.join(sorted(unsupported))}")
    with WRITE_LOCK:
        ForecastStore(repo.store.data_dir).save_settings(settings)
    return settings


@router.post("/run", dependencies=[Depends(require_management)])
async def trigger(request: Request) -> ForecastRunResult:
    result = await run_forecast(request.app.state.repo, request.app.state, manual=True)
    assert result is not None
    return result


@router.post("/settle", dependencies=[Depends(require_management)])
def reconcile(request: Request) -> dict[str, str]:
    return run_settlement(request.app.state.repo)
