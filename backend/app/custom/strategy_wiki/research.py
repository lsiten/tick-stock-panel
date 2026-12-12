"""Tie a single-symbol hypothesis to evidence produced by the backtest engine."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import ConfigDict, Field, FiniteFloat, JsonValue

from app.backtest.evidence import load_evidence

from .models import (
    Feedback,
    FeedbackInput,
    HoldoutDesign,
    HoldoutPlan,
    HoldoutSpec,
    Pair,
    Record,
    RunInput,
)
from .store import WikiConflictError, WikiStore, log_event, recorded_day, utc_now


class PairRecord(Pair):
    id: UUID
    created_at: str


class EvidenceConfig(Record):
    model_config = ConfigDict(extra="allow", frozen=True)

    strategy_id: str
    symbols: list[str]
    asset_type: str
    start: date
    end: date
    params: dict[str, JsonValue] | None = None


class Version(Record):
    model_config = ConfigDict(extra="ignore", frozen=True)

    sha256: str


class StrategyVersion(Version):
    id: str
    changed_during_run: bool


class Check(Record):
    model_config = ConfigDict(extra="ignore", frozen=True)

    status: str


class Evidence(Record):
    model_config = ConfigDict(extra="ignore", frozen=True)

    created_at: str
    started_at: str | None = None
    config: EvidenceConfig
    config_sha256: str
    strategy: StrategyVersion
    data: Version
    runtime: dict[str, JsonValue]
    reproducibility_sha256: str
    lookahead: Check
    execution_timing: Check
    result_summary: dict[str, FiniteFloat | None]


class Comparison(Record):
    comparable: bool
    reasons: tuple[str, ...]
    delta: dict[str, FiniteFloat]


class RunRecord(RunInput):
    created_at: str
    evidence: Evidence
    comparison: Comparison | None = None
    feedback: tuple[Feedback, ...] = Field(default=())
    holdout_scope: Literal["bounded_config", "partial_config"] | None = None
    holdout_design: HoldoutDesign | None = None
    holdout_frozen_at: str | None = None


def compare(a: Evidence, b: Evidence) -> Comparison:
    comparisons = (
        (a.config.model_dump(exclude={"params"}), b.config.model_dump(exclude={"params"}), "区间、成本或成交配置不同"),
        (a.data.sha256, b.data.sha256, "行情或辅助数据版本不同"),
        (a.strategy.sha256, b.strategy.sha256, "策略或依赖版本不同"),
        (a.runtime, b.runtime, "运行环境不同"),
    )
    reasons = [note for before, after, note in comparisons if before != after]
    if a.strategy.changed_during_run or b.strategy.changed_during_run:
        reasons.append("策略定义在回测期间发生变化")
    if any(check.status != "passed" for ev in (a, b) for check in (ev.lookahead, ev.execution_timing)):
        reasons.append("两次回测的前视与成交核查均通过才可比较")
    delta = {}
    if not reasons:
        for metric, after in b.result_summary.items():
            before = a.result_summary.get(metric)
            if before is not None and after is not None:
                delta[metric] = after - before
    return Comparison(comparable=not reasons, reasons=tuple(reasons), delta=delta)


class ResearchStore(WikiStore):
    extra_schema = """
    CREATE TABLE IF NOT EXISTS wiki_holdout_plans (
        id TEXT PRIMARY KEY, pair_id TEXT NOT NULL REFERENCES pairs(id), payload TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS wiki_holdout_plans_pair ON wiki_holdout_plans(pair_id);
    """

    def seal_holdout(self, pair_id: UUID, spec: HoldoutSpec) -> HoldoutPlan:
        with self.connect(write=True) as db:
            if db.execute("SELECT 1 FROM pairs WHERE id=?", (str(pair_id),)).fetchone() is None:
                raise KeyError(pair_id)
            for (payload,) in db.execute("SELECT payload FROM wiki_holdout_plans WHERE pair_id=?", (str(pair_id),)):
                plan = HoldoutPlan.model_validate_json(payload)
                if plan.model_dump(include=set(HoldoutSpec.model_fields)) == spec.model_dump():
                    return _classify_plan(plan)
                if plan.start <= spec.end and spec.start <= plan.end:
                    raise WikiConflictError("该区间已冻结，请沿用原计划或选择未使用的区间")
            reference = None
            for (payload,) in db.execute("SELECT payload FROM runs WHERE pair_id=?", (str(pair_id),)):
                prior = RunRecord.model_validate_json(payload)
                config = prior.evidence.config
                if prior.sample == "development" and config.end >= spec.start:
                    raise ValueError("留出样本必须在所有调试样本结束之后")
                if prior.sample == "holdout" and config.start <= spec.end and config.end >= spec.start:
                    raise WikiConflictError("这个留出区间已有可见结果，请选未使用的区间")
                if prior.sample == "development" and prior.run_id == spec.reference_run_id:
                    reference = prior.evidence
            if spec.reference_run_id and (reference is None or reference.strategy.changed_during_run):
                raise ValueError("请选择具有稳定策略版本的调试回测作为冻结基线")
            plan = _classify_plan(HoldoutPlan(
                **spec.model_dump(), id=uuid4(), created_at=utc_now(),
                effective_params={**(reference.config.params or {}), **spec.params} if reference else None,
                execution_config=_execution_config(reference.config) if reference else None,
                strategy_sha256=reference.strategy.sha256 if reference else None,
                runtime=reference.runtime if reference else None,
            ))
            db.execute("INSERT INTO wiki_holdout_plans VALUES (?,?,?)",
                       (str(plan.id), str(pair_id), plan.model_dump_json()))
            log_event(db, "holdout_sealed", str(plan.id))
            return plan

    def create_pair(self, request: Pair) -> PairRecord:
        with self.connect(write=True) as db:
            if request.page_slug and db.execute(
                "SELECT 1 FROM wiki_pages WHERE slug = ?", (request.page_slug,),
            ).fetchone() is None:
                raise ValueError("关联的 Wiki 条目不存在")
            pairs = [PairRecord.model_validate_json(row[0]) for row in db.execute("SELECT payload FROM pairs")]
            for pair in pairs:
                if (pair.symbol, pair.asset_type, pair.strategy_id) == (
                    request.symbol, request.asset_type, request.strategy_id,
                ):
                    if pair.model_dump(exclude={"id", "created_at"}) == request.model_dump():
                        return pair
                    raise WikiConflictError("这个标的和策略已配对，请打开已有配对")
            pair = PairRecord(**request.model_dump(), id=uuid4(), created_at=utc_now())
            db.execute("INSERT INTO pairs VALUES (?, ?, ?)", (str(pair.id), pair.model_dump_json(), pair.created_at))
            log_event(db, "pair_created", str(pair.id))
            return pair

    def pairs(self) -> list[PairRecord]:
        with self.connect() as db:
            return [PairRecord.model_validate_json(row[0]) for row in db.execute(
                "SELECT payload FROM pairs ORDER BY created_at DESC",
            )]

    def runs(self, pair_id: UUID) -> list[RunRecord]:
        with self.connect() as db:
            if db.execute("SELECT 1 FROM pairs WHERE id = ?", (str(pair_id),)).fetchone() is None:
                raise KeyError(pair_id)
            runs = []
            plans = {
                plan.id: _classify_plan(plan)
                for (payload,) in db.execute("SELECT payload FROM wiki_holdout_plans WHERE pair_id=?", (str(pair_id),))
                for plan in (HoldoutPlan.model_validate_json(payload),)
            }
            for (payload,) in db.execute(
                "SELECT payload FROM runs WHERE pair_id = ? ORDER BY created_at DESC", (str(pair_id),),
            ):
                run = RunRecord.model_validate_json(payload)
                feedback = tuple(Feedback.model_validate_json(row[0]) for row in db.execute(
                    "SELECT payload FROM feedback WHERE run_id = ? ORDER BY created_at, id", (run.run_id,),
                ))
                plan = plans.get(run.holdout_plan_id) if run.holdout_plan_id else None
                runs.append(run.model_copy(update={
                    "feedback": feedback,
                    "holdout_design": plan.design if plan else None,
                    "holdout_frozen_at": plan.created_at if plan else None,
                }))
            return runs

    def attach(self, pair_id: UUID, request: RunInput, data_dir: Path) -> RunRecord:
        evidence = Evidence.model_validate(load_evidence(data_dir, request.run_id))
        with self.connect(write=True) as db:
            row = db.execute("SELECT payload FROM pairs WHERE id = ?", (str(pair_id),)).fetchone()
            if row is None:
                raise KeyError(pair_id)
            pair = PairRecord.model_validate_json(row[0])
            if (
                evidence.config.symbols != [pair.symbol] or evidence.config.asset_type != pair.asset_type
                or evidence.config.strategy_id != pair.strategy_id or evidence.strategy.id != pair.strategy_id
            ):
                raise ValueError("回测证据必须与配对的单一标的、资产类型和策略完全一致")
            existing = db.execute("SELECT pair_id, payload FROM runs WHERE id = ?", (request.run_id,)).fetchone()
            if existing:
                run = RunRecord.model_validate_json(existing[1])
                if existing[0] == str(pair_id) and run.model_dump(include=set(RunInput.model_fields)) == request.model_dump():
                    return run
                raise WikiConflictError("该回测编号已按其他条件归档")
            previous = [RunRecord.model_validate_json(row[0]) for row in db.execute(
                "SELECT payload FROM runs WHERE pair_id = ?", (str(pair_id),),
            )]
            holdout_scope = None
            plan = None
            for prior in previous:
                if prior.sample == request.sample:
                    continue
                dev_end = evidence.config.end if request.sample == "development" else prior.evidence.config.end
                holdout_start = evidence.config.start if request.sample == "holdout" else prior.evidence.config.start
                if dev_end >= holdout_start:
                    raise ValueError("留出样本必须在所有调试样本结束之后")
            if request.sample == "holdout":
                if request.holdout_plan_id is None:
                    raise ValueError("请先冻结留出样本参数再运行回测")
                row = db.execute(
                    "SELECT payload FROM wiki_holdout_plans WHERE id=? AND pair_id=?",
                    (str(request.holdout_plan_id), str(pair_id)),
                ).fetchone()
                if row is None:
                    raise ValueError("找不到此配对冻结的留出计划")
                plan = _classify_plan(HoldoutPlan.model_validate_json(row[0]))
                holdout_scope = "bounded_config" if plan.execution_config is not None else "partial_config"
                if any(prior.holdout_plan_id == plan.id for prior in previous):
                    raise WikiConflictError("冻结计划已有结算结果，不能用不同回测覆盖")
                config = evidence.config
                options = config.model_extra or {}
                actual = config.params or {}
                filter_config = options.get("regime_filter")
                if (
                    evidence.started_at is None
                    or datetime.fromisoformat(evidence.started_at) <= datetime.fromisoformat(plan.created_at)
                    or config.start != plan.start or config.end != plan.end
                    or any(key not in actual or actual[key] != value for key, value in plan.params.items())
                    or options.get("max_exposure_pct") != plan.exposure
                    or bool(filter_config) != plan.strong
                    or (plan.strong and (
                        not isinstance(filter_config, dict)
                        or filter_config.get("states") not in (["strong", "lean_strong"], ["lean_strong", "strong"])
                    ))
                    or options.get("price_basis", "qfq") != "qfq"
                    or options.get("entry_fill") != "open_t+1" or options.get("exit_fill") != "open_t+1"
                    or options.get("max_positions") != 1
                    or evidence.strategy.changed_during_run
                    or (plan.data_sha256 is not None and evidence.data.sha256 != plan.data_sha256)
                    or (plan.effective_params is not None and actual != plan.effective_params)
                    or (plan.execution_config is not None and _execution_config(config) != plan.execution_config)
                    or (plan.strategy_sha256 is not None and evidence.strategy.sha256 != plan.strategy_sha256)
                    or (plan.runtime is not None and evidence.runtime != plan.runtime)
                ):
                    raise ValueError("回测时间或实际配置与冻结计划不一致")
            elif request.holdout_plan_id is not None:
                raise ValueError("调试样本不能使用留出计划")
            baseline = next((item for item in previous if item.run_id == request.baseline_run_id), None)
            if request.baseline_run_id and (baseline is None or baseline.sample != request.sample):
                raise ValueError("基线必须属于同一配对和样本类型")
            comparison = compare(baseline.evidence, evidence) if baseline else None
            run = RunRecord(**request.model_dump(), evidence=evidence, comparison=comparison,
                            created_at=utc_now(), holdout_scope=holdout_scope,
                            holdout_design=plan.design if plan else None, holdout_frozen_at=plan.created_at if plan else None)
            db.execute("INSERT INTO runs VALUES (?, ?, ?, ?)", (run.run_id, str(pair_id), run.model_dump_json(), run.created_at))
            log_event(db, "run_attached", run.run_id)
            return run

    def review(self, pair_id: UUID, run_id: str, request: FeedbackInput) -> Feedback:
        with self.connect(write=True) as db:
            if db.execute(
                "SELECT 1 FROM runs WHERE id = ? AND pair_id = ?", (run_id, str(pair_id)),
            ).fetchone() is None:
                raise KeyError(run_id)
            review = Feedback(**request.model_dump(), id=uuid4(), recorded_at=utc_now())
            db.execute("INSERT INTO feedback VALUES (?, ?, ?, ?)", (
                str(review.id), run_id, review.model_dump_json(), review.recorded_at,
            ))
            log_event(db, "feedback_recorded", run_id)
            return review


def _execution_config(config: EvidenceConfig) -> dict[str, JsonValue]:
    return config.model_dump(exclude={"start", "end", "params", "max_exposure_pct", "regime_filter"})


def _classify_plan(plan: HoldoutPlan) -> HoldoutPlan:
    frozen = recorded_day(plan.created_at)
    design = None if frozen is None else "prospective" if frozen < plan.start else "historical"
    return plan.model_copy(update={"design": design})
