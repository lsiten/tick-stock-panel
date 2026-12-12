"""Keep immutable plan inputs separate from the simulated ledger and submission receipts."""

import json
from datetime import date
from pathlib import Path

from pydantic import TypeAdapter

from app.services.fs_utils import atomic_write_text

from .models import Arm, Attempt, Plan, Receipt, Study

_RECEIPTS = TypeAdapter(dict[str, Receipt])
_STUDY = TypeAdapter(Study | None)


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.root = data_dir / "user_data" / "extensions" / "watchlist_actions"

    def _write(self, path: Path, value: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, value, mode=0o600, durable=True)

    def study(self) -> Study | None:
        path = self.root / "study.json"
        return _STUDY.validate_json(path.read_bytes()) if path.exists() else None

    def save_study(self, value: Study) -> None:
        self._write(self.root / "study.json", value.model_dump_json())

    def scope(self, study: Study) -> "Store":
        if study.storage == 1:
            return self
        store = Store(self.data_dir)
        store.root = self.root / "studies" / study.id
        return store

    def archived(self) -> list[Study]:
        return sorted(
            (
                Study.model_validate_json(path.read_bytes())
                for path in (self.root / "archive").glob("*.json")
            ),
            key=lambda study: study.started_at,
            reverse=True,
        )

    def archived_performance(self, study: Study) -> dict | None:
        path = self.root / "archive" / study.id / "performance.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def archived_attribution(self, study: Study, arm: Arm) -> dict | None:
        path = self.root / "archive" / study.id / "attribution.json"
        return json.loads(path.read_text(encoding="utf-8"))[arm] if path.exists() else None

    def archive(self, value: Study, report: dict, attribution: dict[Arm, dict]) -> None:
        self._write(
            self.root / "archive" / value.id / "performance.json",
            json.dumps(report, ensure_ascii=False, allow_nan=False),
        )
        self._write(
            self.root / "archive" / value.id / "attribution.json",
            json.dumps(attribution, ensure_ascii=False, allow_nan=False),
        )
        self._write(self.root / "archive" / f"{value.id}.json", value.model_dump_json())
        self._write(self.root / "study.json", "null")

    def days(self) -> list[date]:
        return sorted(date.fromisoformat(path.stem) for path in self.root.glob("????-??-??.json"))

    def plan(self, day: date) -> Plan:
        return Plan.model_validate_json((self.root / f"{day}.json").read_bytes())

    def save_plan(self, value: Plan) -> None:
        self._write(self.root / f"{value.execution_date}.json", value.model_dump_json())

    def receipts(self, day: date) -> dict[str, Receipt]:
        path = self.root / f"{day}.receipts.json"
        return _RECEIPTS.validate_json(path.read_bytes()) if path.exists() else {}

    def save_receipts(self, day: date, receipts: dict[str, Receipt]) -> None:
        self._write(self.root / f"{day}.receipts.json", _RECEIPTS.dump_json(receipts).decode())

    def last_attempt(self) -> Attempt | None:
        path = self.root / "last-attempt.json"
        return Attempt.model_validate_json(path.read_bytes()) if path.exists() else None

    def save_attempt(self, value: Attempt) -> None:
        self._write(self.root / "last-attempt.json", value.model_dump_json())
