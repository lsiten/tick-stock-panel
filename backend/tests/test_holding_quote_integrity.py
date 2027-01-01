"""盘中持仓行情完整性回归：市场样本真实性、冲突去重与标的间隔离。

只使用合成帧，不接触真实数据、网络或账户。时间契约与 test_holding_watch 一致：
2026-08-03（周一）10:00 为连续竞价时段。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services.holding_market import live_quotes
from app.strategy.holding_watch import Bar, Leg, Plan, assess

DAY = date(2026, 8, 3)
NOW = datetime(2026, 8, 3, 10, 0, tzinfo=CN_TZ)
A = "600000.SH"
B = "000001.SZ"
ETF = "510300.SH"


def make_plan(*symbols: str, etfs: list[str] | None = None) -> Plan:
    legs = [
        Leg(symbol=s, qty=1200, cost_price=12, step=300, style="close")
        for s in (symbols or (A,))
    ]
    return Plan(
        enabled=True,
        baseline_date=DAY - timedelta(days=4),
        baseline_value=12000,
        risk_budget=1200,
        cash=3000,
        positions=legs,
        sector_etfs=etfs or [],
    )


def tick(
    symbol: str,
    price: float,
    *,
    stamp: datetime | None = None,
    day: date | None = None,
    volume: float = 5100.0,
    low: float | None = None,
    high: float | None = None,
    vwap: float | None = None,
    amount: float | None = None,
    prepared: bool = False,
    prev_close: float | None = 10.0,
    with_optional: bool = True,
) -> dict:
    """构造一条标准化实时快照；with_optional=False 时只保留最少字段。"""
    at = stamp or NOW
    row = {
        "symbol": symbol,
        "close": price,
        "quote_ts": int(at.timestamp() * 1000),
    }
    if not with_optional:
        if prev_close is not None:
            row["prev_close"] = prev_close
        return row
    low = price if low is None else low
    high = price if high is None else high
    if amount is None:
        amount = volume * 100 * (price if vwap is None else vwap)
    row.update(
        date=day or DAY,
        low=low,
        high=high,
        open=10.0,
        volume=volume,
        amount=amount,
        prepared_daily=prepared,
    )
    if prev_close is not None:
        row["prev_close"] = prev_close
    return row


def market_rows(*, invalid: str | None = None, down: int = 1) -> list[dict]:
    """1000 只唯一沪深股票，默认仅 A 下跌，其余平盘；可把 999 只标记为各类无效。"""
    rows = []
    for i in range(1000):
        symbol = A if i == 0 else f"{600000 + i}.SH"
        price = 9.9 if i < down else 10.0
        if i == 0:
            rows.append(tick(symbol, price, low=9.8, high=10.0))
            continue
        kw = {}
        if invalid == "zero_volume":
            kw["volume"] = 0.0
        elif invalid == "prepared":
            kw["prepared"] = True
        elif invalid == "wrong_date":
            kw["day"] = DAY - timedelta(days=3)
        elif invalid == "bad_range":
            kw["low"], kw["high"] = 0.0, 0.0
        rows.append(tick(symbol, price, **kw))
    return rows


def history(last: float = 10.0) -> list[Bar]:
    return [
        Bar(DAY - timedelta(days=i), 10.4, 9.6, last if i == 1 else 10.0, 5000.0)
        for i in range(25, 0, -1)
    ]


def decide(plan: Plan, prices: dict, *, market_ok=None) -> list[dict]:
    report = assess(
        plan,
        prices,
        {s: history() for s in (p.symbol for p in plan.positions)},
        day=DAY,
        final=False,
        market_ok=market_ok,
        state={},
    )
    return [
        {k: row[k] for k in ("symbol", "action", "suggested", "price")}
        for row in report["rows"]
    ]


@pytest.mark.parametrize(
    "invalid", ["zero_volume", "prepared", "wrong_date", "bad_range"]
)
def test_breadth_rejects_non_traded_stale_dated_and_unpriceable_rows(invalid):
    plan = make_plan(A)
    df = pl.DataFrame(market_rows(invalid=invalid))

    prices, ok, msg = live_quotes(plan, df, None, pl.DataFrame(), NOW, False)

    # 999 条无效平盘行不得凑满 1000 只样本，市场结论只能是“未知”而非误判强势。
    assert ok is None
    assert "样本不足" in msg
    # 个股行情与风险判断不依赖全市场样本是否充足。
    assert A in prices and prices[A].price == 9.9


def test_breadth_threshold_and_time_boundaries_are_inclusive():
    # 699/1000 下跌严格低于 70% 阈值；时间窗口下界（now-120s）与涨跌停式等价区间有效。
    rows = market_rows(down=699)
    rows[7] = tick(
        rows[7]["symbol"], 9.9, stamp=NOW - timedelta(seconds=120), low=9.9, high=9.9
    )
    ok, msg = live_quotes(make_plan(A), pl.DataFrame(rows), None, pl.DataFrame(), NOW, False)[1:3]
    assert ok is True and "699 只下跌" in msg

    weak = pl.DataFrame(market_rows(down=700))
    assert live_quotes(make_plan(A), weak, None, pl.DataFrame(), NOW, False)[1] is False


def test_breadth_keeps_working_with_minimal_quote_fields():
    # 旧调用方可能只提供 symbol/close/quote_ts/prev_close；缺列时不得崩溃或误过滤。
    rows = [
        tick(
            A if i == 0 else f"{600000 + i}.SH",
            10.0,
            with_optional=False,
        )
        for i in range(1000)
    ]
    ok, msg = live_quotes(make_plan(A), pl.DataFrame(rows), None, pl.DataFrame(), NOW, False)[1:3]
    assert ok is True and "1000" in msg


def test_same_timestamp_conflicting_prices_are_order_independent_and_block_advice():
    plan = make_plan(A)
    low = tick(A, 9.50, low=9.45, high=9.9)
    high = tick(A, 10.30, low=10.20, high=10.40)

    outcomes = []
    for frame in ([low, high], [high, low]):
        prices, ok, _ = live_quotes(plan, pl.DataFrame(frame), None, pl.DataFrame(), NOW, False)
        assert A not in prices  # 同一时间戳两个现价：不选最后一条，按不可核验处理
        outcomes.append((prices, decide(plan, prices, market_ok=ok)))

    assert outcomes[0] == outcomes[1]
    assert outcomes[0][1] == [
        {"symbol": A, "action": "unavailable", "suggested": 0, "price": None}
    ]

    # 对照：无冲突的有效低价仍可进入个股判断，说明被抑制的是冲突而非低价本身。
    single, _, _ = live_quotes(plan, pl.DataFrame([low]), None, pl.DataFrame(), NOW, False)
    assert A in single and single[A].price == 9.50
    assert decide(plan, single)[0]["action"] != "unavailable"


def test_conflict_on_one_holding_does_not_block_other_holdings():
    plan = make_plan(A, B)
    rows = [
        tick(A, 9.50, low=9.45, high=9.9),
        tick(A, 10.30, low=10.20, high=10.40),
        tick(B, 10.0, low=9.95, high=10.05),
    ]
    prices, ok, _ = live_quotes(plan, pl.DataFrame(rows), None, pl.DataFrame(), NOW, False)

    assert A not in prices
    assert B in prices and prices[B].price == 10.0
    decisions = {row["symbol"]: row for row in decide(plan, prices, market_ok=ok)}
    assert decisions[A]["action"] == "unavailable"
    assert decisions[B]["action"] != "unavailable"


def test_identical_duplicate_ticks_are_deduped_not_conflicting():
    plan = make_plan(A)
    row = tick(A, 9.8)
    prices, _, _ = live_quotes(plan, pl.DataFrame([row, dict(row)]), None, pl.DataFrame(), NOW, False)
    assert A in prices and prices[A].price == 9.8


def test_duplicate_prev_close_extra_dedupes_or_neutralizes_conflict():
    plan = make_plan(A, B)
    daily = pl.DataFrame([
        tick(A, 9.8, prev_close=None),
        tick(B, 10.0, prev_close=None),
    ])

    same = pl.DataFrame([
        {"symbol": A, "prev_close": 10.0},
        {"symbol": A, "prev_close": 10.0},
        {"symbol": B, "prev_close": 10.0},
    ])
    prices, _, _ = live_quotes(plan, daily, same, pl.DataFrame(), NOW, False)
    assert prices[A].prev_close == 10.0 and prices[B].prev_close == 10.0

    conflict = pl.DataFrame([
        {"symbol": A, "prev_close": 10.0},
        {"symbol": A, "prev_close": 12.0},
        {"symbol": B, "prev_close": 10.0},
    ])
    prices, _, _ = live_quotes(plan, daily, conflict, pl.DataFrame(), NOW, False)
    # 昨收冲突独立标记，成交额与手数仍然可以用于计算均价。
    assert A in prices and prices[A].price == 9.8
    assert prices[A].prev_close is None and prices[A].reference_conflict
    assert prices[A].vwap == pytest.approx(9.8)
    assert prices[B].prev_close == 10.0 and prices[B].vwap == 10.0


@pytest.mark.parametrize("field", ["vwap", "volume"])
def test_same_price_vwap_or_volume_conflict_is_not_first_wins(field):
    plan = make_plan(A)
    first = tick(A, 10.0, low=9.9, high=10.2, vwap=10.0, volume=5100.0)
    if field == "vwap":
        second = tick(A, 10.0, low=9.9, high=10.2, vwap=10.1, volume=5100.0)
    else:
        second = tick(A, 10.0, low=9.9, high=10.2, vwap=10.0, volume=6200.0)

    for rows in ([first, second], [second, first]):
        prices, _, _ = live_quotes(plan, pl.DataFrame(rows), None, pl.DataFrame(), NOW, False)
        assert A not in prices


def test_duplicate_daily_rows_together_with_extra_do_not_crash_other_holdings():
    plan = make_plan(A, B)
    a_row = tick(A, 9.8, prev_close=None)
    b_row = tick(B, 10.0, prev_close=None)
    extra = pl.DataFrame([
        {"symbol": A, "prev_close": 10.0},
        {"symbol": B, "prev_close": 10.0},
    ])

    # daily 自身重复（同一标的多条快照）时，m:1 关联不得因左侧不唯一而抛异常。
    duplicated = pl.DataFrame([a_row, dict(a_row), b_row])
    prices, _, _ = live_quotes(plan, duplicated, extra, pl.DataFrame(), NOW, False)
    assert A in prices and prices[A].price == 9.8 and prices[A].prev_close == 10.0
    assert B in prices and prices[B].prev_close == 10.0

    # A 的重复快照互相冲突时只隔离 A，B 仍正常出报价。
    conflicting = pl.DataFrame([
        a_row,
        tick(A, 10.2, low=10.1, high=10.3, prev_close=None),
        b_row,
    ])
    prices, _, _ = live_quotes(plan, conflicting, extra, pl.DataFrame(), NOW, False)
    assert A not in prices
    assert B in prices and prices[B].price == 10.0


def test_prev_close_conflict_blocks_buyback_but_keeps_risk_warning():
    sell = dict(day=DAY - timedelta(days=5), side="sell", qty=500, price=10.5)

    def swing_plan():
        return Plan(
            enabled=True,
            baseline_date=DAY - timedelta(days=4),
            baseline_value=7000,
            risk_budget=1200,
            cash=3000,
            positions=[Leg(
                symbol=A, qty=1200, cost_price=12, step=300, style="swing", fills=[sell]
            )],
        )

    rebound = tick(A, 10.27, low=10.05, high=10.30, vwap=10.20, prev_close=None)
    consistent = pl.DataFrame([{"symbol": A, "prev_close": 10.0}])
    conflict = pl.DataFrame([
        {"symbol": A, "prev_close": 10.0},
        {"symbol": A, "prev_close": 10.4},
    ])

    # 对照组：参考价一致且 VWAP 可核验时，同一反弹形态允许进入接回判断。
    ok_prices, _, _ = live_quotes(
        swing_plan(), pl.DataFrame([rebound]), consistent, pl.DataFrame(), NOW, False
    )
    assert ok_prices[A].vwap == 10.20
    control = decide(swing_plan(), ok_prices, market_ok=True)[0]
    assert control["action"] == "restore" and control["suggested"] > 0

    # 冲突组：现价仍在（非 unavailable），但接回被禁用，不产生建议股数。
    bad_prices, _, _ = live_quotes(
        swing_plan(), pl.DataFrame([rebound]), conflict, pl.DataFrame(), NOW, False
    )
    assert bad_prices[A].price == 10.27 and bad_prices[A].reference_conflict
    assert bad_prices[A].vwap == 10.20
    blocked = decide(swing_plan(), bad_prices, market_ok=True)[0]
    assert blocked["action"] != "restore" and blocked["suggested"] == 0

    # 同一冲突标的若跌破支撑，减仓/预警仍独立产生，不被接回禁用一并静音。
    breakdown = tick(A, 9.50, low=9.45, high=9.9, vwap=9.7, prev_close=None)
    warn_prices, _, _ = live_quotes(
        swing_plan(), pl.DataFrame([breakdown]), conflict, pl.DataFrame(), NOW, False
    )
    warned = decide(swing_plan(), warn_prices, market_ok=True)[0]
    assert warned["action"] in {"warning", "reduce", "risk"} and warned["suggested"] == 0


def test_inline_and_extra_previous_close_must_agree_and_missing_etfs_are_not_a_crash():
    plan = make_plan(A, B, etfs=[ETF])
    frame = pl.DataFrame([tick(A, 9.4), tick(B, 10.0)])
    extra = pl.DataFrame([
        {"symbol": A, "prev_close": 11.0}, {"symbol": B, "prev_close": 10.0},
    ])
    prices, ok, _ = live_quotes(plan, frame, extra, None, NOW, False)
    assert prices[A].reference_conflict and prices[A].prev_close is None
    assert not prices[B].reference_conflict and prices[B].prev_close == 10.0
    assert prices[A].price == 9.4 and ok is None


@pytest.mark.parametrize("final", [False, True])
def test_quote_day_must_match_its_timestamp_for_held_stock_and_etf(final):
    at = NOW.replace(hour=15, minute=30) if final else NOW
    old = DAY - timedelta(days=3)
    rows = [tick(A, 9.5, stamp=at, day=old), tick(B, 10.0, stamp=at)]
    sector = [tick(ETF, 8.0, stamp=at, day=old)]
    prices, ok, _ = live_quotes(
        make_plan(A, B, etfs=[ETF]), pl.DataFrame(rows), None, pl.DataFrame(sector), at, final,
    )
    assert set(prices) == {B}
    assert ok is None


@pytest.mark.parametrize("style,previous", [("swing", 10.2), ("close", 10.0)])
def test_conflicting_previous_close_blocks_trend_reentry_at_the_close(style, previous):
    at = NOW.replace(hour=15, minute=30)
    leg = Leg(
        symbol=A, qty=1200, cost_price=12, step=300, style=style,
        fills=[dict(day=DAY - timedelta(days=5), side="sell", qty=500, price=10.5)],
    )
    plan = make_plan(A).model_copy(update={"positions": (leg,), "baseline_value": 7000})
    frame = pl.DataFrame([tick(A, 10.4, stamp=at, prev_close=None)])

    def assess_close(refs):
        extra = pl.DataFrame([{"symbol": A, "prev_close": p} for p in refs])
        quotes, _, _ = live_quotes(plan, frame, extra, pl.DataFrame(), at, True)
        return assess(
            plan, quotes, {A: history(previous)}, day=DAY, final=True, market_ok=True, state={},
        )["rows"][0]

    assert assess_close([previous])["action"] == "restore"
    blocked = assess_close([previous, 11.0])
    assert blocked["suggested"] == 0 and "昨收" in blocked["reason"]


def test_conflicting_etf_quotes_make_sector_gate_unknown_in_both_orders():
    plan = make_plan(A, etfs=[ETF])
    stocks = pl.DataFrame(market_rows())  # 1000 只平盘/微跌，个股广度本身达标

    def etf(price: float) -> dict:
        return tick(ETF, price, low=price - 0.02, high=price + 0.02)

    up, down = etf(10.05), etf(9.80)
    for rows in ([up, down], [down, up], [up, dict(up)]):
        etf_frame = pl.DataFrame(rows)
        _, ok, msg = live_quotes(plan, stocks, None, etf_frame, NOW, False)
        if len(rows) == 2 and rows[0]["close"] != rows[1]["close"]:
            assert ok is None and "ETF" in msg
        else:
            assert ok is True and "ETF" in msg


def test_conflicting_etf_prev_close_does_not_pick_a_reference_by_order():
    plan = make_plan(A, etfs=[ETF])
    stocks = pl.DataFrame(market_rows())
    first = tick(ETF, 10.0, prev_close=10.0)
    second = tick(ETF, 10.0, prev_close=9.0)

    for frame in ([first, second], [second, first]):
        _, ok, msg = live_quotes(plan, stocks, None, pl.DataFrame(frame), NOW, False)
        assert ok is None and "ETF" in msg
