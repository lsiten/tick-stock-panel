import json
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.forecasting import jobs
from app.forecasting.models import DailyForecast, ForecastSettings, Prediction
from app.forecasting.store import ForecastStore
from app.market_time import CN_TZ

DAY = date(2026, 11, 30)
PREVIOUS = date(2026, 11, 27)
SYMBOL = "600309.SH"
OTHER = "000001.SZ"


def clock(day: date = DAY, hour: int = 8, minute: int = 45) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=CN_TZ)


def sample_forecast(*, two_symbols: bool = False) -> DailyForecast:
    prediction = Prediction(
        direction="up", model="ma20", sample_size=40, evaluated_sessions=0,
        brier_scores={}, forecasts={"ma20": {"up": 0.65, "flat": 0.2, "down": 0.15}},
    )
    stocks = {SYMBOL: prediction}
    if two_symbols:
        stocks[OTHER] = prediction
    return DailyForecast(date=DAY, created_at=clock(), data_through=PREVIOUS, stocks=stocks)


def sample_repo(root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        store=SimpleNamespace(data_dir=root),
        get_name_map=lambda symbols: dict.fromkeys(symbols, "合成样本"),
    )


def save_forecast(store: ForecastStore, forecast: DailyForecast) -> None:
    store.write(f"{forecast.date}.forecast.json", forecast.model_dump_json())
    store.save_settings(ForecastSettings(
        enabled=True, symbols=list(forecast.stocks), notify_feishu=True,
    ))


