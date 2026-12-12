from datetime import date, datetime, timedelta
from json import loads
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_management
from app.custom.forecasts.routes import router
from app.forecasting import service
from app.forecasting.calendar import previous_session, session_days
from app.forecasting.models import Actual, DailyForecast, ForecastSettings, Prediction, predict
from app.forecasting.store import ForecastStore
from app.market_time import CN_TZ

DAY = date(2026, 11, 30)
PREVIOUS = date(2026, 11, 27)
SYMBOL = "600309.SH"
OTHER = "000001.SZ"


def clock(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=CN_TZ)


class DailyData:
    def __init__(self, root):
        self.store = SimpleNamespace(data_dir=root)
        self.requested_end = None
        self.rows = [
            {"symbol": SYMBOL, "date": PREVIOUS - timedelta(days=day), "close": 10 - day * 0.01}
            for day in range(70)
        ]

    def get_instruments(self):
        return pl.DataFrame({"symbol": [SYMBOL, OTHER]})

    def get_name_map(self, symbols):
        return dict.fromkeys(symbols, "样本股票")

    def get_daily_batch(self, symbols, start, end, columns):
        self.requested_end = end
        return pl.DataFrame(self.rows).filter(
            pl.col("symbol").is_in(symbols) & pl.col("date").is_between(start, end)
        ).select(columns)

    def latest_enriched_date(self, _asset_type):
        return max(row["date"] for row in self.rows)

    def get_backtest_raw_daily(self, symbols, start, end):
        return pl.DataFrame({
            "symbol": [SYMBOL], "date": [DAY], "raw_open": [20.2],
            "raw_high": [20.6], "raw_low": [20.1], "raw_close": [20.4],
        })


def test_forecast_seals_prior_day_and_keeps_unavailable_symbols(tmp_path, monkeypatch):
    repo = DailyData(tmp_path)
    store = ForecastStore(tmp_path)
    monkeypatch.setattr(service, "cn_now", lambda: clock(DAY, 8))
    settings = ForecastSettings(enabled=True, symbols=[SYMBOL, OTHER])
    repo.rows.append({"symbol": SYMBOL, "date": DAY, "close": 14.0})

    record = service.create_forecast(repo, store, settings, clock(DAY, 8))

    assert repo.requested_end == PREVIOUS
    assert record.data_through == PREVIOUS
    assert list(record.stocks) == [SYMBOL]
    assert OTHER in record.skipped
    assert sum(record.stocks[SYMBOL].forecasts["ma20"].values()) == pytest.approx(1)
    assert service.create_forecast(repo, store, settings, clock(DAY, 8)) == record
    assert store.forecast(DAY) == record
    with pytest.raises(service.ForecastUnavailableError, match="09:15"):
        service.create_forecast(repo, store, settings, clock(DAY, 10))


def test_late_premarket_data_adds_only_the_missing_symbol(tmp_path, monkeypatch):
    repo = DailyData(tmp_path)
    store = ForecastStore(tmp_path)
    settings = ForecastSettings(symbols=[SYMBOL, OTHER])
    monkeypatch.setattr(service, "cn_now", lambda: clock(DAY, 8))
    first = service.create_forecast(repo, store, settings, clock(DAY, 8))
    repo.rows += [dict(row, symbol=OTHER, close=row["close"] * 2) for row in repo.rows]
    later = clock(DAY, 9)
    monkeypatch.setattr(service, "cn_now", lambda: later)
    completed = service.create_forecast(repo, store, settings, later)
    assert completed.stocks[SYMBOL] == first.stocks[SYMBOL]
    assert completed.provenance[SYMBOL] == first.provenance[SYMBOL]
    assert completed.provenance[OTHER].created_at == later
    assert completed.provenance[OTHER].inputs_sha256 != completed.provenance[SYMBOL].inputs_sha256
    assert completed.skipped == {}


def test_forecast_training_skips_suspension_but_keeps_holiday_adjacency(tmp_path, monkeypatch):
    repo = DailyData(tmp_path)
    store = ForecastStore(tmp_path)
    at = clock(DAY, 8)
    monkeypatch.setattr(service, "cn_now", lambda: at)
    days = session_days(date(2026, 6, 1), PREVIOUS, at, {"XSHG"})[-70:]
    # A missing Tuesday creates a gap in the stock's bars. The session
    # after the National Day holiday supplies the only eligible upward move.
    gap = next(i for i, day in enumerate(days) if i >= 30 and day.weekday() == 1)
    reopening = next(i for i, day in enumerate(days) if i > gap + 1 and (day - days[i - 1]).days > 3)
    repo.rows = [
        {"symbol": SYMBOL, "date": day, "close": 10.0 * (1 + (i > gap) + (i >= reopening))}
        for i, day in enumerate(days) if i != gap
    ]
    forecast = service.create_forecast(repo, store, ForecastSettings(symbols=[SYMBOL]), at)

    assert forecast.stocks[SYMBOL].forecasts["base_rate"]["up"] == pytest.approx(3 / 73)


