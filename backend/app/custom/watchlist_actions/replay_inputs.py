"""Bounded, immutable market inputs for current-group diagnostic replay."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Final

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.forecasting.calendar import CalendarUnavailableError, calendar_coverage, session_days
from app.forecasting.inputs import ForecastCheck
from app.forecasting.models import DailyForecast
from app.forecasting.store import ForecastStore
from app.services import watchlist
from app.tickflow.repository import KlineRepository

from .market import VENUES, StudyUnavailableError, freeze_trade_state, supported_symbols
from .models import CURRENT_POLICY, Config

CURRENT_FORECAST_VERSION: Final = "probability-v4"
FORECAST_CHECKS: Final = TypeAdapter(dict[date, ForecastCheck])


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    config: Config
    start: date
    end: date
    extra_slippage_bps: float = Field(default=10, ge=0, le=50, allow_inf_nan=False)
    min_closed_orders: int = Field(default=10, ge=1, le=1000)
    max_extra_drawdown_pct: float = Field(default=2, ge=0, le=20, allow_inf_nan=False)
    single_symbol: str | None = Field(default=None, pattern=r"^\d{6}\.(SH|SZ|BJ)$")
    probability_margin: float = Field(default=0.05, ge=0, le=1, allow_inf_nan=False)


class ReplayManifest(BaseModel):
    request: ReplayRequest
    members: tuple[str, ...]
    sessions: tuple[date, ...]
    generation: str
    factors_available: bool
    policy: str = "ma20-v1"
    matcher: str = "paper-open-v1"
    inputs: dict[str, str] = Field(default_factory=dict)
    forecast_version: str | None = None
    archived_forecasts: bool = False
    forecast_warmup_sessions: tuple[date, ...] = ()
    forecast_training_sessions: tuple[date, ...] = ()
    expected_model: str | None = None


@dataclass(frozen=True, slots=True)
class ReplayInputs:
    manifest: ReplayManifest
    adjusted: pl.DataFrame
    raw: pl.DataFrame
    factors: pl.DataFrame
    forecasts: tuple[DailyForecast, ...] = ()
    forecast_checks: dict[date, ForecastCheck] = field(default_factory=dict)

    def save(self, root: Path) -> ReplayManifest:
        digests = {}
        for name in ("adjusted", "raw", "factors"):
            path = root / f"{name}.parquet"
            getattr(self, name).write_parquet(path)
            digests[name] = sha256(path.read_bytes()).hexdigest()
        if self.manifest.archived_forecasts:
            payload = TypeAdapter(tuple[DailyForecast, ...]).dump_json(self.forecasts)
            (root / "forecasts.json").write_bytes(payload)
            digests["forecasts"] = sha256(payload).hexdigest()
            if self.manifest.forecast_version == CURRENT_FORECAST_VERSION:
                payload = FORECAST_CHECKS.dump_json(self.forecast_checks)
                (root / "forecast_checks.json").write_bytes(payload)
                digests["forecast_checks"] = sha256(payload).hexdigest()
        return self.manifest.model_copy(update={"inputs": digests})

    @classmethod
    def load(cls, root: Path) -> "ReplayInputs":
        manifest = ReplayManifest.model_validate_json((root / "manifest.json").read_bytes())
        frames = {}
        for name in ("adjusted", "raw", "factors"):
            path = root / f"{name}.parquet"
            payload = path.read_bytes()
            if sha256(payload).hexdigest() != manifest.inputs.get(name):
                raise StudyUnavailableError("回放快照校验失败")
            frames[name] = pl.read_parquet(BytesIO(payload))
        forecasts = ()
        forecast_checks = {}
        if manifest.archived_forecasts:
            payload = (root / "forecasts.json").read_bytes()
            if sha256(payload).hexdigest() != manifest.inputs.get("forecasts"):
                raise StudyUnavailableError("预测快照校验失败")
            forecasts = TypeAdapter(tuple[DailyForecast, ...]).validate_json(payload)
            if manifest.forecast_version == CURRENT_FORECAST_VERSION:
                try:
                    payload = (root / "forecast_checks.json").read_bytes()
                except FileNotFoundError as err:
                    raise StudyUnavailableError("预测核验快照缺失") from err
                if sha256(payload).hexdigest() != manifest.inputs.get("forecast_checks"):
                    raise StudyUnavailableError("预测核验快照校验失败")
                forecast_checks = FORECAST_CHECKS.validate_json(payload)
        return cls(manifest=manifest, forecasts=forecasts, forecast_checks=forecast_checks, **frames)


def capture(
    repo: KlineRepository, request: ReplayRequest, at: datetime, *, archived_forecasts: bool = False,
    expected_model: str | None = None,
) -> ReplayInputs:
    start, end = request.start, request.end
    latest = at.date() if at.time() >= time(15, 35) else at.date() - timedelta(days=1)
    if end < start or (end - start).days > 120 or end > latest:
        raise StudyUnavailableError("请选择不超过 121 个自然日且已经收盘的区间")
    if request.config.slippage_bps + request.extra_slippage_bps > 100:
        raise StudyUnavailableError("压力情景与原滑点之和不得超过 100 基点")
    if request.single_symbol:
        members = supported_symbols(repo, [request.single_symbol])
    else:
        group = watchlist.group_snapshot(request.config.group_id)
        members = supported_symbols(repo, group[1]) if group else ()
    if not 1 <= len(members) <= 50:
        raise StudyUnavailableError("请选择包含 1–50 只可识别 A 股的自选分组")
    venues = {VENUES[symbol.rpartition(".")[2]] for symbol in members}
    dates = session_days(start - timedelta(days=14), end, at, venues)
    first = next((i for i, day in enumerate(dates) if day >= start), len(dates))
    if first == 0 or first == len(dates):
        raise StudyUnavailableError("区间没有可回放交易日，或缺少前一交易日")
    sessions = dates[first - 1 :]
    warmup = sessions[0] - timedelta(days=370)
    calibration_sessions = ()
    if request.single_symbol and not archived_forecasts:
        try:
            calibration_sessions = session_days(warmup, sessions[0], at, venues)
        except CalendarUnavailableError:
            # The report exposes how many prior outcomes could actually be used.
            calibration_sessions = ()
    history_start = calibration_sessions[0] - timedelta(days=370) if calibration_sessions else warmup
    training_sessions = ()
    if request.single_symbol:
        years_by_venue = calendar_coverage()
        first_year = end.year
        while first_year > history_start.year and all(
            first_year - 1 in years_by_venue.get(venue, ()) for venue in venues
        ):
            first_year -= 1
        training_sessions = session_days(max(history_start, date(first_year, 1, 1)), end, at, venues)
        if not archived_forecasts and not calibration_sessions:
            calibration_sessions = tuple(day for day in training_sessions if warmup <= day <= sessions[0])
    generation = repo.get_enriched_generation_snapshot("stock").through(end)
    raw = (repo.get_backtest_raw_daily(list(members), warmup, end, include_trade_activity=True)
           if request.single_symbol else repo.get_backtest_raw_daily(list(members), warmup, end))
    raw = raw.sort(["date", "symbol"])
    adjusted = repo.get_daily_batch(list(members), history_start, end, ["symbol", "date", "close"]).sort(
        ["date", "symbol"]
    )
    if request.single_symbol:
        raw = freeze_trade_state(raw)
        untradable = raw.filter(pl.col("trade_state") != "price").select("symbol", "date")
        adjusted = adjusted.join(untradable, on=["symbol", "date"], how="anti", maintain_order="left")
    actions = repo.get_backtest_corporate_actions(list(members), warmup if request.single_symbol else sessions[0], end)
    if repo.get_enriched_generation_snapshot("stock").through(end) != generation:
        raise StudyUnavailableError("行情正在更新，请重新生成快照")
    factors = (
        actions.sort(["trade_date", "symbol"])
        if actions is not None
        else pl.DataFrame(
            schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64}
        )
    )
    forecasts = ()
    forecast_checks = {}
    if archived_forecasts:
        from .forecast_replay import capture_forecast_checks

        symbol, = members
        store = ForecastStore(repo.store.data_dir)
        forecasts = tuple(
            record.model_copy(update={
                "stocks": {symbol: record.stocks[symbol]}, "advice": {}, "skipped": {}, "research": {},
                "provenance": {symbol: record.provenance[symbol]} if symbol in record.provenance else {},
            })
            for record in store.forecasts(start, end)
            if symbol in record.stocks
        )
        forecast_checks = capture_forecast_checks(store, forecasts, symbol, expected_model, sessions)
    manifest = ReplayManifest(
        policy=CURRENT_POLICY,
        matcher="paper-open-v2",
        request=request,
        members=members,
        sessions=sessions,
        generation=generation,
        factors_available=actions is not None,
        forecast_version=CURRENT_FORECAST_VERSION if request.single_symbol else None,
        archived_forecasts=archived_forecasts,
        forecast_warmup_sessions=calibration_sessions,
        forecast_training_sessions=training_sessions,
        expected_model=expected_model,
    )
    return ReplayInputs(manifest, adjusted, raw, factors, forecasts, forecast_checks)
