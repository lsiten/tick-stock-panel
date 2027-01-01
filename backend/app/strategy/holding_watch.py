"""A-share holding decisions. Inputs are original prices, volume in lots and money in yuan.

There is no order path. Only explicit fills change inventory. A quote can raise a warning,
but a closing decision requires a separately verified final bar.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from itertools import pairwise
from statistics import fmean
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

_MAX_LIVE_GAP_SECONDS = 120


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Fill(_Input):
    day: date
    side: Literal["sell", "buy"]
    qty: int = Field(gt=0, le=10**9, strict=True)
    price: float = Field(gt=0, le=10**6)


class Leg(_Input):
    # The original lot basis is checked again at save and before each live decision.
    symbol: str = Field(pattern=r"^(?:60[0135]\d{3}\.SH|(?:00[0123]|30[01])\d{3}\.SZ)$")
    qty: int = Field(gt=0, le=10**9, strict=True)
    cost_price: float = Field(gt=0, le=10**6)
    buy_date: date | None = None
    style: Literal["close", "swing"] = "close"
    step: int = Field(default=100, ge=100, le=10**9, multiple_of=100, strict=True)
    fills: tuple[Fill, ...] = Field(default=(), max_length=200)

    @model_validator(mode="after")
    def check_trades(self) -> Self:
        day, shares, locked = self.buy_date, self.qty, self.qty
        for trade in self.fills:
            if day and trade.day < day:
                raise ValueError("请按成交日期依次登记，不能早于原批次")
            if day != trade.day:
                day, locked = trade.day, 0
            if trade.side == "sell":
                if trade.qty > shares - locked:
                    raise ValueError("减仓超过当日可卖数量，买回股份次日才可卖")
                shares -= trade.qty
            else:
                if trade.qty > self.qty - shares:
                    raise ValueError("接回不能超过尚未补回的已减数量")
                shares += trade.qty
                locked += trade.qty
        return self


class Plan(_Input):
    enabled: bool = False
    wecom: bool = False
    baseline_date: date
    baseline_value: float = Field(gt=0, le=10**15)
    risk_budget: float = Field(gt=0, le=10**15)
    cash: float = Field(ge=0, le=10**15)
    fee_bps: float = Field(default=20, ge=0, le=500)
    target_pct: float = Field(default=20, gt=0, le=1000)
    sector_etfs: tuple[str, ...] = Field(default=(), max_length=4)
    positions: tuple[Leg, ...] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        if len({p.symbol for p in self.positions}) != len(self.positions):
            raise ValueError("同一标的只能有一条分析计划")
        if len(set(self.sector_etfs)) != len(self.sector_etfs):
            raise ValueError("板块 ETF 不能重复")
        if self.risk_budget > self.baseline_value:
            raise ValueError("风险预算不能超过基准市值")
        return self


@dataclass(frozen=True)
class Inventory:
    shares: int
    available: int
    sold: int
    avg_sale: float | None
    flow: float
    last_sale: date | None


def position(leg: Leg, day: date) -> Inventory:
    sold, proceeds, flow = 0, 0.0, 0.0
    locked = leg.qty if leg.buy_date == day else 0
    last_sale = None
    for fill in leg.fills:
        if fill.day > day:
            raise ValueError("不能用未来的成交记录评估持仓")
        if fill.side == "sell":
            sold += fill.qty
            proceeds += fill.qty * fill.price
            flow += fill.qty * fill.price
            last_sale = fill.day
        else:
            proceeds *= (sold - fill.qty) / sold
            sold -= fill.qty
            flow -= fill.qty * fill.price
            if fill.day == day:
                locked += fill.qty
    shares = leg.qty - sold
    return Inventory(
        shares, shares - locked, sold, proceeds / sold if sold else None, flow, last_sale
    )


@dataclass(frozen=True)
class Bar:
    day: date
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class Quote:
    at: datetime
    price: float
    low: float
    high: float
    vwap: float | None
    prev_close: float | None
    volume: float
    reference_conflict: bool = False


@dataclass(frozen=True)
class Levels:
    support: float
    atr: float
    ma10_cross: float
    ma20_cross: float
    above10: bool
    above20: bool
    volume20: float


def levels(bars: list[Bar]) -> Levels:
    """Prior *completed* sessions. Today's price must exceed the mean of the prior n-1."""
    if len(bars) < 20:
        raise ValueError("不足 20 个完整交易日")
    closes = [x.close for x in bars]
    ranges = [max(b.high, a.close) - min(b.low, a.close) for a, b in pairwise(bars)]
    atr = fmean(ranges[:14])
    for r in ranges[14:]:
        atr += (r - atr) / 14

    def cross(n: int) -> float:
        # A price exactly equal to the average has not crossed it.
        return (sum(round(x * 100) for x in closes[-(n - 1) :]) // (n - 1) + 1) / 100

    return Levels(
        min(b.low for b in bars[-10:]),
        atr,
        cross(10),
        cross(20),
        closes[-1] > fmean(closes[-10:]),
        closes[-1] > fmean(closes[-20:]),
        fmean(b.volume for b in bars[-20:]),
    )


def _decision(
    leg: Leg,
    held: Inventory,
    q: Quote,
    history: list[Bar],
    trace: dict,
    *,
    final: bool,
    fee: float,
    buy_block: str | None,
    cash: float,
) -> dict:
    tech = levels(history)
    support, price, atr = tech.support, q.price, tech.atr
    watch = limit = spread = None
    if held.avg_sale:
        avg = held.avg_sale
        net = avg * (1 - fee) - price * (1 + fee)
        spread = round(net, 4)
        # Round strictly down even when the break-even price is an exact cent.
        free = Decimal(str(avg)) * (1 - Decimal(str(fee))) / (1 + Decimal(str(fee)))
        limit = float(free.quantize(Decimal("0.01"), rounding=ROUND_CEILING)) - 0.01
        limit = round(limit, 2)
        watch = round(avg - atr / 2, 2)
    data = dict(
        support=support,
        atr=round(atr, 4),
        ma10_cross=tech.ma10_cross,
        ma20_cross=tech.ma20_cross,
        watch_price=watch,
        sale_limit=limit,
        net_spread=spread,
        volume_ratio=round(q.volume / tech.volume20, 2) if final else None,
    )

    def result(action: str, reason: str, qty: int = 0) -> dict:
        return {**data, "action": action, "reason": reason, "suggested": qty}

    sell = min(held.available, leg.step) // 100 * 100
    if price < support:
        # Require an observed rebound and subsequent retreat, not the daily high/low order.
        now = q.at.timestamp()
        session = "am" if q.at.hour < 12 else "pm"
        last = trace.get("last")
        # Never extend a break through missing observations. A correction at the same
        # timestamp cannot establish the order of the high and the retreat.
        if (
            trace.get("session") != session
            or last is None
            or not 0 <= now - last <= _MAX_LIVE_GAP_SECONDS
            or (now == last and price != trace.get("last_price"))
        ):
            trace.clear()
            trace.update(since=now, low=price, peak=price, session=session)
        trace.update(last=now, last_price=price)
        if price < trace["low"] and not trace.get("rallied"):
            trace.update(low=price, peak=price)
        trace["peak"] = max(trace["peak"], price)
        tick = max(0.02, 0.08 * atr)
        if trace["peak"] - trace["low"] >= tick:
            trace["rallied"] = True
        failed = (
            leg.style == "swing"
            and now - trace["since"] >= 180
            and trace.get("rallied")
            and trace["peak"] - price >= max(0.01, 0.05 * atr)
        )
        if sell and (final or failed) and held.last_sale != q.at.date():
            why = "收盘未收复" if final else "盘中反弹受阻，仍低于"
            when = "下一交易日" if final else "结合流动性"
            return result(
                "reduce", f"{why}前十日低点 {support:.2f} 元，{when}可考虑分批减 {sell} 股", sell
            )
        if final:
            return result("risk", f"收盘低于 {support:.2f} 元，暂停接回，核对可卖数量和已减记录")
        return result(
            "warning", f"盘中低于前十日低点 {support:.2f} 元，暂停补仓，等待收复或收盘确认"
        )
    recovered = "since" in trace
    trace.clear()
    if recovered:
        return result("recovered", f"已收复 {support:.2f} 元，解除本次破位预警，暂缓减仓")
    if held.sold:
        # A newly entered partial buyback must not cause another tranche on this same signal.
        after_sale = held.last_sale and leg.fills[-1].day < q.at.date()
        trend = (
            final
            and after_sale
            and (
                (leg.style == "close" and not tech.above10 and price >= tech.ma10_cross)
                or (
                    leg.style == "swing"
                    and history[-1].day > held.last_sale
                    and tech.above20
                    and price >= tech.ma20_cross
                )
            )
        )
        reversal = (
            leg.style == "swing"
            and after_sale
            and atr > 0
            and q.low <= watch
            and price - q.low >= atr / 4
            and q.vwap
            and price >= q.vwap
            and price <= limit
            and spread > 0
        )
        if trend or reversal:
            if buy_block:
                return result("hold", f"{buy_block}，暂缓补仓")
            if final and not trend:
                return result(
                    "hold",
                    "当日回踩反弹已结束，暂不接回。下一交易日重新确认回踩、分时均价和扣费价差",
                )
            qty = min(leg.step, held.sold, int(cash / (price * (1 + fee)))) // 100 * 100
            if not qty:
                return result("hold", "剩余预算或可接回数量不足一手")
            if not trend:
                return result(
                    "restore",
                    f"回踩后反弹并收复分时均价 {q.vwap:.2f} 元，按现价估算净价差 {qty * spread:.2f} 元。"
                    f"若本次尚未成交，可考虑分批接回最多 {qty} 股。跌回均价下方或失去正价差时暂停",
                    qty,
                )
            why = (
                "趋势修复，连续两日收在各自 20 日线上方"
                if leg.style == "swing"
                else "趋势修复，收盘重新站上 10 日线"
            )
            if spread <= 0:
                why += "，按现价接回无正价差"
            return result("restore", f"{why}，下一交易日可考虑接回 {qty} 股", qty)
        if after_sale and leg.style == "swing" and watch and price <= watch:
            return result(
                "watch", f"进入回踩观察区 {watch:.2f} 元附近，等止跌并收复分时均价，暂不接回"
            )
    if price - support <= atr / 4:
        return result("near", f"接近前十日低点 {support:.2f} 元，尚未跌破，先观察")
    return result("hold", f"留意前十日低点 {support:.2f} 元，暂未触发减补仓")


def _track_reentry(row: dict, q: Quote, signal: dict, buy_block: str | None) -> str | None:
    """Debounce a change in the live setup. An explicit risk guard takes priority."""
    eligible = row["action"] == "restore"
    lost_spread = row["net_spread"] <= 0 or q.price > row["sale_limit"]
    touched = q.vwap is not None and q.price <= q.vwap and not lost_spread
    if signal.get("active") is False:
        # The day's old low alone cannot establish another entry after a price spike.
        if lost_spread:
            signal.pop("retested", None)
        elif touched:
            signal["retested"] = True
        if eligible and not signal.get("retested"):
            row.update(action="hold", reason="上次接回条件已失效，等待重新回踩分时均价", suggested=0)
            return None
    if signal.get("active") == eligible:
        signal.pop("since", None)
        signal.pop("last", None)
        return None
    risk = row["action"] in ("warning", "reduce")
    if signal and not (risk or buy_block or lost_spread or q.vwap is None):
        # Never count the same quote twice, bridge lunch or infer a continuous move
        # across a gap longer than the live quote freshness window.
        now = q.at.timestamp()
        if "last" not in signal or not 0 <= now - signal["last"] <= _MAX_LIVE_GAP_SECONDS:
            signal["since"] = now
        signal["last"] = now
        if now - signal["since"] < (120 if eligible else 60):
            row.update(
                action="hold",
                reason="接回条件正在重新确认，暂不接回",
                suggested=0,
            )
            return None
    signal.clear()
    signal["active"] = eligible
    if eligible:
        return "restore"
    signal["retested"] = touched
    if risk:
        return None  # The more urgent break or reduction already tells the user to stop.
    if lost_spread:
        reason = "扣费后已无正价差"
    elif buy_block:
        reason = buy_block
    elif q.vwap is None:
        reason = "分时均价暂时无法核验"
    elif q.price < q.vwap:
        reason = f"反弹条件未恢复，现价低于分时均价 {q.vwap:.2f} 元"
    else:
        reason = "回踩反弹条件不再满足"
    row.update(action="warning", reason=f"{reason}，暂停此前的接回计划，已成交请勿重复加仓")
    return "restore_paused"


def assess(
    plan: Plan,
    quotes: dict[str, Quote],
    history: dict[str, list[Bar]],
    *,
    day: date,
    final: bool,
    market_ok: bool | None,
    state: dict,
) -> dict:
    """Pure except for the caller's explicit per-plan transition state. No delivery or fills."""
    fee = plan.fee_bps / 10000
    positions = [(p, position(p, day)) for p in plan.positions]
    complete = all(p.symbol in quotes for p, inv in positions if inv.shares)
    ready = complete and all(
        len(history.get(p.symbol, ())) >= 20 for p, inv in positions if inv.shares
    )
    value = (
        round(sum(quotes[p.symbol].price * inv.shares for p, inv in positions if inv.shares), 2)
        if complete
        else None
    )
    basis = sum(p.qty * p.cost_price for p in plan.positions)
    net_flow = sum(inv.flow for _, inv in positions)
    changes = [f for p, _ in positions for f in p.fills if f.day > plan.baseline_date]
    flow = sum((1 if f.side == "sell" else -1) * f.qty * f.price for f in changes)
    cash = max(0.0, round(plan.cash + flow - fee * sum(f.qty * f.price for f in changes), 2))
    drawdown = round(max(0.0, plan.baseline_value - value - flow), 2) if complete else None
    gap = round(basis - net_flow - value, 2) if complete else None
    stage = (
        max((v for v in (50, 80, 100) if 100 * drawdown >= plan.risk_budget * v), default=0)
        if complete
        else None
    )
    if state.get("day") != day.isoformat():
        state.update(day=day.isoformat(), trace={}, sent=[], reentries={})
    events, rows = [], []
    available = cash
    pending = state.setdefault("pending", {})
    reentries = state.setdefault("reentries", {})
    buy_block = None
    if not ready:
        buy_block = "组合行情或历史数据不完整"
    elif stage:
        buy_block = "组合风险预算已用到一半或以上"
    elif market_ok is not True:
        buy_block = "市场或板块偏弱" if market_ok is False else "市场环境数据不足"

    def emit(
        symbol: str, key: str, text: str, severity: str = "info", *, once_daily: bool = True
    ) -> None:
        token = f"{symbol}:{key}"
        if once_daily:
            if token in state["sent"]:
                return
            state["sent"].append(token)
        events.append(dict(symbol=symbol, key=key, message=text, severity=severity))

    if stage is not None:
        if stage and stage > state.get("risk", 0):
            emit(
                "",
                f"risk{stage}",
                f"组合风险预算已用到 {stage}% 警戒线，暂停加仓并复核敞口",
                "warn",
            )
        state["risk"] = stage
        if gap <= 0 and not state.get("breakeven"):
            emit("", "breakeven", "按登记成交估算组合已回本，请复核实际费用与分红")
            state["breakeven"] = True
        if -gap >= basis * plan.target_pct / 100 and not state.get("target"):
            emit("", "target", f"组合已达到登记的 {plan.target_pct:g}% 收益目标，复核止盈计划")
            state["target"] = True

    for leg, inv in positions:
        symbol = leg.symbol
        q = quotes.get(symbol)
        bars = history.get(symbol, [])
        row = dict(
            symbol=symbol,
            shares=inv.shares,
            sold=inv.sold,
            avg_sale=inv.avg_sale,
            price=q.price if q else None,
            at=q.at.isoformat() if q else None,
            vwap=q.vwap if q else None,
            action="unavailable",
            suggested=0,
            reason="缺少可核验的当日行情" if not q else "日线不足或存在未核实的交易日",
        )
        rows.append(row)
        if not q or len(bars) < 20:
            state["trace"].pop(symbol, None)
            if symbol in reentries:
                reentries[symbol].pop("since", None)
                reentries[symbol].pop("last", None)
            continue
        entry_block = buy_block or ("昨收参考价冲突" if q.reference_conflict else None)
        row.update(
            _decision(
                leg,
                inv,
                q,
                bars,
                state["trace"].setdefault(symbol, {}),
                final=final,
                fee=fee,
                buy_block=entry_block,
                cash=available,
            )
        )
        if final:
            tomorrow = levels([*bars, Bar(day, q.high, q.low, q.price, q.volume)])
            row.update(
                next_support=tomorrow.support,
                next_ma10=tomorrow.ma10_cross,
                next_ma20=tomorrow.ma20_cross,
                next_watch=round(inv.avg_sale - tomorrow.atr / 2, 2) if inv.avg_sale else None,
            )
        transition = None
        if final:
            active = reentries.pop(symbol, {}).get("active")
            if active and row["action"] in ("hold", "near", "watch"):
                emit(symbol, "restore_expired", "盘中接回机会已结束，下一交易日重新确认")
        elif row["action"] == "restore" or symbol in reentries:
            transition = _track_reentry(row, q, reentries.setdefault(symbol, {}), entry_block)
        kind = row["action"]
        if kind == "restore":
            available -= row["suggested"] * q.price * (1 + fee)
        if transition or (kind == "restore" and not final):
            # Unlike closing signals these can expire and re-form on the same day.
            if transition:
                severity = "info" if transition == "restore" else "warn"
                emit(symbol, transition, row["reason"], severity, once_daily=False)
            continue
        if kind in ("reduce", "restore"):
            if pending.get(symbol) == kind:
                continue
            pending[symbol] = kind
        elif kind == "recovered" or (final and kind in ("hold", "near", "watch")):
            pending.pop(symbol, None)
        if kind not in ("hold", "unavailable"):
            emit(
                symbol,
                kind,
                row["reason"],
                "warn" if kind in ("risk", "warning", "reduce", "near") else "info",
            )
    return dict(
        day=day.isoformat(),
        final=final,
        market_ok=market_ok,
        rows=rows,
        value=value,
        gap=gap,
        drawdown=drawdown,
        cash_left=cash,
        risk_stage=stage,
        events=events,
    )
