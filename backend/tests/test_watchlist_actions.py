from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_management
from app.config import settings
from app.custom.watchlist_actions import execution, routes, service
from app.custom.watchlist_actions.decisions import Account, Market, Quote, prioritize
from app.custom.watchlist_actions.market import StudyUnavailableError, planning_dates
from app.custom.watchlist_actions.models import Decision
from app.market_time import CN_TZ
from app.services import watchlist
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SIGNAL = date(2026, 11, 27)
SESSION = date(2026, 11, 30)
FOLLOWING = date(2026, 12, 1)
RISING = "600309.SH"
FALLING = "000001.SZ"


@pytest.mark.parametrize("day", [1, 2, 3])
def test_holiday_preview_uses_the_next_real_open_even_during_weekday_market_hours(day):
    at = datetime(2027, 1, day, 10, tzinfo=CN_TZ)
    assert planning_dates(at, (RISING, FALLING)) == (date(2026, 12, 31), date(2027, 1, 4))


def test_actual_opening_cutoff_still_applies_after_the_holiday():
    at = datetime(2027, 1, 4, 9, 14, tzinfo=CN_TZ)
    assert planning_dates(at, (RISING, FALLING)) == (date(2026, 12, 31), at.date())
    with pytest.raises(StudyUnavailableError, match="等待今日收盘"):
        planning_dates(at.replace(minute=15), (RISING, FALLING))
    assert planning_dates(at.replace(hour=15, minute=35), (RISING, FALLING)) == (
        at.date(), date(2027, 1, 5),
    )


def bars(symbol: str, stop: date, direction: float) -> pl.DataFrame:
    rows = []
    for offset in range(100, -1, -1):
        day = stop - timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        close = 10 - direction * 0.03 * offset
        rows.append(
            {
                "symbol": symbol,
                "date": day,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 10000.0,
                "amount": close * 10000,
            }
        )
    return pl.DataFrame(rows)


class StudyRepository(KlineRepository):
    def __init__(self, data_dir: Path) -> None:
        super().__init__(DataStore(data_dir))
        self.panel = pl.concat([bars(RISING, SIGNAL, 1), bars(FALLING, SIGNAL, -1)])

    def get_instruments(self) -> pl.DataFrame:
        return pl.DataFrame({"symbol": [RISING, FALLING], "name": ["上行样本", "下行样本"]})

    def get_daily_batch(self, symbols, start, end, columns=None) -> pl.DataFrame:
        return self.panel.filter(
            pl.col("symbol").is_in(symbols) & pl.col("date").is_between(start, end)
        ).select(columns or self.panel.columns)

    def latest_enriched_date(self, asset_type: str = "stock") -> date:
        return self.panel["date"].max()


def freeze(monkeypatch: pytest.MonkeyPatch, day: date, hour: int, minute: int = 0) -> None:
    at = datetime.combine(day, time(hour, minute), tzinfo=CN_TZ)
    for module in (execution, paper, routes, service):
        monkeypatch.setattr(module, "cn_now", lambda: at)


def next_bars() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [RISING, FALLING],
            "date": [SESSION, SESSION],
            "open": [10.6, 10.0],
            "high": [10.6, 10.0],
            "low": [10.1, 10.0],
            "close": [10.1, 10.0],
            "volume": [10000.0, 10000.0],
            "amount": [101000.0, 100000.0],
        }
    )


@pytest.mark.parametrize(
    ("capital", "rate", "qty"),
    [(10_050, 0.0025, 100), (10_100, 0.01, 100), (10_049, 0.0025, 0)],
)
def test_candidate_quantity_respects_actual_commission_at_one_lot_boundary(capital, rate, qty):
    config = service.Config(
        group_id="test", capital=capital, exposure_pct=0.5, max_gap_pct=0, commission_pct=rate
    )
    market = Market((RISING,), (RISING,), {RISING: Quote(10.0, 0.05, None)}, "test")
    account = Account(capital, capital, {}, {}, set())

    (decision,) = prioritize("rules", market, account, config)
    assert decision.qty == qty
    assert decision.action == ("buy" if qty else "wait")


