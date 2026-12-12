"""Summarize the available backtest and feedback evidence for Wiki readers."""

from datetime import date

from pydantic import JsonValue

from .research import PairRecord, ResearchStore, RunRecord
from .store import recorded_day

_EVIDENCE_GRADE = (
    "checks_incomplete", "development_checks_passed", "partial_holdout_checks_passed",
    "historical_config_frozen_checks_passed", "prospective_config_frozen_checks_passed",
)


def evidence_grade(run: RunRecord) -> str:
    ev = run.evidence
    produced = recorded_day(ev.created_at)
    if (
        ev.lookahead.status != "passed" or ev.execution_timing.status != "passed"
        or ev.strategy.changed_during_run or (ev.result_summary.get("n_trades") or 0) <= 0
        or produced is None or produced < ev.config.end
    ):
        return _EVIDENCE_GRADE[0]
    if run.sample == "development":
        return _EVIDENCE_GRADE[1]
    if run.holdout_scope != "bounded_config" or run.holdout_design is None:
        return _EVIDENCE_GRADE[2]
    started = recorded_day(ev.started_at) if ev.started_at else None
    if run.holdout_design == "prospective":
        # Daily bars from the final session must be known before claiming prospective evidence.
        return _EVIDENCE_GRADE[4] if started and started > ev.config.end else _EVIDENCE_GRADE[0]
    return _EVIDENCE_GRADE[3]


def available_on(run: RunRecord) -> date | None:
    archived = recorded_day(run.created_at)
    produced = recorded_day(run.evidence.created_at)
    if archived is None or produced is None:
        return None
    return max(archived, produced, run.evidence.config.end)


def _preferred_runs(runs: list[RunRecord], as_of: date | None) -> list[RunRecord]:
    eligible = [
        run for run in runs
        if as_of is None or ((available := available_on(run)) is not None and available <= as_of)
    ]
    return sorted(eligible, key=lambda run: _EVIDENCE_GRADE.index(evidence_grade(run)), reverse=True)[:2]


def _reviews(run: RunRecord, as_of: date | None) -> list[dict[str, JsonValue]]:
    visible = [
        entry for entry in run.feedback
        if as_of is None or ((recorded := recorded_day(entry.recorded_at)) is not None and recorded <= as_of)
    ]
    return [{"conclusion": row.conclusion, "note": row.note[:500]} for row in visible[-2:]]


def run_feedback_context(
    pairs: list[PairRecord], store: ResearchStore, *, as_of: date | None = None,
) -> list[dict[str, JsonValue]]:
    """Give the maintainer a bounded index without sending historical bars."""
    candidates = [(pair, run) for pair in pairs for run in _preferred_runs(store.runs(pair.id), as_of)]
    candidates.sort(key=lambda entry: _EVIDENCE_GRADE.index(evidence_grade(entry[1])), reverse=True)
    return [
        {
            "symbol": pair.symbol,
            "strategy_id": pair.strategy_id,
            "page_slug": pair.page_slug,
            "sample": run.sample,
            "holdout_scope": run.holdout_scope,
            "holdout_design": run.holdout_design,
            "holdout_frozen_at": run.holdout_frozen_at,
            "availability_date": available.isoformat() if (available := available_on(run)) else None,
            "backtest_created_at": run.evidence.created_at,
            "archived_at": run.created_at,
            "evidence_grade": evidence_grade(run),
            "run_id": run.run_id,
            "start": run.evidence.config.start.isoformat(),
            "end": run.evidence.config.end.isoformat(),
            "params": run.evidence.config.params,
            "data_sha256": run.evidence.data.sha256,
            "strategy_sha256": run.evidence.strategy.sha256,
            "lookahead": run.evidence.lookahead.status,
            "execution_timing": run.evidence.execution_timing.status,
            "stats": run.evidence.result_summary,
            "reviews": _reviews(run, as_of),
        }
        for pair, run in candidates[:10]
    ]
