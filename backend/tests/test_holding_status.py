"""A persisted intraday decision must never look live after the quote feed stops."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import lots
from app.market_time import CN_TZ
from app.services import trading_day
from app.services.quote_service import QuoteService


@pytest.fixture
def status(monkeypatch):
    now = datetime(2026, 12, 31, 10, tzinfo=CN_TZ)
    quote = QuoteService()
    quote._enabled = quote._running = True
    monkeypatch.setattr(quote, "realtime_mode", lambda: "full_market")
    monkeypatch.setattr(quote, "_holiday_gate", lambda: pytest.fail("status started a network probe"))
    monkeypatch.setattr(trading_day, "cached_verdict", lambda at: False if at.year == 2027 else None)
    row = dict(
        symbol="600001.SH", shares=200, sold=100, avg_sale=10.0, price=9.5, at=now.isoformat(),
        action="restore", suggested=100, reason="可考虑接回 100 股", vwap=9.43,
    )
    report = dict(day="2026-12-31", final=False, value=1900, gap=100, drawdown=50, risk_stage=0,
                  rows=[row], source="模拟", market="沪深样本", market_ok=True)
    watch = Mock()
    watch.status.return_value = dict(plan=dict(enabled=True), issue="", report=report, delivery=None)
    quote.holding_watch = watch
    app = FastAPI()
    app.include_router(lots.router)
    app.state.quote_service = quote
    client = TestClient(app)

    def read(at=now):
        monkeypatch.setattr(lots, "cn_now", lambda: at)
        response = client.get("/api/lots/watch")
        assert response.status_code == 200
        return response.json()

    return SimpleNamespace(quote=quote, read=read, report=report, row=row, now=now, watch=watch)


def test_status_does_not_refresh_quotes_or_replay_an_old_action(status):
    result = status.read(status.now.replace(minute=1))
    assert result["realtime"] is True
    assert result["feed"] == {"state": "live", "valid_for_ms": 60_000}
    assert result["report"]["rows"][0]["suggested"] == 100
    assert status.read(status.now.replace(minute=3))["report"] is None
    assert status.read(status.now.replace(minute=3))["feed"]["state"] == "stale"
    assert status.row["suggested"] == 100
    status.watch.offer.assert_not_called()


@pytest.mark.parametrize("key,value,state", [
    ("_enabled", False, "disabled"), ("_paused", True, "paused"), ("_running", False, "offline"),
])
def test_disconnected_feed_preserves_only_completed_reports(status, key, value, state):
    setattr(status.quote, key, value)
    assert status.read()["feed"]["state"] == state
    assert status.read()["report"] is None
    status.report.update(final=True)
    assert status.read()["report"]["final"] is True


def test_invalid_provider_and_unconfirmed_intervals_are_not_live(status, monkeypatch):
    monkeypatch.setattr(status.quote, "realtime_mode", lambda: "none")
    assert status.read()["feed"]["state"] == "offline"
    assert status.read()["report"] is None


def test_cutoff_lunch_holiday_and_cross_day_signals_expire(status):
    edge = status.now.replace(hour=14, minute=56, second=55)
    status.row["at"] = edge.isoformat()
    assert status.read(edge)["feed"]["valid_for_ms"] == 5000
    for t in (edge.replace(minute=57), status.now.replace(hour=12), status.now.replace(hour=9, minute=25),
              datetime(2027, 1, 1, 10, tzinfo=CN_TZ)):
        result = status.read(t)
        assert result["feed"]["state"] == "closed"
        assert result["report"] is None
    for stamp in ("not-a-timestamp", None, "2026-12-30T10:00:00+08:00", "2026-12-31T10:30:00+08:00"):
        status.row["at"] = stamp
        assert status.read()["report"] is None


def test_partial_feed_keeps_fresh_risk_but_blocks_restore_and_totals(status):
    status.report["rows"].extend([
        {**status.row, "symbol": "600002.SH", "at": "2026-12-31T09:57:00+08:00"},
        {**status.row, "symbol": "600003.SH", "action": "reduce", "reason": "风险"},
    ])
    result = status.read()
    assert result["feed"]["state"] == "partial"
    report = result["report"]
    assert [r["suggested"] for r in report["rows"]] == [0, 0, 100]
    assert [r["action"] for r in report["rows"]] == ["hold", "unavailable", "reduce"]
    assert report["rows"][1]["price"] is None
    assert report["value"] is report["drawdown"] is report["gap"] is report["risk_stage"] is None
    assert status.report["rows"][0]["suggested"] == 100


def test_staggered_quotes_expose_independent_expiry_without_mutating_the_saved_report(status):
    status.report["rows"].append({
        **status.row, "symbol": "600002.SH", "at": "2026-12-31T09:58:30+08:00",
        "support": 9.4, "watch_price": 9.44, "net_spread": 0.4,
    })
    result = status.read()
    assert result["feed"]["valid_for_ms"] == 30_000
    assert [row["valid_for_ms"] for row in result["report"]["rows"]] == [120_000, 30_000]
    partial = status.read(status.now.replace(second=30))
    assert partial["feed"]["state"] == "partial"
    assert [row["valid_for_ms"] for row in partial["report"]["rows"]] == [90_000, 0]
    expired = partial["report"]["rows"][1]
    assert expired["shares"] == 200 and expired["sold"] == 100 and expired["suggested"] == 0
    assert not {"support", "watch_price", "net_spread"}.intersection(expired)
    assert status.read(status.now.replace(minute=2))["report"] is None
    assert status.report["rows"][1]["net_spread"] == 0.4
    assert all("valid_for_ms" not in row for row in status.report["rows"])
