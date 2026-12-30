from datetime import date, timedelta

import polars as pl
import pytest
from polars.testing import assert_frame_equal

from app.enriched_generation import get_enriched_generation
from app.indicators import pipeline
from app.indicators.incremental import load_incremental_daily
from app.market_time import cn_today
from app.services import preferences


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "get_enriched_batch_size", lambda: 2)
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})
    monkeypatch.setattr(pipeline, "_adaptive_sym_batch", lambda default, rows: 2)
    symbols = [f"{600000 + i}.SH" for i in range(5)]
    rows = []
    for day in range(12):
        for i, symbol in enumerate(symbols):
            close = 10.0 + i + day * 0.1
            rows.append({
                "symbol": symbol, "date": date(2026, 8, 1) + timedelta(days=day),
                "open": close, "high": close + 0.1, "low": close - 0.1,
                "close": close, "volume": 0.0 if i == 4 else 1000.0 + day,
                "amount": 0.0 if i == 4 else 10000.0, "quote_ts": 0,
            })
    raw = pl.DataFrame(rows)
    for frame in raw.partition_by("date"):
        out = tmp_path / "kline_daily" / f"date={frame['date'][0]}" / "part.parquet"
        out.parent.mkdir(parents=True)
        frame.write_parquet(out)
    instruments = pl.DataFrame({
        "symbol": symbols, "name": ["stock"] * 5, "float_shares": [1000000.0] * 5,
    })
    factors = pl.DataFrame({
        "symbol": symbols[:3], "trade_date": [date(2026, 8, 8)] * 3, "ex_factor": [1.1] * 3,
    })
    shares = pl.DataFrame({
        "symbol": symbols[:2], "period_end": [date(2026, 6, 30)] * 2,
        "announce_date": [date(2026, 8, 5)] * 2, "float_shares": [800000.0] * 2,
    })
    for name, frame in (("instruments/all.parquet", instruments), ("adj_factor/all.parquet", factors),
                        ("financials/shares/part.parquet", shares)):
        out = tmp_path / name
        out.parent.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(out)
    return raw, instruments, factors, shares


@pytest.mark.parametrize("adjustment_only", [False, True])
def test_incremental_batches_preserve_values_and_generation(sample, tmp_path, monkeypatch, adjustment_only):
    raw, instruments, factors, shares = sample
    expected = pipeline._select_storage_cols(pipeline.compute_enriched(
        raw, instruments=instruments, factors=factors, historical_shares=shares,
    )).sort("symbol", "date")
    if adjustment_only:
        for frame in raw.partition_by("date"):
            out = tmp_path / "kline_daily_enriched" / f"date={frame['date'][0]}" / "part.parquet"
            out.parent.mkdir(parents=True)
            frame.write_parquet(out)
    original_compute = pipeline.compute_enriched

    def bounded_compute(frame, **kwargs):
        assert frame["symbol"].n_unique() <= 2, "incremental wide compute must be batched"
        return original_compute(frame, **kwargs)

    monkeypatch.setattr(pipeline, "compute_enriched", bounded_compute)
    generation = get_enriched_generation(tmp_path)
    symbols = raw["symbol"].unique().to_list() if adjustment_only else None
    written = pipeline.run_pipeline(tmp_path, symbols=symbols, new_dates_only=True)
    actual = pl.read_parquet(str(tmp_path / "kline_daily_enriched/**/*.parquet"))
    if adjustment_only:
        actual = actual.select(expected.columns)
    assert written > 0
    assert_frame_equal(actual.sort("symbol", "date"), expected, check_exact=True)
    assert get_enriched_generation(tmp_path) != generation


