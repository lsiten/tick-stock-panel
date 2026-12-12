from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from json import dumps
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import require_management
from app.custom.watchlist_actions import holdout, routes
from app.custom.watchlist_actions.forecast_replay import capture_forecast_checks
from app.custom.watchlist_actions.market import StudyUnavailableError
from app.custom.watchlist_actions.models import Config
from app.custom.watchlist_actions.replay import REPLAY_PATH
from app.custom.watchlist_actions.replay_inputs import ReplayRequest
from app.forecasting.calendar import CalendarUnavailableError, session_days
from app.forecasting.inputs import ForecastCheckStatus, ForecastInputs
from app.forecasting.models import DailyForecast, ForecastProvenance, Prediction
from app.forecasting.provenance import forecast_model_version
from app.forecasting.research_evidence import (
    ForecastResearchEvidence,
    publish_evidence,
    read_evidence,
)
from app.forecasting.store import ForecastStore
from app.market_time import CN_TZ

SYMBOL = "600309.SH"
SEALED_AT = datetime(2026, 11, 25, 16, tzinfo=CN_TZ)


@pytest.fixture
def selection(tmp_path: Path) -> tuple[SimpleNamespace, holdout.HoldoutRequest]:
    development = uuid4()
    request = ReplayRequest(
        config=Config(group_id="one-stock"), start=date(2026, 11, 23), end=date(2026, 11, 24),
        single_symbol=SYMBOL,
    )
    target = tmp_path / REPLAY_PATH / development.hex / "result.json"
    target.parent.mkdir(parents=True)
    target.write_text(dumps({
        "mode": "single_symbol_development", "request": request.model_dump(mode="json"),
    }))
    return (
        SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        holdout.HoldoutRequest(development_id=development, start=date(2026, 11, 30), end=date(2026, 12, 1)),
    )


def test_concurrent_reseal_supersedes_stale_future_plan_once(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, request = selection
    original = holdout.seal(repo, request, SEALED_AT)
    previous = repo.store.data_dir / holdout.HOLDOUT_PATH / f"{original.id.hex}.json"
    previous_bytes = previous.read_bytes()
    monkeypatch.setattr(holdout, "execution_version", lambda: "b" * 64)
    ready = Barrier(2)

    def reseal() -> UUID:
        ready.wait(timeout=5)
        return holdout.seal(repo, request, SEALED_AT).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(reseal) for _ in range(2)]
        left, right = (attempt.result(timeout=10) for attempt in attempts)

    assert left == right and left != original.id
    assert previous.read_bytes() == previous_bytes
    app = FastAPI()
    app.state.repo = repo
    app.include_router(routes.router)
    app.dependency_overrides[require_management] = lambda: None
    root = "/api/custom/watchlist-actions/holdouts"
    with TestClient(app) as client:
        plans = client.get(root, params={"development_id": request.development_id}).raise_for_status().json()
        listed = {plan["id"]: plan for plan in plans}
        assert listed[str(original.id)]["status"] == "superseded"
        assert listed[str(original.id)]["superseded_by"] == str(left)
        assert listed[str(original.id)]["superseded_by_development_id"] == str(request.development_id)
        assert listed[str(left)]["status"] == "sealed"
        assert client.get(f"{root}/{original.id}").raise_for_status().json() == original.model_dump(mode="json")
        assert client.get(f"{root}/{uuid4()}").status_code == 404
        assert client.post(f"{root}/{original.id}/run").status_code == 409


