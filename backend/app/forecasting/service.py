"""Generate and reconcile forecasts using the same daily repository as the workbench."""

from datetime import date, datetime, time, timedelta
from math import isfinite
from threading import RLock

import polars as pl

from app.market_time import cn_now
from app.tickflow.repository import KlineRepository

from .calendar import next_session, previous_session, training_sessions
from .inputs import ForecastInputs
from .models import (
    Actual,
    DailyForecast,
    ForecastProvenance,
    ForecastSettings,
    Prediction,
    classify,
    operation_advice,
    shadow_advice,
)
from .provenance import forecast_model_version
from .research_evidence import ForecastResearchEvidence, read_current_evidence
from .store import ForecastStore

WRITE_LOCK = RLock()
OPEN_CUTOFF = time(9, 15)
CLOSE_CUTOFF = time(15, 30)
VENUES = {"SH": "XSHG", "SZ": "XSHE", "BJ": "XBSE"}
_COLUMNS = ["symbol", "date", "close"]


class ForecastUnavailableError(RuntimeError):
    pass


def allowed_symbols(repo: KlineRepository, symbols: list[str]) -> set[str]:
    if not symbols:
        return set()
    instruments = repo.get_instruments()
    if instruments.is_empty():
        return set()
    return set(instruments.filter(pl.col("symbol").is_in(symbols))["symbol"].to_list()) & {
        symbol for symbol in symbols if symbol.rpartition(".")[2] in VENUES
    }


def create_forecast(
    repo: KlineRepository, store: ForecastStore, settings: ForecastSettings, at: datetime,
) -> DailyForecast | None:
    if at.time() >= OPEN_CUTOFF:
        raise ForecastUnavailableError("已过 09:15，不能补写盘前预测")
    if not settings.symbols:
        raise ForecastUnavailableError("请先选择预测标的")
    day = at.date()
    previous_record = store.forecast(day)
    pending = [symbol for symbol in settings.symbols if previous_record is None or symbol not in previous_record.stocks]
    if previous_record is not None and not pending:
        return previous_record
    markets = {VENUES[symbol.rpartition(".")[2]] for symbol in settings.symbols}
    previous = previous_session(day, at, markets)
    if previous is None:
        return None
    if previous_record is not None and previous_record.data_through != previous:
        return previous_record
    try:
        forecasts, skipped, inputs = _calculate(repo, store, pending, target=day, previous=previous, at=at)
    except ForecastUnavailableError:
        if previous_record is not None:
            return previous_record
        raise
    research = _research(repo, forecasts, day)
    with WRITE_LOCK:
        existing = store.forecast(day)
        if existing is not None and existing.data_through != previous:
            return existing
        if existing is not None:
            forecasts = {symbol: prediction for symbol, prediction in forecasts.items() if symbol not in existing.stocks}
            if not forecasts:
                return existing
        fingerprints = {symbol: store.save_inputs(inputs[symbol]) for symbol in forecasts}
        finished = cn_now()
        if finished.date() != day or finished.time() >= OPEN_CUTOFF:
            raise ForecastUnavailableError("计算超过盘前窗口，本次未保存")
        stocks = {**(existing.stocks if existing else {}), **forecasts}
        waiting = {**(existing.skipped if existing else {}), **skipped}
        record = DailyForecast(
            date=day, created_at=existing.created_at if existing else finished, data_through=previous,
            stocks=stocks, skipped={symbol: reason for symbol, reason in waiting.items()
                                    if symbol in settings.symbols and symbol not in stocks},
            advice={**(existing.advice if existing else {}),
                    **{symbol: operation_advice(prediction) for symbol, prediction in forecasts.items()}},
            research={**(existing.research if existing else {}),
                      **{symbol: research[symbol] for symbol in forecasts if symbol in research}},
            provenance={**(existing.provenance if existing else {}), **{
                symbol: ForecastProvenance(created_at=finished, model_version=inputs[symbol].model_version,
                                           inputs_sha256=fingerprints[symbol], inputs_version=inputs[symbol].version)
                for symbol in forecasts
            }},
        )
        store.write(f"{day}.forecast.json", record.model_dump_json())
        return record


def preview_forecast(
    repo: KlineRepository, store: ForecastStore, settings: ForecastSettings, at: datetime,
) -> DailyForecast:
    """Estimate the next session without sealing a record or using intraday bars."""
    if not settings.symbols:
        raise ForecastUnavailableError("请先选择预测标的")
    markets = {VENUES[symbol.rpartition(".")[2]] for symbol in settings.symbols}
    target, previous = next_session(at, markets)
    if previous == at.date() and at.time() < CLOSE_CUTOFF:
        raise ForecastUnavailableError("请在今日收盘且日线同步后，再预览下一交易日")
    forecasts, skipped, _ = _calculate(repo, store, settings.symbols, target=target, previous=previous, at=at)
    return DailyForecast(date=target, created_at=cn_now(), data_through=previous,
                         stocks=forecasts, skipped=skipped,
                         advice={symbol: operation_advice(pred) for symbol, pred in forecasts.items()},
                         research=_research(repo, forecasts, target))