def test_study_freezes_group_and_reports_real_simulated_fills(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    _, group = watchlist.create_group("实验组")
    watchlist.add_batch([RISING, FALLING, "510300.SH"], group_id=group["id"])
    app = FastAPI()
    app.state.repo = repo
    app.include_router(routes.router)
    app.dependency_overrides[require_management] = lambda: None
    endpoint = "/api/custom/watchlist-actions"

    with TestClient(app) as client:
        freeze(monkeypatch, SIGNAL, 16)
        preview = client.post(endpoint + "/preview", json={"group_id": group["id"]}).json()
        assert preview["excluded"] == ["510300.SH"]
        assert preview["plan"]["execution_date"] == SESSION.isoformat()
        assert not (tmp_path / "user_data" / "extensions" / "watchlist_actions").exists()
        assert not paper.accounts_base(tmp_path).exists()
        started = client.post(endpoint + "/start", json={"group_id": group["id"]})
        assert started.status_code == 200, started.text
        generated = client.post(endpoint + "/generate")
        assert generated.status_code == 200, generated.text
        plan = generated.json()
        assert plan["signal_date"] == SIGNAL.isoformat()
        assert plan["execution_date"] == SESSION.isoformat()
        assert set(plan["members"]) == {RISING, FALLING}
        assert [row["action"] for row in plan["decisions"]["rules"]] == ["buy", "watch"]
        assert plan["decisions"]["rules"][0]["max_buy_price"] == 10.2
        forecast = next(row for row in plan["decisions"]["forecast"] if row["symbol"] == RISING)
        assert forecast["action"] == "watch"
        assert forecast["forecast_up"] is not None

        assert client.post(endpoint + "/generate").json() == plan
        before = client.get(endpoint).json()
        assert len(paper.load_orders(tmp_path, before["accounts"]["rules"])) == 1
        assert before["outcomes"][f"rules:{RISING}"]["status"] == "pending"
        assert before["weeks"] == []

        freeze(monkeypatch, SESSION, 16)
        for account in before["accounts"].values():
            paper.settle_day(tmp_path, SESSION.isoformat(), account)
        after = client.get(endpoint).json()
        assert after["outcomes"][f"rules:{RISING}"]["status"] == "expired"
        assert after["weeks"][0]["arms"]["rules"]["unfilled"] == 1
        assert after["weeks"][0]["arms"]["rules"]["nav"] == 100_000
        assert after["weeks"][0]["arms"]["benchmark"]["fills"] == 1
        assert after["weeks"][0]["arms"]["benchmark"]["fees"] > 0
        assert after["summary"]["arms"]["rules"]["avg_exposure_pct"] == 0
        benchmark = after["summary"]["arms"]["benchmark"]
        assert benchmark["fills"] == 1 and 0 < benchmark["avg_exposure_pct"] < 100

        watchlist.remove(RISING)
        repo.panel = pl.concat([repo.panel, next_bars()])
        response = client.post(endpoint + "/generate")
        assert response.status_code == 200, response.text
        next_plan = response.json()
        assert next_plan["members"] == [FALLING]
        assert set(next_plan["benchmark_members"]) == {RISING, FALLING}
        actions = service.WatchlistActions(repo)
        study = actions.store.study()
        assert study is not None
        store = actions.store.scope(study)
        following = store.plan(FOLLOWING)
        decision = Decision(
            symbol=RISING,
            action="buy",
            reason="资金预检样本",
            qty=100_000,
            raw_close=10,
        )
        following = following.model_copy(
            update={
                "decisions": {
                    **following.decisions,
                    "rules": (*following.decisions["rules"], decision),
                }
            }
        )
        store.save_plan(following)
        execution.submit(store, study, following)
        rejected = store.receipts(FOLLOWING)[execution.receipt_key("rules", RISING)]
        assert rejected.order_id is None and rejected.reason
        freeze(monkeypatch, FOLLOWING, 16)
        # One account settles a session with no quotes for its existing holding.
        paper.settle_day(tmp_path, FOLLOWING.isoformat(), before["accounts"]["benchmark"])
        partial = client.get(endpoint).json()
        assert partial["coverage"]["incomplete_sessions"] == 1
        assert partial["summary"]["through"] == SESSION.isoformat()
        for arm in ("rules", "forecast"):
            paper.settle_day(tmp_path, FOLLOWING.isoformat(), before["accounts"][arm])
        completed = client.get(endpoint).json()
        assert completed["coverage"] == {
            "incomplete_sessions": 0,
            "estimated_sessions": 1,
            "unverified_sessions": 0,
        }
        assert client.get(endpoint, params={"day": SESSION.isoformat()}).json()["plan"] == plan
        staggered = FOLLOWING + timedelta(days=1)
        later = staggered + timedelta(days=1)
        late_plan = store.plan(FOLLOWING).model_copy(
            update={
                "signal_date": FOLLOWING,
                "execution_date": staggered,
                "decisions": {
                    "rules": (
                        Decision(symbol=RISING, action="buy", reason="跨截止日委托", qty=100),
                    ),
                    "benchmark": (),
                    "forecast": (),
                },
            }
        )
        store.save_plan(late_plan)
        execution.submit(store, study, late_plan)
        assert client.post(endpoint + "/pause", json={"paused": True}).status_code == 200
        assert client.post(endpoint + "/generate").status_code == 409
        for arm, account in before["accounts"].items():
            paper.settle_day(
                tmp_path, (staggered if arm == "benchmark" else later).isoformat(), account
            )
        freeze(monkeypatch, later, 16)
        before_archive = client.get(endpoint).json()
        attribution_url = endpoint + "/attribution"
        live = client.get(attribution_url, params={"arm": "rules"}).json()
        assert live["unfilled"][rejected.reason] == 1
        assert sum(live["unfilled"].values()) == 3
        archived = client.post(endpoint + "/archive")
        assert archived.status_code == 200, archived.text
        assert archived.json()["archived_through"] == FOLLOWING.isoformat()
        archive_id = archived.json()["id"]
        latest = client.get(endpoint).json()
        assert latest["study"] is None and latest["archives"][0]["id"] == archive_id

        repo.append_daily(next_bars().with_columns(pl.lit(FOLLOWING).alias("date")))
        repaired = paper.settle_day(
            tmp_path, FOLLOWING.isoformat(), before["accounts"]["benchmark"]
        )
        assert repaired["nav"]["missing_price_count"] == 0
        old = client.get(endpoint, params={"study": archive_id, "day": SESSION.isoformat()}).json()
        assert old["plan"] == plan
        for key in ("summary", "weeks", "coverage", "expected_sessions"):
            assert old[key] == before_archive[key]
        archived_trades = client.get(
            attribution_url, params={"arm": "rules", "study": archive_id}
        ).json()
        assert archived_trades["unfilled"][rejected.reason] == 1
        assert (
            sum(archived_trades["unfilled"].values())
            == old["weeks"][0]["arms"]["rules"]["unfilled"]
            == 2
        )

        receipts = store.receipts(FOLLOWING)
        receipts.pop(execution.receipt_key("rules", RISING))
        store.save_receipts(FOLLOWING, receipts)
        assert (
            client.get(attribution_url, params={"arm": "rules", "study": archive_id}).json()
            == archived_trades
        )


@pytest.mark.parametrize("first_common", [FOLLOWING, date(2026, 12, 7)])
def test_report_counts_trade_when_later_common_nav_includes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_common: date,
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    repo.append_daily(next_bars().with_columns(pl.lit(first_common).alias("date")))
    _, group = watchlist.create_group("实验组")
    watchlist.add_batch([RISING, FALLING], group_id=group["id"])
    app = FastAPI()
    app.state.repo = repo
    app.include_router(routes.router)
    app.dependency_overrides[require_management] = lambda: None
    endpoint = "/api/custom/watchlist-actions"

    with TestClient(app) as client:
        freeze(monkeypatch, SIGNAL, 16)
        assert client.post(endpoint + "/start", json={"group_id": group["id"]}).status_code == 200
        assert client.post(endpoint + "/generate").status_code == 200
        accounts = client.get(endpoint).json()["accounts"]
        freeze(monkeypatch, SESSION, 16)
        assert paper.settle_day(tmp_path, SESSION.isoformat(), accounts["benchmark"])["filled"] == 1
        assert client.get(endpoint).json()["summary"] is None

        freeze(monkeypatch, first_common, 16)
        for account in accounts.values():
            paper.settle_day(tmp_path, first_common.isoformat(), account)
        report = client.get(endpoint).json()
        assert report["coverage"]["incomplete_sessions"] == 1
        assert report["summary"]["sessions"] == 1
        assert report["summary"]["arms"]["benchmark"]["fills"] == 1
        week = report["weeks"][0]["arms"]["benchmark"]
        assert week["fills"] == 1
        assert week["requested"] == 2
        assert week["unfilled"] == 1
        assert week["fees"] == paper.load_fills(tmp_path, accounts["benchmark"])[0]["fee"]
        assert week["net_pnl"] < -week["fees"]


def test_open_window_refuses_backfill_and_never_rolls_over(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    paper.create_account(tmp_path, 100_000, queue_limit_orders=True)
    freeze(monkeypatch, SIGNAL, 16)
    order, reason = paper.create_order(
        tmp_path,
        FALLING,
        "buy",
        qty=100,
        ref_price=10,
        order_type="next_open",
        open_window=paper.OpenOrderWindow(SESSION, 10.2),
    )
    assert reason is None
    assert order is not None
    assert paper.settle_day(tmp_path, SIGNAL.isoformat())["filled"] == 0
    assert paper.get_order(tmp_path, order["id"])["status"] == "pending"
    assert paper.settle_day(tmp_path, FOLLOWING.isoformat())["expired"] == 1
    assert paper.load_fills(tmp_path) == []
    freeze(monkeypatch, SESSION, 9, 15)
    late, reason = paper.create_order(
        tmp_path,
        FALLING,
        "buy",
        qty=100,
        order_type="next_open",
        open_window=paper.OpenOrderWindow(SESSION),
    )
    assert late is None and reason


def test_settlement_retry_recovers_persisted_fill_without_debiting_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    paper.create_account(tmp_path, 100_000, slippage_bps=0)
    freeze(monkeypatch, SIGNAL, 16)
    order, reason = paper.create_order(
        tmp_path,
        FALLING,
        "buy",
        qty=100,
        ref_price=10,
        order_type="next_open",
        open_window=paper.OpenOrderWindow(SESSION, 10.2),
    )
    assert order is not None, reason
    save_order = paper.save_order

    def interrupted(data_dir: Path, row: dict, account_id: str) -> None:
        if row["status"] == "filled":
            raise OSError("simulated interruption writing order status")
        save_order(data_dir, row, account_id)

    with monkeypatch.context() as patch:
        patch.setattr(paper, "save_order", interrupted)
        with pytest.raises(OSError, match="simulated interruption"):
            paper.settle_day(tmp_path, SESSION.isoformat())

    paper.settle_day(tmp_path, SESSION.isoformat())
    assert len(paper.load_fills(tmp_path)) == 1
    assert paper.get_order(tmp_path, order["id"])["status"] == "filled"
    assert paper.load_positions(tmp_path)[FALLING]["qty"] == 100
    assert paper.get_account(tmp_path)["cash"] == pytest.approx(98_995)


@pytest.mark.parametrize("has_signal_nav", [False, True])
def test_generation_waits_when_account_is_settled_beyond_signal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_signal_nav: bool,
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    _, group = watchlist.create_group("结算日期样本")
    watchlist.add_batch([RISING, FALLING], group_id=group["id"])
    workspace = service.WatchlistActions(repo)
    freeze(monkeypatch, SIGNAL, 16)
    study = workspace.start(service.Config(group_id=group["id"]))
    workspace.generate(service.cn_now())

    for arm in ("rules", "forecast"):
        paper.settle_day(tmp_path, SESSION.isoformat(), study.account(arm))
    benchmark = study.account("benchmark")
    if has_signal_nav:
        paper.settle_day(tmp_path, SESSION.isoformat(), benchmark)
    paper.settle_day(tmp_path, FOLLOWING.isoformat(), benchmark)
    repo.panel = pl.concat([repo.panel, next_bars()])
    freeze(monkeypatch, SESSION, 16)

    with pytest.raises(service.StudyUnavailableError, match="晚于信号日"):
        workspace.run(service.cn_now())
    store = workspace.store.scope(study)
    assert store.days() == [SESSION]
    assert store.last_attempt().state == "waiting"
    for arm in ("rules", "forecast", "benchmark"):
        assert not any(
            order["open_session"] == FOLLOWING.isoformat()
            for order in paper.load_orders(tmp_path, study.account(arm))
        )


def test_removing_a_held_stock_creates_an_exit_for_the_first_t1_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    _, group = watchlist.create_group("研究组合")
    watchlist.add_batch([RISING, FALLING], group_id=group["id"])
    workspace = service.WatchlistActions(repo)
    freeze(monkeypatch, SIGNAL, 16)
    study = workspace.start(service.Config(group_id=group["id"], max_gap_pct=0.1))
    first = workspace.generate(service.cn_now())
    account = study.account("rules")
    bought = next(row.qty for row in first.decisions["rules"] if row.symbol == RISING)
    freeze(monkeypatch, SESSION, 16)
    for arm in ("rules", "forecast", "benchmark"):
        paper.settle_day(tmp_path, SESSION.isoformat(), study.account(arm))
    assert paper.load_positions(tmp_path, account)[RISING]["qty"] == bought
    assert paper.sell_capacity(tmp_path, RISING, account, on=SESSION) == (0, 0)

    watchlist.remove(RISING)
    repo.panel = pl.concat([repo.panel, next_bars()])
    following = workspace.generate(service.cn_now())
    exit_order = next(row for row in following.decisions["rules"] if row.symbol == RISING)
    assert exit_order.action == "exit"
    assert exit_order.qty == bought
    orders = paper.load_orders(tmp_path, account)
    assert [
        (row["side"], row["qty"], row["open_session"])
        for row in orders
        if row["status"] == "pending"
    ] == [
        ("sell", bought, FOLLOWING.isoformat()),
    ]


def test_replay_rechecks_using_saved_sizing_policy(tmp_path, monkeypatch):
    from dataclasses import replace
    from uuid import UUID

    from app.custom.watchlist_actions import replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars().with_columns(pl.lit(10.0).alias("open")))
    _, group = watchlist.create_group("整手预算回放")
    watchlist.add(RISING, group_id=group["id"])
    freeze(monkeypatch, SESSION, 16)
    request = ReplayRequest(
        config=service.Config(
            group_id=group["id"], capital=10_050, exposure_pct=0.5, max_gap_pct=0, slippage_bps=0
        ),
        start=SESSION,
        end=SESSION,
        extra_slippage_bps=0,
    )
    current = replay.run_replay(repo, request, service.cn_now())
    assert current["normal"]["arms"]["rules"]["fills"] == 1

    def capture_legacy(*args):
        inputs = capture(*args)
        return replace(inputs, manifest=inputs.manifest.model_copy(update={"policy": "ma20-v1"}))

    capture = replay.capture
    with monkeypatch.context() as legacy:
        legacy.setattr(replay, "capture", capture_legacy)
        original = replay.run_replay(repo, request, service.cn_now())
    assert original["normal"]["arms"]["rules"]["fills"] == 0
    for report in (current, original):
        assert replay.run_replay(repo, None, service.cn_now(), source=UUID(report["id"])) == report


def test_replay_uses_frozen_inputs_without_touching_user_accounts(tmp_path, monkeypatch):
    from json import dumps
    from uuid import UUID

    from app.custom.watchlist_actions.market import StudyUnavailableError
    from app.custom.watchlist_actions.replay import run_replay, saved_replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    _, group = watchlist.create_group("回放组")
    watchlist.add_batch([RISING, FALLING], group_id=group["id"])
    freeze(monkeypatch, SESSION, 16)
    request = ReplayRequest(config=service.Config(group_id=group["id"]), start=SESSION, end=SESSION)
    result = run_replay(repo, request, service.cn_now())
    assert result["normal"]["arms"]["rules"]["unfilled"] == {"开盘模拟成交价超过买入上限": 1}
    assert result["normal"]["arms"]["forecast"]["fills"] == 0
    assert result["normal"]["arms"]["matched"]["fills"] == 2
    assert result["normal"]["filtered"][0]["symbol"] == RISING
    assert not paper.accounts_base(tmp_path).exists()

    watchlist.remove(RISING)
    rerun = run_replay(repo, None, service.cn_now(), source=UUID(result["id"]))
    assert rerun == result

    # Simulate a matcher update that changes the result without changing the saved inputs.
    original_slippage = paper.apply_slippage
    monkeypatch.setattr(
        paper,
        "apply_slippage",
        lambda price, side, bps: original_slippage(price, side, bps + 10),
    )
    with pytest.raises(StudyUnavailableError, match="与原报告不一致"):
        run_replay(repo, None, service.cn_now(), source=UUID(result["id"]))
    assert saved_replay(repo, UUID(result["id"])) == result

    monkeypatch.setattr(paper, "apply_slippage", original_slippage)
    old = {key: value for key, value in result.items() if key != "report_version"}
    old["diagnostic_blockers"] = ["滑点压力情景未验证或收益增量未保持为正"]
    path = (
        tmp_path
        / "user_data"
        / "extensions"
        / "watchlist_actions"
        / "replays"
        / result["id"]
        / "result.json"
    )
    path.write_text(dumps(old), encoding="utf-8")
    assert run_replay(repo, None, service.cn_now(), source=UUID(result["id"])) == old
    assert saved_replay(repo, UUID(result["id"])) == old


def test_pressure_diagnostics_reject_positive_lift_with_excess_drawdown_or_thin_sample():
    from app.custom.watchlist_actions.replay import _scenario_blockers
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    request = ReplayRequest(config=service.Config(group_id="test"), start=SESSION, end=SESSION)
    scenario = {
        "arms": {
            "rules": {"net_pct": 1, "drawdown_pct": 3, "closed_orders": 15},
            "forecast": {"net_pct": 2, "drawdown_pct": 7, "closed_orders": 2},
        }
    }
    assert _scenario_blockers(request, scenario, stress=True) == [
        "滑点压力情景至少一组的已平仓委托数低于预设门槛",
        "滑点压力情景预测组回撤增加超过预设容忍值",
    ]


def test_replay_keeps_close_marks_when_opening_quotes_are_missing(tmp_path, monkeypatch):
    from app.custom.watchlist_actions.replay import run_replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    repo.append_daily(next_bars())
    repo.append_daily(
        next_bars().with_columns(
            pl.lit(FOLLOWING).alias("date"),
            pl.lit(None, dtype=pl.Float64).alias("open"),
            pl.lit(12.0).alias("close"),
        )
    )
    _, group = watchlist.create_group("估值组")
    watchlist.add_batch([RISING, FALLING], group_id=group["id"])
    freeze(monkeypatch, FOLLOWING, 16)
    request = ReplayRequest(
        config=service.Config(group_id=group["id"]),
        start=SESSION,
        end=FOLLOWING,
        extra_slippage_bps=0,
    )
    result = run_replay(repo, request, service.cn_now())
    matched = result["normal"]["arms"]["matched"]
    assert matched["fills"] == 2
    assert matched["nav"][-1]["nav"] > matched["nav"][0]["nav"]
    assert matched["estimated_sessions"] == 0
    assert result["missing_symbol_sessions"] == 2


@pytest.mark.asyncio
async def test_opted_in_reminder_uses_one_id_across_transient_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.custom.watchlist_actions import reminders

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    repo.append_daily(repo.panel)
    _, group = watchlist.create_group("提醒样本")
    watchlist.add(RISING, group_id=group["id"])
    freeze(monkeypatch, SIGNAL, 16)
    workspace = service.WatchlistActions(repo)
    study = workspace.start(service.Config(group_id=group["id"]))
    plan = workspace.generate(service.cn_now())
    store = workspace.store.scope(study)
    monkeypatch.setattr(reminders, "_identity", lambda *_: ("oc_test", "identity"))
    sent = []

    async def send(target, content, *, dedup_key):
        sent.append((target, content, dedup_key))
        if len(sent) == 1:
            raise OSError("lost response")

    state = SimpleNamespace(assistant_channel_runtime=SimpleNamespace(feishu_send=send))
    at = service.cn_now()
    await reminders.send_reminder(store, study, plan, state, at)
    assert sent == []
    reminders.configure(
        store, reminders.ReminderRequest(enabled=True, origin="https://example.test"), state
    )
    with pytest.raises(OSError):
        await reminders.send_reminder(store, study, plan, state, at)
    await reminders.send_reminder(store, study, plan, state, at + timedelta(minutes=15))
    await reminders.send_reminder(store, study, plan, state, at + timedelta(minutes=30))
    assert len(sent) == 2 and sent[0] == sent[1]
    assert f"study={study.id}&day={SESSION}" in sent[0][1]


def test_single_stock_holdout_freezes_archives_and_excludes_late_forecasts(tmp_path, monkeypatch):
    from uuid import UUID

    from app.custom.strategy_wiki import reference
    from app.custom.watchlist_actions.holdout import (
        HoldoutRequest,
        list_holdouts,
        run_holdout,
        seal,
    )
    from app.custom.watchlist_actions.market import StudyUnavailableError
    from app.custom.watchlist_actions.replay import replay_result_path, run_replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest
    from app.forecasting.calendar import session_days
    from app.forecasting.inputs import ForecastInputs
    from app.forecasting.models import DailyForecast, ForecastProvenance
    from app.forecasting.provenance import forecast_model_version
    from app.forecasting.store import ForecastStore

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    monkeypatch.setattr(repo, "get_backtest_corporate_actions", lambda *_: pl.DataFrame(
        schema={"trade_date": pl.Date, "symbol": pl.String, "ex_factor": pl.Float64},
    ))
    repo.panel = repo.panel.with_columns(
        pl.when(pl.col("date") == SIGNAL).then(None).otherwise(pl.col("open")).alias("open")
    )
    repo.append_daily(repo.panel)
    next_day = next_bars().with_columns(pl.lit(10.0).alias("open"))
    repo.panel = pl.concat([repo.panel, next_day, next_day.with_columns(pl.lit(FOLLOWING).alias("date"))])
    repo.append_daily(next_day)
    request = ReplayRequest(
        config=service.Config(group_id="single-stock", max_positions=1, max_gap_pct=0.1),
        start=SIGNAL, end=SIGNAL, single_symbol=RISING,
    )
    freeze(monkeypatch, SIGNAL, 16)
    development = run_replay(repo, request, service.cn_now())
    assert "probability" in development["normal"]["arms"]
    selection = HoldoutRequest(development_id=UUID(development["id"]), start=SESSION, end=FOLLOWING)
    plan = seal(repo, selection, service.cn_now())
    assert seal(repo, selection, service.cn_now()) == plan
    assert [(item.id, item.completed) for item in list_holdouts(repo, selection.development_id)] == [(plan.id, False)]
    with pytest.raises(StudyUnavailableError, match="结束后"):
        run_holdout(repo, plan.id, service.cn_now())

    store = ForecastStore(tmp_path)
    for target, signal, hour in [(SESSION, SIGNAL, 8), (FOLLOWING, SESSION, 10)]:
        stamp = datetime.combine(target, time(hour), tzinfo=CN_TZ)
        days = session_days(signal - timedelta(days=140), signal, stamp, {"XSHG"})
        inputs = ForecastInputs(
            symbol=RISING, target=target, data_through=signal, model_version=forecast_model_version(),
            daily=tuple((day, 10 / 1.01 ** (len(days) - index - 1)) for index, day in enumerate(days)),
            sessions=days, history=(),
        )
        record = DailyForecast(date=target, data_through=signal, stocks={RISING: inputs.prediction()},
                               created_at=datetime.combine(target, time(8), tzinfo=CN_TZ),
                               provenance={RISING: ForecastProvenance(
                                   created_at=stamp, model_version=inputs.model_version,
                                   inputs_sha256=store.save_inputs(inputs), inputs_version=1,
                               )})
        store.write(f"{target}.forecast.json", record.model_dump_json())
    freeze(monkeypatch, FOLLOWING + timedelta(days=1), 16)
    with monkeypatch.context() as pending:
        pending.setattr(repo, "latest_enriched_date", lambda asset_type: SESSION)
        with pytest.raises(StudyUnavailableError, match=r"等待 .* 日线同步"):
            run_holdout(repo, plan.id, service.cn_now())
    with pytest.raises(StudyUnavailableError, match=f"{FOLLOWING} 缺少有效开收盘行情"):
        run_holdout(repo, plan.id, service.cn_now())
    repo.append_daily(next_day.with_columns(
        pl.lit(FOLLOWING).alias("date"), pl.lit(0.0).alias("volume"), pl.lit(0.0).alias("amount"),
        pl.lit(int(datetime.combine(SESSION, time(16), tzinfo=CN_TZ).timestamp() * 1000)).alias("quote_ts"),
    ))
    with pytest.raises(StudyUnavailableError, match=f"{FOLLOWING} 缺少有效开收盘行情"):
        run_holdout(repo, plan.id, service.cn_now())
    assert [(item.id, item.completed) for item in list_holdouts(repo, selection.development_id)] == [(plan.id, False)]
    repo.append_daily(next_day.with_columns(pl.lit(FOLLOWING).alias("date")))
    with pytest.raises(StudyUnavailableError, match="交易日历与冻结计划不一致"):
        run_replay(repo, plan.request, service.cn_now(), holdout=plan.id, expected_model=plan.forecast_version,
                   expected_sessions=(SIGNAL - timedelta(days=1), SESSION, FOLLOWING))
    report = run_holdout(repo, plan.id, service.cn_now())
    assert report["mode"] == "sealed_holdout"
    assert report["request"]["probability_margin"] == 0.05
    assert report["probability_evaluation"]["settled"] == 1
    assert report["probability_evaluation"]["entry_gate_days"] == 1
    assert report["forecast_diagnostics"]["gate_days"] == {"allowed": 1, "missing_forecast": 1}
    assert {day: row["status"] for day, row in report["forecast_input_checks"].items()} == {
        str(SESSION): "verified", str(FOLLOWING): "mismatch",
    }
    assert [(item.id, item.completed) for item in list_holdouts(repo, selection.development_id)] == [(plan.id, True)]
    assert report["normal"]["arms"]["probability"]["fills"] == 1
    assert any("覆盖" in reason for reason in report["candidate_blockers"])
    assert not paper.accounts_base(tmp_path).exists()

    store.write(f"{SESSION}.forecast.json", "{}")
    assert run_replay(repo, None, service.cn_now(), source=plan.id) == report
    validation = replay_result_path(repo, plan.id).with_name("forecast_checks.json")
    frozen = validation.read_bytes()
    validation.write_text("{}", encoding="utf-8")
    with pytest.raises(StudyUnavailableError, match="预测核验快照校验失败"):
        run_replay(repo, None, service.cn_now(), source=plan.id)
    validation.write_bytes(frozen)
    monkeypatch.setattr(reference, "cn_today", lambda: FOLLOWING + timedelta(days=1))
    evidence = reference.search_reference(tmp_path, reference.ReferenceQuery(symbol=RISING))["forecast_research"]
    assert evidence["report_id"] == str(plan.id)
    assert evidence["blockers"] == report["candidate_blockers"]


def test_development_forecast_warmup_excludes_evaluation_outcome() -> None:
    from dataclasses import replace

    from app.custom.watchlist_actions.forecast_replay import forecast_series
    from app.custom.watchlist_actions.replay_inputs import (
        ReplayInputs,
        ReplayManifest,
        ReplayRequest,
    )

    days = tuple(date(2025, 1, 1) + timedelta(days=offset) for offset in range(180))
    frame = pl.DataFrame({
        "date": days,
        "close": [10.0 + (i % 17) * 0.15 for i in range(len(days))],
    })
    request = ReplayRequest(config=service.Config(group_id="single"), start=days[-2], end=days[-1],
                            single_symbol=RISING)
    manifest = ReplayManifest(
        request=request, members=(RISING,), sessions=days[-3:], generation="fixed",
        factors_available=True, forecast_version="probability-v2", forecast_warmup_sessions=days[75:-2],
    )
    inputs = ReplayInputs(manifest, frame, pl.DataFrame(), pl.DataFrame())
    original = forecast_series(inputs)
    first = days[-2]
    revised = frame.with_columns(pl.when(pl.col("date") == first).then(1.0).otherwise(pl.col("close")).alias("close"))
    changed = forecast_series(replace(inputs, adjusted=revised))

    assert original.forecasts[first].evaluated_sessions == 60
    assert original.warmup_settled == len(manifest.forecast_warmup_sessions) - 1
    assert original.forecasts[first] == changed.forecasts[first]
    assert original.outcomes[first] == "up"
    assert changed.outcomes[first] == "down"


@pytest.mark.parametrize(
    ("unfinalized_date", "unfinalized_time", "final_time"),
    [(SESSION, time(10), None), (FOLLOWING, time(16), time(15, 30))],
    ids=["intraday-to-official", "next-day-to-exact-cutoff"],
)
def test_holdout_route_waits_for_finalized_symbol_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    unfinalized_date: date, unfinalized_time: time, final_time: time | None,
) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    repo = StudyRepository(tmp_path)
    monkeypatch.setattr(repo, "get_backtest_corporate_actions", lambda *_: pl.DataFrame(
        schema={"trade_date": pl.Date, "symbol": pl.String, "ex_factor": pl.Float64},
    ))
    repo.append_daily(repo.panel)
    daily = next_bars().with_columns(pl.lit(10.0).alias("open"))
    repo.panel = pl.concat([repo.panel, daily])
    stamp = int(datetime.combine(unfinalized_date, unfinalized_time, tzinfo=CN_TZ).timestamp() * 1000)
    repo.append_daily(daily.with_columns(pl.lit(stamp).alias("quote_ts")))
    app = FastAPI()
    app.state.repo = repo
    app.include_router(routes.router)
    app.dependency_overrides[require_management] = lambda: None
    path = "/api/custom/watchlist-actions"
    freeze(monkeypatch, SIGNAL, 16)

    with TestClient(app) as client:
        development = client.post(f"{path}/replays", json={
            "config": {"group_id": "single", "max_positions": 1, "max_gap_pct": 0.1},
            "single_symbol": RISING, "start": str(SIGNAL), "end": str(SIGNAL),
        }).raise_for_status().json()
        plan = client.post(f"{path}/holdouts", json={
            "development_id": development["id"], "start": str(SESSION), "end": str(SESSION),
        }).raise_for_status().json()
        freeze(monkeypatch, FOLLOWING, 16)
        pending = client.post(f"{path}/holdouts/{plan['id']}/run")

        assert pending.status_code == 409
        assert f"{SESSION} 缺少有效开收盘行情" in pending.json()["detail"]
        assert client.get(f"{path}/replays/{plan['id']}").status_code == 404
        final_stamp = (None if final_time is None else
                       int(datetime.combine(SESSION, final_time, tzinfo=CN_TZ).timestamp() * 1000))
        repo.append_daily(daily.with_columns(pl.lit(final_stamp, dtype=pl.Int64).alias("quote_ts")))

        settled = client.post(f"{path}/holdouts/{plan['id']}/run").raise_for_status().json()
        assert settled["mode"] == "sealed_holdout"
        assert settled["market_coverage"] == {"price_gaps": [], "signal_gaps": [], "confirmed_no_trade": []}
        assert settled["normal"]["arms"]["rules"]["fills"] == 1


