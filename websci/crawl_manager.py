"""Crawl jobs: creating, running, resuming and reporting on them."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

from websci.config import AppConfig, Project, parse_rules, rule_to_dict, with_overrides
from websci.crawl_queue import CrawlQueue
from websci.crawler import REASON_SHORT_TEXT, Crawler, CrawlEvent
from websci.db import connect, init_db
from websci.embeddings import Embedder
from websci.fetchers import utc_now
from websci.indexer import PageIndexer
from websci.logging_utils import get_logger
from websci.storage import PageStorage
from websci.urls import UrlError, domain_allowed, domain_of, normalize_url

logger = get_logger(__name__)

HEARTBEAT_SECONDS = 2.0
STALE_AFTER_SECONDS = 30.0
STORED_CATEGORIES = ("new", "updated", "unchanged", "duplicate", "indexed")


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
    new_pages: int
    updated_pages: int
    unchanged_pages: int
    pending: int
    created_at: str
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        elapsed = self.duration_seconds
        if self.status == "running" and self.start_time:
            elapsed = (datetime.now(UTC) - datetime.fromisoformat(self.start_time)).total_seconds()
        data = asdict(self)
        statistics = (
            "pages_discovered", "pages_crawled", "pages_indexed", "new_pages", "updated_pages",
            "unchanged_pages", "duplicates", "skipped", "failed", "pending",
        )
        data["statistics"] = {key: data.pop(key) for key in statistics}
        data["elapsed_seconds"] = round(elapsed, 1) if elapsed is not None else None
        if data["duration_seconds"] is not None:
            data["duration_seconds"] = round(data["duration_seconds"], 1)
        return data


class CrawlManager:
    def __init__(self, project: Project, embedder: Embedder | None = None):
        self.project = project
        self.db_path = project.db_path
        self.embedder = embedder
        self._task: asyncio.Task | None = None
        init_db(self.db_path)
        self.recover_stale_jobs()

    def recover_stale_jobs(self) -> None:
        """Mark jobs failed when the process that ran them is gone."""
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT job_id, pid, heartbeat FROM crawl_jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
        for row in rows:
            silent = time.time() - (row["heartbeat"] or 0) > STALE_AFTER_SECONDS
            if silent or not _alive(row["pid"]):
                self._finish(row["job_id"], "failed", "interrupted")

    def validate_seeds(self, seeds: Any, config: AppConfig) -> list[str]:
        if not isinstance(seeds, list) or not seeds:
            raise CrawlManagerError("Seed list must not be empty.")
        if not config.allowed_domains:
            raise CrawlManagerError("No allowed_domains are configured. Add them to config.yaml.")
        validated = []
        for seed in seeds:
            try:
                url = normalize_url(seed)
            except UrlError as exc:
                raise CrawlManagerError(str(exc)) from exc
            if not domain_allowed(domain_of(url), config.allowed_domains):
                raise CrawlManagerError(
                    f"Domain not allowed: {domain_of(url)} (allowed: {', '.join(config.allowed_domains)})"
                )
            validated.append(url)
        return list(dict.fromkeys(validated))

    def create_job(self, config: AppConfig, seeds: list[str]) -> str:
        seeds = self.validate_seeds(seeds, config)
        job_id = uuid.uuid4().hex[:12]
        options = {
            "max_depth": config.max_depth,
            "max_pages": config.max_pages,
            "allowed_domains": config.allowed_domains,
            "render": config.render,
            "extract": [rule_to_dict(rule) for rule in config.extract],
        }
        self.recover_stale_jobs()
        with connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_idle(connection)
            connection.execute(
                "INSERT INTO crawl_jobs (job_id, status, seeds, start_time, created_at, options, heartbeat, pid) "
                "VALUES (?, 'running', ?, ?, ?, ?, ?, ?)",
                (job_id, json.dumps(seeds), utc_now(), utc_now(), json.dumps(options), time.time(), os.getpid()),
            )
        CrawlQueue(self.db_path, job_id).add(seeds, 0)
        return job_id

    def resume_job(self, job_id: str | None, config: AppConfig, **overrides: Any) -> tuple[str, AppConfig]:
        """Reopen a job that still has pending URLs. Defaults to the latest one."""
        self.recover_stale_jobs()
        with connect(self.db_path) as connection:
            if job_id is None:
                row = connection.execute(
                    "SELECT * FROM crawl_jobs j WHERE EXISTS (SELECT 1 FROM crawl_queue q WHERE "
                    "q.job_id = j.job_id AND q.status IN ('pending', 'active')) ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    raise CrawlManagerError("No unfinished crawl to resume.")
            else:
                row = connection.execute("SELECT * FROM crawl_jobs WHERE job_id = ?", (job_id,)).fetchone()
                if row is None:
                    raise CrawlManagerError(f"Unknown crawl job: {job_id}")
        job_id = row["job_id"]
        options = json.loads(row["options"] or "{}")
        if "extract" in options:
            options["extract"] = parse_rules(options["extract"])
        domains = options.pop("allowed_domains", None)
        config = with_overrides(config, **options)
        if domains:
            config = replace(config, allowed_domains=domains)
        config = with_overrides(config, **overrides)

        counts = CrawlQueue(self.db_path, job_id).counts()
        if not counts["pending"] + counts["active"]:
            raise CrawlManagerError(f"Crawl {job_id} has nothing left to fetch.")
        if counts["done"] >= config.max_pages:
            raise CrawlManagerError(
                f"Crawl {job_id} already reached max_pages={config.max_pages}. Resume with a higher --max-pages."
            )
        with connect(self.db_path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._ensure_idle(connection)
            connection.execute(
                "UPDATE crawl_jobs SET status = 'running', error = NULL, end_time = NULL, "
                "start_time = ?, heartbeat = ?, pid = ? WHERE job_id = ?",
                (utc_now(), time.time(), os.getpid(), job_id),
            )
        return job_id, config

    async def run(
        self,
        job_id: str,
        config: AppConfig,
        *,
        index: bool = True,
        on_event: Callable[[CrawlEvent], None] | None = None,
        on_indexing: Callable[[], None] | None = None,
    ) -> CrawlJob:
        def handle(event: CrawlEvent) -> None:
            self._record(job_id, event)
            if on_event:
                on_event(event)

        heartbeat = asyncio.create_task(self._heartbeat(job_id))
        try:
            storage = PageStorage(self.db_path, self.project.raw_dir)
            await Crawler(config, storage, CrawlQueue(self.db_path, job_id), handle).run()
            error = None
            if index:
                if on_indexing:
                    on_indexing()
                try:
                    await asyncio.to_thread(self._index, config)
                except Exception as exc:
                    logger.debug("Indexing failed", exc_info=True)
                    error = f"Pages were stored but not embedded: {exc}"
            self._finish(job_id, "completed", error)
        except asyncio.CancelledError:
            self._finish(job_id, "failed", "interrupted")
            raise
        except Exception as exc:
            self._finish(job_id, "failed", str(exc))
            raise
        finally:
            heartbeat.cancel()
        return self.get_job(job_id)

    def start_background(self, config: AppConfig, seeds: list[str], resume_job_id: str | None = None) -> CrawlJob:
        """Start or resume a crawl as a task on the running event loop."""
        if self._task is not None and not self._task.done():
            raise CrawlAlreadyRunningError("A crawl is already running.")
        if resume_job_id:
            job_id, config = self.resume_job(resume_job_id, config)
        else:
            job_id = self.create_job(config, seeds)
        self._task = asyncio.get_running_loop().create_task(self._run_quietly(job_id, config))
        return self.get_job(job_id)

    async def _run_quietly(self, job_id: str, config: AppConfig) -> None:
        try:
            await self.run(job_id, config)
        except Exception:
            logger.exception("Crawl job %s failed.", job_id)

    async def shutdown(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def get_job(self, job_id: str) -> CrawlJob | None:
        with connect(self.db_path) as connection:
            row = connection.execute("SELECT * FROM crawl_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return self._to_job(row) if row else None

    def list_jobs(self) -> list[CrawlJob]:
        with connect(self.db_path) as connection:
            rows = connection.execute("SELECT * FROM crawl_jobs ORDER BY rowid DESC").fetchall()
        return [self._to_job(row) for row in rows]

    def get_results(self, job_id: str) -> dict[str, list[dict[str, str]]] | None:
        if self.get_job(job_id) is None:
            return None
        results: dict[str, list[dict[str, str]]] = {
            key: [] for key in ("indexed", "duplicates", "failed", "skipped", "new", "updated", "unchanged")
        }
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT url, category, reason, title FROM crawl_job_urls WHERE job_id = ? ORDER BY url", (job_id,)
            ).fetchall()
        for row in rows:
            entry = {"url": row["url"]}
            for key in ("title", "reason"):
                if row[key]:
                    entry[key] = row[key]
            results["duplicates" if row["category"] == "duplicate" else row["category"]].append(entry)
        return results

    def count_documents(self) -> int:
        with connect(self.db_path) as connection:
            return connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0]

    def list_documents(self, *, page: int, page_size: int) -> list[dict[str, Any]]:
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT pages.rowid AS id, pages.url, pages.title, pages.deleted, "
                "COALESCE(s.indexed_at, pages.fetched_at) AS indexed_at FROM pages "
                "LEFT JOIN page_index_state s ON s.url = pages.url "
                "ORDER BY indexed_at DESC, pages.url LIMIT ? OFFSET ?",
                (page_size, (page - 1) * page_size),
            ).fetchall()
        return [{**dict(row), "deleted": bool(row["deleted"])} for row in rows]

    def get_document(self, document_id: int) -> dict[str, Any] | None:
        storage = PageStorage(self.db_path, self.project.raw_dir)
        page = storage.find_by_id(document_id)
        if page is None:
            return None
        with connect(self.db_path) as connection:
            state = connection.execute("SELECT indexed_at FROM page_index_state WHERE url = ?", (page.url,)).fetchone()
        return {
            "id": page.id,
            "title": page.title,
            "url": page.url,
            "text": page.text,
            "fields": page.fields,
            "fetched_at": page.fetched_at,
            "metadata": {
                "content_hash": page.content_hash,
                "http_status": page.http_status,
                "fetched_at": page.fetched_at,
                "indexed_at": state["indexed_at"] if state else None,
                "etag": page.etag,
                "last_modified": page.last_modified,
                "author": page.author,
                "published": page.published,
                "deleted": page.deleted,
            },
        }

    def _index(self, config: AppConfig) -> None:
        PageIndexer(config, self.db_path, self.project.chroma_path, self.embedder).index()

    async def _heartbeat(self, job_id: str) -> None:
        while True:
            with connect(self.db_path) as connection:
                connection.execute("UPDATE crawl_jobs SET heartbeat = ? WHERE job_id = ?", (time.time(), job_id))
            await asyncio.sleep(HEARTBEAT_SECONDS)

    @staticmethod
    def _ensure_idle(connection) -> None:
        row = connection.execute("SELECT job_id FROM crawl_jobs WHERE status IN ('queued', 'running')").fetchone()
        if row is not None:
            raise CrawlAlreadyRunningError(f"A crawl is already running (job {row['job_id']}).")

    def _record(self, job_id: str, event: CrawlEvent) -> None:
        with connect(self.db_path) as connection:
            if event.kind == "fetching":
                connection.execute("UPDATE crawl_jobs SET current_url = ? WHERE job_id = ?", (event.url, job_id))
                return
            connection.execute(
                "INSERT OR REPLACE INTO crawl_job_urls (job_id, url, category, reason, title, stored_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (job_id, event.url, event.kind, event.reason, event.title,
                 utc_now() if event.kind in STORED_CATEGORIES else None),
            )

    def _stats(self, job_id: str) -> dict[str, int]:
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT category, reason, COUNT(*) AS n FROM crawl_job_urls WHERE job_id = ? GROUP BY category, reason",
                (job_id,),
            ).fetchall()
        counts: dict[str, int] = {}
        short = 0
        for row in rows:
            counts[row["category"]] = counts.get(row["category"], 0) + row["n"]
            if row["reason"] == REASON_SHORT_TEXT:
                short += row["n"]
        queue = CrawlQueue(self.db_path, job_id).counts()
        stored = sum(counts.get(kind, 0) for kind in STORED_CATEGORIES)
        return {
            "pages_discovered": sum(queue.values()) - queue["alias"],
            "pages_crawled": stored + short,
            "pages_indexed": sum(counts.get(kind, 0) for kind in ("indexed", "new", "updated")),
            "duplicates": counts.get("duplicate", 0),
            "skipped": counts.get("skipped", 0),
            "failed": counts.get("failed", 0),
            "new_pages": counts.get("new", 0),
            "updated_pages": counts.get("updated", 0),
            "unchanged_pages": counts.get("unchanged", 0),
        }

    def _finish(self, job_id: str, status: str, error: str | None) -> None:
        with connect(self.db_path) as connection:
            row = connection.execute("SELECT start_time FROM crawl_jobs WHERE job_id = ?", (job_id,)).fetchone()
        duration = None
        if row and row["start_time"]:
            duration = (datetime.now(UTC) - datetime.fromisoformat(row["start_time"])).total_seconds()
        values = {
            **self._stats(job_id),
            "status": status,
            "error": error,
            "end_time": utc_now(),
            "duration_seconds": duration,
            "current_url": None,
        }
        assignments = ", ".join(f"{name} = ?" for name in values)
        with connect(self.db_path) as connection:
            connection.execute(f"UPDATE crawl_jobs SET {assignments} WHERE job_id = ?", (*values.values(), job_id))

    def _to_job(self, row) -> CrawlJob:
        values = {key: row[key] for key in CrawlJob.__dataclass_fields__ if key != "pending"}
        values["seeds"] = json.loads(row["seeds"] or "[]")
        queue = CrawlQueue(self.db_path, row["job_id"]).counts()
        values["pending"] = queue["pending"] + queue["active"]
        # Jobs from 1.0 have no queue, so only running ones are recounted.
        if row["status"] == "running":
            values.update(self._stats(row["job_id"]))
        return CrawlJob(**values)


def _alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