def ready_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "feishu_destination", lambda _store, _state: ("ready", "oc_sample"))
    monkeypatch.setattr(
        "app.custom.assistant.channels._required_values", lambda _platform: {"app_id": "synthetic"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivery", "expected_state"),
    [
        (jobs.FeishuDelivery.SENT, "completed"),
        (jobs.FeishuDelivery.PARTIAL, "partial"),
        (jobs.FeishuDelivery.FAILED, "partial"),
        (jobs.FeishuDelivery.UNAVAILABLE, "partial"),
        (jobs.FeishuDelivery.UNCONFIGURED, "partial"),
        (jobs.FeishuDelivery.AMBIGUOUS, "partial"),
        (jobs.FeishuDelivery.AWAITING_CHAT, "partial"),
    ],
)
async def test_initial_delivery_must_be_confirmed_before_completed(
    tmp_path, monkeypatch, delivery, expected_state,
):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    store.save_settings(ForecastSettings(enabled=True, symbols=[SYMBOL], notify_feishu=True))
    monkeypatch.setattr(jobs, "cn_now", lambda: clock())

    def generate(_repo, _store, _settings, _at):
        store.write(f"{DAY}.forecast.json", forecast.model_dump_json())
        return forecast

    async def deliver(*_args):
        return delivery

    monkeypatch.setattr(jobs, "create_forecast", generate)
    monkeypatch.setattr(jobs, "send_feishu", deliver)

    result = await jobs.run_forecast(repo, None)

    assert result is not None
    assert result["state"] == expected_state
    assert result["message"] == f"已保存 1 条预测 · {delivery}"
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination", "target", "expected"),
    [
        ("unconfigured", None, jobs.FeishuDelivery.UNCONFIGURED),
        ("ambiguous", None, jobs.FeishuDelivery.AMBIGUOUS),
        ("awaiting_chat", None, jobs.FeishuDelivery.AWAITING_CHAT),
        ("ready", None, jobs.FeishuDelivery.UNAVAILABLE),
    ],
)
async def test_archived_delivery_configuration_failures_are_not_completed(
    tmp_path, monkeypatch, destination, target, expected,
):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=50))
    monkeypatch.setattr(jobs, "feishu_destination", lambda *_args: (destination, target))
    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace())

    result = await jobs.run_forecast(repo, state)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == f"已保留原预测 · {expected}"
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
async def test_archived_delivery_exception_is_contained_and_sanitized(tmp_path, monkeypatch, caplog):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=50))

    async def fail(*_args):
        raise RuntimeError("synthetic credential must not escape")

    monkeypatch.setattr(jobs, "send_feishu", fail)

    result = await jobs.run_forecast(repo, None)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == "已保留原预测 · 飞书发送失败"
    assert "synthetic credential" not in result["message"]
    assert "synthetic credential" not in caplog.text
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", [
    b"{broken", b"[]", b'{"symbols": "600309.SH"}', b"{}", b'{"unknown": true}',
    b'{"sent_at": null}', b'{"sent_at": "malformed"}', b'{"symbols": [], "pending": []}',
])
async def test_damaged_receipt_is_not_retried_or_overwritten(tmp_path, monkeypatch, contents):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    receipt = store.root / f"{DAY}.feishu.json"
    store.write(receipt.name, contents.decode())
    ready_destination(monkeypatch)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=55))
    calls = []

    async def reject_send(*_args, **_kwargs):
        calls.append(_args)
        pytest.fail("a damaged receipt must not cause a blind retry")

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=reject_send))

    assert await jobs.send_feishu(repo, store, forecast, state) == jobs.FeishuDelivery.FAILED
    result = await jobs.run_forecast(repo, state)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == "已保留原预测 · 飞书发送失败"
    assert receipt.read_bytes() == contents
    assert calls == []
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
async def test_receipt_read_error_does_not_escape_or_leak_details(tmp_path, monkeypatch, caplog):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    receipt = store.root / f"{DAY}.feishu.json"
    store.write(receipt.name, "{}")
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=55))
    original_read = Path.read_bytes

    def fail_receipt_read(path):
        if path == receipt:
            raise OSError("synthetic receipt path must not escape")
        return original_read(path)

    monkeypatch.setattr(Path, "read_bytes", fail_receipt_read)

    result = await jobs.run_forecast(repo, None)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == "已保留原预测 · 飞书发送失败"
    assert "synthetic receipt path" not in caplog.text
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
@pytest.mark.parametrize("crossed_to", [clock(hour=9, minute=15), clock(DAY + timedelta(days=1), hour=8)])
async def test_initial_send_stops_when_generation_crosses_delivery_window(
    tmp_path, monkeypatch, crossed_to,
):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    store.save_settings(ForecastSettings(enabled=True, symbols=[SYMBOL], notify_feishu=True))
    now = clock(hour=9, minute=14)
    monkeypatch.setattr(jobs, "cn_now", lambda: now)
    ready_destination(monkeypatch)
    calls = []

    def generate(_repo, _store, _settings, _at):
        nonlocal now
        store.write(f"{DAY}.forecast.json", forecast.model_dump_json())
        now = crossed_to
        return forecast

    async def reject_send(*_args, **_kwargs):
        calls.append(_args)
        pytest.fail("a forecast outside its delivery window must not be sent")

    monkeypatch.setattr(jobs, "create_forecast", generate)
    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=reject_send))

    result = await jobs.run_forecast(repo, state)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == "已保存 1 条预测 · 飞书未发送，预测当日 09:15 已截止"
    assert calls == []
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
@pytest.mark.parametrize("crossed_to", [clock(hour=9, minute=15), clock(DAY + timedelta(days=1))])
async def test_first_batch_rechecks_deadline_after_rendering_message(tmp_path, monkeypatch, crossed_to):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    now = clock(hour=9, minute=14)
    monkeypatch.setattr(jobs, "cn_now", lambda: now)
    ready_destination(monkeypatch)

    def render(*_):
        nonlocal now
        now = crossed_to
        return "合成通知"

    async def reject_send(*_args, **_kwargs):
        pytest.fail("must recheck the time after composing, before sending the first batch")

    monkeypatch.setattr(jobs, "_delivery_message", render)
    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=reject_send))
    result = await jobs.run_forecast(repo, state)
    assert result["state"] == "partial"
    assert str(jobs.FeishuDelivery.CUTOFF) in result["message"]
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
async def test_archived_retry_at_cutoff_does_not_send_or_report_completed(tmp_path, monkeypatch):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(hour=9, minute=15))
    ready_destination(monkeypatch)
    calls = []

    async def reject_send(*_args, **_kwargs):
        calls.append(_args)
        pytest.fail("an archived forecast must not be sent at 09:15")

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=reject_send))

    result = await jobs.run_forecast(repo, state)

    assert result is not None
    assert result["state"] == "partial"
    assert result["message"] == "已保留原预测 · 飞书未发送，预测当日 09:15 已截止"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("crossed_to", [clock(hour=9, minute=15), clock(DAY + timedelta(days=1), hour=8)])
