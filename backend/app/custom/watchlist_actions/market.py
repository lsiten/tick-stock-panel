"""Point-in-time inputs from the workbench daily repositories."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import isfinite
from statistics import fmean
from typing import TYPE_CHECKING

import polars as pl
from tivelo_data.legacy.daily_validation import CLOSE_CUTOFF
from tivelo_data.legacy.repository_state import EnrichedGenerationUnavailableError

from app.forecasting.calendar import next_session, previous_session
from app.forecasting.models import predict
from app.forecasting.service import VENUES, allowed_symbols
from app.services.trading_day import is_scheduled_closure
from app.strategy import paper
from app.tickflow.repository import KlineRepository

from .decisions import Market, Quote

if TYPE_CHECKING:
    from .replay_inputs import ReplayInputs


class StudyUnavailableError(ValueError):
    """A known prerequisite for planning or settlement is missing."""


def planning_dates(at: datetime, symbols: tuple[str, ...]) -> tuple[date, date]:
    venues = {VENUES[symbol.rpartition(".")[2]] for symbol in symbols}
    if at.time() < time(9, 15):
        previous = previous_session(at.date(), at, venues)
        if previous is not None:
            return previous, at.date()
    execution, signal = next_session(at, venues)
    if signal == at.date() and at.time() < time(15, 35):
        raise StudyUnavailableError("等待今日收盘及日线同步，15:35 后可生成下一份清单")
    if signal < at.date() and not is_scheduled_closure(at) and at.time() < time(15, 35):
        raise StudyUnavailableError("当日开盘委托窗口已关闭，等待盘后生成新清单")
    return signal, execution


def prepare_market(
    repo: KlineRepository,
    signal: date,
    pools: tuple[tuple[str, ...], tuple[str, ...]],
    held: set[str],
    *,
    require_latest: bool = True,
) -> Market:
    members, benchmark = pools
    symbols = list(dict.fromkeys((*members, *benchmark, *sorted(held))))
    if require_latest and repo.latest_enriched_date("stock") != signal:
        raise StudyUnavailableError(f"等待 {signal} 日线同步完成")
    try:
        generation = repo.get_enriched_generation_snapshot("stock").through(signal)
        raw = repo.get_backtest_raw_daily(symbols, signal, signal)
        bars = repo.get_daily_batch(
            symbols, signal - timedelta(days=370), signal, ["symbol", "date", "close"]
        )
        if repo.get_enriched_generation_snapshot("stock").through(signal) != generation:
            raise StudyUnavailableError("行情正在更新，请稍后重新生成")
    except EnrichedGenerationUnavailableError as err:
        raise StudyUnavailableError("行情正在更新或等待完整性修复") from err
    except ValueError as err:
        raise StudyUnavailableError(str(err)) from err
    closes = {
        row["symbol"]: row["raw_close"]
        for row in raw.iter_rows(named=True)
        if row["raw_close"] is not None and isfinite(row["raw_close"]) and row["raw_close"] > 0
    }
    if bars.is_empty() or not closes:
        raise StudyUnavailableError("所选股票缺少盘后日线")
    return Market(members, benchmark, calculate_quotes(bars, closes, signal), generation)


def calculate_quotes(
    bars: pl.DataFrame, closes: dict[str, float], signal: date
) -> dict[str, Quote]:
    quotes: dict[str, Quote] = {}
    for (symbol,), stock in bars.sort("date").partition_by("symbol", as_dict=True).items():
        if symbol not in closes or stock["date"][-1] != signal:
            continue
        prices = stock["close"].tail(250).to_list()
        if any(price is None or not isfinite(price) or price <= 0 for price in prices[-20:]):
            continue
        momentum = prices[-1] / fmean(prices[-20:]) - 1 if len(prices) >= 20 else None
        ready = len(prices) >= 65 and all(p is not None and isfinite(p) and p > 0 for p in prices)
        # Pin the forecast arm to the existing MA20 probability model for this experiment.
        prediction = predict(prices, []) if ready else None
        quotes[symbol] = Quote(closes[symbol], momentum, prediction)
    return quotes


def supported_symbols(repo: KlineRepository, candidates: list[str]) -> tuple[str, ...]:
    known = allowed_symbols(repo, candidates)
    return tuple(symbol for symbol in dict.fromkeys(candidates) if symbol in known)


def _valid(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0


def freeze_trade_state(raw: pl.DataFrame) -> pl.DataFrame:
    """Distinguish a historical no-trade record from a stale or intraday snapshot."""
    zero = (pl.col("raw_volume") == 0) & (pl.col("raw_amount") == 0)
    timestamp = pl.col("raw_quote_ts")
    day = pl.col("date")
    close_ms = day.dt.combine(CLOSE_CUTOFF).dt.replace_time_zone("Asia/Shanghai").dt.epoch("ms")
    next_day_ms = (day + timedelta(days=1)).cast(pl.Datetime).dt.replace_time_zone("Asia/Shanghai").dt.epoch("ms")
    finalized = timestamp.is_finite() & timestamp.is_between(close_ms, next_day_ms, closed="left")
    return raw.with_columns(
        pl.when(zero & timestamp.is_null()).then(pl.lit("no_trade"))
        .when(zero | (timestamp.is_not_null() & ~finalized.fill_null(False))).then(pl.lit("unverified"))
        .otherwise(pl.lit("price")).alias("trade_state")
    )


@dataclass(frozen=True, slots=True)
class ReplaySession:
    market: Market
    facts: paper.PaperDailyFacts
    signal_closes: frozenset[str]
    complete_prices: frozenset[str]
    confirmed_no_trade: frozenset[str]


def replay_views(inputs: ReplayInputs) -> dict[date, ReplaySession]:
    from .replay_inputs import CURRENT_FORECAST_VERSION

    strict = inputs.manifest.forecast_version == CURRENT_FORECAST_VERSION
    raw = {key[0]: frame for key, frame in inputs.raw.partition_by("date", as_dict=True).items()}
    factors = {
        key[0]: {
            row["symbol"]: row["ex_factor"]
            for row in frame.iter_rows(named=True)
            if _valid(row["ex_factor"])
        }
        for key, frame in inputs.factors.partition_by("trade_date", as_dict=True).items()
    }
    actions = {
        key[0]: {
            row["symbol"]: action
            for row in frame.iter_rows(named=True)
            if (action := paper.PaperCorporateAction.from_row(row)) is not None
        }
        for key, frame in inputs.factors.partition_by("trade_date", as_dict=True).items()
    }
    previous: dict[str, float | None] = {}
    last_close: dict[str, float] = {}
    result: dict[date, ReplaySession] = {}
    members = inputs.manifest.members
    need = set(inputs.manifest.sessions)
    if strict and not inputs.manifest.archived_forecasts:
        need.update(inputs.manifest.forecast_warmup_sessions)
    for day in sorted(need if strict else need | set(raw)):
        bars: dict[str, paper.PaperDailyBar] = {}
        closes: dict[str, float] = {}
        confirmed_no_trade: set[str] = set()
        if day in raw:
            for row in raw[day].iter_rows(named=True):
                symbol = row["symbol"]
                if strict:
                    if row.get("trade_state") == "no_trade":
                        confirmed_no_trade.add(symbol)
                        mark = (last_close.get(symbol) if factors.get(day, {}).get(symbol) in (None, 1.0)
                                and symbol not in actions.get(day, {}) else None)
                        bars[symbol] = paper.daily_bar(None, mark)
                        continue
                    if row.get("trade_state") == "unverified":
                        continue
                bar = paper.daily_bar(row["raw_open"], row["raw_close"])
                bars[symbol] = bar
                if bar["close"] is not None:
                    closes[symbol] = bar["close"]
        if day in need:
            history = inputs.adjusted.filter(
                pl.col("date").is_between(day - timedelta(days=370), day)
            )
            market = Market(
                members, members, calculate_quotes(history, closes, day), inputs.manifest.generation
            )
            available_closes = frozenset(
                symbol for symbol, close in history.filter(pl.col("date") == day).select("symbol", "close").iter_rows()
                if symbol in closes and _valid(close)
            ) if strict else frozenset(closes)
            result[day] = ReplaySession(
                market,
                paper.PaperDailyFacts(bars, previous.copy(), factors.get(day, {}), actions.get(day, {}),
                                     inputs.manifest.matcher == "paper-open-v1"),
                available_closes,
                frozenset(symbol for symbol, bar in bars.items()
                          if bar["open"] is not None and symbol in available_closes),
                frozenset(confirmed_no_trade),
            )
        if strict:
            last_close = {symbol: value for symbol in confirmed_no_trade
                          if (value := bars[symbol]["close"]) is not None} | closes
            previous = closes
        else:
            previous.update({symbol: bar["close"] for symbol, bar in bars.items()})
    return result
