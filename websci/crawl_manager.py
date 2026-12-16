"""Crawl job management: lifecycle, persistence, and statistics."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from websci.config import AppConfig
from websci.crawler import CrawlEvent, PlaywrightFetcher, crawl_pending_urls
from websci.frontier import Frontier, FrontierError, normalize_url
from websci.indexer import PageIndexer
from websci.logging_utils import get_logger
from websci.scraper import Scraper
from websci.storage import PageStorage

logger = get_logger(__name__)

JOB_STATUS_QUEUED = "queued"
JOB_STATUS_RUNNING = "running"
JOB_STATUS_COMPLETED = "completed"
JOB_STATUS_FAILED = "failed"
ACTIVE_JOB_STATUSES = (JOB_STATUS_QUEUED, JOB_STATUS_RUNNING)

URL_CATEGORY_INDEXED = "indexed"
URL_CATEGORY_DUPLICATE = "duplicate"
URL_CATEGORY_SKIPPED = "skipped"
URL_CATEGORY_FAILED = "failed"
URL_CATEGORY_NEW = "new"
URL_CATEGORY_UPDATED = "updated"
URL_CATEGORY_UNCHANGED = "unchanged"
RESULT_KEYS = {
    URL_CATEGORY_INDEXED: "indexed",
    URL_CATEGORY_DUPLICATE: "duplicates",
    URL_CATEGORY_SKIPPED: "skipped",
    URL_CATEGORY_FAILED: "failed",
    URL_CATEGORY_NEW: "new",
    URL_CATEGORY_UPDATED: "updated",
    URL_CATEGORY_UNCHANGED: "unchanged",
}

REASON_ROBOTS_DISALLOWED = "robots_disallowed"
REASON_EXTRACTION_SKIPPED = "extraction_below_min_text_length"


class CrawlManagerError(ValueError):
    """Raised when a crawl request is invalid."""


class CrawlAlreadyRunningError(CrawlManagerError):
    """Raised when a second concurrent crawl is requested."""


@dataclass
class CrawlJob:
    job_id: str
    status: str
    seeds: list[str]
    start_time: str | None
    end_time: str | None
    duration_seconds: float | None
    current_url: str | None
    pages_discovered: int
    pages_crawled: int
    pages_indexed: int
    duplicates: int
    skipped: int
    failed: int
    created_at: str
    error: str | None = None
    new_pages: int = 0
    updated_pages: int = 0
    unchanged_pages: int = 0

    @property
    def elapsed_seconds(self) -> float | None:
        if self.status not in ACTIVE_JOB_STATUSES:
            return self.duration_seconds
        if self.start_time is None:
            return None
        started = datetime.fromisoformat(self.start_time)
        return (datetime.now(UTC) - started).total_seconds()

    def to_dict(self) -> dict[str, Any]:
        elapsed = self.elapsed_seconds
        return {
            "job_id": self.job_id,
            "status": self.status,
            "seeds": list(self.seeds),
            "start_time": self.start_time,
            "end_time": self.end_time,
            "duration_seconds": (
                round(self.duration_seconds, 1)
                if self.duration_seconds is not None
                else None
            ),
            "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
            "current_url": self.current_url,
            "statistics": {
                "pages_discovered": self.pages_discovered,
                "pages_crawled": self.pages_crawled,
                "pages_indexed": self.pages_indexed,
                "new_pages": self.new_pages,
                "updated_pages": self.updated_pages,
                "unchanged_pages": self.unchanged_pages,
                "duplicates": self.duplicates,
                "skipped": self.skipped,
                "failed": self.failed,
            },
            "created_at": self.created_at,
            "error": self.error,
        }


class CrawlManager:
    """Owns the crawl lifecycle: start, guard, track, summarize."""

    def __init__(self, config: AppConfig, project_root: str | Path):
        self.config = config
        self.project_root = Path(project_root).resolve()
        self.db_path = self.project_root / "data" / "db.sqlite"
        self.raw_dir = self.project_root / "data" / "raw"
        self._active_task: asyncio.Task | None = None
        self._start_lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._initialize_db()
        self._recover_interrupted_jobs()

    # ------------------------------------------------------------------ db

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_db(self) -> None:
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS crawl_jobs (
                    job_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    seeds TEXT NOT NULL,
                    start_time TIMESTAMP,
                    end_time TIMESTAMP,
                    duration_seconds REAL,
                    current_url TEXT,
                    pages_discovered INTEGER NOT NULL DEFAULT 0,
                    pages_crawled INTEGER NOT NULL DEFAULT 0,
                    pages_indexed INTEGER NOT NULL DEFAULT 0,
                    duplicates INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP NOT NULL,
                    error TEXT,
                    new_pages INTEGER NOT NULL DEFAULT 0,
                    updated_pages INTEGER NOT NULL DEFAULT 0,
                    unchanged_pages INTEGER NOT NULL DEFAULT 0
                )
                """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS crawl_job_urls (
                    job_id TEXT NOT NULL,
                    url TEXT NOT NULL,
                    category TEXT NOT NULL,
                    reason TEXT,
                    title TEXT,
                    stored_at TIMESTAMP,
                    PRIMARY KEY (job_id, url)
                )
                """)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_crawl_job_urls_job_id ON crawl_job_urls(job_id)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_crawl_jobs_created_at ON crawl_jobs(created_at)"
            )
            table_info = [
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(crawl_jobs)"
                ).fetchall()
            ]
            if "new_pages" not in table_info:
                connection.execute(
                    "ALTER TABLE crawl_jobs ADD COLUMN new_pages INTEGER NOT NULL DEFAULT 0"
                )
            if "updated_pages" not in table_info:
                connection.execute(
                    "ALTER TABLE crawl_jobs ADD COLUMN updated_pages INTEGER NOT NULL DEFAULT 0"
                )
            if "unchanged_pages" not in table_info:
                connection.execute(
                    "ALTER TABLE crawl_jobs ADD COLUMN unchanged_pages INTEGER NOT NULL DEFAULT 0"
                )

    def _recover_interrupted_jobs(self) -> None:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT job_id FROM crawl_jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
        for row in rows:
            self._mark_failed(row["job_id"], "interrupted by server restart")
            logger.warning(
                "Crawl job %s marked failed: interrupted by server restart",
                row["job_id"],
            )

    # ------------------------------------------------------------- control

    def start_crawl(self, seeds: Any, *, resume_job_id: str | None = None) -> CrawlJob:
        if resume_job_id is not None:
            return self._resume_crawl(resume_job_id)

        validated_seeds = self._validate_seeds(seeds)

        job_id = uuid.uuid4().hex
        created_at = _utc_now()
        with self._start_lock:
            if self._active_task is not None and not self._active_task.done():
                raise CrawlAlreadyRunningError(
                    "A crawl is already running. Only one crawl job may run at a time."
                )

            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT job_id FROM crawl_jobs WHERE status IN ('queued', 'running') LIMIT 1"
                ).fetchone()
                if row is not None:
                    raise CrawlAlreadyRunningError(
                        "A crawl is already running. Only one crawl job may run at a time."
                    )
                connection.execute(
                    """
                    INSERT INTO crawl_jobs (
                        job_id, status, seeds, start_time, end_time, duration_seconds, current_url,
                        pages_discovered, pages_crawled, pages_indexed, duplicates, skipped, failed,
                        new_pages, updated_pages, unchanged_pages,
                        created_at, error
                    ) VALUES (?, 'running', ?, ?, NULL, NULL, NULL, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, NULL)
                    """,
                    (job_id, json.dumps(validated_seeds), _utc_now(), created_at),
                )

            logger.info("Crawl started")
            logger.info("Job ID: %s", job_id)
            logger.info("Seeds: %s", ", ".join(validated_seeds))

            try:
                self._active_task = asyncio.get_running_loop().create_task(
                    self._run_job(job_id, validated_seeds)
                )
            except Exception:
                self._mark_failed(job_id, "failed to schedule crawl task")
                self._active_task = None
                raise

        try:
            job = self.get_job(job_id)
        except Exception:
            if self._active_task is not None and not self._active_task.done():
                self._active_task.cancel()
            self._active_task = None
            raise
        if job is None:
            raise CrawlManagerError(
                f"Crawl job {job_id} could not be loaded after start."
            )
        return job

    def _resume_crawl(self, job_id: str) -> CrawlJob:
        job = self.get_job(job_id)
        if job is None:
            raise CrawlManagerError(f"Unknown crawl job: {job_id}")
        if job.status not in ("failed",):
            raise CrawlManagerError(
                f"Cannot resume job in status '{job.status}'. Only failed jobs can be resumed."
            )

        with self._start_lock:
            if self._active_task is not None and not self._active_task.done():
                raise CrawlAlreadyRunningError(
                    "A crawl is already running. Only one crawl job may run at a time."
                )

            new_job_id = uuid.uuid4().hex
            created_at = _utc_now()
            with self._connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT job_id FROM crawl_jobs WHERE status IN ('queued', 'running') LIMIT 1"
                ).fetchone()
                if row is not None:
                    raise CrawlAlreadyRunningError(
                        "A crawl is already running. Only one crawl job may run at a time."
                    )
                connection.execute(
                    """
                    INSERT INTO crawl_jobs (
                        job_id, status, seeds, start_time, end_time, duration_seconds, current_url,
                        pages_discovered, pages_crawled, pages_indexed, duplicates, skipped, failed,
                        new_pages, updated_pages, unchanged_pages,
                        created_at, error
                    ) VALUES (?, 'running', ?, ?, NULL, NULL, NULL, 0, 0, 0, 0, 0, 0, 0, 0, 0, ?, NULL)
                    """,
                    (new_job_id, json.dumps(job.seeds), _utc_now(), created_at),
                )

            logger.info("Crawl resumed")
            logger.info("Job ID: %s (resumed from %s)", new_job_id, job_id)

            try:
                self._active_task = asyncio.get_running_loop().create_task(
                    self._run_job(new_job_id, job.seeds, resume=True)
                )
            except Exception:
                self._mark_failed(new_job_id, "failed to schedule resume task")
                self._active_task = None
                raise

        return self.get_job(new_job_id)

    def is_crawl_active(self) -> bool:
        if self._active_task is not None and not self._active_task.done():
            return True
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM crawl_jobs WHERE status IN ('queued', 'running')"
            ).fetchone()
        return int(row["count"] if row is not None else 0) > 0

    def _validate_seeds(self, seeds: Any) -> list[str]:
        if not isinstance(seeds, list) or not seeds:
            raise CrawlManagerError("Seed list must not be empty.")
        validated: list[str] = []
        for seed in seeds:
            if not isinstance(seed, str) or not seed.strip():
                raise CrawlManagerError(f"Invalid seed URL: {seed!r}")
            raw = seed.strip()
            try:
                normalized = normalize_url(raw)
            except (FrontierError, ValueError) as exc:
                raise CrawlManagerError(f"Malformed URL: {raw!r} ({exc})") from exc
            split = urlsplit(normalized)
            if split.scheme not in ("http", "https"):
                raise CrawlManagerError(f"Unsupported URL scheme: {raw!r}")
            domain = split.hostname or ""
            if domain not in self.config.allowed_domains:
                raise CrawlManagerError(
                    f"Domain not allowed: {domain} (allowed: {', '.join(self.config.allowed_domains)})"
                )
            validated.append(normalized)
        return validated

    # ------------------------------------------------------------ queries

    def get_job(self, job_id: str) -> CrawlJob | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT job_id, status, seeds, start_time, end_time, duration_seconds, current_url,
                       pages_discovered, pages_crawled, pages_indexed, duplicates, skipped, failed,
                       new_pages, updated_pages, unchanged_pages,
                       created_at, error
                FROM crawl_jobs
                WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        job = self._row_to_job(row)
        if job.status in ACTIVE_JOB_STATUSES:
            self._refresh_live_stats(job)
        return job

    def list_jobs(self) -> list[CrawlJob]:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT job_id, status, seeds, start_time, end_time, duration_seconds, current_url,
                       pages_discovered, pages_crawled, pages_indexed, duplicates, skipped, failed,
                       new_pages, updated_pages, unchanged_pages,
                       created_at, error
                FROM crawl_jobs
                ORDER BY created_at DESC, job_id DESC
                """).fetchall()
        jobs = [self._row_to_job(row) for row in rows]
        for job in jobs:
            if job.status in ACTIVE_JOB_STATUSES:
                self._refresh_live_stats(job)
        return jobs

    def get_results(self, job_id: str) -> dict[str, list[dict[str, Any]]] | None:
        if self.get_job(job_id) is None:
            return None
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT url, category, reason, title
                FROM crawl_job_urls
                WHERE job_id = ?
                ORDER BY url ASC
                """,
                (job_id,),
            ).fetchall()
        results: dict[str, list[dict[str, Any]]] = {
            "indexed": [],
            "duplicates": [],
            "failed": [],
            "skipped": [],
            "new": [],
            "updated": [],
            "unchanged": [],
        }
        for row in rows:
            cat = row["category"]
            key = RESULT_KEYS.get(cat, cat)
            if key not in results:
                results[key] = []
            entry: dict[str, Any] = {"url": row["url"]}
            if (
                cat
                in (
                    URL_CATEGORY_INDEXED,
                    URL_CATEGORY_DUPLICATE,
                    URL_CATEGORY_NEW,
                    URL_CATEGORY_UPDATED,
                    URL_CATEGORY_UNCHANGED,
                )
                and row["title"]
            ):
                entry["title"] = row["title"]
            if cat in (URL_CATEGORY_SKIPPED, URL_CATEGORY_FAILED) and row["reason"]:
                entry["reason"] = row["reason"]
            results[key].append(entry)
        return results

    # ------------------------------------------------------------ documents

    def count_documents(self) -> int:
        with self._connect() as connection:
            if not self._table_exists(connection, "pages"):
                return 0
            row = connection.execute("SELECT COUNT(*) AS count FROM pages").fetchone()
        return int(row["count"] if row is not None else 0)

    def list_documents(self, *, page: int, page_size: int) -> list[dict[str, Any]]:
        offset = (page - 1) * page_size
        with self._connect() as connection:
            if not self._table_exists(connection, "pages"):
                return []
            rows = connection.execute(
                """
                SELECT pages.rowid AS id, pages.url, pages.title, pages.deleted,
                       COALESCE(page_index_state.indexed_at, pages.fetched_at) AS indexed_at
                FROM pages
                LEFT JOIN page_index_state
                    ON page_index_state.url = pages.url
                ORDER BY indexed_at DESC, pages.url ASC
                LIMIT ? OFFSET ?
                """,
                (page_size, offset),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "title": row["title"],
                "url": row["url"],
                "deleted": bool(row["deleted"]),
                "indexed_at": row["indexed_at"],
            }
            for row in rows
        ]

    def get_document(self, document_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            if not self._table_exists(connection, "pages"):
                return None
            row = connection.execute(
                """
                SELECT pages.rowid AS id, pages.url, pages.title, pages.text, pages.content_hash,
                       pages.fetched_at, pages.http_status, pages.etag, pages.last_modified, pages.deleted,
                       page_index_state.indexed_at
                FROM pages
                LEFT JOIN page_index_state
                    ON page_index_state.url = pages.url
                WHERE pages.rowid = ?
                """,
                (document_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "url": row["url"],
            "text": row["text"],
            "metadata": {
                "content_hash": row["content_hash"],
                "http_status": row["http_status"],
                "fetched_at": row["fetched_at"],
                "indexed_at": row["indexed_at"],
                "etag": row["etag"],
                "last_modified": row["last_modified"],
                "deleted": bool(row["deleted"]),
            },
            "fetched_at": row["fetched_at"],
        }

    # ------------------------------------------------------------- running

    async def _run_job(
        self, job_id: str, seeds: list[str], *, resume: bool = False
    ) -> None:
        try:
            await self._crawl(job_id, seeds, resume=resume)
        except asyncio.CancelledError:
            await asyncio.to_thread(self._mark_failed, job_id, "crawl cancelled")
            raise
        except Exception as exc:
            logger.exception("Crawl job %s failed.", job_id)
            await asyncio.to_thread(self._mark_failed, job_id, str(exc))
        finally:
            self._active_task = None

    async def _crawl(
        self, job_id: str, seeds: list[str], *, resume: bool = False
    ) -> None:
        frontier = Frontier(self.config, self.db_path)

        if not resume:
            frontier.mark_done_to_pending()
            for seed in seeds:
                result = frontier.add(seed, depth=0)
                if result.outcome != "inserted":
                    logger.warning("Seed not inserted: %s", result.message)
        else:
            logger.info("Resuming crawl — reusing existing frontier state")

        fetcher = PlaywrightFetcher(self.config)
        scraper = Scraper(self.config)
        storage = PageStorage(self.db_path, self.raw_dir)

        async def on_event(event: CrawlEvent) -> None:
            if event.kind == "fetching":
                self._update_current_url(job_id, event.url)
                return
            if event.kind == URL_CATEGORY_INDEXED:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_INDEXED, title=event.title
                )
                logger.info("Page indexed: %s", event.url)
            elif event.kind == URL_CATEGORY_NEW:
                self._record_url(job_id, event.url, URL_CATEGORY_NEW, title=event.title)
                logger.info("New page: %s", event.url)
            elif event.kind == URL_CATEGORY_UPDATED:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_UPDATED, title=event.title
                )
                logger.info("Updated page: %s", event.url)
            elif event.kind == URL_CATEGORY_UNCHANGED:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_UNCHANGED, title=event.title
                )
                logger.info("Unchanged page: %s", event.url)
            elif event.kind == URL_CATEGORY_DUPLICATE:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_DUPLICATE, title=event.title
                )
                logger.info("Duplicate page: %s", event.url)
            elif event.kind == URL_CATEGORY_SKIPPED:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_SKIPPED, reason=event.reason
                )
                logger.info("Skipped page: %s (reason=%s)", event.url, event.reason)
            elif event.kind == URL_CATEGORY_FAILED:
                self._record_url(
                    job_id, event.url, URL_CATEGORY_FAILED, reason=event.reason
                )
                logger.error("Failed page: %s (reason=%s)", event.url, event.reason)

        await crawl_pending_urls(
            frontier,
            fetcher,
            scraper,
            storage,
            max_pages=self.config.max_pages,
            progress_interval=25,
            on_event=on_event,
        )

        index_report = await asyncio.to_thread(self._sync_indexes)
        logger.info("Index update completed")
        logger.info("FTS pages: %s", index_report.fts_pages)
        logger.info("Embedded pages: %s", index_report.embedded_pages)
        logger.info("Chroma documents: %s", index_report.chroma_documents)

        counts = self._url_counts(job_id)
        extraction_skipped, _ = self._skipped_reason_counts(job_id)
        statuses = frontier.count_statuses()
        pages_discovered = sum(statuses.values())
        pages_crawled = (
            counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_DUPLICATE, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0)
            + counts.get(URL_CATEGORY_UNCHANGED, 0)
            + extraction_skipped
        )

        self._complete_job(
            job_id,
            pages_discovered=pages_discovered,
            pages_crawled=pages_crawled,
            pages_indexed=counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0),
            duplicates=counts.get(URL_CATEGORY_DUPLICATE, 0),
            skipped=counts.get(URL_CATEGORY_SKIPPED, 0),
            failed=counts.get(URL_CATEGORY_FAILED, 0),
            new_pages=counts.get(URL_CATEGORY_NEW, 0),
            updated_pages=counts.get(URL_CATEGORY_UPDATED, 0),
            unchanged_pages=counts.get(URL_CATEGORY_UNCHANGED, 0),
        )
        duration = self._job_duration(job_id)
        logger.info("Crawl completed")
        logger.info("Duration: %.1fs", duration if duration is not None else 0.0)
        logger.info(
            "Indexed: %s",
            counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0),
        )
        logger.info("New: %s", counts.get(URL_CATEGORY_NEW, 0))
        logger.info("Updated: %s", counts.get(URL_CATEGORY_UPDATED, 0))
        logger.info("Unchanged: %s", counts.get(URL_CATEGORY_UNCHANGED, 0))
        logger.info("Failed: %s", counts.get(URL_CATEGORY_FAILED, 0))

    def _update_current_url(self, job_id: str, url: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE crawl_jobs SET current_url = ? WHERE job_id = ?", (url, job_id)
            )

    def _record_url(
        self,
        job_id: str,
        url: str,
        category: str,
        *,
        reason: str | None = None,
        title: str | None = None,
    ) -> None:
        stored_at = (
            _utc_now()
            if category
            in (
                URL_CATEGORY_INDEXED,
                URL_CATEGORY_DUPLICATE,
                URL_CATEGORY_NEW,
                URL_CATEGORY_UPDATED,
                URL_CATEGORY_UNCHANGED,
            )
            else None
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO crawl_job_urls (job_id, url, category, reason, title, stored_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, url) DO UPDATE SET
                    category = excluded.category,
                    reason = excluded.reason,
                    title = excluded.title,
                    stored_at = excluded.stored_at
                """,
                (job_id, url, category, reason, title, stored_at),
            )

    def _url_counts(self, job_id: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT category, COUNT(*) AS count
                FROM crawl_job_urls
                WHERE job_id = ?
                GROUP BY category
                """,
                (job_id,),
            ).fetchall()
        for row in rows:
            counts[row["category"]] = int(row["count"])
        return counts

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        row = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        return row is not None

    def _skipped_reason_counts(self, job_id: str) -> tuple[int, int]:
        extraction_skipped = 0
        robots_skipped = 0
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT reason, COUNT(*) AS count
                FROM crawl_job_urls
                WHERE job_id = ? AND category = 'skipped'
                GROUP BY reason
                """,
                (job_id,),
            ).fetchall()
        for row in rows:
            if row["reason"] == REASON_EXTRACTION_SKIPPED:
                extraction_skipped = int(row["count"])
            elif row["reason"] == REASON_ROBOTS_DISALLOWED:
                robots_skipped = int(row["count"])
        return extraction_skipped, robots_skipped

    def _frontier_count(self) -> int:
        with self._connect() as connection:
            if not self._table_exists(connection, "frontier"):
                return 0
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM frontier"
            ).fetchone()
        return int(row["count"] if row is not None else 0)

    def _refresh_live_stats(self, job: CrawlJob) -> None:
        counts = self._url_counts(job.job_id)
        extraction_skipped, _ = self._skipped_reason_counts(job.job_id)
        job.pages_indexed = (
            counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0)
        )
        job.duplicates = counts.get(URL_CATEGORY_DUPLICATE, 0)
        job.skipped = counts.get(URL_CATEGORY_SKIPPED, 0)
        job.failed = counts.get(URL_CATEGORY_FAILED, 0)
        job.new_pages = counts.get(URL_CATEGORY_NEW, 0)
        job.updated_pages = counts.get(URL_CATEGORY_UPDATED, 0)
        job.unchanged_pages = counts.get(URL_CATEGORY_UNCHANGED, 0)
        job.pages_crawled = (
            counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_DUPLICATE, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0)
            + counts.get(URL_CATEGORY_UNCHANGED, 0)
            + extraction_skipped
        )
        job.pages_discovered = self._frontier_count()

    def _complete_job(
        self,
        job_id: str,
        *,
        pages_discovered: int,
        pages_crawled: int,
        pages_indexed: int,
        duplicates: int,
        skipped: int,
        failed: int,
        new_pages: int = 0,
        updated_pages: int = 0,
        unchanged_pages: int = 0,
    ) -> None:
        end_time = _utc_now()
        duration = self._job_duration(job_id)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE crawl_jobs
                SET status = 'completed', end_time = ?, duration_seconds = ?, current_url = NULL,
                    pages_discovered = ?, pages_crawled = ?, pages_indexed = ?,
                    duplicates = ?, skipped = ?, failed = ?,
                    new_pages = ?, updated_pages = ?, unchanged_pages = ?
                WHERE job_id = ?
                """,
                (
                    end_time,
                    duration,
                    pages_discovered,
                    pages_crawled,
                    pages_indexed,
                    duplicates,
                    skipped,
                    failed,
                    new_pages,
                    updated_pages,
                    unchanged_pages,
                    job_id,
                ),
            )

    def _mark_failed(self, job_id: str, error: str) -> None:
        end_time = _utc_now()
        duration = self._job_duration(job_id)
        counts = self._url_counts(job_id)
        extraction_skipped, _ = self._skipped_reason_counts(job_id)
        pages_crawled = (
            counts.get(URL_CATEGORY_INDEXED, 0)
            + counts.get(URL_CATEGORY_DUPLICATE, 0)
            + counts.get(URL_CATEGORY_NEW, 0)
            + counts.get(URL_CATEGORY_UPDATED, 0)
            + counts.get(URL_CATEGORY_UNCHANGED, 0)
            + extraction_skipped
        )
        pages_discovered = self._frontier_count()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE crawl_jobs
                SET status = 'failed', end_time = ?, duration_seconds = ?, current_url = NULL,
                    pages_discovered = ?, pages_crawled = ?, pages_indexed = ?,
                    duplicates = ?, skipped = ?, failed = ?,
                    new_pages = ?, updated_pages = ?, unchanged_pages = ?,
                    error = ?
                WHERE job_id = ?
                """,
                (
                    end_time,
                    duration,
                    pages_discovered,
                    pages_crawled,
                    counts.get(URL_CATEGORY_INDEXED, 0)
                    + counts.get(URL_CATEGORY_NEW, 0)
                    + counts.get(URL_CATEGORY_UPDATED, 0),
                    counts.get(URL_CATEGORY_DUPLICATE, 0),
                    counts.get(URL_CATEGORY_SKIPPED, 0),
                    counts.get(URL_CATEGORY_FAILED, 0),
                    counts.get(URL_CATEGORY_NEW, 0),
                    counts.get(URL_CATEGORY_UPDATED, 0),
                    counts.get(URL_CATEGORY_UNCHANGED, 0),
                    error,
                    job_id,
                ),
            )
        logger.error("Crawl job %s failed: %s", job_id, error)

    def _sync_indexes(self):
        indexer = PageIndexer(
            self.config, self.db_path, self.project_root / "chroma_db"
        )
        return indexer.index_incremental()

    def _job_duration(self, job_id: str) -> float | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT start_time FROM crawl_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None or row["start_time"] is None:
            return None
        started = datetime.fromisoformat(row["start_time"])
        return (datetime.now(UTC) - started).total_seconds()

    # -------------------------------------------------------------- rows

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> CrawlJob:
        try:
            seeds = json.loads(row["seeds"])
        except (TypeError, ValueError):
            seeds = []
        keys = row.keys()
        return CrawlJob(
            job_id=row["job_id"],
            status=row["status"],
            seeds=list(seeds) if isinstance(seeds, list) else [],
            start_time=row["start_time"],
            end_time=row["end_time"],
            duration_seconds=row["duration_seconds"],
            current_url=row["current_url"],
            pages_discovered=int(row["pages_discovered"]),
            pages_crawled=int(row["pages_crawled"]),
            pages_indexed=int(row["pages_indexed"]),
            duplicates=int(row["duplicates"]),
            skipped=int(row["skipped"]),
            failed=int(row["failed"]),
            created_at=row["created_at"],
            error=row["error"],
            new_pages=int(row["new_pages"]) if "new_pages" in keys else 0,
            updated_pages=int(row["updated_pages"]) if "updated_pages" in keys else 0,
            unchanged_pages=(
                int(row["unchanged_pages"]) if "unchanged_pages" in keys else 0
            ),
        )


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()
