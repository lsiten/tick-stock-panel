"""Workbench endpoints for the wiki and its stock/strategy research records."""

import sqlite3
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field, ValidationError

from app.api.auth import require_management
from app.services.ai_provider import ai_configured

from .draft import propose
from .models import (
    DraftRequest,
    Feedback,
    FeedbackInput,
    HoldoutPlan,
    HoldoutSpec,
    PackageInput,
    Page,
    PageEdit,
    Pair,
    Record,
    RunId,
    RunInput,
    Source,
    SourceDetail,
    SourceInput,
)
from .research import PairRecord, ResearchStore, RunRecord
from .store import WikiConflictError, current_pages, read_source, save_pages, save_source
from .watch_browser import CreatorLink, LocalCaptureError, readiness, resolve_creator
from .watch_store import AuthorId, Creator, CreatorInput, VideoId, WatchStore
from .watch_sync import IntakeDecision, LocalWatch, review_details, review_work

router = APIRouter(prefix="/api/strategy-wiki", tags=["strategy-wiki"])
_MANAGE = [Depends(require_management)]


def _store(request: Request) -> ResearchStore:
    return ResearchStore(request.app.state.repo.store.data_dir)


@router.get("/pages")
def pages(request: Request, q: Annotated[str, Query(max_length=120)] = "") -> list[Page]:
    return _store(request).search(q)


@router.get("/pages/{slug}/history")
def page_history(slug: str, request: Request) -> list[Page]:
    with _store(request).connect() as db:
        return [Page.model_validate_json(row[0]) for row in db.execute(
            "SELECT payload FROM wiki_pages WHERE slug = ? ORDER BY revision DESC", (slug,),
        )]


@router.get("/sources")
def sources(request: Request) -> list[Source]:
    return _store(request).sources()


@router.get("/sources/{source_id}")
def source_detail(source_id: str, request: Request) -> SourceDetail:
    try:
        with _store(request).connect() as db:
            return read_source(db, source_id)
    except KeyError as exc:
        raise HTTPException(404, "未找到归档资料") from exc


@router.post("/sources", dependencies=_MANAGE)
def add_source(body: SourceInput, request: Request) -> Source:
    with _store(request).connect(write=True) as db:
        return save_source(db, body)


@router.post("/draft", dependencies=_MANAGE)
async def draft(body: DraftRequest, request: Request) -> list[PageEdit]:
    if not ai_configured():
        raise HTTPException(409, "请在 AI 设置中配置模型，或手动导入已审核条目")
    try:
        return await propose(_store(request), body)
    except KeyError as exc:
        raise HTTPException(404, "未找到归档资料") from exc
    except (ValidationError, ValueError) as exc:
        raise HTTPException(422, "模型没有返回符合 Wiki 规则的草稿") from exc
    except (RuntimeError, TimeoutError) as exc:
        raise HTTPException(502, "模型生成失败，已归档的资料可以再次使用") from exc


@router.post("/pages", dependencies=_MANAGE)
def revise(
    body: Annotated[list[PageEdit], Field(min_length=1, max_length=100)], request: Request,
) -> list[Page]:
    try:
        with _store(request).connect(write=True) as db:
            return save_pages(db, body)
    except WikiConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/import", dependencies=_MANAGE)
def import_package(body: PackageInput, request: Request) -> list[Page]:
    try:
        with _store(request).connect(write=True) as db:
            save_source(db, body.source)
            return save_pages(db, body.pages)
    except WikiConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/lint")
def lint(request: Request) -> dict[str, list[str]]:
    with _store(request).connect() as db:
        pages = current_pages(db)
        slugs = {page.slug for page in pages}
        sources = {row[0] for row in db.execute("SELECT id FROM sources")}
    cited = {ref.source_id for page in pages for ref in page.citations}
    linked = {target for page in pages for target in page.related}
    return {
        "broken_sources": sorted(cited - sources),
        "broken_pages": sorted(linked - slugs),
        "unused_sources": sorted(sources - cited),
        "isolated_pages": sorted(page.slug for page in pages if page.slug not in linked and not page.related),
    }


@router.get("/events")
def events(request: Request) -> list[dict[str, str]]:
    with _store(request).connect() as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT kind, target, happened_at FROM events ORDER BY id DESC LIMIT 100",
        )]


@router.get("/pairs")
def pairs(request: Request) -> list[PairRecord]:
    return _store(request).pairs()


@router.post("/pairs", dependencies=_MANAGE)
def create_pair(body: Pair, request: Request) -> PairRecord:
    engine = request.app.state.strategy_engine
    if not engine.has(body.strategy_id):
        raise HTTPException(422, "策略不存在，请先导入策略")
    strategy = engine.get(body.strategy_id)
    if body.asset_type not in strategy.meta["asset_types"] or "1d" not in strategy.meta["timeframes"]:
        raise HTTPException(422, "请选择支持该资产的日线策略")
    try:
        return _store(request).create_pair(body)
    except WikiConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/pairs/{pair_id}/runs")
