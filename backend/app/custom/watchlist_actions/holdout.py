"""Seal a future single-stock experiment before any target forecast exists."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from app.forecasting.calendar import CalendarUnavailableError, session_days
from app.forecasting.provenance import forecast_model_version, implementation_digest
from app.forecasting.research_evidence import ForecastResearchEvidence, publish_evidence
from app.forecasting.service import VENUES
from app.forecasting.store import ForecastStore
from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text
from app.tickflow.repository import KlineRepository

from .market import StudyUnavailableError
from .replay import replay_result_path, run_replay, saved_replay
from .replay_inputs import ReplayRequest

HOLDOUT_PATH = Path("user_data/extensions/watchlist_actions/holdouts")


class HoldoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    development_id: UUID
    start: date
    end: date


class HoldoutPlan(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: UUID
    development_id: UUID
    sealed_at: datetime
    request: ReplayRequest
    implementation_sha256: str
    forecast_version: str | None = None
    predecessor: date | None = None
    sessions: tuple[date, ...] = ()
    supersedes: tuple[UUID, ...] = ()


class HoldoutSummary(BaseModel):
    id: UUID
    start: date
    end: date
    completed: bool
    status: Literal["sealed", "stale", "superseded", "completed"]
    superseded_by: UUID | None = None
    superseded_by_development_id: UUID | None = None


@contextmanager
def _plan_lock(root: Path) -> Iterator[None]:
    """Serialize overlap checks and settlement across local server processes."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".plans.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            raise StudyUnavailableError("另一个冻结计划操作正在进行") from exc
        yield


def _plans(repo: KlineRepository) -> Iterator[HoldoutPlan]:
    root = repo.store.data_dir / HOLDOUT_PATH
    for path in root.glob("*.json"):
        if path.is_file() and not path.is_symlink():
            yield HoldoutPlan.model_validate_json(path.read_bytes())


def read_holdout(repo: KlineRepository, key: UUID) -> HoldoutPlan:
    path = repo.store.data_dir / HOLDOUT_PATH / f"{key.hex}.json"
    if not path.is_file() or path.is_symlink():
        raise StudyUnavailableError("找不到冻结计划")
    plan = HoldoutPlan.model_validate_json(path.read_bytes())
    if plan.id != key:
        raise StudyUnavailableError("冻结计划编号与存档不一致")
    return plan


def _completed(repo: KlineRepository, key: UUID) -> bool:
    try:
        replay_result_path(repo, key)
    except StudyUnavailableError:
        return False
    return True


def _superseded_by(plans: list[HoldoutPlan]) -> dict[UUID, UUID]:
    return {prior: plan.id for plan in plans for prior in plan.supersedes}


def list_holdouts(repo: KlineRepository, development_id: UUID, *, at: datetime | None = None) -> list[HoldoutSummary]:
    """Find plans attached to a saved development report after reopening it."""
    observed_at = at or cn_now()
    plans = sorted(_plans(repo), key=lambda item: (item.request.start, item.sealed_at, item.id), reverse=True)
    superseded = _superseded_by(plans)
    development_by_plan = {plan.id: plan.development_id for plan in plans}
    methods, model = execution_version(), forecast_model_version()
    summaries = []
    for plan in plans:
        if plan.development_id == development_id:
            completed = _completed(repo, plan.id)
            if plan.id in superseded:
                status = "superseded"
            elif completed:
                status = "completed"
            elif (
                plan.implementation_sha256 != methods
                or plan.forecast_version != model
                or plan.predecessor is None
                or (plan.request.start > observed_at.date() and _calendar_drifted(plan, observed_at))
            ):
                status = "stale"
            else:
                status = "sealed"
            summaries.append(HoldoutSummary(id=plan.id, start=plan.request.start,
                                            end=plan.request.end, completed=completed, status=status,
                                            superseded_by=superseded.get(plan.id),
                                            superseded_by_development_id=development_by_plan.get(
                                                superseded.get(plan.id),
                                            )))
    return summaries


def execution_version() -> str:
    return implementation_digest((
        "app.custom.watchlist_actions.models", "app.custom.watchlist_actions.replay",
        "app.custom.watchlist_actions.replay_inputs", "app.custom.watchlist_actions.market",
        "app.custom.watchlist_actions.decisions", "app.custom.watchlist_actions.attribution",
        "app.custom.watchlist_actions.forecast_replay", "app.strategy.paper", "app.forecasting.calendar",
        "app.custom.watchlist_actions.entry_return",
    ))


def _calendar_window(request: ReplayRequest, at: datetime) -> tuple[date, tuple[date, ...]]:
    if not request.single_symbol:
        raise StudyUnavailableError("冻结计划缺少标的")
    venues = {VENUES[request.single_symbol.rpartition(".")[2]]}
    calendar = session_days(request.start - timedelta(days=14), request.end, at, venues)
    first = next((i for i, day in enumerate(calendar) if day >= request.start), len(calendar))
    if first == len(calendar):
        raise StudyUnavailableError("冻结区间没有交易日")
    if first == 0:
        raise StudyUnavailableError("无法确认冻结区间前一交易日")
    return calendar[first - 1], calendar[first:]


def _calendar_drifted(plan: HoldoutPlan, at: datetime) -> bool:
    try:
        window = _calendar_window(plan.request, at)
    except CalendarUnavailableError:
        return False
    except StudyUnavailableError:
        return True
    return window != (plan.predecessor, plan.sessions)


