"""Atomic persistence and backward reads of the previous scheduled prototype."""

from datetime import date, timedelta
from functools import lru_cache
from hashlib import sha256
from json import loads
from pathlib import Path

from pydantic import TypeAdapter

from app.services.fs_utils import atomic_write_text

from .inputs import ForecastInputs, InputDigest
from .models import Actual, DailyForecast, ForecastSettings, Prediction, scores

_ACTUALS = TypeAdapter(dict[str, Actual])


@lru_cache(maxsize=2048)
def _read_file(path: Path, identity: tuple[int, int, int]) -> bytes:
    """Reuse parsed archive bytes while inode, time and size remain unchanged."""
    return path.read_bytes()


class ForecastStore:
    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / "user_data" / "market_forecasts"
        self.legacy = data_dir / "research" / "powergrid-watchlist" / "forecast-ledger"

    def write(self, name: str, contents: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.root / name, contents, mode=0o600, durable=True)

    def settings(self) -> ForecastSettings:
        path = self.root / "settings.json"
        return ForecastSettings.model_validate_json(path.read_bytes()) if path.exists() else ForecastSettings()

    def save_settings(self, settings: ForecastSettings) -> None:
        self.write("settings.json", settings.model_dump_json())

    def save_inputs(self, inputs: ForecastInputs) -> InputDigest:
        payload = inputs.canonical()
        digest = sha256(payload).hexdigest()
        path = self.root / "inputs" / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, payload.decode("utf-8"), mode=0o600, durable=True)
        return digest

    def read_inputs(self, digest: InputDigest) -> bytes:
        return (self.root / "inputs" / f"{digest}.json").read_bytes()

    def forecasts(self, start: date, end: date) -> list[DailyForecast]:
        paths = {}
        for root in (self.legacy, self.root):
            for path in root.glob("????-??-??.forecast.json"):
                try:
                    day = date.fromisoformat(path.name[:10])
                except ValueError:
                    continue
                if start <= day <= end:
                    paths[day] = path
        return [DailyForecast.model_validate_json(self._read(path)) for _, path in sorted(paths.items())]

    @staticmethod
    def _read(path: Path) -> bytes:
        stat = path.stat()
        return _read_file(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))

    def _path(self, day: date, kind: str) -> Path:
        name = f"{day.isoformat()}.{kind}.json"
        native = self.root / name
        return native if native.exists() else self.legacy / name

    def forecast(self, day: date) -> DailyForecast | None:
        path = self._path(day, "forecast")
        return DailyForecast.model_validate_json(self._read(path)) if path.exists() else None

    def actuals(self, day: date) -> dict[str, Actual]:
        path = self._path(day, "actual")
        return _ACTUALS.validate_json(self._read(path)) if path.exists() else {}

    def save_actuals(self, day: date, actuals: dict[str, Actual]) -> None:
        self.write(f"{day}.actual.json", _ACTUALS.dump_json(actuals).decode())

    def observations(
        self, entries: list[tuple[DailyForecast, dict[str, Actual]]], symbol: str,
    ) -> list[tuple[Prediction, Actual]]:
        return [(prediction, actual) for _, prediction, actual in self.dated_observations(entries, symbol)]

    def dated_observations(
        self, entries: list[tuple[DailyForecast, dict[str, Actual]]], symbol: str,
    ) -> list[tuple[date, Prediction, Actual]]:
        return [
            (day.date, day.stocks[symbol], outcomes[symbol])
            for day, outcomes in entries
            if symbol in day.stocks and symbol in outcomes
        ][-60:]

    def dashboard(self, today: date, *, limit: int = 60) -> dict:
        settings = self.settings()
        days = self.forecasts(today - timedelta(days=365), today)
        entries = [(day, self.actuals(day.date)) for day in days]
        status = self.root / "status.json"

        summaries = {}
        for symbol in settings.symbols:
            history = self.observations(entries, symbol)
            summaries[symbol] = {
                "samples": len(history),
                "hits": sum(p.direction == a.direction for p, a in history),
                "model": next((day.stocks[symbol].model for day in reversed(days) if symbol in day.stocks), None),
                "scores": scores(history),
            }
        return {
            "settings": settings,
            "records": [
                {"forecast": day, "actuals": actuals}
                for day, actuals in reversed(entries[-limit:])
            ],
            "history_total": min(60, len(entries)),
            "evaluation": summaries,
            "last_run": loads(status.read_text()) if status.exists() else {},
        }