@pytest.mark.parametrize("halted", [SIGNAL, SESSION])
def test_holdout_accepts_proven_no_trade_without_counting_unscorable_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, halted: date,
) -> None:
    from uuid import uuid4

    from app.custom.watchlist_actions.replay import run_replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    repo = StudyRepository(tmp_path)
    activity = pl.concat([repo.panel, next_bars(), next_bars().with_columns(pl.lit(FOLLOWING).alias("date"))])
    repo.panel = activity
    repo.append_daily(activity.with_columns(
        pl.when((pl.col("symbol") == RISING) & (pl.col("date") == halted)).then(0).otherwise(pl.col(name)).alias(name)
        for name in ("volume", "amount")
    ))
    monkeypatch.setattr(repo, "get_backtest_corporate_actions", lambda *_: pl.DataFrame(
        schema={"trade_date": pl.Date, "symbol": pl.String, "ex_factor": pl.Float64},
    ))
    request = ReplayRequest(config=service.Config(group_id="single", max_positions=1, max_gap_pct=0.1),
                            start=SESSION, end=FOLLOWING, single_symbol=RISING)
    report = run_replay(repo, request, datetime(2026, 12, 2, 16, tzinfo=CN_TZ), holdout=uuid4())

    assert report["market_coverage"] == {
        "price_gaps": [], "signal_gaps": [], "confirmed_no_trade": [str(halted)],
    }
    assert report["missing_symbol_sessions"] == 0
    metrics = report["probability_evaluation"]
    assert (metrics["sessions"], metrics["eligible_sessions"]) == (2, int(halted == SIGNAL))
    assert report["normal"]["arms"]["rules"]["fills"] == int(halted == SIGNAL)