@pytest.mark.asyncio
async def test_premarket_retry_generates_without_a_delivery_record(monkeypatch):
    from app.forecasting import jobs

    callbacks = {}
    calls = []

    async def generate(repo, state):
        calls.append((repo, state))

    scheduler = SimpleNamespace(add_job=lambda fn, *_, **kw: callbacks.update({kw["id"]: fn}))
    repo = object()
    monkeypatch.setattr(jobs, "run_forecast", generate)
    jobs.register_jobs(scheduler, repo, lambda: None)
    await callbacks["retry_stock_forecast_delivery_open"]()
    assert calls == [(repo, None)]


def test_reconcile_uses_adjusted_return_raw_prices_and_never_mutates_forecast(tmp_path, monkeypatch):
    repo = DailyData(tmp_path)
    store = ForecastStore(tmp_path)
    monkeypatch.setattr(service, "cn_now", lambda: clock(DAY, 8))
    record = service.create_forecast(repo, store, ForecastSettings(symbols=[SYMBOL]), clock(DAY, 8))
    assert service.settle(repo, store, clock(DAY, 19)) == {"settled": 0, "pending": 1}
    repo.rows.append({"symbol": SYMBOL, "date": DAY, "close": 10.2})

    assert service.settle(repo, store, clock(DAY, 14)) == {"settled": 0, "pending": 0}
    assert service.settle(repo, store, clock(DAY, 19)) == {"settled": 1, "pending": 0}
    actual = store.actuals(DAY)[SYMBOL]
    assert (actual.direction, actual.close) == ("up", 20.4)
    assert actual.return_pct == pytest.approx(2.0)
    assert store.forecast(DAY) == record
    assert service.settle(repo, store, clock(DAY, 20)) == {"settled": 0, "pending": 0}


def test_closed_exchange_days_do_not_run():
    holiday = date(2026, 10, 1)
    assert previous_session(holiday, clock(holiday, 8), {"XSHE", "XSHG"}) is None
    assert previous_session(DAY, clock(DAY, 8), {"XSHE", "XSHG", "XBSE"}) == PREVIOUS


def test_model_switch_needs_twenty_settled_predictions():
    prediction = Prediction(
        direction="down", model="ma20", sample_size=60, evaluated_sessions=0, brier_scores={},
        forecasts={
            "ma20": {"up": 0.1, "flat": 0.2, "down": 0.7},
            "ma5": {"up": 0.8, "flat": 0.1, "down": 0.1},
            "base_rate": {"up": 0.4, "flat": 0.3, "down": 0.3},
        },
    )
    actual = Actual(direction="up", return_pct=2.0, open=10.0, high=10.2, low=10.0, close=10.2)
    data = [10 + index * 0.01 for index in range(70)]
    assert predict(data, [(prediction, actual)] * 19).model == "ma20"
    assert predict(data, [(prediction, actual)] * 20).model == "ma5"


def test_settings_api_accepts_other_a_shares_and_rejects_unknown_symbols(tmp_path, monkeypatch):
    app = FastAPI()
    app.state.repo = DailyData(tmp_path)
    app.include_router(router)
    app.dependency_overrides[require_management] = lambda: None
    monkeypatch.setattr("app.custom.forecasts.routes.watchlist.list_symbols", lambda: [{"symbol": SYMBOL}])

    with TestClient(app) as client:
        assert client.get("/api/forecasts").json()["watchlist"][0]["symbol"] == SYMBOL
        assert client.put("/api/forecasts/settings", json={
            "enabled": True, "symbols": [SYMBOL],
        }).status_code == 200
        assert client.put("/api/forecasts/settings", json={
            "enabled": True, "symbols": ["510300.SH"],
        }).status_code == 400
        assert client.get("/api/forecasts").json()["settings"]["symbols"] == [SYMBOL]


def test_feishu_delivery_requires_a_unique_private_chat_or_a_matching_binding(tmp_path, monkeypatch):
    from hashlib import sha256
    from json import dumps

    from app.forecasting.jobs import feishu_destination

    store = ForecastStore(tmp_path)
    chat_ids = []
    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(
        feishu_private_chats=lambda app_id: tuple(chat_ids),
    ))
    monkeypatch.setattr("app.forecasting.jobs.preferences.load", lambda: {
        "assistant_message_channel_status": {"feishu": "connected"},
    })
    monkeypatch.setattr("app.custom.assistant.channels._required_values", lambda _platform: {"app_id": "app_1"})
    assert feishu_destination(store, state) == ("awaiting_chat", None)
    chat_ids.extend(["oc_one", "oc_two"])
    assert feishu_destination(store, state) == ("ambiguous", None)
    store.write("feishu-target.json", dumps({
        "chat": "oc_one", "app_fingerprint": sha256(b"app_1").hexdigest(),
    }))
    assert feishu_destination(store, state) == ("ready", "oc_one")
    monkeypatch.setattr("app.custom.assistant.channels._required_values", lambda _platform: {"app_id": "app_2"})
    chat_ids.clear()
    assert feishu_destination(store, state) == ("awaiting_chat", None)


