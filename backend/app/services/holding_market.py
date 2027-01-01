"""Build a verified A-share window for the holding monitor. Never write market data."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite

import polars as pl
from tivelo_data.legacy.daily_validation import CLOSE_CUTOFF

from app.forecasting.calendar import training_sessions
from app.market_time import CN_TZ
from app.services import daily_health, kline_sync, preferences
from app.services.quote_freshness import QuoteFreshness
from app.strategy.holding_watch import Bar, Plan, Quote

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Window:
    day: date
    history: dict[str, list[Bar]]
    closes: dict[str, Quote]
    source: str
    previous: date | None = None


def _valid(*numbers) -> bool:
    return all(isinstance(x, (float, int)) and isfinite(x) and x > 0 for x in numbers)


def _time(ms) -> datetime | None:
    if not _valid(ms):
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, CN_TZ)
    except (OverflowError, OSError, ValueError):
        return None


def _session(t: time) -> str | None:
    if time(9, 30) <= t <= time(11, 30):
        return "morning"
    if time(13) <= t < time(14, 57):
        return "afternoon"
    if t >= time(15):
        return "close"
    return None


def _quote(row: dict, at: datetime) -> Quote | None:
    price, low, high, volume, amount = (
        row.get(k) for k in ("close", "low", "high", "volume", "amount")
    )
    if not _valid(price, low, high, volume) or not low <= price <= high:
        return None
    # Normalized A-share volume is in lots. A source using shares must not create a bogus VWAP.
    vwap = amount / (volume * 100) if _valid(amount) else None
    if vwap is not None and not low - 0.01 <= vwap <= high + 0.01:
        vwap = None
    prev = row.get("prev_close")
    return Quote(at, price, low, high, vwap, prev if _valid(prev) else None, volume)


def _fresh(row: dict, now: datetime, final: bool) -> Quote | None:
    at = _time(row.get("quote_ts"))
    if (
        not at
        or at.date() != now.date()
        or at > now + timedelta(seconds=5)
        or row.get("prepared_daily")
        or now.weekday() >= 5
    ):
        return None
    if final:
        # A refreshed server timestamp can still carry the pre-auction price and volume.
        if now.time() < CLOSE_CUTOFF or at.time() < CLOSE_CUTOFF:
            return None
    elif (
        _session(now.time()) not in ("morning", "afternoon")
        or _session(at.time()) != _session(now.time())
        or QuoteFreshness(now=now, trading=True, interval=40).describe(row)["state"] != "live"
    ):
        return None
    return _quote(row, at)


def _reference_prev_close(
    daily: pl.DataFrame, extra: pl.DataFrame | None
) -> tuple[pl.DataFrame, frozenset[str]]:
    """Attach the external prev_close map without duplicate rows failing the join.

    Identical repeated references are deduplicated; disagreeing references become null
    for that symbol and are reported as conflicts instead of letting the join raise or
    silently picking the last row. The reference side is unique (m:1); the live frame may
    repeat a symbol across ticks.
    """
    if (
        extra is None
        or "symbol" not in extra.columns
        or "prev_close" not in extra.columns
        or "prev_close" in daily.columns
    ):
        return daily, frozenset()
    grouped = (
        extra.select("symbol", "prev_close")
        .filter(pl.col("symbol").is_not_null())
        .group_by("symbol")
        .agg(
            pl.col("prev_close").drop_nulls().n_unique().alias("kinds"),
            pl.col("prev_close").drop_nulls().first().alias("prev_close"),
        )
    )
    conflicts = frozenset(
        grouped.filter(pl.col("kinds") > 1)["symbol"].cast(pl.String).to_list()
    )
    refs = (
        grouped.with_columns(
            pl.when(pl.col("kinds") <= 1)
            .then(pl.col("prev_close"))
            .otherwise(None)
            .alias("prev_close")
        )
        .select("symbol", "prev_close")
    )
    return daily.join(refs, on="symbol", how="left", validate="m:1"), conflicts


def _resolve_tick(ticks: list[tuple[datetime, Quote]]) -> Quote | None:
    """Latest tick independent of frame order; reject conflicting data at that instant."""
    if not ticks:
        return None
    latest = max(at for at, _ in ticks)
    current = [q for at, q in ticks if at == latest]
    # Same timestamp must agree on every traded/reference field. Otherwise input order
    # would decide price, VWAP or volume and could flip a reduction/repurchase suggestion.
    if len(set(current)) > 1:
        return None
    return current[0]


def _breadth_sample(daily: pl.DataFrame, now: datetime, final: bool) -> pl.DataFrame:
    """Count only real same-session prints with valid volume and comparable prices."""
    if daily.height < 1000 or "prev_close" not in daily.columns:
        return pl.DataFrame()
    earliest = (
        datetime.combine(now.date(), CLOSE_CUTOFF, CN_TZ)
        if final
        else max(
            now - timedelta(seconds=120),
            datetime.combine(now.date(), time(13) if now.hour >= 13 else time(9, 30), CN_TZ),
        )
    )
    mask = (
        pl.col("quote_ts").is_between(
            earliest.timestamp() * 1000, now.timestamp() * 1000 + 5000
        )
        & pl.col("prev_close").is_finite()
        & (pl.col("prev_close") > 0)
        & pl.col("close").is_finite()
        & (pl.col("close") > 0)
        & (pl.col("symbol").str.ends_with(".SH") | pl.col("symbol").str.ends_with(".SZ"))
    )
    if "date" in daily.columns:
        mask &= (
            pl.col("date").cast(pl.String, strict=False).str.slice(0, 10)
            == now.date().isoformat()
        )
    if "prepared_daily" in daily.columns:
        prepared = pl.col("prepared_daily")
        if daily.schema.get("prepared_daily") != pl.Boolean:
            prepared = prepared.cast(pl.Boolean, strict=False)
        mask &= ~prepared.fill_null(False)
    if "volume" in daily.columns:
        mask &= pl.col("volume").is_finite() & (pl.col("volume") > 0)
    if {"low", "high"} <= set(daily.columns):
        mask &= (
            pl.col("low").is_finite()
            & (pl.col("low") > 0)
            & pl.col("high").is_finite()
            & (pl.col("high") > 0)
            & (pl.col("low") <= pl.col("high"))
            & (pl.col("low") <= pl.col("close"))
            & (pl.col("close") <= pl.col("high"))
        )
    return daily.filter(mask)


def live_quotes(
    plan: Plan,
    daily: pl.DataFrame,
    extra: pl.DataFrame | None,
    etf: pl.DataFrame,
    now: datetime,
    final: bool,
) -> tuple[dict[str, Quote], bool | None, str]:
    """Join only this round's frames. A targeted feed cannot masquerade as full-market breadth."""
    if daily.is_empty() or not {"symbol", "close", "quote_ts"} <= set(daily.columns):
        return {}, None, "缺少当日行情"
    symbols = [p.symbol for p in plan.positions]
    daily, ref_conflicts = _reference_prev_close(daily, extra)

    ticks: dict[str, list[tuple[datetime, Quote]]] = {}
    for row in daily.filter(pl.col("symbol").is_in(symbols)).iter_rows(named=True):
        q = _fresh(row, now, final)
        if q is not None:
            ticks.setdefault(row["symbol"], []).append((q.at, q))
    prices = {}
    for symbol, symbol_ticks in ticks.items():
        q = _resolve_tick(symbol_ticks)
        if q is None:
            logger.info("同一时间戳行情相互冲突，暂不判断 %s", symbol)
            continue
        if symbol in ref_conflicts:
            # 昨收参考自相矛盾：保留现价以维持个股减仓预警，但清空 prev_close 与由成交额
            # 推算的 VWAP，使依赖均价/价差的接回条件按“无法核验”处理（减仓不依赖 VWAP）。
            logger.info("昨收参考存在冲突，暂停 %s 的接回判断", symbol)
            q = replace(q, prev_close=None, vwap=None)
        prices[symbol] = q

    try:
        sample = _breadth_sample(daily, now, final)
    except Exception as exc:  # noqa: BLE001 — breadth must not discard verified held quotes
        logger.info("盘中市场样本无法核实 (%s)", type(exc).__name__)
        sample = pl.DataFrame()

    observed: dict[str, float] = {}
    if plan.sector_etfs and "symbol" in etf.columns:
        etf_ticks: dict[str, list[tuple[datetime, Quote]]] = {}
        for row in etf.filter(pl.col("symbol").is_in(plan.sector_etfs)).iter_rows(named=True):
            q = _fresh(row, now, final)
            if q is not None and q.prev_close:
                etf_ticks.setdefault(row["symbol"], []).append((q.at, q))
        for symbol, symbol_ticks in etf_ticks.items():
            q = _resolve_tick(symbol_ticks)
            if q is not None and q.prev_close:
                observed[symbol] = q.price / q.prev_close - 1

    ok, label = _market_check(plan, sample, observed)
    return prices, ok, label


