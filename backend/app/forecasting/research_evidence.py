"""Read sealed replay evidence for a symbol without altering forecast policy."""

import re
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ValidationError

from app.services.fs_utils import atomic_write_text

EVIDENCE_PATH = Path("user_data/extensions/watchlist_actions/holdout_evidence")


class ForecastResearchEvidence(BaseModel):
    report_id: UUID
    symbol: str
    through: date
    probability_margin: float
    settled: int
    brier_skill: float | None
    normal_lift_pct: float
    stress_lift_pct: float | None
    blockers: tuple[str, ...]
    shadow: str | None = None
    model_version: str | None = None
    execution_version: str | None = None
    published_at: AwareDatetime | None = None

    def label(self) -> str:
        status = "留出期未达门槛" if self.blockers else "留出期达门槛，待前向模拟确认"
        return f"{status} · 回放 {self.report_id.hex}"


def _read(path: Path) -> ForecastResearchEvidence | None:
    try:
        return ForecastResearchEvidence.model_validate_json(path.read_bytes())
    except (FileNotFoundError, ValidationError):
        return None


def read_evidence(
    data_dir: Path, symbol: str, before: date, *, as_of: datetime | None = None,
) -> ForecastResearchEvidence | None:
    """Select the most recent completed holdout available by the requested cutoff."""
    if not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", symbol):
        return None
    root = data_dir / EVIDENCE_PATH
    files = (root / f"{symbol}.json", *(root / symbol).glob("*.json"))
    available = [
        evidence for path in files
        if not path.is_symlink() and (evidence := _read(path)) is not None
        and evidence.symbol == symbol and evidence.through < before
        and (as_of is None or (evidence.published_at is not None and evidence.published_at <= as_of))
    ]
    return max(
        available,
        key=lambda evidence: (
            evidence.through, evidence.published_at or datetime.min.replace(tzinfo=UTC), evidence.report_id,
        ),
        default=None,
    )


def read_current_evidence(data_dir: Path, symbol: str, before: date) -> ForecastResearchEvidence | None:
    evidence = read_evidence(data_dir, symbol, before)
    if evidence is None or evidence.blockers:
        return evidence
    from app.custom.watchlist_actions.holdout import execution_version
    from app.forecasting.provenance import forecast_model_version

    if evidence.model_version != forecast_model_version() or evidence.execution_version != execution_version():
        return evidence.model_copy(update={"blockers": ("模型或撮合版本已变化，需重新验证",), "shadow": None})
    return evidence


def publish_evidence(data_dir: Path, evidence: ForecastResearchEvidence) -> None:
    root = data_dir / EVIDENCE_PATH
    path = root / evidence.symbol / f"{evidence.report_id.hex}.json"
    legacy = _read(root / f"{evidence.symbol}.json")
    if path.exists() or (legacy and legacy.report_id == evidence.report_id):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, evidence.model_dump_json(), durable=True)