def test_failed_compute_batch_publishes_no_partial_new_dates(sample, tmp_path, monkeypatch):
    original_compute = pipeline.compute_enriched
    calls = 0

    def fail_second(frame, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("batch failed")
        return original_compute(frame, **kwargs)

    monkeypatch.setattr(pipeline, "compute_enriched", fail_second)
    generation = get_enriched_generation(tmp_path)
    with pytest.raises(RuntimeError, match="batch failed"):
        pipeline.run_pipeline(tmp_path, new_dates_only=True)
    assert not list((tmp_path / "kline_daily_enriched").rglob("*.parquet"))
    assert get_enriched_generation(tmp_path) == generation


def test_refresh_replaces_old_quotes_once_and_keeps_the_raw_warmup(tmp_path, monkeypatch):
    """A retained auction snapshot must not become a second trading session."""
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})
    days = [cn_today() - timedelta(days=n) for n in (6, 5, 3, 2, 1)]
    symbol = "600001.SH"
    raw = pl.DataFrame({
        "symbol": [symbol] * 5, "date": days,
        "close": [10., 11., 12.10, 6.65, 7.32], "volume": [200.] * 5,
        "amount": [200000., 220000., 242000., 133000., 146400.], "quote_ts": [0] * 5,
    }).with_columns(*(pl.col("close").alias(c) for c in ("open", "high", "low")))
    inst = pl.DataFrame({"symbol": [symbol], "name": ["sample"], "float_shares": [1000000.]})
    factors = pl.DataFrame({"symbol": [symbol], "trade_date": [days[3]], "ex_factor": [2.]})
    for folder, frame in (("adj_factor", factors), ("instruments", inst)):
        (tmp_path / folder).mkdir()
        frame.write_parquet(tmp_path / folder / "all.parquet")
    expected = pipeline._select_storage_cols(pipeline.compute_enriched(
        raw, factors=factors, instruments=inst,
    )).sort("date")
    targets = {days[1], days[3], days[4]}
    snapshots = {}
    for day in days:
        source = tmp_path / "kline_daily" / f"date={day}" / "part.parquet"
        source.parent.mkdir(parents=True)
        raw.filter(pl.col("date") == day).write_parquet(source)
        path = tmp_path / "kline_daily_enriched" / f"date={day}" / "part.parquet"
        path.parent.mkdir(parents=True)
        prior = expected.filter(pl.col("date") == day)
        if day in targets:
            prior = prior.with_columns(pl.lit(3.45).alias("close"), pl.lit(333.).alias("volume"))
            if day == days[3]:
                prior = pl.concat([prior, prior])
        prior.write_parquet(path)
        if day not in targets:
            snapshots[path] = path.read_bytes()
    for _ in range(2):
        written = pipeline.run_pipeline(
            tmp_path, new_dates_only=True, refresh_dates={d.isoformat() for d in targets},
        )
        result = pl.read_parquet(str(tmp_path / "kline_daily_enriched/**/*.parquet")).sort("date")
        assert written == len(targets)
        assert_frame_equal(result.select(expected.columns), expected, check_exact=True)
        assert all(path.read_bytes() == original for path, original in snapshots.items())


def test_incremental_duplicate_source_fails_before_first_partition_write(sample, tmp_path):
    raw, *_ = sample
    row = raw.filter(pl.col("date") == raw["date"].max()).head(1)
    path = tmp_path / "kline_daily" / f"date={row['date'][0]}"
    row.write_parquet(path / "second.parquet")
    generation = get_enriched_generation(tmp_path)
    with pytest.raises(ValueError, match=r"日K.*重复"):
        pipeline.run_pipeline(tmp_path, new_dates_only=True)
    assert not list((tmp_path / "kline_daily_enriched").rglob("*.parquet"))
    assert get_enriched_generation(tmp_path) == generation


def test_warmup_uses_local_sessions_before_historical_target_only(tmp_path):
    days = [date(2020, 1, 1) + timedelta(days=i * 2) for i in range(63)]
    for i, day in enumerate(days):
        folder = tmp_path / f"date={day}"
        folder.mkdir()
        path = folder / "part.parquet"
        if i in (0, 62):
            path.write_bytes(b"outside the requested window")
        else:
            pl.DataFrame({"symbol": ["600001.SH"], "date": [day]}).write_parquet(path)
    frame = load_incremental_daily(tmp_path, {days[61]})
    assert frame["date"].to_list() == days[1:62]


def test_missing_raw_target_keeps_previous_snapshot_and_generation(sample, tmp_path):
    raw, *_ = sample
    target = raw["date"].max()
    path = tmp_path / "kline_daily_enriched" / f"date={target}" / "part.parquet"
    path.parent.mkdir(parents=True)
    raw.filter(pl.col("date") == target).write_parquet(path)
    original = path.read_bytes()
    raw.head(0).write_parquet(tmp_path / "kline_daily" / f"date={target}" / "part.parquet")
    generation = get_enriched_generation(tmp_path)
    with pytest.raises(ValueError, match="缺少目标日期"):
        pipeline.run_pipeline(tmp_path, new_dates_only=True, refresh_dates={target.isoformat()})
    assert path.read_bytes() == original
    assert get_enriched_generation(tmp_path) == generation