def _market_check(
    plan: Plan, sample: pl.DataFrame, observed: dict[str, float]
) -> tuple[bool | None, str]:
    checks, labels = [], []
    if sample.height >= 1000 and sample["symbol"].n_unique() == sample.height:
        down = int((sample["close"] < sample["prev_close"]).sum())
        labels.append(f"沪深样本 {sample.height} 只，{down} 只下跌")
        checks.append(down / sample.height < 0.7)
    else:
        labels.append("市场样本不足")
        checks.append(None)
    if plan.sector_etfs:
        if len(observed) != len(plan.sector_etfs):
            labels.append("板块 ETF 行情不全")
            checks.append(None)
        else:
            move = sum(observed.values()) / len(observed)
            labels.append(f"板块 ETF 平均 {move:+.2%}")
            checks.append(move > -0.01)
    ok = False if False in checks else True if all(checks) else None
    return ok, "，".join(labels)


def closing_market(repo, plan: Plan, previous: date | None, day: date) -> tuple[bool | None, str]:
    """Two settled sessions only. Never substitute a live or pre-auction breadth reading."""
    if previous is None or previous >= day:
        return None, "缺少前一交易日"
    try:
        daily_health.assert_usable(repo.store.data_dir, end=day)
        raw = repo.get_backtest_raw_daily([], previous, day, include_trade_activity=True)
        if raw.is_empty():
            return None, "市场收盘样本不足"
        stamp = pl.col("raw_quote_ts")
        close_ms = (
            pl.col("date")
            .dt.combine(CLOSE_CUTOFF)
            .dt.replace_time_zone("Asia/Shanghai")
            .dt.epoch("ms")
        )
        next_day_ms = (
            (pl.col("date") + timedelta(days=1))
            .cast(pl.Datetime)
            .dt.replace_time_zone("Asia/Shanghai")
            .dt.epoch("ms")
        )
        good = raw.filter(
            pl.col("symbol").str.ends_with(".SH") | pl.col("symbol").str.ends_with(".SZ"),
            pl.col("raw_close").is_finite() & (pl.col("raw_close") > 0),
            pl.col("raw_volume").is_finite() & (pl.col("raw_volume") > 0),
            stamp.is_null() | stamp.is_between(close_ms, next_day_ms, closed="left"),
        )
        prior = good.filter(pl.col("date") == previous).select("symbol", prev_close="raw_close")
        current = good.filter(pl.col("date") == day).select("symbol", close="raw_close")
        sample = current.join(prior, on="symbol", validate="1:1")
        actions = repo.get_backtest_corporate_actions(sample["symbol"].to_list(), day, day)
        if actions is not None and not actions.is_empty():
            sample = sample.filter(~pl.col("symbol").is_in(actions["symbol"].to_list()))
        observed = {}
        for symbol in plan.sector_etfs:
            bars = repo.get_etf_daily(
                symbol, previous, day, ["date", "close", "volume", "quote_ts"]
            )
            if not {"date", "close", "volume", "quote_ts"} <= set(bars.columns):
                continue
            rows = bars.sort("date").to_dicts()
            if [r["date"] for r in rows] != [previous, day]:
                continue
            if all(_valid(r["close"], r["volume"]) and _settled(r) for r in rows):
                observed[symbol] = rows[1]["close"] / rows[0]["close"] - 1
        return _market_check(plan, sample, observed)
    except Exception as exc:  # noqa: BLE001 — missing market context blocks buying, never risk warnings
        logger.info("盘后市场样本无法核实 (%s)", type(exc).__name__)
        return None, "市场收盘数据待核实"


