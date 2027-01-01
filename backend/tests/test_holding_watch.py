"""Behavior of the real holding watch, independent of paper orders and static lots."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from pydantic import ValidationError

from app.market_time import CN_TZ
from app.strategy.holding_watch import Bar, Leg, Plan, Quote, assess, levels, position

DAY = date(2026, 8, 3)
A = "600001.SH"
B = "000001.SZ"


def leg(symbol=A, **changes):
    row = dict(symbol=symbol, qty=1200, cost_price=12, step=300, style="close")
    return Leg(**{**row, **changes})


def trade(qty=500, price=10.50, side="sell", day=DAY - timedelta(days=5)):
    return dict(day=day, side=side, qty=qty, price=price)


def plan(*legs, **changes):
    base = dict(
        enabled=True,
        baseline_date=DAY - timedelta(days=4),
        baseline_value=12000,
        risk_budget=1200,
        cash=3000,
        positions=legs or [leg()],
    )
    return Plan(**{**base, **changes})


def history(last=10.0):
    return [
        Bar(DAY - timedelta(days=i), 10.4, 9.6, last if i == 1 else 10.0, 5000.0)
        for i in range(30, 0, -1)
    ]


def quote(price=10.0, minute=0, **changes):
    at = datetime(2026, 8, 3, 10, minute, tzinfo=CN_TZ)
    defaults = dict(
        at=at,
        price=price,
        low=min(price, 9.9),
        high=max(price, 10.2),
        vwap=10.0,
        prev_close=10.0,
        volume=5400.0,
    )
    return Quote(**{**defaults, **changes})


def check(p, q, state=None, *, final=False, market=True, hist=None):
    state = {} if state is None else state
    h = hist or {x.symbol: history() for x in p.positions}
    return assess(p, q, h, day=DAY, final=final, market_ok=market, state=state)


def test_confirmed_fills_change_remaining_shares_and_risk_without_double_counting():
    p = plan(leg(fills=[trade(), trade(200, 9.8, "buy", DAY)]), baseline_value=7000)
    held = position(p.positions[0], DAY)
    assert (held.shares, held.available, held.sold, held.avg_sale) == (900, 700, 300, 10.5)
    report = check(p, {A: quote()})
    assert report["value"] == 9000
    assert report["gap"] == 14400 - 5250 + 1960 - 9000
    assert report["drawdown"] == 0
    assert report["cash_left"] == 1036.08
    assert report["rows"][0]["sale_limit"] == 10.45
    assert p.positions[0].qty == 1200


@pytest.mark.parametrize(
    "fills",
    [
        [trade(1300)],
        [trade(-1)],
        [trade(price=float("nan"))],
        [trade(side="buy")],
        [trade(day=DAY), trade()],
        [trade(1200, day=DAY), trade(300, 9, "buy", DAY), trade(100, day=DAY)],
    ],
)
def test_only_confirmed_valid_trades(fills):
    with pytest.raises(ValidationError):
        leg(fills=fills)


def test_rejects_duplicate_symbol_and_unsupported_positions():
    with pytest.raises(ValidationError):
        plan(leg(), leg())
    with pytest.raises(ValidationError):
        leg("510300.SH")
    with pytest.raises(ValidationError):
        leg(step=150)


def test_break_warns_once_and_recovery_is_not_a_sale():
    p, state = plan(), {}
    assert check(p, {A: quote(9.6)}, state)["rows"][0]["action"] != "reduce"
    hit = check(p, {A: quote(9.55, 1)}, state)
    assert hit["rows"][0]["action"] == "warning"
    assert "盘中" in hit["events"][0]["message"]
    assert not check(p, {A: quote(9.54, 2)}, state)["events"]
    repair = check(p, {A: quote(9.65, 5, low=9.54)}, state)
    assert repair["rows"][0]["action"] == "recovered"
    assert repair["rows"][0]["suggested"] == 0
    assert not check(p, {A: quote(9.66, 6, low=9.54)}, state)["events"]
    close = check(p, {A: quote(9.54, 7)}, state, final=True)
    assert close["rows"][0]["suggested"] == 300
    assert close["rows"][0]["action"] == "reduce"
    assert not check(p, {A: quote(9.54, 7)}, state, final=True)["events"]


def test_swing_needs_a_real_failed_rebound_or_a_confirmed_close():
    p, state = plan(leg(style="swing")), {}
    assert check(p, {A: quote(9.55)}, state)["rows"][0]["action"] == "warning"
    assert check(p, {A: quote(9.52, 2)}, state)["rows"][0]["action"] == "warning"
    assert check(p, {A: quote(9.50, 4)}, state)["rows"][0]["action"] == "warning"
    check(p, {A: quote(9.59, 5)}, state)
    assert check(p, {A: quote(9.53, 6)}, state)["rows"][0]["action"] == "reduce"


@pytest.mark.parametrize("minutes", [(0, 1, 29), (0, 2, 4, 4), (0, 2, 4, 3)])
def test_intraday_reduction_does_not_bridge_outages_or_conflicting_timestamps(minutes):
    p, state = plan(leg(style="swing")), {}
    for m in minutes[:-2]:
        check(p, {A: quote(9.50, m)}, state)
    check(p, {A: quote(9.59, minutes[-2])}, state)
    after = check(p, {A: quote(9.51, minutes[-1])}, state)
    assert after["rows"][0]["action"] == "warning"
    assert not after["rows"][0]["suggested"]
    assert not after["events"]
    # A verified closing bar is still independent evidence.
    close = check(p, {A: quote(9.51, at=quote().at.replace(hour=15))}, state, final=True)
    assert [e["key"] for e in close["events"]] == ["reduce"]


def test_intraday_reduction_restarts_after_gap_and_ignores_identical_ticks():
    p, state = plan(leg(style="swing")), {}
    for minute, price in [(0, 9.55), (4, 9.50), (5, 9.59), (5, 9.59), (6, 9.53)]:
        result = check(p, {A: quote(price, minute)}, state)
        assert result["rows"][0]["action"] == "warning"
    confirmed = check(p, {A: quote(9.52, 7)}, state)
    assert [e["key"] for e in confirmed["events"]] == ["reduce"]
    assert not check(p, {A: quote(9.52, 7)}, state)["events"]


def test_swing_reentry_requires_reversal_spread_market_and_available_budget():
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=7000)
    q = quote(10.27, low=10.05, vwap=10.20)
    assert check(p, {A: q})["rows"][0]["suggested"] == 200
    assert check(p, {A: q})["rows"][0]["action"] == "restore"
    for bad in [
        quote(10.11, low=10.05),
        quote(10.49, low=10.05),
        quote(10.27, low=10.05, vwap=10.3),
        quote(10.27, low=10.05, vwap=None),
    ]:
        assert check(p, {A: bad})["rows"][0]["suggested"] == 0
    assert check(p, {A: q}, market=False)["rows"][0]["suggested"] == 0
    assert check(p, {A: q}, market=None)["rows"][0]["suggested"] == 0
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=7000, cash=800)
    assert check(p, {A: q})["rows"][0]["suggested"] == 0


def test_intraday_reversal_expires_at_close_but_a_separate_ma_signal_still_counts():
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=7000)
    quotes = {A: quote(10.27, low=10.05, vwap=10.20)}
    state = {}
    assert check(p, quotes, state)["rows"][0]["action"] == "restore"
    close = check(p, quotes, state, final=True)
    assert close["rows"][0]["suggested"] == 0
    assert "下一交易日重新确认" in close["rows"][0]["reason"]
    assert [e["key"] for e in close["events"]] == ["restore_expired"]
    assert not check(p, quotes, state, final=True)["events"]
    trend = check(p, quotes, final=True, hist={A: history(10.2)})["rows"][0]
    assert trend["action"] == "restore" and "连续两日" in trend["reason"]


def test_live_reentry_pauses_and_rearms_only_after_distinct_confirming_quotes():
    p, state = plan(leg(style="swing", fills=[trade()]), baseline_value=7000), {}

    def tick(minute, price=10.27):
        return check(p, {A: quote(price, minute, low=10.05, vwap=10.20)}, state)

    assert [x["key"] for x in tick(0)["events"]] == ["restore"]
    assert not tick(1, 10.18)["events"]
    assert not tick(1, 10.18)["events"]
    assert not tick(2)["events"]
    assert not tick(3, 10.18)["events"]
    stopped = tick(4, 10.17)
    assert [x["key"] for x in stopped["events"]] == ["restore_paused"]
    assert "分时均价" in stopped["events"][0]["message"]
    assert stopped["rows"][0]["suggested"] == 0
    assert not tick(5, 10.17)["events"]
    assert tick(6)["rows"][0]["suggested"] == 0
    assert not tick(7)["events"]
    assert [x["key"] for x in tick(8)["events"]] == ["restore"]
    assert tick(9)["rows"][0]["shares"] == 700


def test_price_bobbing_across_the_fee_limit_is_not_a_fresh_retest():
    p, state = plan(leg(style="swing", fills=[trade()]), baseline_value=7000), {}

    def tick(minute, price):
        return check(p, {A: quote(price, minute, low=10.05, vwap=10.20)}, state)

    assert tick(0, 10.27)["events"][0]["key"] == "restore"
    assert tick(1, 10.49)["events"][0]["key"] == "restore_paused"
    for m in range(2, 6):
        out = tick(m, 10.40)
        assert not out["events"] and out["rows"][0]["suggested"] == 0
    assert not tick(6, 10.18)["events"]
    assert not tick(7, 10.27)["events"]
    assert not tick(8, 10.49)["events"]
    assert not tick(9, 10.27)["events"]
    assert not tick(11, 10.27)["events"]


def test_reentry_does_not_infer_continuity_over_missing_quotes_or_lunch():
    p, state = plan(leg(style="swing", fills=[trade()]), baseline_value=7000), {}
    good = quote(10.27, low=10.05, vwap=10.20)
    bad = quote(10.18, 1, low=10.05, vwap=10.20)
    check(p, {A: good}, state)
    check(p, {A: bad}, state)
    check(p, {}, state)
    for hour, minute in [(10, 2), (11, 30), (13, 0)]:
        q = quote(10.18, low=10.05, vwap=10.20, at=bad.at.replace(hour=hour, minute=minute))
        assert not check(p, {A: q}, state)["events"]
    after = quote(10.18, low=10.05, vwap=10.20, at=bad.at.replace(hour=13, minute=1))
    assert [e["key"] for e in check(p, {A: after}, state)["events"]] == ["restore_paused"]


def test_live_reentry_stops_immediately_on_lost_spread_market_or_support():
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=7000)
    good = quote(10.27, low=10.05, vwap=10.20)
    for market, q, event in [
        (True, quote(10.49, 1, low=10.05), "restore_paused"),
        (False, good, "restore_paused"),
        (None, good, "restore_paused"),
        (True, quote(9.52, 1), "warning"),
    ]:
        state = {}
        check(p, {A: good}, state)
        out = check(p, {A: q}, state, market=market)
        assert [e["key"] for e in out["events"]] == [event]
        assert out["rows"][0]["suggested"] == 0
        assert not check(p, {A: q}, state, market=market)["events"]


def test_trend_uses_two_different_ma20_closes_and_reserves_cash_across_symbols():
    p = plan(
        leg(style="swing", fills=[trade()]),
        leg(B, style="swing", fills=[trade()]),
        baseline_value=14000,
        cash=3500,
    )
    qs = {A: quote(10.70), B: quote(10.70)}
    assert all(not x["suggested"] for x in check(p, qs, final=True)["rows"])
    h = {k: history(10.20) for k in (A, B)}
    assert all(not x["suggested"] for x in check(p, qs, hist=h)["rows"])
    r = check(p, qs, final=True, hist=h)
    assert [x["suggested"] for x in r["rows"]] == [300, 0]
    assert "趋势" in r["rows"][0]["reason"]
    assert r["rows"][0]["net_spread"] < 0


def test_no_sale_means_no_repurchase_and_missing_quotes_never_zero_the_portfolio():
    p = plan(leg(), leg(B), baseline_value=24000)
    r = check(p, {A: quote(10.25)}, final=True)
    assert r["value"] is r["gap"] is r["drawdown"] is None
    assert r["rows"][1]["action"] == "unavailable"
    assert r["rows"][0]["suggested"] == 0
    assert all("组合风险" not in e["message"] for e in r["events"])


def test_dynamic_support_excludes_signal_session_and_budget_alerts_are_staged():
    bars = history()
    bars[-11] = Bar(bars[-11].day, 10.4, 8.0, 10.0, 5000.0)
    assert levels(bars).support == 9.6
    p, state = plan(), {}
    for price, stage in [(9.50, 50), (9.20, 80), (9.0, 100)]:
        out = check(p, {A: quote(price)}, state)
        assert out["risk_stage"] == stage
        assert sum(e["symbol"] == "" for e in out["events"]) == 1
        assert not check(p, {A: quote(price)}, state)["events"]


def snapshot(now, symbol=A, price=9.54, *, stamp=None):
    return dict(
        symbol=symbol,
        date=now.date(),
        close=price,
        low=min(price, 9.53),
        high=max(price, 10.10),
        open=10.0,
        volume=5100.0,
        amount=5100.0 * 100 * 9.8,
        quote_ts=int((stamp or now).timestamp() * 1000),
    )


def test_live_time_freshness_auction_and_sector_gate():
    from app.services.holding_market import live_quotes

    now = datetime(2026, 8, 3, 10, tzinfo=CN_TZ)
    p = plan(leg(), leg(B), sector_etfs=["510300.SH"])
    extra = pl.DataFrame([dict(symbol=A, prev_close=10.0), dict(symbol=B, prev_close=10.0)])
    for t in [now - timedelta(minutes=3), now - timedelta(days=1), now + timedelta(seconds=20)]:
        df = pl.DataFrame([snapshot(now, stamp=t), snapshot(now, B)])
        prices, ok, _ = live_quotes(p, df, extra, pl.DataFrame(), now, False)
        assert ok is None and set(prices) == {B}
        assert prices[B].vwap == 9.8
    for clock in [
        now.replace(hour=9, minute=29),
        now.replace(hour=12),
        now.replace(hour=14, minute=57),
    ]:
        assert not live_quotes(
            p, pl.DataFrame([snapshot(clock)]), extra, pl.DataFrame(), clock, False
        )[0]
    close = now.replace(hour=15, minute=30, second=2)
    df = pl.DataFrame([snapshot(close, stamp=close - timedelta(seconds=5)), snapshot(close, B)])
    etf = pl.DataFrame([{**snapshot(close, "510300.SH"), "prev_close": 10.0}])
    prices, ok, _ = live_quotes(p, df, extra, etf, close, True)
    assert set(prices) == {B} and ok is False
    bad_units = pl.DataFrame([{**snapshot(now), "volume": 510000}])
    assert live_quotes(p, bad_units, extra, etf, now, False)[0][A].vwap is None


def test_market_breadth_ignores_old_rows_and_rejects_weak_market():
    from app.services.holding_market import live_quotes

    now = datetime(2026, 8, 3, 10, tzinfo=CN_TZ)
    rows = [{**snapshot(now, f"{600000 + i}.SH", 9.8), "prev_close": 10.0} for i in range(1000)]
    _, good, msg = live_quotes(plan(), pl.DataFrame(rows), None, pl.DataFrame(), now, False)
    assert good is False and "1000" in msg
    rows[-1]["quote_ts"] -= 130000
    assert live_quotes(plan(), pl.DataFrame(rows), None, pl.DataFrame(), now, False)[1] is None


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from app.services import holding_watch as service
    from app.services.holding_market import Window
    from app.strategy import lots

    lot = dict(id="lot_example", symbol=A, qty=1200, cost_price=12.0, target_pct=20.0)
    lots.save_one(tmp_path, lot)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        resolve_asset_type=lambda _: "stock",
        get_name_map=lambda _: {A: "测试股票"},
        get_etf_symbol_set=lambda: set(),
    )
    pushed, calls = [], []
    now = datetime(2026, 8, 3, 10, 0, tzinfo=CN_TZ)
    monkeypatch.setattr(service, "cn_now", lambda: now)
    monkeypatch.setattr(service, "_channel", lambda: ("local-test", "测试"))
    monkeypatch.setattr(service.preferences, "get_realtime_data_provider", lambda: "测试行情")
    monkeypatch.setattr(service.preferences, "data_source_stamp", lambda: ("test",))
    monkeypatch.setattr(
        service,
        "load_window",
        lambda *args, **kwargs: Window(
            DAY, {A: history()}, {A: quote(9.55, at=now.replace(hour=15))}, "测试日线"
        ),
    )
    monkeypatch.setattr(
        service.webhook_adapter,
        "send_wecom",
        lambda _, title, body: calls.append((title, body)) or True,
    )
    monkeypatch.setattr(service.alert_store, "append_many", lambda *_: None)
    monkeypatch.setattr(service._POOL, "submit", lambda fn: fn())

    def build():
        return service.HoldingWatch(repo, pushed.extend, lambda: None)

    return SimpleNamespace(
        watch=build(),
        build=build,
        now=now,
        calls=calls,
        pushed=pushed,
        service=service,
        repo=repo,
        lot=lot,
    )


def test_notifications_are_opt_in_persistent_and_private(workspace, monkeypatch):
    w, t = workspace.watch, workspace.now
    df = pl.DataFrame([snapshot(t)])
    w.offer(df, None, pl.DataFrame())
    assert not workspace.pushed
    p = plan(wecom=True)
    w.save(p, "")
    assert w.symbols() == {A}
    report = w.preview(p, t)
    assert report["rows"][0]["action"] == "reduce"
    assert not workspace.pushed and not workspace.calls and not w.state_path.exists()
    w.offer(df, None, pl.DataFrame())
    assert len(workspace.calls) == 1
    assert workspace.pushed[0]["type"] == "warning" and workspace.pushed[0]["source"] == "holding"
    assert w.status()["delivery"]["status"] == "accepted"
    text = workspace.calls[0][1]
    assert "盘中" in text and "9.54" in text and "测试行情" in text
    assert not any(str(v) in text for v in (p.baseline_value, p.cash, p.positions[0].qty))
    assert "local-test" not in w.path.read_text() + w.state_path.read_text()
    restarted = workspace.build()
    restarted.offer(df, None, pl.DataFrame())
    assert len(workspace.calls) == 1
    revised = plan(leg(fills=[trade(300, day=DAY)]), wecom=True)
    restarted.save(revised, restarted.status()["revision"])
    restarted.offer(df, None, pl.DataFrame())
    assert restarted.status()["report"]["rows"][0]["shares"] == 900
    assert all("减 300" not in evt["message"] for evt in workspace.pushed)


def test_reentry_notification_state_survives_restart_without_inventing_fills(workspace, monkeypatch):
    w = workspace.watch
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=7000, wecom=True)
    w.save(p, "")
    t = workspace.now
    monkeypatch.setattr(workspace.service, "cn_now", lambda: t)
    good = quote(10.27, low=10.05, vwap=10.20)
    monkeypatch.setattr(workspace.service, "live_quotes", lambda *a: ({A: good}, True, "测试市场"))
    w.offer()
    w.offer()
    assert [a["type"] for a in workspace.pushed] == ["restore"]
    for m in (1, 2, 3):
        t = workspace.now.replace(minute=m)
        good = quote(10.18, m, low=10.05, vwap=10.20)
        w = workspace.build()
        w.offer()
    assert [a["type"] for a in workspace.pushed] == ["restore", "restore_paused"]
    assert len(workspace.calls) == 2
    assert "暂停" in workspace.calls[-1][1] and "10.20" in workspace.calls[-1][1]
    assert w.status()["plan"] == p
    assert w.status()["report"]["rows"][0]["shares"] == 700


def test_restarted_watch_does_not_send_a_reduction_on_the_first_quote_after_an_outage(
    workspace, monkeypatch,
):
    p = plan(leg(style="swing"), baseline_value=11500, wecom=True)
    workspace.watch.save(p, "")

    def tick(minute, price):
        now = workspace.now.replace(minute=minute)
        monkeypatch.setattr(workspace.service, "cn_now", lambda: now)
        watch = workspace.build()
        watch.offer(pl.DataFrame([snapshot(now, price=price)]))
        assert not watch.status()["issue"]
        return watch.status()["report"]["rows"][0]

    tick(0, 9.50)
    tick(1, 9.59)
    assert tick(29, 9.51)["suggested"] == 0
    assert [e["type"] for e in workspace.pushed] == ["warning"]
    assert len(workspace.calls) == 1
    tick(31, 9.59)
    assert tick(32, 9.51)["action"] == "reduce"
    tick(32, 9.51)
    assert [e["type"] for e in workspace.pushed] == ["warning", "reduce"]
    assert len(workspace.calls) == 2


def test_stale_member_close_requires_daily_confirmation_and_no_duplicate(workspace, monkeypatch):
    w = workspace.watch
    w.save(plan(wecom=True), "")
    t = workspace.now.replace(hour=15, second=2)
    monkeypatch.setattr(workspace.service, "cn_now", lambda: t)
    auction = pl.DataFrame([snapshot(t, stamp=t - timedelta(seconds=5))])
    w.offer(auction, None, pl.DataFrame(), final=True)
    assert w.status()["report"]["value"] is None
    assert [e["type"] for e in workspace.pushed] == ["missing_close"]
    t = t.replace(minute=40)
    w.offer(settled=True)
    assert [e["type"] for e in workspace.pushed] == ["missing_close", "reduce"]
    assert w.status()["report"]["rows"][0]["suggested"] == 300
    workspace.build().offer(settled=True)
    assert len(workspace.calls) == 2


def test_unconfirmed_receipt_not_replayed_and_changed_group_is_blocked(workspace, monkeypatch):
    w = workspace.watch
    w.save(plan(wecom=True), "")
    calls = []
    monkeypatch.setattr(
        workspace.service.webhook_adapter, "send_wecom", lambda *a: calls.append(a) or False
    )
    t = workspace.now
    df = pl.DataFrame([snapshot(t)])
    w.offer(df, None, pl.DataFrame())
    other = workspace.build()
    other.offer(df, None, pl.DataFrame())
    assert len(calls) == 1 and other.status()["delivery"]["status"] == "unconfirmed"
    monkeypatch.setattr(workspace.service, "_channel", lambda: ("another-test", "测试"))
    other.offer(pl.DataFrame([snapshot(t, price=9.80)]), None, pl.DataFrame())
    assert len(calls) == 1 and other.status()["delivery"]["status"] == "blocked"


def test_invalidated_batches_prevent_sending_and_stale_writes(workspace, tmp_path):
    from app.strategy import lots

    w = workspace.watch
    w.save(plan(), "")
    with pytest.raises(workspace.service.WatchConflictError):
        w.save(plan(), "")
    lots.save_one(tmp_path, {**workspace.lot, "qty": 900})
    assert "批次已变化" in w.status()["issue"]
    w.offer(pl.DataFrame([snapshot(workspace.now)]), None, pl.DataFrame())
    assert not workspace.pushed
    assert not w.status()["report"]


@pytest.mark.parametrize("age", [0, 1, 6])
def test_unconfirmed_daily_row_is_checked_only_for_missing_symbol(workspace, monkeypatch, age):
    from app.services import holding_market as market

    at = workspace.now.replace(hour=16)
    days = tuple(DAY - timedelta(days=i) for i in range(29, -1, -1))
    stale_day = days[-age - 1]
    stale = datetime.combine(stale_day, at.replace(hour=15, minute=0, second=1).timetz())
    monkeypatch.setattr(market, "training_sessions", lambda *a: days)
    raw = []
    for d in days:
        for s in (A, B):
            r = snapshot(at, s)
            raw.append(
                dict(
                    symbol=s,
                    date=d,
                    raw_close=9.55,
                    raw_low=9.50,
                    raw_high=10.0,
                    raw_volume=r["volume"],
                    raw_amount=r["amount"],
                    raw_quote_ts=int(stale.timestamp() * 1000)
                    if d == stale_day and s == A
                    else None,
                )
            )
    workspace.repo.get_backtest_raw_daily = lambda *a, **kw: pl.DataFrame(raw)
    workspace.repo.get_backtest_corporate_actions = lambda *a: None
    monkeypatch.setattr(market.kline_sync, "daily_batch_available", lambda _: True)
    got = []

    def provider(symbols, caps, **kwargs):
        got.append((symbols, kwargs["start_time"].date(), kwargs["end_time"].date()))
        yield pl.DataFrame([{**snapshot(stale, price=9.59), "quote_ts": None}])

    monkeypatch.setattr(market.kline_sync, "iter_daily_frames", provider)
    monkeypatch.setattr(market.preferences, "get_daily_data_provider", lambda: "test")
    w = market.load_window(workspace.repo, object(), plan(leg(), leg(B)), at, completed=True)
    assert got == [([A], stale_day, stale_day)]
    assert w.closes[A].price == (9.59 if age == 0 else 9.55)
    assert w.closes[B].price == 9.55 and len(w.history[A]) == len(days) - 1
    assert w.history[A][-1].day < DAY
    if age:
        assert w.history[A][-age].day == stale_day and w.history[A][-age].close == 9.59


def test_verification_bounds_requests_and_rejects_duplicate_or_partial_bars(monkeypatch):
    from app.services import holding_market as market

    previous = DAY - timedelta(days=3)
    pending = {previous - timedelta(days=1): [A], previous: [B], DAY: [A, B]}
    requests = []

    def provider(symbols, caps, **kwargs):
        session = kwargs["start_time"].date()
        requests.append((session, symbols))
        stamp = kwargs["start_time"].replace(hour=16)
        if session == DAY:
            yield pl.DataFrame([snapshot(stamp, A), snapshot(stamp, B)])
            yield pl.DataFrame([snapshot(stamp, B)])
        else:
            yield pl.DataFrame([snapshot(stamp, B)])
            raise RuntimeError("incomplete daily response")

    monkeypatch.setattr(market.kline_sync, "daily_batch_available", lambda _: True)
    monkeypatch.setattr(market.kline_sync, "iter_daily_frames", provider)
    assert set(market._verify_bars(object(), pending)) == {(A, DAY)}
    assert requests == [(DAY, [A, B]), (previous, [B])]


def test_routes_preview_is_read_only_and_revision_prevents_lost_update(workspace):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.lots import router

    app = FastAPI()
    app.include_router(router)
    app.state.quote_service = SimpleNamespace(
        holding_watch=workspace.watch, status=lambda: {"enabled": True}
    )
    client = TestClient(app)
    body = plan().model_dump(mode="json")
    assert client.get("/api/lots/watch").json()["plan"] is None
    assert client.post("/api/lots/watch/preview", json=body).status_code == 200
    assert not workspace.watch.path.exists()
    update = {"plan": body, "revision": ""}
    saved = client.put("/api/lots/watch", json=update)
    assert saved.status_code == 200
    assert saved.json()["eligible"][0]["qty"] == 1200
    assert client.put("/api/lots/watch", json=update).status_code == 409
    assert not workspace.pushed


@pytest.mark.parametrize(
    "response,accepted",
    [
        ({"errcode": 0}, True),
        ({"errcode": False}, False),
        ({"errcode": 123}, False),
        ("not json", False),
    ],
)
def test_wecom_requires_real_ack_and_redacts_errors(response, accepted, monkeypatch, caplog):
    import httpx

    from app.services import webhook_adapter

    def post(*args, **kwargs):
        return (
            httpx.Response(200, json=response)
            if isinstance(response, dict)
            else httpx.Response(200, text=response)
        )

    monkeypatch.setattr(httpx, "post", post)
    assert webhook_adapter._post_wecom("private-key", {}) is accepted

    def broken(*args, **kwargs):
        raise OSError("private-key")

    monkeypatch.setattr(httpx, "post", broken)
    assert not webhook_adapter._post_wecom("private-key", {})
    assert "private-key" not in caplog.text


def test_annual_review_excludes_the_signal_day_and_resets_on_gaps(monkeypatch):
    from app.services import holding_market as market

    days = tuple(DAY - timedelta(days=i) for i in range(32, 0, -1))
    monkeypatch.setattr(market, "training_sessions", lambda *a: days)
    df = pl.DataFrame(
        [
            dict(
                symbol=A,
                date=day,
                low=(9.0 if i in (12, 23) else 9.6),
                close=(9.2 if i == 23 else 10.0),
            )
            for i, day in enumerate([*days, DAY])
            if i != 18
        ]
    )

    def read(symbols, start, end, columns):
        assert end == DAY - timedelta(days=1)
        return df

    out = market.annual_evidence(SimpleNamespace(get_daily_batch=read), [A], DAY, quote().at)
    assert out[A] == dict(days=31, expected=32, broken=1, recovered=1, drawdown=0.08)


def test_first_session_of_2027_uses_the_last_2026_close_offline(workspace, monkeypatch):
    from app.forecasting import calendar
    from app.services import holding_market

    before = datetime(2026, 12, 31, 16, tzinfo=CN_TZ)
    opening = datetime(2027, 1, 4, 9, 45, tzinfo=CN_TZ)
    venues = {"XSHE", "XSHG"}
    monkeypatch.setattr(calendar.custom, "is_custom_provider", lambda *_: False)
    assert calendar.next_session(before, venues) == (opening.date(), before.date())
    days = calendar.session_days(opening.date() - timedelta(days=95), before.date(), before, venues)
    quotes = pl.DataFrame([
        dict(symbol=symbol, date=day, raw_high=10.1, raw_low=9.8, raw_close=10.0,
             raw_volume=1000.0, raw_amount=1000000.0, raw_quote_ts=None)
        for symbol in (A, B)
        for day in days
    ])
    workspace.repo.get_backtest_raw_daily = lambda *a, **kw: quotes
    workspace.repo.get_backtest_corporate_actions = lambda *a: None
    holdings = plan(leg(), leg(B))
    with pytest.raises(ValueError, match="尚未确认开市"):
        holding_market.load_window(
            workspace.repo, None, holdings, opening - timedelta(days=3), completed=False
        )
    for t, completed, day in (
        (opening - timedelta(days=2), True, before.date()),
        (opening, False, opening.date()),
    ):
        window = holding_market.load_window(
            workspace.repo, None, holdings, t, completed=completed
        )
        assert window.day == day
        for symbol in (A, B):
            assert len(window.history[symbol]) >= 20
            if completed:
                assert window.closes[symbol].price == 10.0
            else:
                assert window.previous == before.date()
                assert window.history[symbol][-1].day == before.date()
                assert not window.closes


def test_tomorrow_levels_use_verified_close_without_looking_ahead():
    p = plan(leg(fills=[trade()], style="swing"), baseline_value=7000)
    current = check(p, {A: quote(9.2)}, final=True)["rows"][0]
    assert current["support"] == 9.60
    assert current["next_support"] == 9.20
    assert current["ma20_cross"] == 10.01
    assert current["next_ma20"] == 9.96


def test_disabled_plan_never_subscribes_and_targeted_feed_includes_enabled_watch(
    workspace, monkeypatch
):
    from app.services.quote_service import QuoteService

    repo = workspace.repo
    repo.get_index_symbol_set = lambda: set()
    repo.get_etf_instruments = lambda: pl.DataFrame()
    qs = QuoteService()
    qs.set_repo(repo)
    monkeypatch.setattr(qs._quote_demand, "symbols", lambda *a: set())
    w = qs.holding_watch
    w.save(plan(enabled=False), "")
    assert qs._wanted_quotes()["stock"] == set()
    w.save(plan(), w.status()["revision"])
    assert qs._wanted_quotes()["stock"] == {A}


def test_holding_and_paper_etf_demand_coexist_without_mutating_the_watchlist(workspace, monkeypatch):
    from app.services.quote_service import QuoteService
    from app.strategy import paper

    repo = workspace.repo
    repo.get_index_symbol_set = lambda: {"000300.SH"}
    repo.get_etf_instruments = lambda: pl.DataFrame({"symbol": ["510300.SH"]})
    repo.get_etf_symbol_set = lambda: {"510300.SH"}
    service = QuoteService()
    service.set_repo(repo)
    demand = {B, "000300.SH"}
    monkeypatch.setattr(service._quote_demand, "symbols", lambda *_: demand)
    monkeypatch.setattr(paper, "pending_etf_symbols", lambda *_: {"159919.SZ", "510300.SH"})
    watch = service.holding_watch
    watch.save(plan(sector_etfs=["510300.SH"]), "")
    assert service._wanted_quotes() == {
        "stock": {A, B}, "index": {"000300.SH"}, "etf": {"510300.SH", "159919.SZ"},
    }
    watch.save(plan(enabled=False), watch.status()["revision"])
    assert service._wanted_quotes()["stock"] == {B}
    assert demand == {B, "000300.SH"}


def test_no_evaluation_in_auction_lunch_or_weekend(workspace, monkeypatch):
    watch = workspace.watch
    watch.save(plan(), "")
    for t in (
        workspace.now.replace(hour=9, minute=25),
        workspace.now.replace(hour=12),
        workspace.now.replace(hour=14, minute=57),
        workspace.now + timedelta(days=5),
    ):
        monkeypatch.setattr(workspace.service, "cn_now", lambda t=t: t)
        watch.offer(pl.DataFrame([snapshot(t)]), None, pl.DataFrame())
    assert watch.status()["report"] is None and not workspace.calls and not workspace.pushed


def test_coalesced_quote_does_not_outlive_disable(workspace, monkeypatch):
    jobs = []
    monkeypatch.setattr(workspace.service._POOL, "submit", jobs.append)
    watch = workspace.watch
    watch.save(plan(wecom=True), "")
    for _ in range(4):
        watch.offer(pl.DataFrame([snapshot(workspace.now)]), None, pl.DataFrame())
    assert len(jobs) == 1
    watch.save(plan(enabled=False), watch.status()["revision"])
    jobs[0]()
    assert not workspace.calls and not workspace.pushed


def test_sub_cent_adjustment_is_not_a_new_tradable_low(monkeypatch):
    from app.services import holding_market as market

    dates = tuple(DAY - timedelta(days=i) for i in range(25, 0, -1))
    monkeypatch.setattr(market, "training_sessions", lambda *a: dates)
    bars = pl.DataFrame(
        [dict(symbol=A, date=d, low=9.55 if d == dates[-1] else 9.55358, close=9.65) for d in dates]
    )
    report = market.annual_evidence(
        SimpleNamespace(get_daily_batch=lambda *a: bars), [A], DAY, quote().at
    )
    assert report[A]["broken"] == 0


def test_intraday_repurchase_is_not_repeated_after_partial_fill():
    p = plan(
        leg(style="swing", fills=[trade(), trade(100, 10.15, "buy", DAY)]),
        baseline_value=7000,
        cash=7000,
    )
    result = check(p, {A: quote(10.27, low=10.05, vwap=10.20)})
    assert result["rows"][0]["sold"] == 400
    assert result["rows"][0]["suggested"] == 0


def test_rebound_does_not_span_lunch_or_stale_quotes():
    p, state = plan(leg(style="swing")), {}
    check(p, {A: quote(9.50)}, state)
    check(p, {A: quote(9.59, 5)}, state)
    q = quote(9.5, at=quote().at.replace(hour=13, minute=1))
    assert check(p, {A: q}, state)["rows"][0]["action"] == "warning"
    check(p, {}, state)
    q2 = quote(9.48, at=quote().at.replace(hour=13, minute=10))
    assert check(p, {A: q2}, state)["rows"][0]["action"] == "warning"


def test_wecom_digest_respects_utf8_limit(monkeypatch):
    from app.services import webhook_adapter

    sent = []
    monkeypatch.setattr(webhook_adapter, "_post_wecom", lambda url, body: sent.append(body) or True)
    assert webhook_adapter.send_wecom("a" * 32, "持仓分析", "示例股票测试提醒" * 250)
    body = sent[0]["text"]["content"]
    assert len(body.encode("utf-8")) <= 2048 and "已截断" in body


def test_close_only_reclaim_needs_an_actual_prior_reduction():
    p = plan(leg(fills=[trade()]), baseline_value=7000)
    quotes = {A: quote(10.3)}
    assert check(p, quotes)["rows"][0]["suggested"] == 0
    assert check(p, quotes, final=True)["rows"][0]["action"] == "restore"
    assert check(plan(), quotes, final=True)["rows"][0]["action"] == "hold"
    assert check(p, quotes, hist={A: history(10.1)}, final=True)["rows"][0]["action"] == "hold"


@pytest.mark.parametrize("wecom", [False, True])
def test_alert_history_failure_does_not_silence_live_delivery(workspace, monkeypatch, wecom):
    def unwritable(*_):
        raise OSError("history storage unavailable")

    monkeypatch.setattr(workspace.service.alert_store, "append_many", unwritable)
    workspace.watch.save(plan(wecom=wecom), "")
    frame = pl.DataFrame([snapshot(workspace.now)])
    workspace.watch.offer(frame, None, pl.DataFrame())
    workspace.build().offer(frame, None, pl.DataFrame())
    assert [event["type"] for event in workspace.pushed] == ["warning"]
    assert len(workspace.calls) == int(wecom)


def test_channel_failure_does_not_replay_an_event_after_restart(workspace, monkeypatch):
    def interrupted(*_):
        raise OSError("reply missing")

    monkeypatch.setattr(workspace.service.webhook_adapter, "send_wecom", interrupted)
    workspace.watch.save(plan(wecom=True), "")
    df = pl.DataFrame([snapshot(workspace.now)])
    workspace.watch.offer(df, None, pl.DataFrame())
    restarted = workspace.build()
    assert restarted.status()["delivery"]["status"] == "unconfirmed"
    restarted.offer(df, None, pl.DataFrame())
    assert len(workspace.pushed) == 1


def test_quote_worker_routes_real_holding_events_outside_rule_and_paper_streams(
    workspace, monkeypatch
):
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    qs.set_repo(workspace.repo)
    watch = qs.holding_watch
    watch.save(plan(wecom=True), "")
    before = workspace.now
    batch = (pl.DataFrame([snapshot(before)]), pl.DataFrame(), pl.DataFrame())
    subs, normal, system = [], [], []
    monkeypatch.setattr(qs, "_wanted_quotes", lambda: {"stock": {A}})
    monkeypatch.setattr(qs, "_fetch_full_market_quotes", lambda **kwargs: batch)
    monkeypatch.setattr(qs, "_flush_pending_to_disk", lambda **kwargs: True)
    monkeypatch.setattr(qs, "_evaluate_monitors", lambda *snap: normal.append(snap))
    monkeypatch.setattr(qs, "push_alerts", subs.extend)
    monkeypatch.setattr(qs, "_maybe_send_system_notifications", system.extend)
    qs._fetch_quotes()
    assert len(normal) == 1 and all(x is y for x, y in zip(normal[0], batch, strict=True))
    assert subs == system and len(subs) == 1
    assert subs[0]["type"] == "warning" and subs[0]["source"] == "holding"
    assert "rule_id" not in subs[0] and len(workspace.calls) == 1
    assert watch.status()["plan"].positions[0].fills == ()


def test_a_budget_breach_blocks_a_simultaneous_repurchase():
    p = plan(leg(style="swing", fills=[trade()]), baseline_value=8000, risk_budget=1000)
    out = check(p, {A: quote(10.27, low=10.05, vwap=10.20)})
    assert out["risk_stage"] == 80 and out["rows"][0]["suggested"] == 0
    assert out["rows"][0]["action"] == "hold"


def test_unknown_channel_and_suspended_quotes_do_not_create_a_trade(workspace, monkeypatch):
    monkeypatch.setattr(workspace.service, "_channel", lambda: ("", ""))
    with pytest.raises(ValueError, match="请先配置"):
        workspace.watch.save(plan(wecom=True), "")
    workspace.watch.save(plan(), "")
    df = pl.DataFrame([{**snapshot(workspace.now), "volume": 0}])
    workspace.watch.offer(df, None, pl.DataFrame())
    report = workspace.watch.status()["report"]
    assert report["rows"][0]["action"] == "unavailable" and report["value"] is None
    assert not workspace.calls


def _market_bars(*, weak=False, count=1000, auction=False):
    previous = DAY - timedelta(days=3)
    stale = int(datetime(2026, 8, 3, 14, 59, 57, tzinfo=CN_TZ).timestamp() * 1000)
    return pl.DataFrame(
        [
            dict(
                symbol=f"{600000 + i}.SH",
                date=d,
                raw_low=9.0,
                raw_high=11.0,
                raw_close=10.0 if d == previous else 9.7 if weak else 10.1,
                raw_quote_ts=stale if d == DAY and auction and i == 0 else None,
                raw_volume=500.0,
            )
            for d in (previous, DAY)
            for i in range(count)
        ],
        schema_overrides={"raw_quote_ts": pl.Int64},
    )


@pytest.mark.parametrize("conflict", [False, True])
def test_daily_confirmation_can_restore_after_missing_closing_breadth(workspace, monkeypatch, conflict):
    from app.services.holding_market import Window

    t = workspace.now.replace(hour=15, minute=30)
    monkeypatch.setattr(workspace.service, "cn_now", lambda: t)
    previous = DAY - timedelta(days=3)
    window = Window(DAY, {A: history()}, {A: quote(10.3, at=t)}, "核验日线", previous)
    monkeypatch.setattr(workspace.service, "load_window", lambda *a, **kw: window)
    workspace.repo.get_backtest_raw_daily = lambda *a, **kw: _market_bars()
    workspace.repo.get_backtest_corporate_actions = lambda *a: None
    w = workspace.watch
    p = plan(leg(fills=[trade()]), baseline_value=7000, wecom=True)
    w.save(p, "")
    rows, extra = [snapshot(t, price=10.3)], None
    if conflict:
        rows.extend(snapshot(t, f"{601000 + i}.SH", 10.0) for i in range(1000))
        extra = pl.DataFrame([dict(symbol=r["symbol"], prev_close=10.0) for r in rows] + [
            dict(symbol=A, prev_close=10.2),
        ])
    w.offer(pl.DataFrame(rows), extra, pl.DataFrame(), final=True)
    assert not any(x["type"] == "restore" for x in workspace.pushed)
    if conflict:
        assert w.status()["report"]["market_ok"] is True
        assert [x["type"] for x in workspace.pushed] == ["await_reference"]
    else:
        assert w.status()["report"]["market_ok"] is None
    t = t.replace(minute=40)
    restarted = workspace.build()
    restarted.offer(settled=True)
    assert restarted.status()["report"]["market_ok"] is True
    assert [x["type"] for x in workspace.pushed].count("restore") == 1
    assert "10 日线" in workspace.calls[-1][1]
    restarted.offer(settled=True)
    assert [x["type"] for x in workspace.pushed].count("restore") == 1
    before = len(workspace.calls)
    assert restarted.preview(p, t)["rows"][0]["action"] == "restore"
    assert len(workspace.calls) == before


@pytest.mark.parametrize(
    "weak,auction,expected", [(True, False, False), (False, True, None), (False, False, True)]
)
def test_daily_breadth_needs_two_verified_closes(workspace, weak, auction, expected):
    from app.services.holding_market import closing_market

    bars = _market_bars(weak=weak, auction=auction)

    def read(symbols, start, end, **kwargs):
        assert start == DAY - timedelta(days=3) and end == DAY
        assert not symbols and kwargs["include_trade_activity"]
        return bars

    workspace.repo.get_backtest_raw_daily = read
    workspace.repo.get_backtest_corporate_actions = lambda *args: None
    result, _ = closing_market(workspace.repo, plan(), DAY - timedelta(days=3), DAY)
    assert result is expected


def test_daily_breadth_rejects_unknown_sector_and_noncomparable_stocks(workspace):
    from app.services.holding_market import closing_market

    previous = DAY - timedelta(days=3)
    workspace.repo.get_backtest_raw_daily = lambda *a, **kw: _market_bars()
    workspace.repo.get_backtest_corporate_actions = lambda *a: pl.DataFrame({"symbol": [A]})
    assert closing_market(workspace.repo, plan(), previous, DAY)[0] is None
    workspace.repo.get_backtest_corporate_actions = lambda *a: None
    workspace.repo.get_etf_daily = lambda *a, **kw: pl.DataFrame()
    assert closing_market(workspace.repo, plan(sector_etfs=["510300.SH"]), previous, DAY)[0] is None
    assert closing_market(workspace.repo, plan(), None, DAY)[0] is None


def test_sector_cannot_replace_the_market_or_use_an_auction_quote(workspace):
    from app.services.holding_market import closing_market

    previous = DAY - timedelta(days=3)
    p = plan(sector_etfs=["510300.SH"])
    repo = workspace.repo
    repo.get_backtest_corporate_actions = lambda *args: None

    def etf(close, stamp=None):
        return pl.DataFrame(
            {
                "date": [previous, DAY],
                "close": [10.0, close],
                "volume": [500.0, 500.0],
                "quote_ts": [None, stamp],
            }
        )

    repo.get_backtest_raw_daily = lambda *a, **kw: _market_bars(count=600)
    repo.get_etf_daily = lambda *a, **kw: etf(10.20)
    assert closing_market(repo, p, previous, DAY)[0] is None
    repo.get_backtest_raw_daily = lambda *a, **kw: _market_bars()
    assert closing_market(repo, p, previous, DAY)[0] is True
    repo.get_etf_daily = lambda *a, **kw: etf(9.8)
    assert closing_market(repo, p, previous, DAY)[0] is False
    auction = int(datetime(2026, 8, 3, 14, 59, 57, tzinfo=CN_TZ).timestamp() * 1000)
    repo.get_etf_daily = lambda *a, **kw: etf(10.20, auction)
    assert closing_market(repo, p, previous, DAY)[0] is None


def test_missing_market_does_not_delay_a_confirmed_reduction(workspace, monkeypatch):
    at = workspace.now.replace(hour=15, minute=30)
    monkeypatch.setattr(workspace.service, "cn_now", lambda: at)
    w = workspace.watch
    w.save(plan(leg(fills=[trade()]), baseline_value=7000, wecom=True), "")
    w.offer(pl.DataFrame([snapshot(at, price=9.55)]), None, pl.DataFrame(), final=True)
    assert [x["type"] for x in workspace.pushed].count("reduce") == 1
    at = at.replace(minute=45)
    w.offer(settled=True)
    assert [x["type"] for x in workspace.pushed].count("reduce") == 1
    assert not any(x["type"] == "restore" for x in workspace.pushed)


@pytest.mark.parametrize("clock", ["14:59:57", "15:00:01", "15:29:59"])
def test_fresh_timestamp_on_an_auction_price_is_not_a_close(workspace, monkeypatch, clock):
    from app.services.holding_market import _final_bar, closing_market

    day_end = datetime.fromisoformat(f"{DAY}T15:30:00+08:00")
    stale = datetime.fromisoformat(f"{DAY}T{clock}+08:00")
    watch = workspace.watch
    watch.save(plan(wecom=True), "")
    monkeypatch.setattr(
        workspace.service, "cn_now", lambda: max(stale, day_end.replace(minute=0, second=1))
    )
    before = snapshot(stale, price=9.40)
    assert _final_bar(before) is None
    assert _final_bar({**before, "quote_ts": None}).price == 9.40
    assert _final_bar(snapshot(day_end, price=9.88)).price == 9.88
    watch.offer(pl.DataFrame([before]), None, pl.DataFrame(), final=True)
    assert watch.status()["report"]["value"] is None
    assert [r["type"] for r in workspace.pushed] == ["missing_close"]
    assert "9.40" not in workspace.calls[0][1]
    actual = _market_bars().with_columns(
        pl.when(pl.col("date") == DAY)
        .then(pl.lit(int(stale.timestamp() * 1000)))
        .otherwise(None)
        .alias("raw_quote_ts")
    )
    workspace.repo.get_backtest_raw_daily = lambda *a, **kw: actual
    workspace.repo.get_backtest_corporate_actions = lambda *a: None
    assert closing_market(workspace.repo, plan(), DAY - timedelta(days=3), DAY)[0] is None


def test_pipeline_failure_still_offers_a_narrow_holding_recheck(workspace, monkeypatch):
    from app.jobs import daily_pipeline

    def unavailable(*args, **kwargs):
        raise RuntimeError("daily provider unavailable")

    monkeypatch.setattr(daily_pipeline.instrument_sync, "sync_instruments", unavailable)
    at = workspace.now.replace(hour=16)
    monkeypatch.setattr(daily_pipeline, "cn_now", lambda: at)
    monkeypatch.setattr(workspace.service, "cn_now", lambda: at)
    monkeypatch.setattr(
        daily_pipeline,
        "_get_app_state",
        lambda: SimpleNamespace(
            quote_service=SimpleNamespace(holding_watch=workspace.watch), repo=workspace.repo
        ),
    )
    workspace.watch.save(plan(wecom=True), "")
    with pytest.raises(RuntimeError, match="daily provider unavailable"):
        daily_pipeline.run_now(workspace.repo, None)
    assert [e["type"] for e in workspace.pushed] == ["reduce"]
    with pytest.raises(RuntimeError, match="daily provider unavailable"):
        daily_pipeline.run_now(workspace.repo, None)
    assert len(workspace.calls) == 1
