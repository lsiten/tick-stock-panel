"""Use the workbench scheduler and the installed Feishu assistant connection."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from threading import Lock
from typing import Literal

import httpx
from apscheduler.triggers.cron import CronTrigger
from starlette.datastructures import State

from app.market_time import cn_now
from app.services import preferences
from app.tickflow.repository import KlineRepository

from .calendar import CalendarUnavailableError
from .models import DailyForecast, ForecastSettings, operation_advice
from .service import (
    CLOSE_CUTOFF,
    OPEN_CUTOFF,
    WRITE_LOCK,
    ForecastUnavailableError,
    create_forecast,
    preview_forecast,
    settle,
)
from .store import ForecastStore

logger = logging.getLogger(__name__)
FORECAST_JOB = "daily_stock_forecast"
SETTLE_JOB = "settle_stock_forecast"
_FORECAST_RUN = Lock()
LABELS = {"up": "上涨", "flat": "震荡", "down": "下跌"}


def record_status(store: ForecastStore, action: str, state: str, message: str) -> dict[str, str]:
    with WRITE_LOCK:
        path = store.root / "status.json"
        status = json.loads(path.read_text()) if path.exists() else {}
        value = {"at": cn_now().isoformat(), "state": state, "message": message}
        status[action] = value
        store.write("status.json", json.dumps(status, ensure_ascii=False))
        return value


def run_settlement(repo: KlineRepository) -> dict[str, str]:
    store = ForecastStore(repo.store.data_dir)
    result = settle(repo, store, cn_now())
    return record_status(store, "settle", "waiting" if result["pending"] else "completed",
                         f"新增对账 {result['settled']} 条，待日线 {result['pending']} 条")


FeishuState = Literal["ready", "unconfigured", "awaiting_chat", "ambiguous"]


class FeishuDelivery(StrEnum):
    SENT = "飞书已发送"
    PARTIAL = "飞书部分发送，仍有标的待补发"
    CUTOFF = "飞书未发送，预测当日 09:15 已截止"
    FAILED = "飞书发送失败"
    UNAVAILABLE = "飞书智能体不可用"
    UNCONFIGURED = "飞书智能体未连接"
    AMBIGUOUS = "飞书未能唯一确认接收会话"
    AWAITING_CHAT = "飞书智能体尚未收到私聊消息"


def _delivery_window_open(forecast: DailyForecast, at: datetime) -> bool:
    return at.date() == forecast.date and at.time() < OPEN_CUTOFF


def _delivery_run_state(delivery: FeishuDelivery) -> str:
    return "completed" if delivery == FeishuDelivery.SENT else "partial"


def _read_receipt(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("invalid forecast delivery receipt")
    for field in ("symbols", "pending"):
        values = data.get(field, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError("invalid forecast delivery receipt")
    if "sent_at" in data:
        if not isinstance(data["sent_at"], str):
            raise ValueError("invalid forecast acknowledgement")
        datetime.fromisoformat(data["sent_at"])
    elif not data.get("pending") and not data.get("symbols"):
        raise ValueError("unrecognized forecast delivery receipt")
    return data


def _legacy_sent(path: Path) -> bool:
    receipt = _read_receipt(path)
    if receipt and ("sent_at" not in receipt or receipt.get("pending")):
        raise ValueError("unconfirmed legacy delivery receipt")
    return bool(receipt)


def feishu_destination(store: ForecastStore, state: State | None) -> tuple[FeishuState, str | None]:
    adapter = getattr(state, "assistant_channel_runtime", None)
    if adapter is None or preferences.load().get("assistant_message_channel_status", {}).get("feishu") != "connected":
        return "unconfigured", None
    from app.custom.assistant.channels import _required_values

    app_id = _required_values("feishu").get("app_id")
    if not app_id:
        return "unconfigured", None
    fingerprint = hashlib.sha256(app_id.encode()).hexdigest()
    # A confirmed recipient survives a restart but never transfers to a replacement app.
    for binding in (store.root / "feishu-target.json", store.legacy.parent / ".forecast-feishu.json"):
        if not binding.exists():
            continue
        try:
            saved = json.loads(binding.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(saved, dict) and saved.get("app_fingerprint") == fingerprint:
            target = saved.get("chat")
            if isinstance(target, str) and target.startswith("oc_"):
                return "ready", target
    targets = adapter.feishu_private_chats(app_id)
    if len(targets) > 1:
        return "ambiguous", None
    return ("ready", targets[0]) if targets else ("awaiting_chat", None)


async def send_feishu(
    repo: KlineRepository, store: ForecastStore, forecast: DailyForecast, state: State | None,
) -> FeishuDelivery:
    try:
        return await _send_feishu(repo, store, forecast, state)
    except Exception as exc:  # noqa: BLE001 — an unreadable receipt must not trigger a blind retry
        logger.warning("forecast delivery failed: %s", type(exc).__name__)
        return FeishuDelivery.FAILED


async def _send_feishu(
    repo: KlineRepository, store: ForecastStore, forecast: DailyForecast, state: State | None,
) -> FeishuDelivery:
    receipt = f"{forecast.date}.feishu.json"
    receipt_path = store.root / receipt
    receipt_data = _read_receipt(receipt_path)
    if ("sent_at" in receipt_data and "symbols" not in receipt_data) or _legacy_sent(store.legacy / receipt):
        return FeishuDelivery.SENT
    sent = set(receipt_data.get("symbols", ()))
    unsent = forecast.stocks.keys() - sent
    if not unsent:
        return FeishuDelivery.SENT
    pending = unsent.intersection(receipt_data.get("pending", ())) or unsent
    supplement = unsent - pending
    delivery, target = feishu_destination(store, state)
    adapter = getattr(state, "assistant_channel_runtime", None)
    if target is None or adapter is None:
        if sent:
            return FeishuDelivery.PARTIAL
        return {
            "ready": FeishuDelivery.UNAVAILABLE,
            "unconfigured": FeishuDelivery.UNCONFIGURED,
            "ambiguous": FeishuDelivery.AMBIGUOUS,
            "awaiting_chat": FeishuDelivery.AWAITING_CHAT,
        }[delivery]
    from app.custom.assistant.channels import _required_values

    app_id = _required_values("feishu").get("app_id", "")
    # Preserve the batch identity on retry. On acknowledgement the receipt
    # advances to any newly archived symbols before attempting their delivery.
    store.write(receipt, json.dumps({"symbols": sorted(sent), "pending": sorted(pending)}))
    for batch in (pending, supplement) if supplement else (pending,):
        symbols = sorted(batch)
        key = hashlib.sha256(
            f"forecast:{app_id}:{target}:{forecast.date}:{','.join(symbols)}".encode()
        ).hexdigest()[:48]
        try:
            body = _delivery_message(repo, forecast, symbols)
            if not _delivery_window_open(forecast, cn_now()):
                return FeishuDelivery.PARTIAL if sent else FeishuDelivery.CUTOFF
            await adapter.feishu_send(target, body, dedup_key=key)
        except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
            logger.warning("forecast delivery failed: %s", type(exc).__name__)
            return FeishuDelivery.PARTIAL if sent else FeishuDelivery.FAILED
        sent.update(batch)
        left = forecast.stocks.keys() - sent
        with WRITE_LOCK:
            store.write(receipt, json.dumps({
                "sent_at": cn_now().isoformat(), "dedup_key": key, "symbols": sorted(sent),
                **({"pending": sorted(left)} if left else {}),
            }))
            store.write("feishu-target.json", json.dumps({
                "chat": target, "app_fingerprint": hashlib.sha256(app_id.encode()).hexdigest(),
            }))
    return FeishuDelivery.SENT


def _delivery_message(repo: KlineRepository, forecast: DailyForecast, symbols: list[str]) -> str:
    names = repo.get_name_map(symbols)
    lines = [f"{forecast.date} A 股盘前预测", f"行情截至 {forecast.data_through}"]
    for symbol, pred in forecast.stocks.items():
        if symbol not in symbols:
            continue
        probabilities = pred.forecasts[pred.model]
        detail = " / ".join(f"{label} {probabilities[key]:.0%}" for key, label in LABELS.items())
        lines.append(f"{names.get(symbol, symbol)} {symbol} · {detail}")
        advice = forecast.advice.get(symbol) or operation_advice(pred)
        lines.append(f"操作建议｜{advice.message()}")
        if evidence := forecast.research.get(symbol):
            lines.append(f"策略研究｜{evidence.label()}")
            if evidence.shadow:
                lines.append(evidence.shadow)
    lines.extend(f"{symbol} · 数据不足，先观望（{reason}）" for symbol, reason in forecast.skipped.items())
    lines.append("震荡区间为 ±0.5%，收盘后在面板对账。")
    return "\n".join(lines)


ForecastRunResult = dict[str, str | DailyForecast]


async def run_forecast(
    repo: KlineRepository, state: State | None, *, manual: bool = False,
) -> ForecastRunResult | None:
    store = ForecastStore(repo.store.data_dir)
    settings = store.settings()
    if not manual and not settings.enabled:
        return None
    if not _FORECAST_RUN.acquire(blocking=False):
        return {"at": cn_now().isoformat(), "state": "running", "message": "盘前预测正在运行，请稍后查看结果"}
    try:
        return await _execute_forecast(repo, state, store, settings, manual=manual)
    finally:
        _FORECAST_RUN.release()


async def _execute_forecast(
    repo: KlineRepository, state: State | None, store: ForecastStore, settings: ForecastSettings,
    *, manual: bool,
) -> ForecastRunResult:
    at = cn_now()
    existing = store.forecast(at.date())
    needs_generation = at.time() < OPEN_CUTOFF and (
        existing is None or bool(set(settings.symbols) - existing.stocks.keys())
    )
    if existing is not None and not needs_generation and not (manual and at.time() >= CLOSE_CUTOFF):
        if settings.notify_feishu and (at.time() < OPEN_CUTOFF or not manual):
            delivery = None
            try:
                receipt = store.root / f"{existing.date}.feishu.json"
                delivery_state = _read_receipt(receipt)
                if _legacy_sent(store.legacy / receipt.name):
                    delivery = FeishuDelivery.SENT
                elif not delivery_state or "pending" in delivery_state or (
                    "symbols" in delivery_state
                    and existing.stocks.keys() - set(delivery_state["symbols"])
                ):
                    if _delivery_window_open(existing, cn_now()):
                        delivery = await send_feishu(repo, store, existing, state)
                    else:
                        delivery = FeishuDelivery.CUTOFF
            except Exception as exc:  # noqa: BLE001 — delivery errors cannot discard a saved forecast
                logger.warning("forecast delivery failed: %s", type(exc).__name__)
                delivery = FeishuDelivery.FAILED
            if delivery is not None:
                return record_status(
                    store, "forecast", _delivery_run_state(delivery), f"已保留原预测 · {delivery}",
                )
        return {
            "at": existing.created_at.isoformat(), "state": "completed",
            "message": f"今日已有 {len(existing.stocks)} 条预测，已显示原结果",
        }
    try:
        if manual and at.time() >= OPEN_CUTOFF:
            return await _preview(repo, store, settings, at)
        forecast = await asyncio.to_thread(create_forecast, repo, store, settings, at)
        if forecast is None and manual:
            return await _preview(repo, store, settings, at)
    except (CalendarUnavailableError, ForecastUnavailableError) as exc:
        return {**record_status(store, "forecast", "waiting", str(exc))}
    except Exception as exc:
        logger.exception("stock forecast generation failed")
        return {**record_status(store, "forecast", "error", f"生成失败（{type(exc).__name__}）")}
    if forecast is None:
        return {**record_status(store, "forecast", "closed", "休市日，未生成预测")}
    message = f"已保存 {len(forecast.stocks)} 条预测"
    delivery = FeishuDelivery.SENT
    if forecast.skipped:
        message += f"，{len(forecast.skipped)} 只标的数据不足"
    if settings.notify_feishu:
        if _delivery_window_open(forecast, cn_now()):
            try:
                delivery = await send_feishu(repo, store, forecast, state)
            except Exception as exc:  # noqa: BLE001 — delivery errors cannot discard a saved forecast
                logger.warning("forecast delivery failed: %s", type(exc).__name__)
                delivery = FeishuDelivery.FAILED
        else:
            delivery = FeishuDelivery.CUTOFF
        message += f" · {delivery}"
    return record_status(store, "forecast", _delivery_run_state(delivery), message)


async def _preview(
    repo: KlineRepository, store: ForecastStore, settings: ForecastSettings, at: datetime,
) -> ForecastRunResult:
    preview = await asyncio.to_thread(preview_forecast, repo, store, settings, at)
    return {
        "at": preview.created_at.isoformat(), "state": "preview",
        "message": f"已生成 {preview.date} 的盘前预览，正式存档和飞书通知在交易日开盘前执行。",
        "preview": preview,
    }


def scheduled_settle(repo: KlineRepository) -> None:
    if not ForecastStore(repo.store.data_dir).settings().enabled:
        return
    try:
        run_settlement(repo)
    except Exception as exc:
        logger.exception("forecast settlement failed")
        record_status(ForecastStore(repo.store.data_dir), "settle", "error", f"对账失败（{type(exc).__name__}）")


def register_jobs(scheduler, repo: KlineRepository, app_state: Callable[[], State | None]) -> None:
    async def forecast() -> None:
        await run_forecast(repo, app_state())

    scheduler.add_job(
        forecast, CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone="Asia/Shanghai"),
        id=FORECAST_JOB, max_instances=1, misfire_grace_time=20 * 60, replace_existing=True,
    )
    scheduler.add_job(
        forecast, CronTrigger(day_of_week="mon-fri", hour=8, minute="50,55", timezone="Asia/Shanghai"),
        id="retry_stock_forecast_delivery", max_instances=1, replace_existing=True,
    )
    scheduler.add_job(
        forecast, CronTrigger(day_of_week="mon-fri", hour=9, minute="0,5,10,14", timezone="Asia/Shanghai"),
        id="retry_stock_forecast_delivery_open", max_instances=1, replace_existing=True,
    )
    scheduler.add_job(
        scheduled_settle, CronTrigger(day_of_week="mon-fri", hour=19, minute=10, timezone="Asia/Shanghai"),
        args=[repo], id=SETTLE_JOB, max_instances=1, misfire_grace_time=2 * 60 * 60, replace_existing=True,
    )
    scheduler.add_job(
        scheduled_settle, CronTrigger(day_of_week="mon-fri", hour=8, minute=35, timezone="Asia/Shanghai"),
        args=[repo], id="recover_stock_forecast_settlement", max_instances=1, replace_existing=True,
    )
