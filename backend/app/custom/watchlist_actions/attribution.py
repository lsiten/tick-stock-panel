"""Join the archived decisions to submitted orders and fee-aware FIFO exits."""

from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import NamedTuple

from app.strategy import paper

from .execution import receipt_key
from .market import ReplaySession
from .models import Arm, Study
from .store import Store


@dataclass(frozen=True, slots=True)
class ExecutionLabel:
    entry: date
    maturity: date
    net_return: float


class ExecutionLabels(NamedTuple):
    resolved: tuple[ExecutionLabel, ...]
    excluded: int


def execution_labels(root: Path, views: dict[date, ReplaySession]) -> ExecutionLabels:
    """Join completely depleted FIFO lots to their original fee-inclusive buy cost."""
    account = "rules"
    entries: set[str] = set()
    realized: Counter[str] = Counter()
    last_exit: dict[str, date] = {}
    for row in paper.round_trips(root, account, closed_entries=entries):
        if order_id := row["entry_order_id"]:
            realized[order_id] += row["pnl"]
            last_exit[order_id] = max(last_exit.get(order_id, date.min), date.fromisoformat(row["close_date"]))
    nav = {date.fromisoformat(row["date"]): row for row in paper.load_nav(root, account)}
    signals = dict(zip(tuple(views)[1:], tuple(views)[:-1], strict=True))
    excluded = 0
    resolved = []
    for fill in paper.load_fills(root, account):
        order_id = fill.get("order_id")
        if fill["side"] != "buy" or order_id not in entries:
            continue
        entry, maturity = date.fromisoformat(fill["date"]), last_exit[order_id]
        symbol = fill["symbol"]
        if symbol not in views[signals[entry]].signal_closes or any(
            symbol not in view.complete_prices | view.confirmed_no_trade
            or symbol in nav[day].get("unresolved_corporate_actions", ())
            for day, view in views.items() if entry <= day <= maturity
        ):
            excluded += 1
            continue
        cost = fill["qty"] * fill["price"] + fill.get("fee", 0)
        resolved.append(ExecutionLabel(entry, maturity, realized[order_id] / cost))
    return ExecutionLabels(tuple(resolved), excluded)


def study_attribution(store: Store, study: Study, arm: Arm) -> dict:
    labels: dict[str, str] = {}
    without_order: Counter[str] = Counter()
    for day in store.days():
        if study.archived_at and (study.archived_through is None or day > study.archived_through):
            break
        receipts = store.receipts(day)
        for decision in store.plan(day).decisions[arm]:
            if decision.action not in ("buy", "exit", "reduce"):
                continue
            receipt = receipts.get(receipt_key(arm, decision.symbol))
            if receipt is None:
                without_order["未记录委托回执"] += 1
            elif receipt.order_id:
                labels[receipt.order_id] = decision.reason
            else:
                without_order[receipt.reason or "未记录拒单原因"] += 1
    result = trade_attribution(store.data_dir, study.account(arm), labels, only_tagged=True)
    result["unfilled"] = dict(Counter(result["unfilled"]) + without_order)
    return result


def trade_attribution(
    root: Path,
    account: str,
    labels: dict[str, str],
    *,
    only_tagged: bool = False,
    include_entry_count: bool = False,
) -> dict:
    orders = paper.load_orders(root, account)
    completed = []
    exits = set()
    entries: set[str] = set()
    rounds = (paper.round_trips(root, account, closed_entries=entries) if include_entry_count
              else paper.round_trips(root, account))
    for row in rounds:
        if only_tagged and row.get("exit_order_id") not in labels:
            continue
        if row.get("exit_order_id"):
            exits.add(row["exit_order_id"])
        completed.append(
            {
                **{key: row[key] for key in ("symbol", "open_date", "close_date", "qty", "pnl")},
                "entry_reason": labels.get(row.get("entry_order_id"), "未记录"),
                "exit_reason": labels.get(row.get("exit_order_id"), "未记录"),
            }
        )
    reasons: Counter[str] = Counter()
    for row in completed:
        reasons[row["exit_reason"]] += row["pnl"]
    unfilled = Counter(
        row.get("reason") or "未记录原因"
        for row in orders
        if row["status"] in ("expired", "cancelled") and (not only_tagged or row["id"] in labels)
    )
    if only_tagged:
        missing = labels.keys() - {row["id"] for row in orders}
        if missing:
            unfilled["模拟委托记录缺失"] += len(missing)
    result = {
        "rounds": completed,
        "closed_orders": len(exits),
        "exit_pnl": [
            {"reason": reason, "pnl": round(amount, 2)} for reason, amount in reasons.items()
        ],
        "unfilled": dict(unfilled),
    }
    if include_entry_count:
        result["closed_entries"] = len(entries)
    return result
