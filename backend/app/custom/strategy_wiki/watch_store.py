"""Keep local creator subscriptions and the seen-work ledger."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, StringConstraints, field_validator

from .models import Record, Title
from .store import WikiStore, log_event, utc_now

AuthorId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{6,160}$")]
VideoId = Annotated[str, StringConstraints(pattern=r"^[0-9]{12,24}$")]

WATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS wiki_watch_creators (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, enabled INTEGER NOT NULL,
    next_check TEXT NOT NULL, checked_at TEXT, outcome TEXT
);
CREATE TABLE IF NOT EXISTS wiki_watch_works (
    id TEXT PRIMARY KEY, author_id TEXT NOT NULL REFERENCES wiki_watch_creators(id),
    payload TEXT NOT NULL, status TEXT NOT NULL, discovered_at TEXT NOT NULL,
    retry_at TEXT NOT NULL, detail TEXT, page_slug TEXT
);
CREATE INDEX IF NOT EXISTS wiki_watch_due ON wiki_watch_creators(enabled, next_check);
CREATE INDEX IF NOT EXISTS wiki_watch_queue ON wiki_watch_works(status, retry_at, discovered_at);
CREATE TABLE IF NOT EXISTS wiki_watch_reviews (
    work_id TEXT PRIMARY KEY REFERENCES wiki_watch_works(id),
    transcript TEXT NOT NULL, proposal TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_watch_history_capture (
    author_id TEXT PRIMARY KEY REFERENCES wiki_watch_creators(id),
    pages INTEGER NOT NULL, reached_end INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wiki_watch_poll (
    author_id TEXT PRIMARY KEY REFERENCES wiki_watch_creators(id),
    ids TEXT NOT NULL
);
"""


class CreatorInput(Record):
    title: Title
    url: str = Field(max_length=512)
    enabled: bool = True
    interval_hours: int = Field(default=6, ge=1, le=168)

    @field_validator("url")
    @classmethod
    def validate_profile(cls, url: str) -> str:
        """Only accept canonical HTTPS pages on Douyin's public profile host."""
        import re

        parsed = urlsplit(url.strip())
        if (
            parsed.scheme != "https" or parsed.netloc != "www.douyin.com"
            or re.fullmatch(r"/user/[A-Za-z0-9_-]{6,160}/?", parsed.path) is None
        ):
            raise ValueError("请填写抖音博主的个人主页地址")
        return f"https://www.douyin.com{parsed.path.rstrip('/')}"


class Creator(CreatorInput):
    id: AuthorId
    checked_at: str | None = None
    outcome: str | None = None
    next_check: str | None = None


class WorkInput(Record):
    id: VideoId
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=900)]


class Work(WorkInput):
    author_id: AuthorId
    status: Literal["seen", "queued", "ignored", "published", "retry", "review"]
    discovered_at: str
    detail: str | None = None
    page_slug: str | None = None


class PollCursor(Record):
    ids: tuple[VideoId, ...] = ()
    pinned_ids: tuple[VideoId, ...] = ()
    high_water: VideoId | None = None

    @property
    def needs_baseline(self) -> bool:
        return "high_water" not in self.model_fields_set