def _research(
    repo: KlineRepository, forecasts: dict[str, Prediction], target: date,
) -> dict[str, ForecastResearchEvidence]:
    return {
        symbol: evidence.model_copy(update={"shadow": shadow_advice(prediction, evidence)})
        for symbol, prediction in forecasts.items()
        if (evidence := read_current_evidence(repo.store.data_dir, symbol, target)) is not None
    }


def _calculate(
    repo: KlineRepository, store: ForecastStore, symbols: list[str], *, target: date, previous: date, at: datetime,
) -> tuple[dict[str, Prediction], dict[str, str], dict[str, ForecastInputs]]:
    window_start = previous - timedelta(days=370)
    bars = repo.get_daily_batch(symbols, window_start, previous, _COLUMNS)
    if bars.is_empty():
        raise ForecastUnavailableError("本地日线未就绪")
    entries = [
        (item, store.actuals(item.date))
        for item in store.forecasts(previous - timedelta(days=365), previous)
    ]
    grouped = bars.sort("date").partition_by("symbol", as_dict=True)
    forecasts: dict[str, Prediction] = {}
    skipped: dict[str, str] = {}
    inputs: dict[str, ForecastInputs] = {}
    calendars: dict[str, tuple[date, ...]] = {}
    model_version = forecast_model_version()
    for symbol in symbols:
        stock = grouped.get((symbol,))
        if stock is None or stock["date"][-1] != previous:
            skipped[symbol] = f"缺少上一交易日 {previous} 的日线"
            continue
        prices = stock["close"].tail(250).to_list()
        if len(prices) < 65 or any(p is None or not isfinite(p) or p <= 0 for p in prices):
            skipped[symbol] = "至少需要 65 根有效日线"
            continue
        venue = VENUES[symbol.rpartition(".")[2]]
        if venue not in calendars:
            calendars[venue] = training_sessions(window_start, previous, at, venue)
        inputs[symbol] = ForecastInputs(
            symbol=symbol, target=target, data_through=previous, model_version=model_version,
            daily=tuple(zip(stock["date"].tail(250).to_list(), prices, strict=True)),
            sessions=calendars[venue],
            history=tuple(
                (day, pred, actual.direction) for day, pred, actual in store.dated_observations(entries, symbol)
            ),
        )
        forecasts[symbol] = inputs[symbol].prediction()
    if not forecasts:
        raise ForecastUnavailableError("标的日线未就绪。请确认上一交易日已同步，且具备至少 65 根有效日线。")
    return forecasts, skipped, inputs


def _settle_one(
    repo: KlineRepository, store: ForecastStore, record: DailyForecast,
) -> tuple[int, int]:
    actuals = store.actuals(record.date)
    remaining = list(set(record.stocks) - set(actuals))
    if not remaining:
        return 0, 0
    adjusted = repo.get_daily_batch(remaining, record.data_through, record.date, _COLUMNS)
    if adjusted.is_empty():
        return 0, len(remaining)
    try:
        original = repo.get_backtest_raw_daily(remaining, record.date, record.date)
    except ValueError:
        return 0, len(remaining)
    prices = {row["symbol"]: row for row in original.iter_rows(named=True)}
    observed: dict[str, Actual] = {}
    for symbol in remaining:
        pair = adjusted.filter(pl.col("symbol") == symbol).sort("date")
        raw = prices.get(symbol)
        if (
            raw is None or pair["date"].to_list() != [record.data_through, record.date]
            or any(p is None or not isfinite(p) or p <= 0 for p in pair["close"])
            or any(raw[f"raw_{key}"] is None or not isfinite(raw[f"raw_{key}"])
                   or raw[f"raw_{key}"] <= 0 for key in ("open", "high", "low", "close"))
        ):
            continue
        change = pair["close"][1] / pair["close"][0] - 1
        observed[symbol] = Actual(
            direction=classify(change), return_pct=change * 100,
            open=raw["raw_open"], high=raw["raw_high"], low=raw["raw_low"], close=raw["raw_close"],
        )
    with WRITE_LOCK:
        current = store.actuals(record.date)
        fresh = {symbol: value for symbol, value in observed.items() if symbol not in current}
        if fresh:
            store.save_actuals(record.date, {**current, **fresh})
    return len(fresh), len(set(remaining) - set(current) - set(fresh))


def settle(repo: KlineRepository, store: ForecastStore, at: datetime) -> dict[str, int]:
    cutoff = at.date() if at.time() >= CLOSE_CUTOFF else at.date() - timedelta(days=1)
    count, pending = 0, 0
    latest = repo.latest_enriched_date("stock")
    for record in store.forecasts(cutoff - timedelta(days=365), cutoff):
        if latest is None or record.date > latest:
            pending += len(set(record.stocks) - set(store.actuals(record.date)))
            continue
        new, waiting = _settle_one(repo, store, record)
        count += new
        pending += waiting
    return {"settled": count, "pending": pending}
