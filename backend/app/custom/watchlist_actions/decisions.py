"""Generate actionable decisions from one market snapshot and a paper account."""

from bisect import bisect_right
from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from app.forecasting.models import Prediction
from app.strategy import paper

from .models import Arm, Config, Decision


@dataclass(frozen=True)
class Quote:
    raw_close: float
    momentum: float | None
    prediction: Prediction | None


@dataclass(frozen=True)
class Market:
    members: tuple[str, ...]
    benchmark: tuple[str, ...]
    quotes: dict[str, Quote]
    generation: str


@dataclass(frozen=True)
class Account:
    cash: float
    equity: float | None
    positions: dict[str, int]
    sellable: dict[str, int]
    pending: set[str]


def prioritize(
    arm: Arm,
    market: Market,
    account: Account,
    config: Config,
    *,
    benchmark_exposure: float = 1.0,
    legacy_sizing: bool = False,
) -> tuple[Decision, ...]:
    pool = market.benchmark if arm == "benchmark" else market.members
    symbols = dict.fromkeys((*account.positions, *pool))
    decisions = [_decision(arm, market, account, symbol) for symbol in symbols]
    if arm != "benchmark":
        decisions = [_risk_reduction(row, account, config) for row in decisions]
    candidates = [row for row in decisions if row.action == "buy"]
    candidates.sort(
        key=lambda row: (
            (-(row.momentum or 0), row.symbol) if arm != "benchmark" else (0, row.symbol)
        )
    )
    allocated = _allocate(
        arm,
        market,
        config,
        account,
        candidates,
        benchmark_exposure=benchmark_exposure,
        legacy_sizing=legacy_sizing,
    )
    rows = [row for row in decisions if row.action != "buy"] + allocated
    priority = {"exit": 0, "reduce": 1, "hold": 2, "buy": 3, "wait": 4, "watch": 5}
    return tuple(sorted(rows, key=lambda row: (priority[row.action], not row.held)))


def _risk_reduction(row: Decision, account: Account, config: Config) -> Decision:
    if row.action != "hold" or not account.equity or row.raw_close is None:
        return row
    target = account.equity * config.exposure_pct / config.max_positions
    value = row.held * row.raw_close
    if value <= target * 1.2:
        return row
    qty = paper.normalize_qty(
        min(
            (value - target) / row.raw_close,
            account.sellable.get(row.symbol, 0),
        )
    )
    if qty > 0:
        return row.model_copy(
            update={"action": "reduce", "qty": qty, "reason": "单股仓位超过目标值的 120%"}
        )
    return row.model_copy(
        update={"action": "wait", "reason": "单股仓位超目标，当前可减数量不足一手"}
    )


def _decision(arm: Arm, market: Market, account: Account, symbol: str) -> Decision:
    held = account.positions.get(symbol, 0)
    quote = market.quotes.get(symbol)
    if quote is None:
        return Decision(
            symbol=symbol, held=held, action="wait", reason="缺少当日有效日线或原始收盘价"
        )
    prediction = quote.prediction
    up = prediction.forecasts[prediction.model]["up"] if prediction else None
    row = Decision(
        symbol=symbol,
        held=held,
        action="watch",
        reason="等待收盘价站上 20 日均线",
        raw_close=quote.raw_close,
        momentum=quote.momentum,
        forecast_up=up,
    )
    if symbol in account.pending:
        return row.model_copy(update={"action": "wait", "reason": "已有待处理模拟委托"})
    if held:
        if arm == "benchmark":
            return row.model_copy(update={"action": "hold", "reason": "基准持有初始自选池"})
        if symbol not in market.members or (quote.momentum is not None and quote.momentum <= 0):
            qty = min(held, account.sellable.get(symbol, 0))
            reason = (
                "已移出自选池" if symbol not in market.members else "收盘价回到 20 日均线或以下"
            )
            if qty:
                return row.model_copy(update={"action": "exit", "qty": qty, "reason": reason})
            return row.model_copy(
                update={"action": "wait", "reason": f"{reason}，执行日无可卖数量"}
            )
        if quote.momentum is None:
            return row.model_copy(update={"action": "wait", "reason": "有效日线不足 20 根"})
        return row.model_copy(update={"action": "hold", "reason": "收盘价仍在 20 日均线以上"})
    if arm == "benchmark":
        return row.model_copy(update={"action": "buy", "reason": "按初始自选池等额配置"})
    if quote.momentum is None:
        return row.model_copy(update={"action": "wait", "reason": "有效日线不足 20 根"})
    if quote.momentum <= 0:
        return row
    if arm == "forecast" and (prediction is None or prediction.direction != "up"):
        return row.model_copy(
            update={"reason": "预测未给出上涨方向" if prediction else "预测样本不足"}
        )
    return row.model_copy(
        update={
            "action": "buy",
            "reason": "收盘价站上 20 日均线" + ("，预测偏涨" if arm == "forecast" else ""),
        }
    )