def _settled(row: dict) -> bool:
    if row.get("quote_ts") is None:
        return True
    at = _time(row["quote_ts"])
    return bool(at and at.date() == row["date"] and at.time() >= CLOSE_CUTOFF)


def _final_bar(row: dict) -> Quote | None:
    day = row["date"]
    if not _settled(row):
        return None
    return _quote(row, datetime.combine(day, time(15), CN_TZ))


def _verify_bars(caps, pending: dict[date, list[str]]) -> dict[tuple[str, date], Quote]:
    """Only recheck the affected symbol/date pairs. Never write to the history store."""
    if not pending or caps is None or not kline_sync.daily_batch_available(caps):
        return {}
    verified = {}
    # A prolonged outage needs a regular data repair, not a full download on every preview.
    for session in sorted(pending, reverse=True)[:2]:
        symbols = pending[session]
        replacements = {}
        try:
            for frame in kline_sync.iter_daily_frames(
                symbols,
                caps,
                start_time=datetime.combine(session, time.min, CN_TZ),
                end_time=datetime.combine(session, time.max, CN_TZ),
                history=True,
            ):
                for row in frame.iter_rows(named=True):
                    if row["symbol"] in symbols and row["date"] == session:
                        key = (row["symbol"], session)
                        replacements[key] = _final_bar(row) if key not in replacements else None
        except Exception as exc:  # noqa: BLE001 — never promote partial or unconfirmed results
            logger.warning("持仓监控日线核验失败 (%s)", type(exc).__name__)
            break
        verified.update((key, q) for key, q in replacements.items() if q is not None)
    return verified


