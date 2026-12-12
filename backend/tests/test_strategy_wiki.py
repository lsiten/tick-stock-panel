"""Behavioral tests for the wiki workbench, storage boundary and pairing guards."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import JsonValue

from app.api.auth import require_management
from app.backtest.evidence import save_evidence
from app.custom.strategy_wiki.models import PackageInput, SourceInput
from app.custom.strategy_wiki.routes import router
from app.custom.strategy_wiki.store import source_id
from app.strategy.engine import StrategyEngine


def allow_management() -> None:
    """The isolated ASGI app has no interactive session."""
    return None


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_management] = allow_management
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    strategies = tmp_path / "strategies" / "custom"
    strategies.mkdir(parents=True)
    pilot = Path(__file__).resolve().parents[2] / "examples/strategy-wiki/custom_cge_left_pullback.py"
    (strategies / pilot.name).write_bytes(pilot.read_bytes())
    app.state.strategy_engine = StrategyEngine([strategies])
    return TestClient(app)


@pytest.fixture
def wiki_package() -> PackageInput:
    source = SourceInput(title="趋势复盘", content="这是待检验的回撤假设")
    return PackageInput.model_validate({
        "source": source.model_dump(mode="json"),
        "pages": [{
            "slug": "pullback", "title": "回撤研究", "body": "用回撤条件提出研究假设",
            "kind": "setup", "scope": "日线",
            "citations": [{"source_id": source_id(source), "locator": "首段"}],
        }],
    })


def test_invalid_reference_rolls_back_package_and_source(client: TestClient, wiki_package: PackageInput) -> None:
    package = wiki_package.model_dump(mode="json")
    invalid = {**package["pages"][0], "slug": "broken", "related": ["missing"]}
    result = client.post("/api/strategy-wiki/import", json={
        **package, "pages": [*package["pages"], invalid],
    })
    assert result.status_code == 422
    assert client.get("/api/strategy-wiki/pages").json() == []
    assert client.get("/api/strategy-wiki/sources").json() == []


def test_wiki_retains_old_revision_and_rejects_stale_edit(client: TestClient, wiki_package: PackageInput) -> None:
    base = "/api/strategy-wiki"
    package = wiki_package.model_dump(mode="json")
    assert client.post(f"{base}/import", json=package).json()[0]["revision"] == 1
    revised = {**package["pages"][0], "body": "补充 20% 回撤约束", "expected_revision": 1}
    assert client.post(f"{base}/pages", json=[revised]).json()[0]["revision"] == 2

    stale = client.post(f"{base}/pages", json=[{**revised, "body": "并发请求的旧内容"}])

    assert stale.status_code == 409
    latest = client.get(f"{base}/pages", params={"q": "20%"}).json()
    assert [p["slug"] for p in latest] == ["pullback"]
    assert [p["body"] for p in client.get(f"{base}/pages/pullback/history").json()] == [
        "补充 20% 回撤约束", "用回撤条件提出研究假设",
    ]


def create_pair(client: TestClient) -> str:
    response = client.post("/api/strategy-wiki/pairs", json={
        "symbol": "600406.SH", "strategy_id": "custom_cge_left_pullback",
        "hypothesis": "在给定样本验证首笔试仓。",
    })
    assert response.status_code == 200, response.text
    return response.json()["id"]


def write_evidence(data_dir: Path, run_id: str, **changes: JsonValue) -> None:
    overrides = changes.pop("config", {})
    assert isinstance(overrides, dict)
    config = {
        "symbols": ["600406.SH"], "strategy_id": "custom_cge_left_pullback",
        "asset_type": "stock", "start": "2025-01-02", "end": "2025-06-30",
        "params": {"drawdown_ratio": 0.2}, "slippage_bps": 5, "price_basis": "qfq",
    } | overrides
    evidence = {
        "schema_version": 1, "run_id": run_id, "created_at": "2026-01-02T00:00:00+00:00",
        "config": config, "config_sha256": "a" * 64, "reproducibility_sha256": "b" * 64,
        "strategy": {"id": config["strategy_id"], "sha256": "c" * 64, "changed_during_run": False},
        "data": {"sha256": "d" * 64}, "runtime": {"engine": "v1"},
        "lookahead": {"status": "passed"}, "execution_timing": {"status": "passed"},
        "result_summary": {"total_return": 0.02, "n_trades": 2},
    } | changes
    save_evidence(data_dir, evidence)


def test_pair_rejects_evidence_from_other_symbols(client: TestClient, tmp_path: Path) -> None:
    pair = create_pair(client)
    write_evidence(tmp_path, "0000000001", config={"symbols": ["600406.SH", "000001.SZ"]})
    url = f"/api/strategy-wiki/pairs/{pair}/runs"

    rejected = client.post(url, json={"run_id": "0000000001", "sample": "development"})

    assert rejected.status_code == 422
    assert client.get(url).json() == []


def test_retuning_compares_equal_inputs_and_persists_feedback(client: TestClient, tmp_path: Path) -> None:
    pair = create_pair(client)
    write_evidence(tmp_path, "0000000001")
    write_evidence(tmp_path, "0000000002", config={"params": {"drawdown_ratio": 0.25}},
                   result_summary={"total_return": 0.05, "n_trades": 3})
    url = f"/api/strategy-wiki/pairs/{pair}/runs"
    client.post(url, json={"run_id": "0000000001", "sample": "development"}).raise_for_status()
    payload = {"run_id": "0000000002", "sample": "development", "baseline_run_id": "0000000001"}
    client.post(url, json=payload).raise_for_status()
    review = {"conclusion": "observe", "note": "在另一段样本复验"}
    client.post(f"{url}/0000000002/feedback", json=review).raise_for_status()

    run = client.get(url).json()[0]

    assert run["comparison"]["comparable"] is True
    assert run["comparison"]["delta"] == pytest.approx({"total_return": 0.03, "n_trades": 1})
    assert run["feedback"][0]["note"] == review["note"]


def test_holdout_cannot_overlap_development_and_cost_changes_gate_comparison(
    client: TestClient, tmp_path: Path,
) -> None:
    pair = create_pair(client)
    url = f"/api/strategy-wiki/pairs/{pair}/runs"
    write_evidence(tmp_path, "0000000001")
    write_evidence(tmp_path, "0000000002", config={"slippage_bps": 10})
    client.post(url, json={"run_id": "0000000001", "sample": "development"}).raise_for_status()

    rejected = client.post(url, json={"run_id": "0000000002", "sample": "holdout"})
    comparison = client.post(url, json={
        "run_id": "0000000002", "sample": "development", "baseline_run_id": "0000000001",
    }).json()["comparison"]

    assert rejected.status_code == 422
    assert comparison["comparable"] is False
    assert comparison["delta"] == {}


def test_holdout_must_follow_the_frozen_config_and_be_computed_after_it(client: TestClient, tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    base = f"/api/strategy-wiki/pairs/{create_pair(client)}"
    spec = {"start": "2026-08-01", "end": "2026-08-31", "params": {"drawdown_ratio": 0.2},
            "exposure": 0.1, "strong": False}
    plan = client.post(f"{base}/holdout", json=spec).raise_for_status().json()
    config = {"start": spec["start"], "end": spec["end"], "max_exposure_pct": 0.1, "max_positions": 1,
              "entry_fill": "open_t+1", "exit_fill": "open_t+1"}
    write_evidence(tmp_path, "0000000001", config=config)
    written = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    write_evidence(tmp_path, "0000000002", config=config, created_at=written, started_at=written)
    payload = {"sample": "holdout", "holdout_plan_id": plan["id"]}
    assert client.post(f"{base}/runs", json=payload | {"run_id": "0000000001"}).status_code == 422
    accepted = client.post(f"{base}/runs", json=payload | {"run_id": "0000000002"})
    assert accepted.raise_for_status().json()["holdout_plan_id"] == plan["id"]
    write_evidence(tmp_path, "0000000003", config=config | {"slippage_bps": 25}, started_at=written)
    assert client.post(f"{base}/runs", json=payload | {"run_id": "0000000003"}).status_code == 409
    assert client.post(f"{base}/holdout", json=spec | {"params": {"drawdown_ratio": 0.3}}).status_code == 409


def test_comparison_with_insufficient_execution_evidence_has_no_delta(client: TestClient, tmp_path: Path) -> None:
    run_url = f"/api/strategy-wiki/pairs/{create_pair(client)}/runs"
    write_evidence(tmp_path, "0000000001")
    write_evidence(tmp_path, "0000000002", execution_timing={"status": "insufficient"},
                   result_summary={"total_return": 0.25})
    client.post(run_url, json={"run_id": "0000000001", "sample": "development"}).raise_for_status()
    result = client.post(run_url, json={
        "run_id": "0000000002", "sample": "development", "baseline_run_id": "0000000001",
    }).raise_for_status().json()
    assert result["comparison"]["comparable"] is False
    assert result["comparison"]["delta"] == {}


def test_pilot_emits_one_crossing_and_does_not_use_later_bars(tmp_path: Path) -> None:
    from datetime import date, timedelta

    import polars as pl

    path = Path(__file__).resolve().parents[2] / "examples/strategy-wiki/custom_cge_left_pullback.py"
    target = tmp_path / path.name
    target.write_bytes(path.read_bytes())
    strategy = StrategyEngine([tmp_path]).get("custom_cge_left_pullback")
    bars = pl.DataFrame({
        "symbol": ["600406.SH"] * 65,
        "date": [date(2025, 1, 1) + timedelta(days=i) for i in range(65)],
        "close": [100.0] * 61 + [80.0, 79.0, 78.0, 95.0],
    })
    assert strategy.filter_history_fn is not None

    actual = strategy.filter_history_fn(bars, {"drawdown_ratio": 0.2})
    shortened = strategy.filter_history_fn(bars.head(62), {"drawdown_ratio": 0.2})

    assert actual["date"].to_list() == [bars["date"][61]]
    assert shortened.equals(actual)


def test_model_proposals_preserve_citations_and_leave_saved_page_intact(
    client: TestClient, wiki_package: PackageInput, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from app.custom.strategy_wiki import draft, routes

    base = "/api/strategy-wiki"
    client.post(f"{base}/import", json=wiki_package.model_dump(mode="json")).raise_for_status()
    new_source = client.post(f"{base}/sources", json={"title": "另一轮回测", "content": "回撤样本不足"}).json()
    edit = wiki_package.pages[0]
    proposal = {
        **edit.model_dump(mode="json"),
        "expected_revision": 1,
        "body": "结果只能用于当前样本",
        "citations": [{"source_id": new_source["id"], "locator": "首句"}],
    }

    async def provider(*_args: JsonValue, **_kwargs: JsonValue) -> str:
        return json.dumps([proposal])

    monkeypatch.setattr(routes, "ai_configured", lambda: True)
    monkeypatch.setattr(draft, "generate_ai_text", provider)

    response = client.post(f"{base}/draft", json={"source_id": new_source["id"], "focus": "回撤"})

    assert response.status_code == 200, response.text
    assert {ref["source_id"] for ref in response.json()[0]["citations"]} == {
        edit.citations[0].source_id, new_source["id"],
    }
    assert client.get(f"{base}/pages/pullback/history").json()[0]["body"] == edit.body


@pytest.mark.asyncio
async def test_workspace_assistant_reads_cited_wiki_and_only_the_requested_stock(
    client: TestClient, tmp_path: Path, wiki_package: PackageInput,
) -> None:
    from app.custom.assistant.tools import ToolContext, build_tool_schemas, execute_assistant_tool

    source = wiki_package.source.model_copy(update={"title": "原始回测研究"})
    page = wiki_package.pages[0].model_copy(update={
        "citations": (wiki_package.pages[0].citations[0].model_copy(update={"source_id": source_id(source)}),),
    })
    package = PackageInput(source=source, pages=(page,))
    client.post("/api/strategy-wiki/import", json=package.model_dump(mode="json")).raise_for_status()
    pair = create_pair(client)
    write_evidence(tmp_path, "0000000001")
    client.post(f"/api/strategy-wiki/pairs/{pair}/runs", json={
        "run_id": "0000000001", "sample": "development",
    }).raise_for_status()
    ctx = ToolContext.build(data_dir=tmp_path)
    schemas = {item["function"]["name"] for item in build_tool_schemas() if item.get("type") == "function"}
    assert "search_strategy_wiki" in schemas

    result = await execute_assistant_tool("search_strategy_wiki", {
        "query": "回撤", "symbol": "600406.SH", "strategy_id": "custom_cge_left_pullback",
    }, ctx)
    unrelated = await execute_assistant_tool("search_strategy_wiki", {"symbol": "000001.SZ"}, ctx)

    assert result["ok"] is True
    assert result["result"]["items"][0]["sources"][0]["title"] == "原始回测研究"
    assert result["result"]["items"][0]["sources"][0]["locator"] == "首段"
    assert [(row["run_id"], row["sample"]) for row in result["result"]["backtests"]] == [
        ("0000000001", "development"),
    ]
    assert unrelated["result"]["backtests"] == []


def test_subscription_only_publishes_reusable_strategy_material(client: TestClient, tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import WatchStore, WorkInput
    from app.custom.strategy_wiki.watch_sync import IntakeDecision, save_intake

    base = "/api/strategy-wiki"
    config = {"title": "示例博主", "url": "https://www.douyin.com/user/MS4wLj-test?source=share"}
    creator = client.put(f"{base}/subscriptions", json=config)
    creator.raise_for_status()
    assert creator.json()["url"] == "https://www.douyin.com/user/MS4wLj-test"
    store = WatchStore(tmp_path)
    author = store.due()
    assert author is not None
    old = WorkInput(id="7712000323728323001", title="历史作品")
    relevant = WorkInput(id="7712000323728323002", title="仓位复盘")
    unrelated = WorkInput(id="7712000323728323003", title="周末日常")
    insufficient = WorkInput(id="7712000323728323004", title="无法还原的音频")
    assert store.note_scan(author, [old], None) == 1
    assert store.pending() is None
    works = [old, relevant, unrelated, insufficient]
    assert store.note_scan(author, works, None) == 3
    assert store.note_scan(author, works, None) == 0
    queued = {work.id: work for work in store.recent()}

    save_intake(store, queued[unrelated.id], "周末出门买东西", IntakeDecision(decision="unrelated"))
    save_intake(store, queued[insufficient.id], "00:20 先验证成交成本\n00:41 记录滑点",
                IntakeDecision(decision="needs_review"))
    excerpt = "分批建仓前先验证成交成本，仓位上限控制在10%。\n但这只适用于模拟盘，不适用于实盘。"
    transcript = "00:20 分批建仓前先验证成交成本，仓位上限控制在10%。\n00:41 但这只适用于模拟盘，不适用于实盘。"
    decision = IntakeDecision(
        decision="strategy", body=excerpt.replace("\n", "  "), locator="00:20–00:42", excerpt=excerpt,
    )
    client.put(f"{base}/subscriptions", json={**config, "enabled": False}).raise_for_status()
    save_intake(store, queued[relevant.id], transcript, decision)
    assert client.get(f"{base}/sources").json() == []
    client.put(f"{base}/subscriptions", json=config).raise_for_status()
    save_intake(store, queued[relevant.id], transcript, decision)
    save_intake(store, queued[relevant.id], transcript, decision)

    dashboard = client.get(f"{base}/subscriptions").json()
    assert {work["id"]: work["status"] for work in dashboard["works"]} == {
        relevant.id: "published", unrelated.id: "ignored", insufficient.id: "review",
    }
    sources = client.get(f"{base}/sources").json()
    pages = client.get(f"{base}/pages").json()
    assert [source["url"] for source in sources] == [f"https://www.douyin.com/video/{relevant.id}"]
    assert [page["citations"] for page in pages] == [[{"source_id": sources[0]["id"], "locator": "00:20–00:42"}]]
    assert [(page["title"], page["scope"], page["body"]) for page in pages] == [
        (f"抖音策略原文 · {relevant.id}", "原片转写", excerpt),
    ]
    review_api = f"{base}/subscriptions/works/{insufficient.id}"
    assert "00:41" in client.get(review_api).raise_for_status().json()["transcript"]
    proposal = decision.model_dump(mode="json") | {
        "title": "分批建仓研究", "scope": "日线股票", "body": "人工审阅后，补充分批建仓的成本研究。",
    }
    rejected = client.post(review_api, json={"action": "approve", "proposal": proposal | {"locator": "10:20–10:42"}})
    assert rejected.status_code == 422
    client.post(review_api, json={"action": "approve", "proposal": proposal}).raise_for_status()
    assert {page["slug"] for page in client.get(f"{base}/pages").json()} == {
        f"douyin-{relevant.id}", f"douyin-{insufficient.id}",
    }
    from app.custom.strategy_wiki.reference import ReferenceQuery, search_reference

    found = search_reference(tmp_path, ReferenceQuery(query="分批建仓"))
    origins = {item["slug"]: item["sources"][0] for item in found["items"]}
    assert origins[f"douyin-{relevant.id}"]["provenance_grade"] == "transcript_excerpt_matched"
    assert origins[f"douyin-{relevant.id}"]["excerpt"] == decision.excerpt
    assert origins[f"douyin-{insufficient.id}"]["provenance_grade"] == "human_reviewed"
    assert origins[f"douyin-{insufficient.id}"]["excerpt"] is None
    assert next(item["body"] for item in found["items"] if item["slug"] == f"douyin-{insufficient.id}") == proposal["body"]


def test_subscribe_with_share_link_preserves_existing_settings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.custom.strategy_wiki import watch_browser

    profile = "https://www.douyin.com/user/MS4wLj-test"
    seen = []

    def capture(target: str, job: str, known: list[str]) -> str:
        seen.append(target)
        return watch_browser.ResolvedCreator(title="测试博主", url=profile).model_dump_json()

    monkeypatch.setattr(watch_browser, "_browser_payload", capture)
    endpoint = "/api/strategy-wiki/subscriptions"
    bad = client.post(endpoint, json={"url": "https://www.douyin.com.example.com/video/7712000323728323046"})
    assert bad.status_code == 422
    added = client.post(endpoint, json={"url": "复制打开抖音 https://v.douyin.com/u7hY25exTC4/ 其他分享文字"})
    added.raise_for_status()
    assert added.json()["title"] == "测试博主"
    assert added.json()["interval_hours"] == 6
    assert added.json()["url"] == profile
    client.put(endpoint, json={"title": "已有备注", "url": profile, "enabled": False, "interval_hours": 12}).raise_for_status()
    duplicate = client.post(endpoint, json={"url": "https://www.douyin.com/video/7712000323728323046?from=share"})
    duplicate.raise_for_status()
    assert duplicate.json()["enabled"] is False
    assert duplicate.json()["interval_hours"] == 12
    assert duplicate.json()["title"] == "已有备注"
    assert seen == ["https://v.douyin.com/u7hY25exTC4/", "https://www.douyin.com/video/7712000323728323046"]


def test_historical_backfill_preserves_published_status(client: TestClient, tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    creator = store.save_creator(CreatorInput(title="历史作者", url="https://www.douyin.com/user/history-author"))
    work = WorkInput(id="123456789012345", title="样本策略")
    assert store.record_history(creator, [work], 4, False) == 1
    assert store.record_history(creator, [work], 8, True) == 0
    response = client.post(f"/api/strategy-wiki/subscriptions/{creator.id}/backfill").raise_for_status()
    assert response.json() == {"added": 1, "remaining": 0}
    assert store.pending().id == work.id
    assert store.record_history(creator, [work], 8, True) == 0
    assert store.history_progress()[creator.id] == {"pages": 8, "reached_end": True}
    assert client.post(f"/api/strategy-wiki/subscriptions/{creator.id}/backfill").json()["added"] == 0


@pytest.mark.parametrize("history_before_poll", [True, False])
def test_incremental_poll_and_history_do_not_claim_each_others_works(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history_before_poll: bool,
) -> None:
    from app.custom.strategy_wiki import watch_sync
    from app.custom.strategy_wiki.watch_browser import ProfileDiscovery
    from app.custom.strategy_wiki.watch_store import Creator, PollCursor, WorkInput

    base = "/api/strategy-wiki/subscriptions"
    creator = client.put(base, json={"title": "样本", "url": "https://www.douyin.com/user/history-author"}).json()
    client.app.state.strategy_wiki_watch = watch_sync.LocalWatch(tmp_path)
    baseline = WorkInput(id="7712000323728323001", title="首次可见")
    older = WorkInput(id="7712000323728323000", title="历史")
    fresh = WorkInput(id="7712000323728323002", title="新发布")

    def poll(_creator: Creator, cursor: PollCursor | None) -> ProfileDiscovery:
        known = cursor.ids if cursor else ()
        works = (fresh, older) if baseline.id in known and fresh.id not in known else (() if known else (baseline,))
        return ProfileDiscovery(works=works, pages=0, reached_end=False, head_ids=(baseline.id,))

    def history(_creator: Creator, _pages: int) -> ProfileDiscovery:
        return ProfileDiscovery(works=(fresh, baseline, older), pages=1, reached_end=True)

    monkeypatch.setattr(watch_sync, "readiness", lambda: {"browser": True, "transcriber": False})
    monkeypatch.setattr(watch_sync, "discover", poll)
    monkeypatch.setattr(watch_sync, "discover_history", history)
    endpoint = f"{base}/{creator['id']}"
    assert client.post(f"{endpoint}/check").json() == {"status": "checked", "added": 1}
    if history_before_poll:
        assert client.post(f"{endpoint}/history-scan").json()["added"] == 2
    assert client.post(f"{endpoint}/check").json() == {"status": "checked", "added": 1}
    if not history_before_poll:
        assert client.post(f"{endpoint}/history-scan").json()["added"] == 1
    assert client.post(f"{endpoint}/check").json() == {"status": "checked", "added": 0}
    state = client.get(base).json()
    assert [(row["id"], row["status"]) for row in state["works"]] == [(fresh.id, "queued")]
    assert state["historical_counts"] == {creator["id"]: 2}


def test_legacy_poll_recovers_last_verified_ids_without_consuming_historical_rows(tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    creator = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    seed = WorkInput(id="7712000323728323001", title="首次检查")
    later = WorkInput(id="7712000323728323002", title="历史扫描时已发布")
    store.note_scan(creator, [seed], None)
    store.record_history(creator, [later], 1, False)
    with store.connect(write=True) as db:
        db.execute("DELETE FROM wiki_watch_poll WHERE author_id=?", (creator.id,))

    assert store.known(creator.id) == [seed.id]
    assert store.note_scan(creator, [later], None) == 1
    assert store.known(creator.id) == [later.id, seed.id]
    assert [work.id for work in store.recent()] == [later.id]


@pytest.mark.parametrize("rescan_before_poll", [False, True])
def test_first_history_head_anchors_the_first_incremental_poll(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rescan_before_poll: bool,
) -> None:
    from app.custom.strategy_wiki import watch_sync
    from app.custom.strategy_wiki.watch_browser import ProfileDiscovery
    from app.custom.strategy_wiki.watch_store import Creator, PollCursor, WorkInput

    base = "/api/strategy-wiki/subscriptions"
    creator = client.put(base, json={"title": "样本", "url": "https://www.douyin.com/user/history-author"}).json()
    client.app.state.strategy_wiki_watch = watch_sync.LocalWatch(tmp_path)
    pinned = WorkInput(id="7712000323728323000", title="置顶旧作")
    head = WorkInput(id="7712000323728323001", title="扫描时最新")
    fresh = WorkInput(id="7712000323728323002", title="首次增量检查前发布")
    history_steps = iter([
        ProfileDiscovery(works=(pinned, head), pages=0, reached_end=False, head_ids=(head.id,)),
        ProfileDiscovery(works=(pinned, fresh, head), pages=0, reached_end=False, head_ids=(fresh.id, head.id)),
    ])

    def profile(_creator: Creator, cursor: PollCursor | None) -> ProfileDiscovery:
        known = cursor.ids if cursor else ()
        works = (fresh,) if head.id in known else (pinned, fresh, head)
        return ProfileDiscovery(works=works, pages=0, reached_end=False, head_ids=(head.id, fresh.id),
                                pinned_ids=(pinned.id,))

    def history(_creator: Creator, _pages: int) -> ProfileDiscovery:
        return next(history_steps)

    monkeypatch.setattr(watch_sync, "readiness", lambda: {"browser": True, "transcriber": False})
    monkeypatch.setattr(watch_sync, "discover", profile)
    monkeypatch.setattr(watch_sync, "discover_history", history)
    endpoint = f"{base}/{creator['id']}"
    assert client.post(f"{endpoint}/history-scan").json() == {"added": 2, "pages": 0, "reached_end": False}
    if rescan_before_poll:
        assert client.post(f"{endpoint}/history-scan").json() == {"added": 1, "pages": 0, "reached_end": False}
    assert client.post(f"{endpoint}/check").json() == {"status": "checked", "added": 1}
    state = client.get(base).json()
    assert [(item["id"], item["status"]) for item in state["works"]] == [(fresh.id, "queued")]
    assert state["historical_counts"] == {creator["id"]: 2}


@pytest.mark.parametrize("with_pinned", [False, True], ids=["terminal-empty", "terminal-pinned-only"])
def test_terminal_history_baseline_survives_a_repeat_scan_before_first_poll(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_pinned: bool,
) -> None:
    from app.custom.strategy_wiki import watch_sync
    from app.custom.strategy_wiki.watch_browser import ProfileDiscovery
    from app.custom.strategy_wiki.watch_store import Creator, PollCursor, WorkInput

    base = "/api/strategy-wiki/subscriptions"
    creator = client.put(base, json={"title": "样本", "url": "https://www.douyin.com/user/history-author"}).json()
    watch = watch_sync.LocalWatch(tmp_path)
    client.app.state.strategy_wiki_watch = watch
    pinned = WorkInput(id="7712000323728323003", title="旧置顶")
    fresh = WorkInput(id="7712000323728323002", title="后来发布")
    initial = (pinned,) if with_pinned else ()
    pin_ids = (pinned.id,) if with_pinned else ()

    def profile(_creator: Creator, _cursor: PollCursor | None) -> ProfileDiscovery:
        return ProfileDiscovery(works=(*initial, fresh), pages=0, reached_end=False,
                                head_ids=(fresh.id,), pinned_ids=pin_ids)

    def history(_creator: Creator, _pages: int) -> ProfileDiscovery:
        return ProfileDiscovery(works=initial, pages=0, reached_end=True, pinned_ids=pin_ids)

    monkeypatch.setattr(watch_sync, "readiness", lambda: {"browser": True, "transcriber": False})
    monkeypatch.setattr(watch_sync, "discover", profile)
    monkeypatch.setattr(watch_sync, "discover_history", history)
    endpoint = f"{base}/{creator['id']}"
    assert client.post(f"{endpoint}/history-scan").json() == {
        "added": len(initial), "pages": 0, "reached_end": True,
    }
    account = watch.store.due(creator["id"])
    assert account is not None
    # A second worker can finish a capture it began before the first worker saved the terminal marker.
    assert watch.store.record_history(
        account, (*initial, fresh), 0, True, head_ids=(fresh.id,), pinned_ids=pin_ids,
    ) == 1
    assert client.post(f"{endpoint}/history-scan").json() == {"added": 0, "pages": 0, "reached_end": True}
    assert client.post(f"{endpoint}/check").json() == {"status": "checked", "added": 1}
    state = client.get(base).json()
    assert [(item["id"], item["status"]) for item in state["works"]] == [(fresh.id, "queued")]
    assert state["historical_counts"] == ({creator["id"]: 1} if with_pinned else {})


def test_unreliable_pinned_only_history_does_not_initialize_incremental_poll(tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    author = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    pin = WorkInput(id="7712000323728323003", title="置顶")
    old = WorkInput(id="7712000323728323002", title="停顿期间无法读到的旧作品")
    assert store.record_history(author, [pin], 0, False, pinned_ids=(pin.id,)) == 1
    assert store.note_scan(author, [pin, old], None) == 1
    assert store.pending() is None
    assert store.historical_counts() == {author.id: 2}


@pytest.mark.parametrize("terminal", [False, True], ids=["stalled-pins", "confirmed-terminal-pins"])
def test_normal_poll_keeps_pinned_works_out_of_the_incremental_head(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal: bool,
) -> None:
    from app.custom.strategy_wiki import watch_browser, watch_sync
    from app.custom.strategy_wiki.watch_browser import ProfileDiscovery
    from app.custom.strategy_wiki.watch_store import WorkInput

    base = "/api/strategy-wiki/subscriptions"
    config = client.put(base, json={"title": "作者", "url": "https://www.douyin.com/user/history-author"}).json()
    watch = watch_sync.LocalWatch(tmp_path)
    client.app.state.strategy_wiki_watch = watch
    pin = WorkInput(id="7712000323728323009", title="ID 较大的旧置顶")
    first = WorkInput(id="7712000323728323002", title="第一个普通作品")
    latest = WorkInput(id="7712000323728323003", title="之后发布")
    captures = iter([
        ProfileDiscovery(works=(pin,), pages=0, reached_end=terminal, pinned_ids=(pin.id,)),
        ProfileDiscovery(works=(pin, first), pages=0, reached_end=False, head_ids=(first.id,), pinned_ids=(pin.id,)),
        ProfileDiscovery(works=(latest,), pages=0, reached_end=False, head_ids=(first.id, latest.id)),
    ])

    def capture(_target: str, _job: str, _known: tuple[str, ...], *, high_water: str | None) -> str:
        return next(captures).model_dump_json()

    monkeypatch.setattr(watch_browser, "_browser_payload", capture)
    monkeypatch.setattr(watch_sync, "readiness", lambda: {"browser": True, "transcriber": False})
    endpoint = f"{base}/{config['id']}/check"

    result = client.post(endpoint).raise_for_status().json()
    expected = {"status": "checked", "added": 1} if terminal else {"status": "failed", "added": 0}
    assert result == expected
    assert watch.store.known(config["id"]) == []
    assert bool(watch.store.creators()[0].checked_at) is terminal
    assert watch.store.pending() is None

    assert client.post(endpoint).raise_for_status().json()["status"] == "checked"
    assert watch.store.known(config["id"]) == [first.id]
    assert client.post(endpoint).raise_for_status().json() == {"status": "checked", "added": 1}
    state = client.get(base).raise_for_status().json()
    assert {work["id"] for work in state["works"]} == ({first.id, latest.id} if terminal else {latest.id})
    assert state["historical_counts"] == {config["id"]: 1 if terminal else 2}


def test_terminal_normal_poll_can_replace_a_re_pinned_anchor(tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    author = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    old = WorkInput(id="7712000323728323001", title="原水位")
    latest = WorkInput(id="7712000323728323002", title="新发布")
    assert store.note_scan(author, [old], None) == 1
    assert store.note_scan(author, [latest], None, pinned_ids=(old.id,), reached_end=True) == 1
    assert store.known(author.id) == [latest.id]
    assert [work.id for work in store.recent()] == [latest.id]
    assert store.historical_counts() == {author.id: 1}


def test_re_pinning_does_not_lower_the_persisted_incremental_cutoff(tmp_path: Path) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    author = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    older = WorkInput(id="7712000323728323101", title="旧作品")
    anchor = WorkInput(id="7712000323728323102", title="原水位")
    newer = WorkInput(id="7712000323728323103", title="新发布")

    assert store.note_scan(author, [anchor], None) == 1
    assert store.note_scan(author, [older], None, pinned_ids=(anchor.id,), reached_end=True) == 0
    store = WatchStore(tmp_path)
    cursor = store.poll_cursor(author.id)
    assert cursor is not None
    assert (cursor.high_water, cursor.ids) == (anchor.id, ())
    assert store.note_scan(author, [], "阅读范围不完整") == 0
    assert store.poll_cursor(author.id) == cursor
    assert store.note_scan(author, [older], None, pinned_ids=(anchor.id,), reached_end=True, head_ids=(older.id,)) == 0
    cursor = store.poll_cursor(author.id)
    assert cursor is not None
    assert (cursor.high_water, cursor.ids) == (anchor.id, (older.id,))
    assert store.record_history(author, [older, newer], 1, True, head_ids=(newer.id,)) == 2
    assert store.poll_cursor(author.id) == cursor
    assert store.note_scan(author, [older, newer], None, pinned_ids=(anchor.id,), head_ids=(newer.id, older.id)) == 1
    assert [work.id for work in store.recent()] == [newer.id]
    assert store.historical_counts() == {author.id: 2}


@pytest.mark.parametrize("legacy_shape", ["list", "object", "lost-ordinary"])
def test_legacy_poll_cursor_uses_only_verifiable_ordinary_ids(tmp_path: Path, legacy_shape: str) -> None:
    import json

    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput

    store = WatchStore(tmp_path)
    author = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    older = WorkInput(id="7712000323728323101", title="未归档的旧作品")
    anchor = WorkInput(id="7712000323728323102", title="过去的普通作品")
    newer = WorkInput(id="7712000323728323103", title="之后发布")
    assert store.note_scan(author, [anchor], None) == 1
    if legacy_shape == "list":
        saved = [anchor.id]
    elif legacy_shape == "object":
        saved = {"ids": [anchor.id], "pinned_ids": []}
    else:
        saved = {"ids": [], "pinned_ids": [anchor.id]}
    with store.connect(write=True) as db:
        db.execute("UPDATE wiki_watch_poll SET ids=? WHERE author_id=?", (json.dumps(saved), author.id))

    missing = legacy_shape == "lost-ordinary"
    cursor = store.poll_cursor(author.id)
    assert cursor is not None
    assert cursor.needs_baseline is missing
    assert cursor.high_water == (None if missing else anchor.id)
    assert store.note_scan(author, [older], None, pinned_ids=(anchor.id,), reached_end=True, head_ids=(older.id,)) == int(missing)
    assert store.pending() is None
    assert ("旧水位无法还原" in (store.creators()[0].outcome or "")) is missing
    assert store.note_scan(author, [older, newer], None, pinned_ids=(anchor.id,), reached_end=True) == 1
    assert [work.id for work in store.recent()] == [newer.id]


def test_history_scan_retries_unobserved_depth_after_stall_and_timeout(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.custom.strategy_wiki import watch_sync
    from app.custom.strategy_wiki.watch_browser import LocalCaptureError, ProfileDiscovery
    from app.custom.strategy_wiki.watch_store import Creator, WorkInput

    base = "/api/strategy-wiki/subscriptions"
    creator = client.put(base, json={"title": "样本", "url": "https://www.douyin.com/user/history-author"}).json()
    client.app.state.strategy_wiki_watch = watch_sync.LocalWatch(tmp_path)
    loaded = WorkInput(id="7712000323728323001", title="已读取")
    deeper = WorkInput(id="7712000323728323000", title="恢复后读取")
    calls = []

    def browse(_creator: Creator, pages: int) -> ProfileDiscovery:
        calls.append(pages)
        if len(calls) == 1:
            return ProfileDiscovery(works=(loaded,), pages=1, reached_end=False)
        if len(calls) == 2:
            raise LocalCaptureError("采集超时")
        return ProfileDiscovery(works=(loaded, deeper), pages=2, reached_end=True)

    monkeypatch.setattr(watch_sync, "discover_history", browse)
    endpoint = f"{base}/{creator['id']}/history-scan"
    assert client.post(endpoint).json() == {"added": 1, "pages": 1, "reached_end": False}
    assert client.post(endpoint).status_code == 409
    assert client.get(base).json()["history_progress"][creator["id"]] == {"pages": 1, "reached_end": False}
    assert client.post(endpoint).json() == {"added": 1, "pages": 2, "reached_end": True}
    assert client.post(endpoint).json() == {"added": 0, "pages": 2, "reached_end": True}
    assert calls == [4, 5, 5]


@pytest.mark.parametrize(("transcript", "quote", "body"), [
    ("周末和家人出门旅行，先去买饮料。", "周末和家人出门旅行，先去买饮料。", "先用 20% 仓位买入"),
    ("周末先卖出收藏多年的一个盲盒。", "周末先卖出收藏多年的一个盲盒。", "先卖出手里的股票。"),
    ("仓位上限控制在10%，跌破均线再清仓。", "仓位上限控制在10%，跌破均线再清仓。", "仓位上限控制在20%"),
    ("仓位上限控制在10%，跌破均线再清仓。", "仓位上限控制在10%，跌破均线再清仓。", "止损10%，跌破均线清仓"),
    ("仓位上限控制在10%，跌破均线再清仓。", "止损20%后清仓并重新买入。", "仓位上限控制在10%"),
])
def test_plausible_locator_cannot_publish_unsupported_claims(
    client: TestClient, tmp_path: Path, transcript: str, quote: str, body: str,
) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput
    from app.custom.strategy_wiki.watch_sync import IntakeDecision, save_intake

    store = WatchStore(tmp_path)
    creator = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    store.note_scan(creator, [], None, reached_end=True)
    work = WorkInput(id="7712000323728323001", title="新发布")
    store.note_scan(creator, [work], None)
    decision = IntakeDecision(
        decision="strategy", title="样本观察", scope="日线", body=body, locator="00:20–00:34", excerpt=quote,
    )
    save_intake(store, store.recent()[0], f"00:20 {transcript}", decision)

    base = "/api/strategy-wiki"
    assert client.get(f"{base}/pages").json() == []
    assert client.get(f"{base}/sources").json() == []
    assert [(item["id"], item["status"]) for item in client.get(f"{base}/subscriptions").json()["works"]] == [
        (work.id, "review"),
    ]
    details = client.get(f"{base}/subscriptions/works/{work.id}").json()
    assert details["transcript"] == f"00:20 {transcript}"


@pytest.mark.parametrize(("source", "body", "title", "scope"), [
    pytest.param("若仓位超过20%，先降低仓位。", "若仓位低于20%，先提高仓位。",
                 "抖音策略原文", "原片转写", id="reversed-comparator-and-action"),
    pytest.param("仅在强势市场且仓位未超过20%时，才分批建仓。", "仓位未超过20%时，分批建仓。",
                 "抖音策略原文", "原片转写", id="dropped-market-condition"),
    pytest.param("若回撤达20%，先降低仓位。", "用20%目标收益决定何时降低仓位。",
                 "抖音策略原文", "原片转写", id="reassigned-percentage"),
    pytest.param("若仓位超过20%，先降低仓位。", "若仓位超过20%，先降低仓位。",
                 "建议立刻加仓", "原片转写", id="misleading-title"),
    pytest.param("若仓位超过20%，先降低仓位。", "若仓位超过20%，先降低仓位。",
                 "抖音策略原文", "对所有股票直接执行", id="misleading-scope"),
])
def test_automatic_intake_requires_extractive_body_and_neutral_metadata(
    client: TestClient, tmp_path: Path, source: str, body: str, title: str, scope: str,
) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput
    from app.custom.strategy_wiki.watch_sync import IntakeDecision, save_intake

    store = WatchStore(tmp_path)
    creator = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    store.note_scan(creator, [], None, reached_end=True)
    work = WorkInput(id="7712000323728323001", title="作品")
    store.note_scan(creator, [work], None)
    decision = IntakeDecision(
        decision="strategy", title=title, scope=scope, body=body, locator="00:20–00:34", excerpt=source,
    )
    save_intake(store, store.recent()[0], f"00:20 {source}", decision)

    base = "/api/strategy-wiki"
    assert [(item["id"], item["status"]) for item in client.get(f"{base}/subscriptions").json()["works"]] == [
        (work.id, "review"),
    ]
    assert client.get(f"{base}/pages").json() == []
    assert client.get(f"{base}/sources").json() == []
    assert client.get(f"{base}/subscriptions/works/{work.id}").json()["proposal"]["body"] == body


@pytest.mark.parametrize("stamp", ["00:25 ", ""], ids=["later-segment", "continued-line"])
def test_automatic_intake_cannot_omit_a_later_source_qualifier(
    client: TestClient, tmp_path: Path, stamp: str,
) -> None:
    from app.custom.strategy_wiki.watch_store import CreatorInput, WatchStore, WorkInput
    from app.custom.strategy_wiki.watch_sync import IntakeDecision, save_intake

    store = WatchStore(tmp_path)
    creator = store.save_creator(CreatorInput(title="作者", url="https://www.douyin.com/user/history-author"))
    store.note_scan(creator, [], None, reached_end=True)
    work = WorkInput(id="7712000323728323001", title="作品")
    store.note_scan(creator, [work], None)
    excerpt = "若仓位超过20%，先降低仓位。"
    transcript = f"00:20 {excerpt}\n{stamp}但这只适用于模拟盘，不适用于实盘。"
    save_intake(store, store.recent()[0], transcript, IntakeDecision(
        decision="strategy", body=excerpt, locator="00:20–00:24", excerpt=excerpt,
    ))

    base = "/api/strategy-wiki"
    assert [(item["id"], item["status"]) for item in client.get(f"{base}/subscriptions").json()["works"]] == [
        (work.id, "review"),
    ]
    assert client.get(f"{base}/pages").json() == []
    assert client.get(f"{base}/sources").json() == []
    assert client.get(f"{base}/subscriptions/works/{work.id}").json()["transcript"] == transcript


@pytest.mark.asyncio
async def test_wiki_reference_resolves_linked_revisions_and_available_evidence(
    client: TestClient, tmp_path: Path, wiki_package: PackageInput, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.custom.assistant.tools import ToolContext, execute_assistant_tool
    from app.custom.strategy_wiki import research, store

    base = "/api/strategy-wiki"
    clock = {"now": "2025-09-01T03:00:00+00:00"}
    monkeypatch.setattr(research, "utc_now", lambda: clock["now"])
    monkeypatch.setattr(store, "utc_now", lambda: clock["now"])
    client.post(f"{base}/import", json=wiki_package.model_dump(mode="json")).raise_for_status()
    pair = client.post(f"{base}/pairs", json={
        "symbol": "600406.SH", "strategy_id": "custom_cge_left_pullback",
        "page_slug": "pullback", "hypothesis": "核对旧版方法",
    }).raise_for_status().json()["id"]
    runs = f"{base}/pairs/{pair}/runs"
    execution: dict[str, JsonValue] = {
        "max_exposure_pct": 0.1, "max_positions": 1, "entry_fill": "open_t+1", "exit_fill": "open_t+1",
    }
    write_evidence(tmp_path, "0000000001", config=execution, created_at=clock["now"])
    client.post(runs, json={"run_id": "0000000001", "sample": "development"}).raise_for_status()

    def seal(start: str, end: str) -> dict[str, JsonValue]:
        return client.post(f"{base}/pairs/{pair}/holdout", json={
            "start": start, "end": end, "params": {"drawdown_ratio": 0.2}, "strong": False, "exposure": 0.1,
            "reference_run_id": "0000000001",
        }).raise_for_status().json()

    historical = seal("2025-07-01", "2025-07-31")
    prospective = seal("2025-10-01", "2025-10-31")
    assert (historical["design"], prospective["design"]) == ("historical", "prospective")

    def attach(run_id: str, plan: dict[str, JsonValue]) -> None:
        write_evidence(tmp_path, run_id,
                       config={**execution, "start": plan["start"], "end": plan["end"]},
                       created_at=clock["now"], started_at=clock["now"])
        client.post(runs, json={
            "run_id": run_id, "sample": "holdout", "holdout_plan_id": plan["id"],
        }).raise_for_status()

    clock["now"] = "2025-09-02T03:00:00+00:00"
    attach("0000000002", historical)
    clock["now"] = "2025-11-01T16:30:00+00:00"
    attach("0000000003", prospective)
    clock["now"] = "2025-11-03T03:00:00+00:00"
    client.post(f"{runs}/0000000002/feedback", json={"conclusion": "observe", "note": "后来补记"}).raise_for_status()
    updated = wiki_package.pages[0].model_dump(mode="json") | {"body": "后来的改稿", "expected_revision": 1}
    client.post(f"{base}/pages", json=[updated]).raise_for_status()
    write_evidence(tmp_path, "0000000004", config=execution, created_at=clock["now"],
                   execution_timing={"status": "insufficient"})
    client.post(runs, json={"run_id": "0000000004", "sample": "development"}).raise_for_status()

    ctx = ToolContext.build(data_dir=tmp_path)
    args = {"symbol": "600406.SH", "strategy_id": "custom_cge_left_pullback"}
    early = (await execute_assistant_tool("search_strategy_wiki", args | {"as_of": "2025-11-01"}, ctx))["result"]
    observed = (await execute_assistant_tool("search_strategy_wiki", args | {"as_of": "2025-11-02"}, ctx))["result"]
    latest = (await execute_assistant_tool("search_strategy_wiki", args, ctx))["result"]
    assert [(row["run_id"], row["evidence_grade"]) for row in early["backtests"]] == [
        ("0000000002", "historical_config_frozen_checks_passed"), ("0000000001", "development_checks_passed"),
    ]
    assert early["backtests"][0]["reviews"] == []
    assert [row["run_id"] for row in observed["backtests"]] == ["0000000003", "0000000002"]
    assert observed["backtests"][0]["availability_date"] == "2025-11-02"
    assert observed["backtests"][0]["evidence_grade"] == "prospective_config_frozen_checks_passed"
    assert observed["backtests"][0]["page_slug"] == "pullback"
    assert [(row["slug"], row["revision"], row["body"]) for row in early["items"]] == [
        ("pullback", 1, wiki_package.pages[0].body),
    ]
    assert [row["run_id"] for row in latest["backtests"]] == ["0000000003", "0000000002"]
    assert latest["backtests"][1]["reviews"] == [{"conclusion": "observe", "note": "后来补记"}]
    assert [(row["slug"], row["revision"], row["body"]) for row in latest["items"]] == [("pullback", 2, "后来的改稿")]


@pytest.mark.asyncio
async def test_wiki_dated_lookup_does_not_use_future_or_current_forecast_state(tmp_path: Path) -> None:
    from datetime import date, datetime
    from uuid import UUID

    from app.custom.assistant.tools import ToolContext, execute_assistant_tool
    from app.forecasting.research_evidence import ForecastResearchEvidence, publish_evidence

    first = ForecastResearchEvidence(
        report_id=UUID(int=1), symbol="600406.SH", through=date(2025, 11, 1),
        probability_margin=0.27, settled=72, brier_skill=0.04, normal_lift_pct=1.2,
        stress_lift_pct=0.2, blockers=(), model_version="as-of-model", execution_version="as-of-execution",
        published_at=datetime.fromisoformat("2025-11-01T07:00:00+00:00"),
    )
    second = first.model_copy(update={
        "report_id": UUID(int=2), "through": date(2025, 11, 3),
        "published_at": datetime.fromisoformat("2025-11-03T16:30:00+00:00"),
    })
    publish_evidence(tmp_path, first)
    publish_evidence(tmp_path, second)
    ctx = ToolContext.build(data_dir=tmp_path)

    async def search(day: str) -> dict[str, JsonValue]:
        return (await execute_assistant_tool("search_strategy_wiki", {
            "symbol": "600406.SH", "as_of": day,
        }, ctx))["result"]

    assert "forecast_research" not in await search("2025-10-31")
    old = (await search("2025-11-01"))["forecast_research"]
    assert old["report_id"] == str(first.report_id)
    assert old["blockers"] == []
    assert (await search("2025-11-03"))["forecast_research"]["report_id"] == str(first.report_id)
    assert (await search("2025-11-04"))["forecast_research"]["report_id"] == str(second.report_id)
