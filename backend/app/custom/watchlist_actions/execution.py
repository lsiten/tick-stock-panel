"""Submit immutable plan decisions to the existing simulated ledger."""

from datetime import date
from pathlib import Path

from app.market_time import cn_now
from app.strategy import paper, paper_auto

from .decisions import Account, Market
from .market import StudyUnavailableError
from .models import ARMS, Arm, Plan, Receipt, Study
from .store import Store

LABELS: dict[Arm, str] = {
    "benchmark": "等权持有",
    "rules": "日线规则",
    "forecast": "日线规则 + 预测",
}
PREFIX = "watchlist-actions:"


def ensure_accounts(data_dir: Path, study: Study) -> None:
    config = study.config
    for arm in ARMS:
        paper.create_account(
            data_dir,
            config.capital,
            account_id=study.account(arm),
            name=f"自选 · {LABELS[arm]}",
            commission_pct=config.commission_pct,
            stamp_tax_pct=config.stamp_tax_pct,
            slippage_bps=config.slippage_bps,
        )


def held_symbols(data_dir: Path, study: Study) -> set[str]:
    return {
        symbol
        for arm in ARMS
        for symbol, pos in paper.load_positions(data_dir, study.account(arm)).items()
        if pos["qty"] > 0
    }


def check_account(data_dir: Path, study: Study, arm: Arm) -> tuple[dict, list[dict]]:
    account_id = study.account(arm)
    account = paper.get_account(data_dir, account_id)
    if account is None or account.get("status") != "active":
        raise StudyUnavailableError(f"{LABELS[arm]}模拟账户不存在或已冻结")
    config = study.config
    if any(
        account[key] != getattr(config, key)
        for key in ("commission_pct", "stamp_tax_pct", "slippage_bps")
    ):
        raise StudyUnavailableError(f"{LABELS[arm]}模拟账户费用已变动")
    orders = paper.load_orders(data_dir, account_id)
    if any(not str(item.get("source", "")).startswith(f"{PREFIX}{study.id}:") for item in orders):
        raise StudyUnavailableError(f"{LABELS[arm]}模拟账户存在外部委托，无法继续公平对照")
    if paper_auto.load_auto_rules(data_dir, account_id, enabled_only=True):
        raise StudyUnavailableError(f"{LABELS[arm]}模拟账户启用了其他自动规则")
    return account, orders


def snapshot(store: Store, study: Study, arm: Arm, execution: date, market: Market) -> Account:
    account, orders = check_account(store.data_dir, study, arm)
    account_id = study.account(arm)
    positions = {
        symbol: row["qty"]
        for symbol, row in paper.load_positions(store.data_dir, account_id).items()
        if row["qty"] > 0
    }
    sellable = {}
    for symbol in positions:
        capacity = paper.sell_capacity(store.data_dir, symbol, account_id, on=execution)
        if capacity:
            sellable[symbol] = max(0, capacity[0] - capacity[1])
    cash = float(account["cash"])
    equity = (
        cash + sum(qty * market.quotes[symbol].raw_close for symbol, qty in positions.items())
        if positions.keys() <= market.quotes.keys()
        else None
    )
    return Account(
        cash,
        equity,
        positions,
        sellable,
        {order["symbol"] for order in orders if order["status"] == "pending"},
    )


def receipt_key(arm: Arm, symbol: str) -> str:
    return f"{arm}:{symbol}"


def submit(store: Store, study: Study, plan: Plan) -> None:
    receipts = store.receipts(plan.execution_date)
    arm_orders = {arm: check_account(store.data_dir, study, arm)[1] for arm in ARMS}
    for arm, decisions in plan.decisions.items():
        account = study.account(arm)
        existing = {order["source"]: order["id"] for order in arm_orders[arm]}
        for item in decisions:
            if item.action not in ("buy", "exit", "reduce"):
                continue
            key = receipt_key(arm, item.symbol)
            if key in receipts:
                continue
            source = f"{PREFIX}{study.id}:{plan.execution_date}:{key}"
            if order_id := existing.get(source):
                receipts[key] = Receipt(order_id=order_id)
            else:
                if cn_now().date() > plan.execution_date:
                    order, reason = None, "指定开盘执行窗口已过"
                else:
                    order, reason = paper.create_order(
                        store.data_dir,
                        item.symbol,
                        "buy" if item.action == "buy" else "sell",
                        account_id=account,
                        qty=item.qty,
                        asset_type="stock",
                        order_type="next_open",
                        ref_price=item.max_buy_price or item.raw_close,
                        source=source,
                        open_window=paper.OpenOrderWindow(plan.execution_date, item.max_buy_price),
                    )
                receipts[key] = Receipt(order_id=order["id"] if order else None, reason=reason)
            store.save_receipts(plan.execution_date, receipts)
