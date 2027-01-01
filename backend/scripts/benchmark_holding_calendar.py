"""Compare repeated calendar requests with compilation bypassed and enabled.

Run from backend with python -m scripts.benchmark_holding_calendar.
The optional --preview reads a configured local plan and its settled bars.
No delivery or data synchronization takes place. Only timings are printed.
"""

import argparse
import json
from collections.abc import Callable
from datetime import date, datetime
from statistics import median
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from app.forecasting import calendar
from app.market_time import CN_TZ, cn_now


def measure(call: Callable, rounds: int) -> dict:
    compiled = calendar._compiled
    samples = {"bypass": [], "reuse": []}
    for index in range(rounds + 1):
        results = []
        for key in (list(samples) if index % 2 == 0 else list(reversed(samples))):
            implementation = compiled if key == "reuse" else compiled.__wrapped__
            with patch.object(calendar, "_compiled", implementation):
                started = perf_counter_ns()
                results.append(call())
                elapsed_ms = (perf_counter_ns() - started) / 1e6
            if index:
                samples[key].append(elapsed_ms)
        if results[0] != results[1]:
            raise RuntimeError("结果不一致，请停止对比并检查期间是否有数据更新")
    return {
        key: {"runs": len(values), "median_ms": round(median(values), 2)}
        for key, values in samples.items()
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--preview", action="store_true", help="同时只读测量本机组合收盘预览")
    args = parser.parse_args()
    if not 1 <= args.rounds <= 100:
        parser.error("rounds must be between 1 and 100")
    at = datetime(2027, 1, 1, 10, tzinfo=CN_TZ)
    venues = {"XSHE", "XSHG"}
    results = {
        "session_days": measure(
            lambda: calendar.session_days(date(2025, 9, 30), date(2026, 12, 31), at, venues),
            args.rounds,
        ),
        "next_session": measure(lambda: calendar.next_session(at, venues), args.rounds),
    }
    if args.preview:
        from app.config import settings
        from app.repository import KlineRepository
        from app.services.holding_watch import HoldingWatch

        # Opening a full DataStore here would also run startup migrations.
        repo = KlineRepository(SimpleNamespace(data_dir=settings.data_dir))
        watch = HoldingWatch(repo, None, lambda: None)
        plan = watch.status()["plan"]
        if not plan:
            parser.error("本机没有可用持仓计划，请去掉 --preview")
        now = cn_now()
        with patch.object(calendar.custom, "is_custom_provider", return_value=False):
            results["holding_preview"] = measure(lambda: watch.preview(plan, now), args.rounds)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