class WatchStore(WikiStore):
    extra_schema = WATCH_SCHEMA

    def save_creator(self, config: CreatorInput, *, replace: bool = True) -> Creator:
        key = config.url.rsplit("/", 1)[-1]
        with self.connect(write=True) as db:
            conflict = (
                "DO UPDATE SET payload=excluded.payload, enabled=excluded.enabled, next_check=excluded.next_check"
                if replace else "DO NOTHING"
            )
            cursor = db.execute(
                f"""INSERT INTO wiki_watch_creators(id,payload,enabled,next_check) VALUES(?,?,?,?)
                    ON CONFLICT(id) {conflict}""",
                (key, config.model_dump_json(), config.enabled, utc_now()),
            )
            payload, checked, outcome = db.execute(
                "SELECT payload,checked_at,outcome FROM wiki_watch_creators WHERE id=?", (key,),
            ).fetchone()
            if cursor.rowcount:
                log_event(db, "creator_saved", key)
        return Creator(**CreatorInput.model_validate_json(payload).model_dump(),
                       id=key, checked_at=checked, outcome=outcome)

    def creators(self) -> list[Creator]:
        with self.connect() as db:
            return [
                Creator(**CreatorInput.model_validate_json(payload).model_dump(),
                        id=key, checked_at=checked, outcome=outcome, next_check=next_check)
                for key, payload, checked, outcome, next_check in db.execute(
                    "SELECT id,payload,checked_at,outcome,next_check FROM wiki_watch_creators ORDER BY id",
                )
            ]

    def due(self, author_id: str | None = None) -> Creator | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT id,payload,checked_at,outcome FROM wiki_watch_creators
                   WHERE enabled=1 AND ((? IS NULL AND next_check<=?) OR id=?)
                   ORDER BY next_check,id LIMIT 1""",
                (author_id, utc_now(), author_id),
            ).fetchone()
        if row is None:
            return None
        key, payload, checked, outcome = row
        return Creator(**CreatorInput.model_validate_json(payload).model_dump(),
                       id=key, checked_at=checked, outcome=outcome)

    def note_scan(
        self, creator: Creator, works: Sequence[WorkInput], error: str | None, *,
        pinned_ids: Sequence[str] = (), reached_end: bool = False, head_ids: Sequence[str] = (),
    ) -> int:
        """Atomically advance the poll cursor and record newly observed IDs."""
        now = datetime.now(UTC)
        with self.connect(write=True) as db:
            current = db.execute(
                "SELECT enabled,checked_at FROM wiki_watch_creators WHERE id=?", (creator.id,),
            ).fetchone()
            if current is None or not current[0]:
                return 0
            poll = self._poll_cursor(db, creator.id)
            first_scan = poll is None or poll.needs_baseline
            poll = poll or PollCursor()
            pinned = set(pinned_ids)
            ids = set(poll.ids) - pinned
            excluded = set(poll.pinned_ids)
            high_water = poll.high_water or max(poll.ids, key=int, default=None)
            newest = int(high_water or "0")
            if first_scan and not reached_end and all(work.id in pinned for work in works):
                error = error or "尚未读取到普通作品或主页终点，等待重试"
            count = 0
            if error is None:
                for work in works:
                    if work.id in excluded or int(work.id) <= newest:
                        continue
                    if work.id not in pinned:
                        ids.add(work.id)
                    cursor = db.execute(
                        """INSERT INTO wiki_watch_works
                           (id,author_id,payload,status,discovered_at,retry_at) VALUES(?,?,?,?,?,?)
                           ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,status='queued',
                               retry_at=excluded.retry_at,detail=NULL
                           WHERE wiki_watch_works.author_id=excluded.author_id
                             AND wiki_watch_works.status='seen' AND excluded.status='queued'""",
                        (work.id, creator.id, work.model_dump_json(), "seen" if first_scan else "queued",
                         now.isoformat(), now.isoformat()),
                    )
                    count += cursor.rowcount
                excluded.update(pinned if first_scan else pinned.intersection(poll.ids))
                if reached_end:
                    ids.update(set(head_ids) - pinned - excluded)
                candidate = max(ids, key=int, default=None)
                if candidate is not None and int(candidate) > newest:
                    high_water = candidate
                db.execute(
                    """INSERT INTO wiki_watch_poll VALUES(?,?)
                       ON CONFLICT(author_id) DO UPDATE SET ids=excluded.ids""",
                    (creator.id, PollCursor(
                        ids=tuple(sorted(ids, key=int, reverse=True)[:200]),
                        pinned_ids=tuple(sorted(excluded, key=int)),
                        high_water=high_water,
                    ).model_dump_json()),
                )
            baseline_count = len({work.id for work in works})
            note = error or (
                f"发现 {count} 个新作品" if not first_scan else (
                    f"旧水位无法还原，重新记录 {baseline_count} 个当前可见作品，可从历史补录"
                    if current[1] else f"建立增量检查水位，记录 {baseline_count} 个已发布作品"
                )
            )
            checked_at = current[1] if error else now.isoformat()
            interval = 1 if error else creator.interval_hours
            db.execute(
                "UPDATE wiki_watch_creators SET next_check=?,checked_at=?,outcome=? WHERE id=?",
                ((now + timedelta(hours=interval)).isoformat(), checked_at, note, creator.id),
            )
        return count

    def known(self, author_id: str) -> list[str]:
        cursor = self.poll_cursor(author_id)
        return list(cursor.ids) if cursor is not None else []

    def poll_cursor(self, author_id: str) -> PollCursor | None:
        with self.connect() as db:
            return self._poll_cursor(db, author_id)

    def historical_counts(self) -> dict[str, int]:
        with self.connect() as db:
            return dict(db.execute(
                "SELECT author_id, COUNT(*) FROM wiki_watch_works WHERE status='seen' GROUP BY author_id",
            ))

    def history_progress(self) -> dict[str, dict[str, int | bool]]:
        with self.connect() as db:
            return {author: {"pages": pages, "reached_end": bool(reached)}
                    for author, pages, reached in db.execute(
                        "SELECT author_id,pages,reached_end FROM wiki_watch_history_capture",
                    )}

    def record_history(
        self, creator: Creator, works: Sequence[WorkInput], pages: int, reached_end: bool, *,
        head_ids: Sequence[str] = (), pinned_ids: Sequence[str] = (),
    ) -> int:
        with self.connect(write=True) as db:
            current = db.execute(
                "SELECT enabled,checked_at FROM wiki_watch_creators WHERE id=?", (creator.id,),
            ).fetchone()
            if current is None or not current[0]:
                return 0
            now = utc_now()
            count = 0
            for work in works:
                count += db.execute(
                    """INSERT OR IGNORE INTO wiki_watch_works(id,author_id,payload,status,discovered_at,retry_at)
                       VALUES(?,?,?,'seen',?,?)""",
                    (work.id, creator.id, work.model_dump_json(), now, now),
                ).rowcount
            if current[1] is None:
                discovered = {work.id for work in works}
                pinned = set(pinned_ids) & discovered
                baseline = (set(head_ids) & discovered) - pinned
                # A terminal empty head is a durable baseline; pinned works only exclude exact IDs.
                if baseline or (reached_end and discovered == pinned):
                    db.execute(
                        "INSERT OR IGNORE INTO wiki_watch_poll VALUES(?,?)",
                        (creator.id, PollCursor(
                            ids=tuple(sorted(baseline, key=int, reverse=True)[:200]),
                            pinned_ids=tuple(sorted(pinned, key=int)),
                            high_water=max(baseline, key=int, default=None),
                        ).model_dump_json()),
                    )
            db.execute(
                """INSERT INTO wiki_watch_history_capture VALUES(?,?,?)
                   ON CONFLICT(author_id) DO UPDATE SET
                       pages=MAX(pages,excluded.pages),reached_end=MAX(reached_end,excluded.reached_end)""",
                (creator.id, pages, reached_end),
            )
            return count

    def enqueue_history(self, author_id: str, *, batch: int = 25) -> int:
        """Resume an explicit historical import without touching processed works."""
        with self.connect(write=True) as db:
            creator = db.execute(
                "SELECT enabled FROM wiki_watch_creators WHERE id=?", (author_id,),
            ).fetchone()
            if creator is None or not creator[0]:
                raise ValueError("请先启用需要补录的博主")
            now = utc_now()
            return db.execute(
                """UPDATE wiki_watch_works SET status='queued',retry_at=?,detail=NULL
                   WHERE id IN (
                     SELECT id FROM wiki_watch_works WHERE author_id=? AND status='seen'
                     ORDER BY id DESC LIMIT ?
                   )""",
                (now, author_id, batch),
            ).rowcount

    def pending(self) -> Work | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT w.payload,w.author_id,w.status,w.discovered_at,w.detail,w.page_slug
                   FROM wiki_watch_works w JOIN wiki_watch_creators a ON w.author_id=a.id
                   WHERE a.enabled=1 AND w.status IN ('queued','retry') AND w.retry_at<=?
                   ORDER BY w.retry_at,w.id LIMIT 1""",
                (utc_now(),),
            ).fetchone()
        return _work(row) if row else None

    def recent(self) -> list[Work]:
        with self.connect() as db:
            return [
                _work(row) for row in db.execute(
                    """SELECT payload,author_id,status,discovered_at,detail,page_slug
                       FROM wiki_watch_works WHERE status<>'seen'
                       ORDER BY CASE status WHEN 'review' THEN 0 WHEN 'retry' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,
                       discovered_at DESC,id DESC LIMIT 50""",
                )
            ]

    def queue_status(self) -> dict[str, int | str | None]:
        with self.connect() as db:
            queued, oldest = db.execute(
                """SELECT COUNT(*),MIN(discovered_at) FROM wiki_watch_works
                   WHERE status IN ('queued','retry','review')""",
            ).fetchone()
            overdue = db.execute(
                "SELECT COUNT(*) FROM wiki_watch_creators WHERE enabled=1 AND next_check<=?", (utc_now(),),
            ).fetchone()[0]
        return {"pending": queued, "oldest_at": oldest, "overdue": overdue}

    @staticmethod
    def _poll_cursor(db: sqlite3.Connection, author_id: str) -> PollCursor | None:
        row = db.execute(
            """SELECT p.ids,a.checked_at FROM wiki_watch_poll p
               JOIN wiki_watch_creators a ON a.id=p.author_id WHERE p.author_id=?""",
            (author_id,),
        ).fetchone()
        if row is not None:
            saved = json.loads(row[0])
            cursor = PollCursor(ids=tuple(saved)) if isinstance(saved, list) else PollCursor.model_validate(saved)
            if not cursor.needs_baseline:
                return cursor
            high_water = max(cursor.ids, key=int, default=None)
            # Old checked cursors cannot distinguish original pins from a lost ordinary high-water mark.
            if row[1] and any(int(pin) > int(high_water or "0") for pin in cursor.pinned_ids):
                return cursor
            return cursor.model_copy(update={"high_water": high_water})
        # Legacy databases only prove poll membership when the discovery stamp matches the check.
        legacy = [row[0] for row in db.execute(
            """SELECT w.id FROM wiki_watch_works w JOIN wiki_watch_creators a ON w.author_id=a.id
               WHERE a.id=? AND w.discovered_at=a.checked_at ORDER BY LENGTH(w.id) DESC,w.id DESC LIMIT 200""",
            (author_id,),
        )]
        return PollCursor(ids=tuple(legacy), high_water=max(legacy, key=int)) if legacy else None


def _work(row: tuple[str, str, str, str, str | None, str | None]) -> Work:
    payload, author, status, discovered, detail, page = row
    return Work(**WorkInput.model_validate_json(payload).model_dump(), author_id=author, status=status,
                discovered_at=discovered, detail=detail, page_slug=page)