def load_window(repo, caps, plan: Plan, now: datetime, *, completed: bool) -> Window:
    """Live decisions exclude today's bar. A completed preview uses the last settled session."""
    symbols = [p.symbol for p in plan.positions]
    end = now.date()
    if completed and now.time() < CLOSE_CUTOFF:
        end -= timedelta(days=1)
    start = end - timedelta(days=95)
    venues = {"XSHE" if k.endswith(".SZ") else "XSHG" for k in symbols}
    calendars = [set(training_sessions(start, end, now, v)) for v in sorted(venues)]
    dates = sorted(set.intersection(*calendars))
    if len(dates) < 21 or (not completed and dates[-1] != now.date()):
        raise ValueError("尚未确认开市或交易日历覆盖不足")
    day = dates[-1]
    cutoff = day if completed else dates[-2]
    daily_health.assert_usable(repo.store.data_dir, symbols=symbols, end=cutoff)
    raw = repo.get_backtest_raw_daily(symbols, start, cutoff, include_trade_activity=True)
    changes = repo.get_backtest_corporate_actions(symbols, start, day)
    ex_dates = {}
    if changes is not None:
        for action in changes.iter_rows(named=True):
            ex_dates.setdefault(action["symbol"], set()).add(action["trade_date"])
    by_key = {}
    pending: dict[date, list[str]] = {}
    for item in raw.iter_rows(named=True):
        key = (item["symbol"], item["date"])
        if key in by_key:
            raise ValueError("日线有重复记录，请先核验数据")
        by_key[key] = _final_bar({k.removeprefix("raw_"): v for k, v in item.items()})
        # An unconfirmed auction snapshot can otherwise disable an entire 20-day window.
        if (
            dates[-21] <= item["date"] < cutoff
            and item["symbol"] in symbols
            and item.get("raw_quote_ts") is not None
            and not by_key[key]
        ):
            pending.setdefault(item["date"], []).append(item["symbol"])
    source = "本地原始日线"
    missing = [k for k in symbols if not by_key.get((k, cutoff))]
    if missing:
        pending[cutoff] = missing
    if verified := _verify_bars(caps, pending):
        by_key.update(verified)
        source += f" / {preferences.get_daily_data_provider()} 日线核验"
    histories, closes = {}, {}
    for symbol in symbols:
        bars = []
        for session in reversed(dates[:-1]):
            q = by_key.get((symbol, session))
            if not q:
                break
            bars.append(Bar(session, q.high, q.low, q.price, q.volume))
            # All comparisons are unadjusted. Never straddle a known corporate action.
            if session in ex_dates.get(symbol, set()):
                break
        if day not in ex_dates.get(symbol, set()):
            histories[symbol] = bars[::-1]
        if completed and (q := by_key.get((symbol, day))):
            closes[symbol] = q
    return Window(day, histories, closes, source, dates[-2])


def annual_evidence(repo, symbols: list[str], before: date, now: datetime) -> dict:
    """On-demand only. Use a single adjusted series, ending *before* the decision bar."""
    start, end = before - timedelta(days=365), before - timedelta(days=1)
    warmup = start - timedelta(days=25)
    venues = {"XSHE" if k.endswith(".SZ") else "XSHG" for k in symbols}
    sessions = sorted(
        set.intersection(*(set(training_sessions(warmup, end, now, v)) for v in venues))
    )
    data = repo.get_daily_batch(symbols, warmup, end, ["symbol", "date", "low", "close"])
    if data.is_empty() or not {"symbol", "date", "low", "close"} <= set(data.columns):
        return {}

    def cents(price: float) -> int:
        # Factor adjustment can introduce sub-cent lows. The comparison must be
        # reproducible at the same one-cent precision as the quoted risk level.
        return int((Decimal(str(price)) * 100).to_integral_value(rounding=ROUND_HALF_UP))

    out = {}
    for (symbol,), frame in data.partition_by("symbol", as_dict=True).items():
        if frame["date"].n_unique() != frame.height:
            continue
        rows = {r["date"]: r for r in frame.iter_rows(named=True)}
        lows, prices = [], []
        broken = recovered = 0
        peak = drawdown = 0.0
        for day in sessions:
            row = rows.get(day)
            if not row or not _valid(row["low"], row["close"]) or row["low"] > row["close"]:
                lows.clear()
                continue
            low = cents(row["low"])
            if day >= start:
                prices.append(row["close"])
                peak = max(peak, row["close"])
                drawdown = max(drawdown, 1 - row["close"] / peak)
                if len(lows) == 10 and low < min(lows):
                    broken += 1
                    recovered += cents(row["close"]) >= min(lows)
            lows = [*lows[-9:], low]
        if len(prices) >= 20:
            out[symbol] = dict(
                days=len(prices),
                expected=sum(d >= start for d in sessions),
                broken=broken,
                recovered=recovered,
                drawdown=round(drawdown, 5),
            )
    return out
