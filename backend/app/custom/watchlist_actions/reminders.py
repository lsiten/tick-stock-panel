"""Opt-in Feishu reminders tied to the confirmed private recipient and dated plan."""

from datetime import datetime, time, timedelta
from hashlib import sha256
from json import dumps, loads
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, HttpUrl, field_validator
from starlette.datastructures import State

from app.custom.assistant.channels import _required_values
from app.forecasting.jobs import feishu_destination
from app.forecasting.store import ForecastStore
from app.strategy import paper

from .execution import receipt_key
from .market import StudyUnavailableError
from .models import Plan, Study
from .store import Store

SETTINGS = "reminder.json"


class ReminderRequest(BaseModel):
    enabled: bool
    origin: HttpUrl | None = None

    @field_validator("origin")
    @classmethod
    def origin_only(cls, value: HttpUrl | None) -> HttpUrl | None:
        if value and (
            value.username
            or value.password
            or value.path not in (None, "/")
            or value.query
            or value.fragment
        ):
            raise ValueError("仅填写工作台的协议、域名和端口")
        return value


def _identity(store: Store, state: State | None) -> tuple[str, str] | None:
    _, target = feishu_destination(ForecastStore(store.data_dir), state)
    if not target:
        return None
    app_id = _required_values("feishu").get("app_id", "")
    return target, sha256(f"{app_id}:{target}".encode()).hexdigest()


def settings(store: Store) -> dict:
    path = store.root / SETTINGS
    return loads(path.read_bytes()) if path.exists() else {"enabled": False}


def configure(store: Store, request: ReminderRequest, state: State) -> dict:
    identity = _identity(store, state) if request.enabled else None
    if request.enabled and (not identity or not request.origin):
        raise StudyUnavailableError("请先连接飞书并确认唯一私聊，再填写可访问的工作台地址")
    value = {
        "enabled": request.enabled,
        "origin": str(request.origin).rstrip("/") if request.origin else None,
    }
    if identity:
        value["recipient_hash"] = identity[1]
    store._write(store.root / SETTINGS, dumps(value))
    return {"enabled": value["enabled"], "origin": value["origin"]}


def _digest(store: Store, study: Study, plan: Plan) -> list[str]:
    earlier = [day for day in store.days() if day < plan.execution_date]
    previous = store.plan(earlier[-1]) if earlier else None
    prior = (
        {
            row.symbol: (row.action, row.qty, row.max_buy_price)
            for row in previous.decisions["rules"]
        }
        if previous
        else {}
    )
    names = {"buy": "条件买入", "reduce": "减仓", "exit": "退出"}
    lines = [
        f"{row.symbol} {names[row.action]} {row.qty} 股"
        + (f" · 买价上限 {row.max_buy_price:.2f}" if row.max_buy_price else "")
        for row in plan.decisions["rules"]
        if row.action in names and (row.action, row.qty, row.max_buy_price) != prior.get(row.symbol)
    ]
    if previous:
        receipts = store.receipts(previous.execution_date)
        orders = {
            order["id"]: order
            for order in paper.load_orders(store.data_dir, study.account("rules"))
        }
        for row in previous.decisions["rules"]:
            receipt = receipts.get(receipt_key("rules", row.symbol))
            if not receipt:
                continue
            order = orders.get(receipt.order_id)
            reason = (
                order["reason"]
                if order and order["status"] in ("expired", "cancelled")
                else receipt.reason
            )
            if reason:
                lines.append(f"{row.symbol} 上次未成交 · {reason}")
    return lines


async def send_reminder(
    store: Store, study: Study, plan: Plan, state: State | None, at: datetime
) -> None:
    options = settings(store)
    if not options["enabled"] or (at.date(), at.time()) >= (plan.execution_date, time(9, 15)):
        return
    identity = _identity(store, state)
    if not identity or identity[1] != options["recipient_hash"]:
        return
    target, recipient_hash = identity
    identifier = str(
        uuid5(NAMESPACE_URL, f"tsp:watchlist:{study.id}:{plan.execution_date}:{recipient_hash}")
    )
    path = store.root / "deliveries" / f"{identifier}.json"
    if path.exists():
        receipt = loads(path.read_bytes())
    else:
        lines = _digest(store, study, plan)
        if not lines:
            return
        link = f"{options['origin']}/watchlist-actions?study={study.id}&day={plan.execution_date}"
        text = "\n".join(
            [f"{plan.execution_date} 自选模拟清单 · {plan.group_name}", *lines[:20], link]
        )
        receipt = {"first_attempt": at.isoformat(), "sent": False, "text": text}
        store._write(path, dumps(receipt))
    if receipt["sent"] or at - datetime.fromisoformat(receipt["first_attempt"]) >= timedelta(
        minutes=45
    ):
        return
    await state.assistant_channel_runtime.feishu_send(target, receipt["text"], dedup_key=identifier)
    store._write(path, dumps({**receipt, "sent": True}))