@pytest.mark.parametrize("gap", [False, True])
def test_execution_candidate_uses_fee_aware_rule_exit_and_rejects_unknown_held_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: bool,
) -> None:
    from app.custom.watchlist_actions.replay import run_replay
    from app.custom.watchlist_actions.replay_inputs import ReplayRequest

    repo = StudyRepository(tmp_path)
    prices = ((SESSION, 10.6, 10.7), (FOLLOWING, 10.7, 10.8),
              (date(2026, 12, 2), 10.7, 10.8), (date(2026, 12, 3), 10.3, 9.9),
              (date(2026, 12, 4), 10.0, 10.0), (date(2026, 12, 7), 10.0, 10.0))
    rows = [next_bars().filter(pl.col("symbol") == RISING).with_columns(
        pl.lit(day).alias("date"), pl.lit(opening).alias("open"), pl.lit(closing).alias("close"),
    ) for day, opening, closing in prices]
    repo.panel = pl.concat([repo.panel.with_columns(
        pl.when(pl.col("date") == SIGNAL).then(10.5).otherwise(10.0).alias(name)
        for name in ("open", "close")
    ), *rows])
    repo.append_daily(repo.panel.filter(pl.col("date") != FOLLOWING) if gap else repo.panel)
    factor = pl.DataFrame({"trade_date": [date(2026, 12, 2)], "symbol": [RISING], "ex_factor": [0.95],
                          "dividend": [0.8], "bonus": [0.0], "allot": [0.0]})

    def corporate_actions(symbols: list[str], start: date, end: date) -> pl.DataFrame:
        return factor.filter(pl.col("symbol").is_in(symbols) & pl.col("trade_date").is_between(start, end))

    monkeypatch.setattr(repo, "get_backtest_corporate_actions", corporate_actions)
    config = service.Config(group_id="single", max_positions=1, max_gap_pct=0.1, slippage_bps=0)
    at = datetime(2026, 12, 7, 16, tzinfo=CN_TZ)
    request = ReplayRequest(config=config, start=date(2026, 12, 4), end=date(2026, 12, 4), single_symbol=RISING,
                            extra_slippage_bps=0)
    before_exit = run_replay(repo, request, at)["entry_execution_research"]
    after_exit = run_replay(repo, request.model_copy(update={"end": at.date()}), at)["entry_execution_research"]

    assert before_exit["last_sample_count"] == 0
    assert before_exit["last_mean_pct"] is None
    assert after_exit["last_sample_count"] == (0 if gap else 1)
    assert after_exit["excluded_labels"] == int(gap)
    if gap:
        assert after_exit["last_mean_pct"] is None
    else:
        # 5,100 shares cost 54,060 plus 13.52 commission. The sale at ¥10 pays
        # 12.75 commission and 25.50 stamp duty, and the dividend contributes 4,080.
        assert after_exit["last_mean_pct"] == pytest.approx(100 * 968.23 / 54_073.52)


