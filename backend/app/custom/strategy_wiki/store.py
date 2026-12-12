"""SQLite persistence for immutable sources, revised pages and research feedback."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

from app.market_time import CN_TZ

from .models import Page, PageEdit, Source, SourceDetail, SourceInput

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_pages (
    slug TEXT NOT NULL, revision INTEGER NOT NULL, payload TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (slug, revision)
);
CREATE TABLE IF NOT EXISTS wiki_page_origin (
    slug TEXT NOT NULL, revision INTEGER NOT NULL, source_id TEXT NOT NULL REFERENCES sources(id),
    grade TEXT NOT NULL, excerpt TEXT,
    PRIMARY KEY (slug, revision, source_id),
    FOREIGN KEY (slug, revision) REFERENCES wiki_pages(slug, revision)
);
CREATE TABLE IF NOT EXISTS pairs (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, pair_id TEXT NOT NULL REFERENCES pairs(id),
    payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feedback (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
    payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL, happened_at TEXT NOT NULL
);
"""


class WikiConflictError(ValueError):
    """A recorded input conflicts with an existing version."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def recorded_day(timestamp: str) -> date | None:
    try:
        instant = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return instant.astimezone(CN_TZ).date() if instant.tzinfo is not None else None


def source_id(source: SourceInput) -> str:
    serial = json.dumps(source.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(serial.encode("utf-8")).hexdigest()


def log_event(db: sqlite3.Connection, kind: str, target: str) -> None:
    db.execute("INSERT INTO events (kind, target, happened_at) VALUES (?, ?, ?)", (kind, target, utc_now()))


def save_source(db: sqlite3.Connection, source: SourceInput) -> Source:
    key = source_id(source)
    now = utc_now()
    cursor = db.execute(
        "INSERT OR IGNORE INTO sources VALUES (?, ?, ?)",
        (key, source.model_dump_json(), now),
    )
    if cursor.rowcount:
        log_event(db, "source_added", key)
    stored = db.execute("SELECT created_at FROM sources WHERE id = ?", (key,)).fetchone()
    return Source(id=key, created_at=stored[0], title=source.title, url=source.url)


def current_pages(db: sqlite3.Connection, *, as_of: date | None = None) -> list[Page]:
    if as_of is not None:
        # SQLite offsets use UTC unless the +8h shift is explicit.
        return [
            Page.model_validate_json(row[0]) for row in db.execute(
                """SELECT payload FROM wiki_pages WHERE (slug,revision) IN (
                    SELECT slug,MAX(revision) FROM wiki_pages WHERE DATE(updated_at,'+8 hours')<=? GROUP BY slug
                ) ORDER BY slug""",
                (as_of.isoformat(),),
            )
        ]
    return [
        Page.model_validate_json(row[0])
        for row in db.execute(
            """SELECT payload FROM wiki_pages
               WHERE (slug, revision) IN (SELECT slug, MAX(revision) FROM wiki_pages GROUP BY slug)
               ORDER BY slug"""
        )
    ]


def read_source(db: sqlite3.Connection, key: str) -> SourceDetail:
    row = db.execute("SELECT payload, created_at FROM sources WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    value = SourceInput.model_validate_json(row[0])
    return SourceDetail(id=key, created_at=row[1], **value.model_dump())


def save_pages(db: sqlite3.Connection, edits: Sequence[PageEdit]) -> list[Page]:
    previous = {page.slug: page for page in current_pages(db)}
    slugs = {edit.slug for edit in edits}
    if len(slugs) != len(edits):
        raise ValueError("同一批次包含重复的 Wiki 条目 ID")
    known = previous.keys() | slugs
    saved = []
    for edit in edits:
        old = previous.get(edit.slug)
        proposed = edit.model_dump(exclude={"expected_revision"})
        if old and old.model_dump(exclude={"revision", "updated_at"}) == proposed:
            saved.append(old)
            continue
        if edit.expected_revision != (old.revision if old else 0):
            raise WikiConflictError(f"条目 {edit.slug} 版本已更新，请重新载入")
        if edit.slug in edit.related or any(slug not in known for slug in edit.related):
            raise ValueError(f"条目 {edit.slug} 的关联条目无效")
        for citation in edit.citations:
            if db.execute("SELECT 1 FROM sources WHERE id = ?", (citation.source_id,)).fetchone() is None:
                raise ValueError(f"条目 {edit.slug} 引用了未归档的资料")
        now = utc_now()
        page = Page(**proposed, revision=edit.expected_revision + 1, updated_at=now)
        db.execute(
            "INSERT INTO wiki_pages VALUES (?, ?, ?, ?)",
            (page.slug, page.revision, page.model_dump_json(), now),
        )
        log_event(db, "page_revised", page.slug)
        saved.append(page)
    return saved


class WikiStore:
    extra_schema = ""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / "strategy_wiki" / "wiki.sqlite3"

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript(_SCHEMA + self.extra_schema)
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def sources(self) -> list[Source]:
        with self.connect() as db:
            return [
                Source(id=key, created_at=created_at, title=value.title, url=value.url)
                for key, payload, created_at in db.execute(
                    "SELECT id, payload, created_at FROM sources ORDER BY created_at DESC, id"
                )
                for value in (SourceInput.model_validate_json(payload),)
            ]

    def search(self, query: str, *, as_of: date | None = None) -> list[Page]:
        words = query.casefold().split()
        with self.connect() as db:
            return [
                page for page in current_pages(db, as_of=as_of)
                if all(word in f"{page.slug} {page.title} {page.scope} {page.body}".casefold()
                       for word in words)
            ]