def seal(repo: KlineRepository, selection: HoldoutRequest, at: datetime) -> HoldoutPlan:
    development = saved_replay(repo, selection.development_id)
    if development["mode"] != "single_symbol_development":
        raise StudyUnavailableError("请先完成单股概率对照回放")
    request = ReplayRequest.model_validate(development["request"])
    if selection.start <= max(at.date(), request.end) or not 0 <= (selection.end - selection.start).days <= 120:
        raise StudyUnavailableError("留出期须完整位于未来，且不超过 121 个自然日")
    request = request.model_copy(update={"start": selection.start, "end": selection.end})
    predecessor, sessions = _calendar_window(request, at)
    root = repo.store.data_dir / HOLDOUT_PATH
    methods, model = execution_version(), forecast_model_version()
    with _plan_lock(root):
        plans = list(_plans(repo))
        inactive = _superseded_by(plans)
        replaced: list[HoldoutPlan] = []
        for prior in plans:
            if (
                prior.id in inactive or prior.request.single_symbol != request.single_symbol
                or prior.request.start > request.end or request.start > prior.request.end
            ):
                continue
            same_selection = prior.request == request and prior.development_id == selection.development_id
            same_window = prior.request.start == request.start and prior.request.end == request.end
            current = (
                prior.implementation_sha256 == methods and prior.forecast_version == model
                and prior.predecessor is not None
                and (not same_window or (prior.predecessor == predecessor and prior.sessions == sessions))
            )
            if current and same_selection:
                return prior
            if current:
                raise StudyUnavailableError("该标的已有重叠的冻结计划，请使用原计划或选择其他区间")
            if at.date() >= (prior.sessions[0] if prior.sessions else prior.request.start) or _completed(repo, prior.id):
                raise StudyUnavailableError("原冻结计划已进入观察期，无法替换，请选择其他区间")
            replaced.append(prior)
        store = ForecastStore(repo.store.data_dir)
        first = min([request.start, *(item.request.start for item in replaced)])
        last = max([request.end, *(item.request.end for item in replaced)])
        try:
            exposed = any(request.single_symbol in record.stocks for record in store.forecasts(first, last))
        except (OSError, ValidationError) as exc:
            raise StudyUnavailableError("无法核验预测存档，冻结计划未变更") from exc
        if exposed:
            raise StudyUnavailableError("目标区间预测已存档，无法新建或替换冻结计划")
        plan = HoldoutPlan(id=uuid4(), development_id=selection.development_id, sealed_at=at,
                           request=request, implementation_sha256=methods, forecast_version=model,
                           predecessor=predecessor, sessions=sessions,
                           supersedes=tuple(sorted(item.id for item in replaced)))
        atomic_write_text(root / f"{plan.id.hex}.json", plan.model_dump_json(), durable=True)
        return plan


def run_holdout(repo: KlineRepository, key: UUID, at: datetime) -> dict:
    with _plan_lock(repo.store.data_dir / HOLDOUT_PATH):
        return _run_holdout_locked(repo, key, at)


def _run_holdout_locked(repo: KlineRepository, key: UUID, at: datetime) -> dict:
    plan = read_holdout(repo, key)
    if replacement := _superseded_by(list(_plans(repo))).get(key):
        raise StudyUnavailableError(f"冻结计划已被替代，请使用 {replacement.hex}")
    try:
        report = saved_replay(repo, key)
    except StudyUnavailableError:
        if (
            plan.implementation_sha256 != execution_version() or plan.forecast_version != forecast_model_version()
            or plan.predecessor is None
        ):
            raise StudyUnavailableError("策略、预测或撮合实现已变更，请重新冻结未来区间") from None
        if at.date() <= plan.request.end:
            raise StudyUnavailableError("须等冻结区间结束后再结算") from None
        predecessor, sessions = _calendar_window(plan.request, at)
        if plan.predecessor != predecessor or plan.sessions != sessions:
            raise StudyUnavailableError("交易日历与冻结计划不一致，请重新核对") from None
        latest = repo.latest_enriched_date("stock")
        if latest is None or latest < sessions[-1]:
            raise StudyUnavailableError(f"等待 {sessions[-1]} 日线同步后再结算") from None
        report = run_replay(
            repo, plan.request, at, holdout=key, expected_model=plan.forecast_version,
            expected_sessions=(predecessor, *sessions),
        )
    request = ReplayRequest.model_validate(report["request"])
    if report["mode"] != "sealed_holdout" or not request.single_symbol or request != plan.request:
        raise StudyUnavailableError("结果与冻结计划不匹配")
    normal, stress = report["normal"], report["stress"]
    metrics = report["probability_evaluation"]
    evidence = ForecastResearchEvidence(
        report_id=key, symbol=request.single_symbol, through=request.end,
        probability_margin=request.probability_margin, settled=metrics["settled"],
        brier_skill=metrics["brier_skill"],
        normal_lift_pct=normal["arms"]["probability"]["net_pct"] - normal["arms"]["rules"]["net_pct"],
        stress_lift_pct=(stress["arms"]["probability"]["net_pct"] - stress["arms"]["rules"]["net_pct"])
        if stress is not None else None,
        blockers=report["candidate_blockers"],
        model_version=plan.forecast_version, execution_version=plan.implementation_sha256,
        published_at=cn_now(),
    )
    publish_evidence(repo.store.data_dir, evidence)
    return report