@pytest.mark.asyncio
async def test_feishu_sends_each_stocks_plan_and_gates_close_probabilities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.forecasting import jobs

    async def capture(_chat: str, text: str, *, dedup_key: str | None = None) -> None:
        if not keys:
            keys.append(dedup_key)
            raise OSError("delivery acknowledgement lost")
        keys.append(dedup_key)
        delivered.append(text)

    delivered: list[str] = []
    keys: list[str | None] = []
    monkeypatch.setattr(jobs, "feishu_destination", lambda _store, _state: ("ready", "oc_sample"))
    monkeypatch.setattr("app.custom.assistant.channels._required_values", lambda _platform: {"app_id": "test"})
    adapter = SimpleNamespace(feishu_send=capture)
    repo = DailyData(tmp_path)
    store = ForecastStore(tmp_path)
    first = Prediction(
        direction="up", model="ma20", sample_size=40, evaluated_sessions=0,
        brier_scores={}, forecasts={"ma20": {"up": 0.65, "flat": 0.2, "down": 0.15}},
    )
    second = first.model_copy(update={"forecasts": {"ma20": {"up": 0.42, "flat": 0.18, "down": 0.4}}})
    record = DailyForecast(date=DAY, created_at=clock(DAY, 8), data_through=PREVIOUS,
                           stocks={SYMBOL: first, OTHER: second})
    state = SimpleNamespace(assistant_channel_runtime=adapter)

    assert await jobs.send_feishu(repo, store, record, state) == "飞书发送失败"
    store.write(f"{DAY}.forecast.json", record.model_dump_json())
    store.save_settings(ForecastSettings(enabled=True, symbols=[SYMBOL, OTHER], notify_feishu=True))
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(DAY, 8))
    retried = await jobs.run_forecast(repo, state, manual=True)
    assert retried and retried["message"] == "已保留原预测 · 飞书已发送"
    await jobs.send_feishu(repo, store, record, state)

    assert len(delivered) == 1
    assert keys[0] and keys == [keys[0], keys[0]]
    first_stock, second_stock = delivered[0].split(f" {OTHER} · ")
    assert SYMBOL in first_stock and "回踩昨收" in first_stock and "试仓" in first_stock
    assert "概率接近" in second_stock and "暂缓加仓" in second_stock and "试仓" not in second_stock


@pytest.mark.asyncio
@pytest.mark.parametrize("supplement_fails", [False, True])
async def test_final_notification_retry_drains_old_batch_and_newly_archived_symbol(
    tmp_path, monkeypatch, supplement_fails,
):
    from app.forecasting import jobs

    first = Prediction(
        direction="up", model="ma20", sample_size=40, evaluated_sessions=0,
        brier_scores={}, forecasts={"ma20": {"up": 0.65, "flat": 0.2, "down": 0.15}},
    )
    existing = DailyForecast(
        date=DAY, created_at=clock(DAY, 8), data_through=PREVIOUS, stocks={SYMBOL: first},
    )
    receipts = []

    async def send(_chat: str, body: str, *, dedup_key: str) -> None:
        receipts.append((dedup_key, tuple(symbol for symbol in (SYMBOL, OTHER) if symbol in body)))
        if len(receipts) == 1 or (supplement_fails and len(receipts) == 3):
            raise OSError("delivery acknowledgement lost")

    repo, store = DailyData(tmp_path), ForecastStore(tmp_path)
    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=send))
    monkeypatch.setattr(jobs, "cn_now", lambda: clock(DAY, 9).replace(minute=14))
    monkeypatch.setattr(jobs, "feishu_destination", lambda _store, _state: ("ready", "oc_sample"))
    monkeypatch.setattr("app.custom.assistant.channels._required_values", lambda _platform: {"app_id": "test"})
    assert await jobs.send_feishu(repo, store, existing, state) == "飞书发送失败"
    updated = existing.model_copy(update={"stocks": {SYMBOL: first, OTHER: first}})
    store.write(f"{DAY}.forecast.json", updated.model_dump_json())
    store.save_settings(ForecastSettings(enabled=True, symbols=[SYMBOL, OTHER], notify_feishu=True))

    result = await jobs.run_forecast(repo, state)

    receipt = loads((store.root / f"{DAY}.feishu.json").read_bytes())
    assert [symbols for _, symbols in receipts] == [(SYMBOL,), (SYMBOL,), (OTHER,)]
    assert receipts[0][0] == receipts[1][0]
    if supplement_fails:
        assert result["state"] == "partial"
        assert receipt["symbols"] == [SYMBOL]
        assert receipt["pending"] == [OTHER]
        completed = await jobs.run_forecast(repo, state)
        assert completed["state"] == "completed"
        assert receipts[2] == receipts[3]
    else:
        assert result["state"] == "completed"
        assert receipt["symbols"] == sorted([SYMBOL, OTHER])
        assert "pending" not in receipt


