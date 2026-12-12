"""Forecast inputs and probability evaluation for the single-stock comparison."""

from collections import Counter, deque
from dataclasses import dataclass
from datetime import date, time, timedelta
from hashlib import sha256
from itertools import pairwise
from math import isfinite
from statistics import fmean

import polars as pl
from pydantic import ValidationError

from app.forecasting.inputs import ForecastCheck, ForecastInputs, adjacent_outcomes
from app.forecasting.models import (
    DailyForecast,
    Direction,
    ModelName,
    Prediction,
    ProbabilityGate,
    brier_score,
    classify,
    predict_from_directions,
    probability_gate,
)
from app.forecasting.provenance import forecast_model_version
from app.forecasting.store import ForecastStore
from app.market_time import CN_TZ

from .replay_inputs import ReplayInputs


@dataclass(frozen=True)
class ForecastTrace:
    forecasts: dict[date, Prediction]
    outcomes: dict[date, Direction]
    warmup_settled: int = 0
    provenance_rejected: int = 0


def capture_forecast_checks(
    store: ForecastStore, records: tuple[DailyForecast, ...], symbol: str, expected_model: str | None,
    sessions: tuple[date, ...],
) -> dict[date, ForecastCheck]:
    current_model = forecast_model_version()
    signals = {target: signal for signal, target in pairwise(sessions)}
    return {
        record.date: _check_forecast(store, record, symbol, expected_model or current_model, signals.get(record.date))
        for record in records
    }


def _check_forecast(
    store: ForecastStore, record: DailyForecast, symbol: str, expected_model: str,
    signal: date | None,
) -> ForecastCheck:
    provenance = record.provenance.get(symbol)
    digest = provenance.inputs_sha256 if provenance else None
    if provenance is None or provenance.inputs_version is None:
        return ForecastCheck(status="missing_legacy", inputs_sha256=digest)
    result = ForecastCheck(status="mismatch", inputs_sha256=digest)
    if provenance.inputs_version != 1 or provenance.model_version != expected_model or record.data_through != signal:
        return result
    stamp = provenance.created_at
    if stamp.utcoffset() is None:
        return result
    created = stamp.astimezone(CN_TZ)
    if created.date() != record.date or created.time() >= time(9, 15):
        return result
    try:
        raw = store.read_inputs(provenance.inputs_sha256)
        if sha256(raw).hexdigest() != provenance.inputs_sha256:
            return result
        inputs = ForecastInputs.model_validate_json(raw)
        if (
            inputs.canonical() != raw
            or inputs.symbol != symbol
            or inputs.target != record.date
            or inputs.data_through != record.data_through
            or inputs.model_version != provenance.model_version
            or inputs.model_version != forecast_model_version()
            or inputs.prediction() != record.stocks.get(symbol)
        ):
            return result
    except (OSError, ValidationError, KeyError, ValueError):
        return result
    return ForecastCheck(status="verified", inputs_sha256=digest)


def forecast_series(inputs: ReplayInputs) -> ForecastTrace:
    """Forecast each execution day before adding that day's outcome to model history."""
    manifest = inputs.manifest
    symbol, = manifest.members
    archived = {record.date: record for record in inputs.forecasts}
    closes = dict(inputs.adjusted.select("date", "close").iter_rows())
    forecasts: dict[date, Prediction] = {}
    outcomes: dict[date, Direction] = {}
    history: deque[tuple[date, Prediction, Direction]] = deque(maxlen=60)
    evaluation_start = manifest.sessions[1]
    sessions = (*manifest.forecast_warmup_sessions[:-1], *manifest.sessions)
    warmup_settled = 0
    provenance_rejected = 0
    for signal, target in pairwise(sessions):
        prediction = None
        if manifest.archived_forecasts:
            record = archived.get(target)
            provenance = record.provenance.get(symbol) if record else None
            if record and (inputs.forecast_checks or manifest.forecast_version == "probability-v4"):
                check = inputs.forecast_checks.get(target)
                if (
                    check is None or check.status != "verified" or provenance is None
                    or check.inputs_sha256 != provenance.inputs_sha256 or record.data_through != signal
                ):
                    provenance_rejected += 1
                    continue
            if record and manifest.expected_model and (
                provenance is None or provenance.model_version != manifest.expected_model
            ):
                provenance_rejected += 1
                continue
            timestamp = provenance.created_at if provenance else record.created_at if record else None
            if record and timestamp and timestamp.utcoffset() is not None:
                created = timestamp.astimezone(CN_TZ)
                if created.date() == target and created.time() < time(9, 15) and record.data_through == signal:
                    prediction = record.stocks.get(symbol)
        elif signal in closes:
            prices = inputs.adjusted.filter(pl.col("date").is_between(signal - timedelta(days=370), signal))
            values = prices["close"].tail(250).to_list()
            if len(values) >= 65 and all(value is not None and isfinite(value) and value > 0 for value in values):
                cutoff = signal - timedelta(days=365)
                eligible = (
                    adjacent_outcomes(prices["date"].tail(250).to_list(), manifest.forecast_training_sessions)
                    if manifest.forecast_version == "probability-v4" else None
                )
                prediction = predict_from_directions(
                    values, [(pred, actual) for day, pred, actual in history
                             if manifest.forecast_version == "probability-v1" or day >= cutoff],
                    eligible_outcomes=eligible,
                )
        if prediction is not None and target >= evaluation_start:
            forecasts[target] = prediction
        previous, current = closes.get(signal), closes.get(target)
        if all(value is not None and isfinite(value) and value > 0 for value in (previous, current)):
            direction = classify(current / previous - 1)
            if target >= evaluation_start:
                outcomes[target] = direction
            if prediction is not None:
                history.append((target, prediction, direction))
                warmup_settled += target < evaluation_start
    return ForecastTrace(forecasts, outcomes, warmup_settled, provenance_rejected)


def gate_diagnostics(
    trace: ForecastTrace, sessions: tuple[date, ...], margin: float,
) -> dict[str, int | dict[ProbabilityGate, int] | dict[ModelName, int]]:
    return {
        "warmup_settled": trace.warmup_settled,
        "model_days": dict(Counter(pred.model for pred in trace.forecasts.values())),
        "gate_days": dict(Counter(probability_gate(trace.forecasts.get(day), margin) for day in sessions)),
    }


def probability_metrics(
    forecasts: dict[date, Prediction], outcomes: dict[date, Direction], session_count: int,
) -> dict:
    """Score candidate and historical-frequency baseline on identical settled days."""
    pairs = [(prediction, outcomes[day]) for day, prediction in forecasts.items() if day in outcomes]
    active = [brier_score(p.forecasts[p.model], actual) for p, actual in pairs]
    baseline = [brier_score(p.forecasts["base_rate"], actual) for p, actual in pairs]
    score = fmean(active) if active else None
    reference = fmean(baseline) if baseline else None
    calibration = []
    for low in range(0, 100, 20):
        bucket = [(p.forecasts[p.model]["up"], actual == "up") for p, actual in pairs
                  if min(99, int(p.forecasts[p.model]["up"] * 100)) // 20 == low // 20]
        if bucket:
            calibration.append({"lower_pct": low, "samples": len(bucket),
                                "mean_up": fmean(p for p, _ in bucket),
                                "observed_up": fmean(actual for _, actual in bucket)})
    return {
        "available": len(forecasts), "sessions": session_count, "settled": len(pairs),
        "brier": score, "base_rate_brier": reference,
        "brier_skill": 1 - score / reference if score is not None and reference else None,
        "up_calibration": calibration,
    }
