"""原始日线增量计算窗口。待替换的实时分区不能参与历史计算。"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.parquet import partition_parquet_files, scan_daily_parquet


def load_incremental_daily(daily_dir: Path, targets: set[date]) -> pl.DataFrame:
    """按每个目标日前 60 个本地交易日取原始价格，重叠窗口只读一次。"""
    days = sorted(
        date.fromisoformat(p.name.removeprefix("date="))
        for p in daily_dir.glob("date=*") if p.is_dir()
    )
    needed: set[date] = set()
    for index, day in enumerate(days):
        if day in targets:
            needed.update(days[max(0, index - 60):index + 1])

    paths = [
        str(path)
        for day in sorted(needed)
        for path in partition_parquet_files(daily_dir / f"date={day}")
    ]
    if not paths:
        raise ValueError("增量计算缺少原始日K分区")
    raw = scan_daily_parquet(paths, glob=False).sort("symbol", "date").collect(streaming=True)
    if raw["symbol"].null_count() or raw["date"].null_count():
        raise ValueError("原始日K缺少股票代码或日期，请先核验日线")
    if targets.difference(raw["date"].unique().to_list()):
        raise ValueError("增量计算缺少目标日期的原始日K，请先核验日线")
    if raw.select(pl.struct("symbol", "date").is_duplicated().any()).item():
        raise ValueError("原始日K存在重复的股票和日期，请先核验日线")
    return raw