def test_manual_trigger_works_when_schedule_is_off_and_does_not_resend(tmp_path, monkeypatch):
    app = FastAPI()
    app.state.repo = DailyData(tmp_path)
    app.include_router(router)
    app.dependency_overrides[require_management] = lambda: None
    store = ForecastStore(tmp_path)
    store.save_settings(ForecastSettings(enabled=False, symbols=[SYMBOL], notify_feishu=True))
    sent = []

    async def deliver(repo, state_store, forecast, state):
        sent.append(forecast.date)
        return "飞书已发送"

    monkeypatch.setattr("app.forecasting.jobs.send_feishu", deliver)
    monkeypatch.setattr("app.forecasting.jobs.cn_now", lambda: clock(DAY, 8))
    monkeypatch.setattr(service, "cn_now", lambda: clock(DAY, 8))

    with TestClient(app) as client:
        first = client.post("/api/forecasts/run")
        assert first.status_code == 200
        assert first.json()["state"] == "completed"
        assert first.json()["message"] == "已保存 1 条预测 · 飞书已发送"
        original = store.forecast(DAY)
        assert original is not None and SYMBOL in original.stocks

        monkeypatch.setattr("app.forecasting.jobs.cn_now", lambda: clock(DAY, 10))
        second = client.post("/api/forecasts/run")
        assert second.json()["message"] == "今日已有 1 条预测，已显示原结果"
        assert store.forecast(DAY) == original
        assert store.settings().enabled is False
        assert sent == [DAY]

        app.state.repo.rows.append({"symbol": SYMBOL, "date": DAY, "close": 10.1})
        monkeypatch.setattr("app.forecasting.jobs.cn_now", lambda: clock(DAY, 16))
        monkeypatch.setattr(service, "cn_now", lambda: clock(DAY, 16))
        preview = client.post("/api/forecasts/run").raise_for_status().json()
        assert preview["state"] == "preview"
        assert preview["preview"]["date"] == (DAY + timedelta(days=1)).isoformat()
        assert store.forecast(DAY) == original
        assert sent == [DAY]


def test_manual_trigger_after_cutoff_returns_reason_without_creating_record(tmp_path, monkeypatch):
    app = FastAPI()
    app.state.repo = DailyData(tmp_path)
    app.include_router(router)
    app.dependency_overrides[require_management] = lambda: None
    store = ForecastStore(tmp_path)
    store.save_settings(ForecastSettings(symbols=[SYMBOL]))
    monkeypatch.setattr("app.forecasting.jobs.cn_now", lambda: clock(DAY, 10))

    with TestClient(app) as client:
        response = client.post("/api/forecasts/run")
        assert response.status_code == 200
        assert response.json()["state"] == "waiting"
        assert "今日收盘" in response.json()["message"]
        assert store.forecast(DAY) is None


def test_manual_trigger_previews_next_session_on_closed_day_without_writing_or_sending(tmp_path, monkeypatch):
    app = FastAPI()
    repo = DailyData(tmp_path)
    app.state.repo = repo
    app.include_router(router)
    app.dependency_overrides[require_management] = lambda: None
    store = ForecastStore(tmp_path)
    store.save_settings(ForecastSettings(symbols=[SYMBOL], notify_feishu=True))
    sunday = date(2026, 11, 29)
    monkeypatch.setattr("app.forecasting.jobs.cn_now", lambda: clock(sunday, 22))
    monkeypatch.setattr(service, "cn_now", lambda: clock(sunday, 22))

    async def reject_delivery(*_args):
        pytest.fail("A preview must not send a Feishu message")

    monkeypatch.setattr("app.forecasting.jobs.send_feishu", reject_delivery)
    with TestClient(app) as client:
        response = client.post("/api/forecasts/run")
        assert response.status_code == 200
        result = response.json()
        assert result["state"] == "preview"
        assert result["preview"]["date"] == DAY.isoformat()
        assert result["preview"]["data_through"] == PREVIOUS.isoformat()
        assert set(result["preview"]["stocks"]) == {SYMBOL}
        assert repo.requested_end == PREVIOUS
        assert store.forecast(DAY) is None
        assert store.forecast(sunday) is None