async def test_acknowledgement_crossing_window_blocks_supplement(tmp_path, monkeypatch, crossed_to):
    repo, store = sample_repo(tmp_path), ForecastStore(tmp_path)
    forecast = sample_forecast(two_symbols=True)
    store.write(f"{DAY}.feishu.json", json.dumps({"symbols": [], "pending": [SYMBOL]}))
    now = clock(hour=9, minute=14)
    monkeypatch.setattr(jobs, "cn_now", lambda: now)
    ready_destination(monkeypatch)
    calls = []

    async def send(_chat, _body, *, dedup_key):
        nonlocal now
        calls.append(dedup_key)
        now = crossed_to

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=send))

    delivery = await jobs.send_feishu(repo, store, forecast, state)

    assert delivery == jobs.FeishuDelivery.PARTIAL
    assert len(calls) == 1
    receipt = json.loads((store.root / f"{DAY}.feishu.json").read_bytes())
    assert receipt["symbols"] == [SYMBOL]
    assert receipt["pending"] == [OTHER]


@pytest.mark.asyncio
async def test_retry_preserves_dedup_key_and_successful_batch_is_not_resent(tmp_path, monkeypatch):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=55))
    ready_destination(monkeypatch)
    keys = []

    async def send(_chat, _body, *, dedup_key):
        keys.append(dedup_key)
        if len(keys) == 1:
            raise OSError("synthetic lost acknowledgement")

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=send))

    failed = await jobs.run_forecast(repo, state)
    completed = await jobs.run_forecast(repo, state)
    duplicate = await jobs.run_forecast(repo, state)

    assert failed is not None and failed["state"] == "partial"
    assert completed is not None and completed["state"] == "completed"
    assert duplicate is not None and duplicate["state"] == "completed"
    assert len(keys) == 2
    assert keys[0] == keys[1]
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
async def test_disabled_notifications_keep_saved_forecast_flow_unchanged(tmp_path, monkeypatch):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    store.save_settings(ForecastSettings(enabled=True, symbols=[SYMBOL], notify_feishu=False))
    monkeypatch.setattr(jobs, "cn_now", lambda: clock())

    def generate(*_args):
        store.write(f"{DAY}.forecast.json", forecast.model_dump_json())
        return forecast

    async def reject_delivery(*_args):
        pytest.fail("disabled notifications must not call delivery")

    monkeypatch.setattr(jobs, "create_forecast", generate)
    monkeypatch.setattr(jobs, "send_feishu", reject_delivery)

    result = await jobs.run_forecast(repo, None)

    assert result is not None
    assert result["state"] == "completed"
    assert result["message"] == "已保存 1 条预测"
    assert store.forecast(DAY) == forecast


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", ["{}", '{"pending": ["600309.SH"]}', "{"])
async def test_ambiguous_legacy_receipt_is_not_success_or_a_reason_to_resend(
    tmp_path, monkeypatch, contents,
):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    store.legacy.mkdir(parents=True)
    path = store.legacy / f"{DAY}.feishu.json"
    path.write_text(contents)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock())

    async def reject_send(*_args, **_kwargs):
        pytest.fail("never retry an unknown legacy receipt")

    monkeypatch.setattr(jobs, "send_feishu", reject_send)
    result = await jobs.run_forecast(repo, None)
    assert result["state"] == "partial"
    assert path.read_text() == contents
    assert not (store.root / path.name).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["native", "legacy"])
async def test_legacy_success_receipts_are_accepted_without_resending(tmp_path, monkeypatch, location):
    repo, store, forecast = sample_repo(tmp_path), ForecastStore(tmp_path), sample_forecast()
    save_forecast(store, forecast)
    receipt_name = f"{DAY}.feishu.json"
    legacy_receipt = json.dumps({"sent_at": clock().isoformat()})
    if location == "native":
        store.write(receipt_name, legacy_receipt)
    else:
        store.legacy.mkdir(parents=True, exist_ok=True)
        (store.legacy / receipt_name).write_text(legacy_receipt)
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(minute=55))
    ready_destination(monkeypatch)

    async def reject_send(*_args, **_kwargs):
        pytest.fail("a legacy successful receipt must not cause a resend")

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=reject_send))

    assert await jobs.send_feishu(repo, store, forecast, state) == jobs.FeishuDelivery.SENT
    result = await jobs.run_forecast(repo, state)

    assert result is not None
    assert result["state"] == "completed"
    assert store.forecast(DAY) == forecast