def test_stale_holdout_with_archived_target_cannot_be_superseded(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, request = selection
    original = holdout.seal(repo, request, SEALED_AT)
    monkeypatch.setattr(holdout, "execution_version", lambda: "b" * 64)
    prediction = Prediction(
        direction="up", model="ma20", evaluated_sessions=0, sample_size=20,
        brier_scores={}, forecasts={"ma20": {"up": 0.8, "flat": 0.1, "down": 0.1}},
    )
    record = DailyForecast(
        date=request.start, data_through=date(2026, 11, 27),
        created_at=datetime(2026, 11, 30, 8, tzinfo=CN_TZ), stocks={SYMBOL: prediction},
    )
    ForecastStore(repo.store.data_dir).write(f"{request.start}.forecast.json", record.model_dump_json())

    with pytest.raises(StudyUnavailableError, match="预测已存档"):
        holdout.seal(repo, request, SEALED_AT)

    assert [plan.id for plan in holdout.list_holdouts(repo, request.development_id)] == [original.id]


def test_started_holdout_cannot_be_superseded_even_without_a_forecast(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, request = selection
    original = holdout.seal(repo, request, SEALED_AT)
    replacement = request.model_copy(update={"start": request.end})
    monkeypatch.setattr(holdout, "execution_version", lambda: "b" * 64)
    at = datetime.combine(request.start, datetime.min.time(), tzinfo=CN_TZ)

    with pytest.raises(StudyUnavailableError, match="已进入观察期"):
        holdout.seal(repo, replacement, at)

    assert [plan.id for plan in holdout.list_holdouts(repo, request.development_id)] == [original.id]


@pytest.mark.parametrize("revised_predecessor_only", [False, True])
def test_calendar_revision_allows_reseal_without_code_upgrade(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
    revised_predecessor_only: bool,
) -> None:
    repo, request = selection
    first = holdout.seal(repo, request, SEALED_AT)
    if revised_predecessor_only:
        predecessor, sessions = date(2026, 11, 26), (request.start, request.end)
    else:
        predecessor, sessions = date(2026, 11, 27), (request.end,)
    monkeypatch.setattr(holdout, "session_days", lambda *_: (predecessor, *sessions))
    monkeypatch.setattr(routes, "cn_now", lambda: SEALED_AT)
    app = FastAPI()
    app.state.repo = repo
    app.include_router(routes.router)

    with TestClient(app) as client:
        listed = client.get("/api/custom/watchlist-actions/holdouts", params={
            "development_id": request.development_id,
        }).raise_for_status().json()

    assert [(plan["id"], plan["status"]) for plan in listed] == [(str(first.id), "stale")]

    second = holdout.seal(repo, request, SEALED_AT)

    assert second.supersedes == (first.id,)
    assert second.sessions == sessions
    assert second.predecessor == predecessor
    assert first.forecast_version == second.forecast_version
    assert first.implementation_sha256 == second.implementation_sha256


def test_calendar_outage_preserves_existing_future_holdout_status(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, request = selection
    first = holdout.seal(repo, request, SEALED_AT)

    def unavailable(*_args: date | datetime | set[str]) -> tuple[date, ...]:
        raise CalendarUnavailableError("测试日历暂不可用")

    monkeypatch.setattr(holdout, "session_days", unavailable)

    assert [(plan.id, plan.status) for plan in holdout.list_holdouts(repo, request.development_id, at=SEALED_AT)] == [
        (first.id, "sealed"),
    ]


def test_settlement_rejects_changed_predecessor_even_when_target_sessions_match(
    selection: tuple[SimpleNamespace, holdout.HoldoutRequest], monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, request = selection
    plan = holdout.seal(repo, request, SEALED_AT)
    monkeypatch.setattr(holdout, "session_days", lambda *_: (date(2026, 11, 26), request.start, request.end))

    with pytest.raises(StudyUnavailableError, match="交易日历与冻结计划不一致"):
        holdout.run_holdout(repo, plan.id, datetime(2026, 12, 2, 16, tzinfo=CN_TZ))

    assert not (repo.store.data_dir / REPLAY_PATH / plan.id.hex).exists()


def test_evidence_retry_keeps_first_publication_and_historical_reports(tmp_path: Path) -> None:
    first = ForecastResearchEvidence(
        report_id=uuid4(), symbol=SYMBOL, through=date(2026, 11, 27),
        probability_margin=0.05, settled=5, brier_skill=-0.02,
        normal_lift_pct=0.2, stress_lift_pct=-0.4, blockers=("样本不足",),
        published_at=datetime(2026, 11, 30, 16, tzinfo=CN_TZ),
    )
    later = first.model_copy(update={
        "report_id": uuid4(), "through": date(2026, 12, 1),
        "published_at": datetime(2026, 12, 2, 16, tzinfo=CN_TZ),
    })
    publish_evidence(tmp_path, first)
    publish_evidence(tmp_path, later)
    publish_evidence(tmp_path, first.model_copy(update={"published_at": datetime(2026, 12, 3, 16, tzinfo=CN_TZ)}))

    end = date(2026, 12, 4)
    assert read_evidence(tmp_path, SYMBOL, date(2026, 12, 1)) == first
    assert read_evidence(tmp_path, SYMBOL, end, as_of=datetime(2026, 11, 30, 15, tzinfo=CN_TZ)) is None
    assert read_evidence(tmp_path, SYMBOL, end, as_of=first.published_at) == first
    assert read_evidence(tmp_path, SYMBOL, end) == later


@pytest.mark.parametrize(("archive", "status"), [
    ("intact", "verified"),
    ("legacy_hash_only", "missing_legacy"),
    ("forged_hash", "mismatch"),
    ("corrupted_bytes", "mismatch"),
    ("different_inputs_at_valid_address", "mismatch"),
])
def test_holdout_verifies_archived_probabilities_against_canonical_input_bytes(
    tmp_path: Path, archive: str, status: ForecastCheckStatus,
) -> None:
    target, previous = date(2026, 11, 30), date(2026, 11, 27)
    at = datetime(2026, 11, 30, 8, tzinfo=CN_TZ)
    calendar = session_days(date(2026, 6, 1), previous, at, {"XSHG"})
    model = forecast_model_version()
    daily = tuple((day, 10.0 + i / 100) for i, day in enumerate(calendar))
    observed = Prediction(
        direction="up", model="ma20", evaluated_sessions=0, sample_size=50, brier_scores={},
        forecasts={name: {"up": 0.67662459, "flat": 0.2376252, "down": 0.08575021}
                   for name in ("ma20", "ma5", "base_rate")},
    )
    original = ForecastInputs(
        symbol=SYMBOL, target=target, data_through=previous, model_version=model,
        daily=daily, sessions=calendar, history=((previous, observed, "down"),),
    )
    prediction = original.prediction()
    store = ForecastStore(tmp_path)
    digest = store.save_inputs(original)
    version = 1
    match archive:
        case "legacy_hash_only":
            version = None
        case "forged_hash":
            digest = "a" * 64
        case "corrupted_bytes":
            (store.root / "inputs" / f"{digest}.json").write_bytes(b'{"version":1}')
        case "different_inputs_at_valid_address":
            changed = original.model_copy(update={"daily": (*daily[:-1], (previous, 2.0))})
            assert changed.prediction() != prediction
            digest = store.save_inputs(changed)
        case "intact":
            assert store.read_inputs(digest) == original.canonical()
    record = DailyForecast(
        date=target, data_through=previous, created_at=at, stocks={SYMBOL: prediction},
        provenance={SYMBOL: ForecastProvenance(
            created_at=at, model_version=model, inputs_version=version, inputs_sha256=digest,
        )},
    )
    store.write(f"{target}.forecast.json", record.model_dump_json())
    loaded = tuple(store.forecasts(target, target))

    checks = capture_forecast_checks(store, loaded, SYMBOL, model, (previous, target))

    assert set(checks) == {target}
    assert checks[target].status == status