def test_entry_return_gate_excludes_outcome_after_the_decision_date() -> None:
    from dataclasses import replace

    from app.custom.watchlist_actions.entry_return import entry_return_gate
    from app.custom.watchlist_actions.replay_inputs import (
        ReplayInputs,
        ReplayManifest,
        ReplayRequest,
    )

    days = tuple(date(2025, 1, 1) + timedelta(days=index) for index in range(80))
    closes = [10 + i * 0.08 for i in range(len(days))]
    raw = pl.DataFrame({"date": days, "raw_open": closes, "raw_close": closes})
    req = ReplayRequest(config=service.Config(group_id="single", max_positions=1),
                        start=days[-2], end=days[-1], single_symbol=RISING)
    manifest = ReplayManifest(request=req, members=(RISING,), sessions=days[-3:],
                              generation="fixture", factors_available=True, forecast_warmup_sessions=days[:-2])
    inputs = ReplayInputs(manifest, pl.DataFrame({"date": days, "close": closes}), raw,
                          pl.DataFrame(schema={"trade_date": pl.Date}))
    first_target = days[-2]
    estimate = entry_return_gate(inputs)[first_target]
    perturbed = raw.with_columns(pl.when(pl.col("date") >= first_target).then(1.0)
                                .otherwise(pl.col("raw_open")).alias("raw_open"))
    assert estimate.allowed and estimate.samples >= 20
    assert entry_return_gate(replace(inputs, raw=perturbed))[first_target] == estimate
