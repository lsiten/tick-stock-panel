"""持仓成交日期校验：交易所公告休市日不能登记成交。

复现：2027-01-01（周五，元旦休市）被旧校验当作普通工作日，800 股原仓卖出
100 股后被算成 700 股有效持仓。本文件只覆盖服务层成交时间校验：

- 休市集合来自本机市场规则包（测试中注入合成公告），不联网、不读真实持仓；
- 保留未来/周末限制、基准日自身的校验，以及禁用计划的应急暂停；
- 日历未覆盖的年份或日历包不可用时放行工作日，不能因“缺少公告”推断休市；
- 启用保存、只读预览和运行中已落盘的错误计划都不能继续生成持仓信号。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from tivelo_contracts.errors import ErrorCode, TiveloError

from app.market_time import CN_TZ
from app.services import holding_watch as hw
from app.services import trading_day
from app.strategy import lots
from app.strategy.holding_watch import Fill, Leg, Plan, position

A = "600001.SH"

EVAL_DAY = date(2027, 1, 4)  # 周一，元旦后首个交易日
BASELINE = date(2026, 12, 31)  # 周四，节前最后一个交易日
NEW_YEAR = date(2027, 1, 1)  # 周五，元旦休市
SPRING = date(2027, 2, 8)  # 周一，春节休市
SPRING_LATE = date(2027, 2, 9)  # 周二，春节休市
NATIONAL = date(2027, 10, 1)  # 周五，国庆休市
NATIONAL_LATE = date(2027, 10, 4)  # 周一，国庆休市
NORMAL_MONDAY = date(2027, 2, 1)  # 周一，正常交易日
LEGACY_UNCOVERED = date(2023, 10, 2)  # 周一；合成公告未覆盖的年份，不得推断休市

# 合成的“本机已公告工作日休市”集合，只包含用例明确声明的日期。
ANNOUNCED = frozenset({NEW_YEAR, SPRING, SPRING_LATE, NATIONAL, NATIONAL_LATE})


@pytest.fixture
def announced(monkeypatch):
    monkeypatch.setattr(trading_day, "announced_weekday_closures", lambda: ANNOUNCED)
    return ANNOUNCED


def make_fill(day, *, side="sell", qty=100, price=12.5):
    return Fill(day=day, side=side, qty=qty, price=price)


def make_leg(*, qty=800, buy_date=None, fills=()):
    return Leg(
        symbol=A,
        qty=qty,
        cost_price=12.0,
        buy_date=buy_date,
        step=100,
        fills=tuple(fills),
    )


def make_plan(leg=None, *, baseline=BASELINE, enabled=True, wecom=False):
    return Plan(
        enabled=enabled,
        wecom=wecom,
        baseline_date=baseline,
        baseline_value=9600.0,
        risk_budget=1000.0,
        cash=2000.0,
        positions=[leg if leg is not None else make_leg()],
    )


def check_basis(plan, day=EVAL_DAY, available=None):
    leg = plan.positions[0]
    return hw._check_basis(plan, available or {A: leg}, day)


# ---- 复现与节假日合成用例 ----


def test_announced_new_year_fill_is_rejected_before_inventory_reduction(announced):
    bad = make_plan(make_leg(fills=[make_fill(NEW_YEAR)]))
    with pytest.raises(ValueError, match="休市") as exc:
        check_basis(bad)
    assert "2027-01-01" in str(exc.value)

    # 策略持仓算术不变：合法交易日的卖出仍按 800 - 100 = 700 计算。
    valid = make_leg(fills=[make_fill(BASELINE)])
    assert position(valid, EVAL_DAY).shares == 700


@pytest.mark.parametrize(
    "holiday",
    [NEW_YEAR, SPRING, SPRING_LATE, NATIONAL, NATIONAL_LATE],
)
def test_each_announced_holiday_fill_is_rejected(announced, holiday):
    plan = make_plan(make_leg(fills=[make_fill(holiday)]))
    with pytest.raises(ValueError, match="休市"):
        check_basis(plan, day=holiday + timedelta(days=4))


def test_normal_session_fill_is_accepted(announced):
    plan = make_plan(make_leg(fills=[make_fill(NORMAL_MONDAY)]))
    check_basis(plan, day=NORMAL_MONDAY + timedelta(days=1))  # 不抛异常即通过


def test_uncovered_year_is_not_treated_as_holiday(announced):
    # 2023-10-02 现实中属于国庆假期，但本机公告集合未覆盖该年份时，
    # 缺少公告不能被当成“全年休市”；它是周一，应按普通工作日放行。
    leg = make_leg(buy_date=date(2023, 9, 25), fills=[make_fill(LEGACY_UNCOVERED)])
    plan = make_plan(leg, baseline=date(2023, 9, 28))
    check_basis(plan)


@pytest.mark.parametrize(
    "error",
    [
        ImportError("No module named 'tivelo_market_cn'"),
        TiveloError(ErrorCode.ARTIFACT_CORRUPT, "calendar unreadable"),
    ],
)
def test_missing_or_corrupt_calendar_fails_open(monkeypatch, error):
    def unavailable():
        raise error

    monkeypatch.setattr(trading_day, "announced_weekday_closures", unavailable)
    plan = make_plan(make_leg(fills=[make_fill(NORMAL_MONDAY)]))
    check_basis(plan, day=NORMAL_MONDAY + timedelta(days=1))


# ---- 既有约束保留：未来/周末、基准日与成交日区分 ----


def test_weekend_and_future_fills_keep_existing_message(announced):
    saturday = date(2027, 1, 2)  # 同时落在元旦休市区间，周末分支优先
    with pytest.raises(ValueError, match="未来或周末"):
        check_basis(make_plan(make_leg(fills=[make_fill(saturday)])))

    with pytest.raises(ValueError, match="未来或周末"):
        check_basis(make_plan(make_leg(fills=[make_fill(date(2027, 1, 5))])))


def test_baseline_and_buy_date_keep_their_own_rules(announced):
    # 基准日落在休市日（沿用节前收盘设定）不按“成交日”校验；基准日只和评估日比较。
    check_basis(make_plan(make_leg(), baseline=NEW_YEAR))
    check_basis(make_plan(make_leg(), baseline=date(2027, 1, 3)))  # 周日

    with pytest.raises(ValueError, match="基准日期不能晚于评估日"):
        check_basis(make_plan(baseline=date(2027, 1, 10)))

    with pytest.raises(ValueError, match="基准日不能早于原持仓的买入日期"):
        check_basis(make_plan(make_leg(buy_date=EVAL_DAY), baseline=NEW_YEAR))

    # 休市校验只作用于成交：基准日为元旦、但成交发生在正常交易日时仍通过。
    plan = make_plan(make_leg(fills=[make_fill(NORMAL_MONDAY)]), baseline=NEW_YEAR)
    # 基准日晚于成交日不影响成交日本身的合法性（基准日前成交已计入基准市值）。
    check_basis(plan, day=date(2027, 2, 2))


# ---- 服务层：启用保存、预览、运行中计划与禁用应急暂停 ----


@pytest.fixture
def watchspace(tmp_path, monkeypatch, announced):
    from app.services import holding_watch as service

    lots.save_one(
        tmp_path,
        {
            "id": "lot_800",
            "symbol": A,
            "qty": 800,
            "cost_price": 12.0,
            "target_pct": 20.0,
        },
    )
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        resolve_asset_type=lambda _symbol: "stock",
        get_etf_symbol_set=lambda: set(),
        get_name_map=lambda _symbols: {A: "测试股票"},
    )
    now = datetime(2027, 1, 4, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(service, "cn_now", lambda: now)
    monkeypatch.setattr(service, "_channel", lambda: ("local-test", "测试"))
    monkeypatch.setattr(service.alert_store, "append_many", lambda *_args: None)
    # 让 offer 投递的后台 drain 在测试线程内同步执行。
    monkeypatch.setattr(service._POOL, "submit", lambda fn: fn())

    pushed: list = []

    def build():
        return service.HoldingWatch(repo, pushed.extend, lambda: None)

    return SimpleNamespace(
        build=build,
        now=now,
        pushed=pushed,
        service=service,
        tmp_path=tmp_path,
    )


def test_enabled_save_and_preview_reject_holiday_fill_without_persisting(watchspace):
    watch = watchspace.build()
    bad = make_plan(make_leg(fills=[make_fill(NEW_YEAR)]))

    with pytest.raises(ValueError, match="休市"):
        watch.save(bad, "")
    assert not watch.path.exists()

    with pytest.raises(ValueError, match="休市"):
        watch.preview(bad, watchspace.now)
    assert not watch.path.exists()
    assert watchspace.pushed == []


def test_disabled_plan_emergency_pause_still_saves_and_never_runs(watchspace):
    watch = watchspace.build()
    paused = make_plan(make_leg(fills=[make_fill(NEW_YEAR)]), enabled=False)

    # 禁用即应急暂停：保存不被成交校验拦住，避免错误计划无法关闭。
    watch.save(paused, "")
    assert watch.path.exists()

    watch.offer(None, None, None)
    assert watchspace.pushed == []

    # 重新启用时仍然拦截。
    revision = watch.status()["revision"]
    enabled = make_plan(make_leg(fills=[make_fill(NEW_YEAR)]))
    with pytest.raises(ValueError, match="休市"):
        watch.save(enabled, revision)


def test_running_persisted_plan_with_holiday_fill_emits_no_signal_and_explains(
    watchspace,
):
    service = watchspace.service
    watch = watchspace.build()
    bad = make_plan(make_leg(fills=[make_fill(NEW_YEAR)]), enabled=True)
    service._write(
        watch.path,
        {
            "revision": "already-saved-revision",
            "plan": bad.model_dump(mode="json"),
            "recipient": "",
        },
    )

    # 模拟重启后加载“修复前已保存”的运行中计划。
    running = watchspace.build()
    assert running._plan is not None and running._plan.enabled

    running.offer(None, None, None)

    assert watchspace.pushed == []
    assert not running.state_path.exists()
    status = running.status()
    assert status["report"] is None
    assert "休市" in status["issue"] and "2027-01-01" in status["issue"]


def test_valid_trading_day_fill_saves_and_status_is_clean(watchspace):
    watch = watchspace.build()
    plan = make_plan(make_leg(fills=[make_fill(BASELINE)]))
    watch.save(plan, "")
    assert watch.status()["issue"] == ""
    assert watch.status()["plan"].positions[0].fills[0].day == BASELINE


# ---- 与本机真实公告目录的接线（无网络） ----


def test_local_announcement_calendar_contains_reproduced_new_year():
    pytest.importorskip("tivelo_market_cn")
    # 直接读取本机市场规则包；未安装该包时跳过，其余用例均为合成数据。
    assert NEW_YEAR in trading_day.announced_weekday_closures()