def runs(pair_id: UUID, request: Request) -> list[RunRecord]:
    try:
        return _store(request).runs(pair_id)
    except KeyError as exc:
        raise HTTPException(404, "研究配对不存在") from exc


@router.post("/pairs/{pair_id}/runs", dependencies=_MANAGE)
def attach(pair_id: UUID, body: RunInput, request: Request) -> RunRecord:
    try:
        return _store(request).attach(pair_id, body, request.app.state.repo.store.data_dir)
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(404, "研究配对或已保存的回测证据不存在") from exc
    except WikiConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(422, "回测证据不包含可验证的单标的配置") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/pairs/{pair_id}/holdout", dependencies=_MANAGE)
def seal_holdout(pair_id: UUID, body: HoldoutSpec, request: Request) -> HoldoutPlan:
    try:
        return _store(request).seal_holdout(pair_id, body)
    except KeyError as exc:
        raise HTTPException(404, "研究配对不存在") from exc
    except WikiConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/pairs/{pair_id}/runs/{run_id}/feedback", dependencies=_MANAGE)
def feedback(pair_id: UUID, run_id: RunId, body: FeedbackInput, request: Request) -> Feedback:
    try:
        return _store(request).review(pair_id, run_id, body)
    except KeyError as exc:
        raise HTTPException(404, "该配对中没有这次回测") from exc


@router.get("/subscriptions")
def subscriptions(request: Request) -> dict:
    data_dir = request.app.state.repo.store.data_dir
    store = WatchStore(data_dir)
    return {
        "creators": store.creators(),
        "works": store.recent(),
        "queue": store.queue_status(),
        "historical_counts": store.historical_counts(),
        "history_progress": store.history_progress(),
        "capabilities": {**readiness(), "model": ai_configured(), "schedule": bool(
            getattr(request.app.state, "strategy_wiki_watch", None),
        )},
    }


class WorkReview(Record):
    action: Literal["approve", "ignore", "retry"]
    proposal: IntakeDecision | None = None


@router.get("/subscriptions/works/{video_id}", dependencies=_MANAGE)
def get_work_review(video_id: VideoId, request: Request) -> dict:
    details = review_details(WatchStore(request.app.state.repo.store.data_dir), video_id)
    if details is None:
        raise HTTPException(404, "暂无可审核的转写")
    return details


@router.post("/subscriptions/works/{video_id}", dependencies=_MANAGE)
def update_work_review(video_id: VideoId, body: WorkReview, request: Request) -> dict:
    try:
        review_work(WatchStore(request.app.state.repo.store.data_dir), video_id, body.action, body.proposal)
    except KeyError as exc:
        raise HTTPException(409, "作品状态已变化，请刷新") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"updated": True}


@router.put("/subscriptions", dependencies=_MANAGE)
def save_subscription(body: CreatorInput, request: Request) -> Creator:
    return WatchStore(request.app.state.repo.store.data_dir).save_creator(body)


@router.post("/subscriptions", dependencies=_MANAGE)
def add_subscription(body: CreatorLink, request: Request) -> Creator:
    try:
        author = resolve_creator(body)
        config = CreatorInput(url=author.url, title=author.title)
    except ValueError as exc:
        raise HTTPException(422, "请粘贴一个有效的抖音主页、视频或分享链接") from exc
    except LocalCaptureError as exc:
        raise HTTPException(503, str(exc)) from exc
    return WatchStore(request.app.state.repo.store.data_dir).save_creator(config, replace=False)


@router.post("/subscriptions/{author_id}/check", dependencies=_MANAGE)
async def check_subscription(author_id: AuthorId, request: Request) -> dict[str, str | int]:
    watch = getattr(request.app.state, "strategy_wiki_watch", None)
    if not isinstance(watch, LocalWatch):
        raise HTTPException(503, "本机检查服务尚未启动")
    return await watch.check(author_id)


@router.post("/subscriptions/{author_id}/backfill", dependencies=_MANAGE)
def queue_subscription_history(author_id: AuthorId, request: Request) -> dict[str, int]:
    store = WatchStore(request.app.state.repo.store.data_dir)
    try:
        added = store.enqueue_history(author_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"added": added, "remaining": store.historical_counts().get(author_id, 0)}


@router.post("/subscriptions/{author_id}/history-scan", dependencies=_MANAGE)
async def scan_subscription_history(author_id: AuthorId, request: Request) -> dict[str, int | bool]:
    watch = getattr(request.app.state, "strategy_wiki_watch", None)
    if not isinstance(watch, LocalWatch):
        raise HTTPException(503, "本机检查服务尚未启动")
    try:
        return await watch.scan_history(author_id)
    except (LocalCaptureError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
