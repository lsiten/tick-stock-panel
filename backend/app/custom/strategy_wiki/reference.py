"""Read-only Wiki evidence for workbench agents."""

from datetime import date, datetime, time, timedelta
from pathlib import Path

from pydantic import Field, JsonValue

from app.forecasting.research_evidence import read_current_evidence, read_evidence
from app.market_time import CN_TZ, cn_today

from .models import Record
from .reference_evidence import run_feedback_context
from .research import ResearchStore
from .store import current_pages, read_source, recorded_day


class ReferenceQuery(Record):
    query: str = Field(default="", max_length=120)
    symbol: str = Field(default="", max_length=12)
    strategy_id: str = Field(default="", max_length=128)
    as_of: date | None = None


def search_reference(data_dir: Path, request: ReferenceQuery) -> dict[str, JsonValue]:
    """Return sourced pages and evidence restricted to the requested symbol."""
    words = request.query.casefold().split()
    symbol = request.symbol.strip().upper()
    as_of = request.as_of or cn_today()
    comparison = None
    if symbol and not request.strategy_id:
        if request.as_of is None:
            comparison = read_current_evidence(data_dir, symbol, as_of)
        else:
            next_day = as_of + timedelta(days=1) if as_of < date.max else date.max
            comparison = read_evidence(data_dir, symbol, next_day, as_of=datetime.combine(as_of, time.max, CN_TZ))
    extra = {"forecast_research": comparison.model_dump(mode="json")} if comparison is not None else {}
    if request.as_of is not None:
        extra["as_of"] = as_of.isoformat()
    store = ResearchStore(data_dir)
    if not store.path.exists():
        return {"items": [], "backtests": [], **extra}
    pairs = [
        pair for pair in store.pairs()
        if pair.symbol == symbol and (not request.strategy_id or pair.strategy_id == request.strategy_id)
        and (created := recorded_day(pair.created_at)) is not None and created <= as_of
    ] if symbol else []
    linked = {pair.page_slug for pair in pairs if pair.page_slug}
    items = []
    with store.connect() as db:
        visible = current_pages(db, as_of=as_of)
        pages = {page.slug: page for page in visible}
        matches = [
            page for page in visible
            if page.slug in linked or (
                (words or not symbol)
                and all(word in f"{page.slug} {page.title} {page.scope} {page.body}".casefold() for word in words)
            )
        ]
        for page in sorted(matches, key=lambda page: page.slug not in linked):
            sources = []
            for ref in page.citations:
                source = read_source(db, ref.source_id)
                archived = recorded_day(source.created_at)
                if archived is None or archived > as_of:
                    continue
                provenance = db.execute(
                    "SELECT grade,excerpt FROM wiki_page_origin WHERE slug=? AND revision=? AND source_id=?",
                    (page.slug, page.revision, source.id),
                ).fetchone()
                sources.append({
                    "source_id": source.id, "locator": ref.locator,
                    "title": source.title, "url": str(source.url) if source.url else None,
                    "archived_at": source.created_at,
                    "provenance_grade": provenance[0] if provenance else "archived_reference",
                    "excerpt": provenance[1] if provenance else None,
                })
            if len(sources) != len(page.citations):
                continue
            item = page.model_dump(mode="json", exclude={"citations", "related"})
            item["body"] = page.body[:1800]
            item["excerpt_truncated"] = len(page.body) > 1800
            item["sources"] = sources
            item["related"] = [slug for slug in page.related if slug in pages]
            items.append(item)
            if len(items) == 6:
                break
    return {"items": items, "backtests": run_feedback_context(pairs, store, as_of=as_of), **extra}