def _affordable_quantity(allocation: float, price: float, commission_pct: float) -> int:
    max_lots = paper.qty_from_amount(allocation, price) // paper.LOT_SIZE

    def cost(lots: int) -> float:
        qty = lots * paper.LOT_SIZE
        return qty * price + paper.buy_fee(qty, price, commission_pct)

    lots = bisect_right(range(1, max_lots + 1), allocation, key=cost)
    return lots * paper.LOT_SIZE


def _allocate(
    arm: Arm,
    market: Market,
    config: Config,
    account: Account,
    candidates: list[Decision],
    *,
    benchmark_exposure: float,
    legacy_sizing: bool,
) -> list[Decision]:
    benchmark = arm == "benchmark"
    capacity = len(market.benchmark) if benchmark else config.max_positions
    slots = max(0, capacity - len(account.positions))
    exposure = benchmark_exposure if benchmark else config.exposure_pct
    equity = account.equity or 0
    held_value = max(0.0, equity - account.cash)
    room = max(0.0, equity * exposure - held_value)
    cash = account.cash
    budget = (
        config.capital * exposure / capacity
        if benchmark and capacity
        else (equity * exposure / capacity if capacity else 0)
    )
    rows: list[Decision] = []
    for row in candidates:
        if account.equity is None or row.raw_close is None or account.pending:
            reason = "等待待处理委托结束" if account.pending else "持仓价格缺失，无法核算敞口"
        elif not slots:
            reason = "已达到持仓数上限"
        else:
            gap = 0 if benchmark else config.max_gap_pct
            ceiling = (
                None
                if benchmark
                else float(
                    (Decimal(str(row.raw_close)) * (1 + Decimal(str(gap)))).quantize(
                        Decimal("0.01"), rounding=ROUND_FLOOR
                    )
                )
            )
            # 基准用前收加一档保守缓冲预算，开盘按实际价格与账户现金撮合。
            reserve = (
                ceiling
                if ceiling is not None
                else row.raw_close * (1 + config.slippage_bps / 10_000)
            )
            allocation = min(budget, room, cash)
            if legacy_sizing:
                qty = paper.qty_from_amount(
                    max(0.0, allocation - paper.MIN_COMMISSION) / (1 + config.commission_pct),
                    reserve,
                )
            else:
                qty = _affordable_quantity(allocation, reserve, config.commission_pct)
            if qty:
                cost = qty * reserve + paper.buy_fee(qty, reserve, config.commission_pct)
                rows.append(
                    row.model_copy(
                        update={
                            "qty": qty,
                            "max_buy_price": ceiling,
                            "expected_weight": qty * reserve / equity,
                        }
                    )
                )
                slots -= 1
                room -= cost
                cash -= cost
                continue
            reason = "可用资金或仓位额度不足一手"
        rows.append(row.model_copy(update={"action": "wait", "reason": reason}))
    return rows
