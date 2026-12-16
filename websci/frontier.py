from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from websci.config import AppConfig
from websci.logging_utils import get_logger

logger = get_logger(__name__)

FrontierStatus = Literal["pending", "in_progress", "done", "failed", "skipped"]


class FrontierError(ValueError):
    """Raised when frontier operations receive invalid input."""


@dataclass(frozen=True)
class FrontierEntry:
    url: str
    domain: str
    depth: int
    status: str
    discovered_at: str
    last_crawled_at: str | None
    retry_count: int


@dataclass(frozen=True)
class AddResult:
    outcome: str
    normalized_url: str | None
    message: str


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def normalize_url(url: str, base_url: str | None = None) -> str:
    if not isinstance(url, str) or not url.strip():
        raise FrontierError("URL must be a non-empty string.")

    candidate = url.strip()
    if base_url:
        candidate = urljoin(base_url, candidate)

    split = urlsplit(candidate)
    if not split.scheme or not split.netloc:
        raise FrontierError(f"URL must be absolute after normalization: {url!r}")

    scheme = split.scheme.lower()
    hostname = (split.hostname or "").lower()
    if not hostname:
        raise FrontierError(f"URL is missing a hostname: {url!r}")

    port = split.port
    netloc = hostname
    if port is not None:
        default_port = (scheme == "http" and port == 80) or (
            scheme == "https" and port == 443
        )
        if not default_port:
            netloc = f"{hostname}:{port}"

    path = split.path or "/"
    if not path.startswith("/"):
        path = f"/{path}"

    query_pairs = parse_qsl(split.query, keep_blank_values=True)
    normalized_query = urlencode(sorted(query_pairs), doseq=True)

    return urlunsplit((scheme, netloc, path, normalized_query, ""))


class Frontier:
    def __init__(self, config: AppConfig, db_path: str | Path):
        self.config = config
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_db()
        self._recover_in_progress_rows()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_db(self) -> None:
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS frontier (
                    url TEXT PRIMARY KEY,
                    domain TEXT NOT NULL,
                    depth INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    discovered_at TIMESTAMP NOT NULL,
                    last_crawled_at TIMESTAMP,
                    retry_count INTEGER NOT NULL DEFAULT 0
                )
                """)

    def add(self, url: str, depth: int, base_url: str | None = None) -> AddResult:
        normalized_url = normalize_url(url, base_url=base_url)
        domain = urlsplit(normalized_url).hostname or ""

        if domain not in self.config.allowed_domains:
            return AddResult(
                "rejected_domain",
                normalized_url,
                f"Rejected (domain): {normalized_url}",
            )

        if depth > self.config.max_depth:
            return AddResult(
                "rejected_depth",
                normalized_url,
                f"Rejected (depth): depth={depth} > max_depth={self.config.max_depth}",
            )

        discovered_at = _utc_now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO frontier (
                    url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                ) VALUES (?, ?, ?, 'pending', ?, NULL, 0)
                """,
                (normalized_url, domain, depth, discovered_at),
            )

        if cursor.rowcount == 0:
            return AddResult(
                "duplicate", normalized_url, f"Ignored duplicate: {normalized_url}"
            )

        return AddResult("inserted", normalized_url, f"Inserted: {normalized_url}")

    def get_next_batch(self, n: int) -> list[FrontierEntry]:
        if n <= 0:
            raise FrontierError("Batch size must be greater than zero.")

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                FROM frontier
                WHERE status = 'pending'
                ORDER BY depth ASC, discovered_at ASC, url ASC
                LIMIT ?
                """,
                (n,),
            ).fetchall()

            if not rows:
                connection.commit()
                return []

            urls = [row["url"] for row in rows]
            placeholders = ", ".join("?" for _ in urls)
            connection.execute(
                f"UPDATE frontier SET status = 'in_progress' WHERE url IN ({placeholders})",
                urls,
            )
            connection.commit()

            updated_rows = connection.execute(
                f"""
                SELECT url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                FROM frontier
                WHERE url IN ({placeholders})
                ORDER BY depth ASC, discovered_at ASC, url ASC
                """,
                urls,
            ).fetchall()

        return [self._row_to_entry(row) for row in updated_rows]

    def mark_done(self, url: str, status: FrontierStatus) -> FrontierEntry:
        if status not in {"done", "failed", "skipped"}:
            raise FrontierError("Status must be one of: done, failed, skipped.")

        normalized_url = normalize_url(url)

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                FROM frontier
                WHERE url = ?
                """,
                (normalized_url,),
            ).fetchone()

            if row is None:
                connection.rollback()
                raise FrontierError(f"URL not found in frontier: {normalized_url}")

            if status == "done":
                connection.execute(
                    """
                    UPDATE frontier
                    SET status = 'done',
                        last_crawled_at = ?
                    WHERE url = ?
                    """,
                    (_utc_now(), normalized_url),
                )
            elif status == "skipped":
                connection.execute(
                    """
                    UPDATE frontier
                    SET status = 'skipped'
                    WHERE url = ?
                    """,
                    (normalized_url,),
                )
            else:
                next_retry_count = row["retry_count"] + 1
                if next_retry_count <= self.config.retries.max_retries:
                    connection.execute(
                        """
                        UPDATE frontier
                        SET status = 'pending',
                            retry_count = ?
                        WHERE url = ?
                        """,
                        (next_retry_count, normalized_url),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE frontier
                        SET status = 'skipped',
                            retry_count = ?
                        WHERE url = ?
                        """,
                        (next_retry_count, normalized_url),
                    )

            updated = connection.execute(
                """
                SELECT url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                FROM frontier
                WHERE url = ?
                """,
                (normalized_url,),
            ).fetchone()
            connection.commit()

        return self._row_to_entry(updated)

    def list_entries(self) -> list[FrontierEntry]:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT url, domain, depth, status, discovered_at, last_crawled_at, retry_count
                FROM frontier
                ORDER BY depth ASC, discovered_at ASC, url ASC
                """).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def count_statuses(self) -> dict[str, int]:
        counts = {"pending": 0, "in_progress": 0, "done": 0, "failed": 0, "skipped": 0}
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT status, COUNT(*) AS count
                FROM frontier
                GROUP BY status
                """).fetchall()
        for row in rows:
            counts[row["status"]] = row["count"]
        return counts

    def mark_done_to_pending(self) -> None:
        """Re-enqueue all 'done' URLs as 'pending' for incremental re-checking."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM frontier WHERE status = 'done'"
            ).fetchone()
            count = int(row["count"] if row is not None else 0)
            if count:
                connection.execute(
                    "UPDATE frontier SET status = 'pending' WHERE status = 'done'"
                )
                connection.commit()
                logger.info(
                    "Re-enqueued %s done URLs as pending for incremental crawl", count
                )

    def reset(self) -> None:
        with self._connect() as connection:
            connection.execute("DROP TABLE IF EXISTS frontier")
            connection.commit()
        self._initialize_db()

    def _recover_in_progress_rows(self) -> None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM frontier WHERE status = 'in_progress'"
            ).fetchone()
            connection.execute(
                "UPDATE frontier SET status = 'pending' WHERE status = 'in_progress'"
            )
            connection.commit()
        recovered = int(row["count"] if row is not None else 0)
        if recovered:
            logger.info("Recovered in-progress frontier rows: %s", recovered)

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> FrontierEntry:
        return FrontierEntry(
            url=row["url"],
            domain=row["domain"],
            depth=row["depth"],
            status=row["status"],
            discovered_at=row["discovered_at"],
            last_crawled_at=row["last_crawled_at"],
            retry_count=row["retry_count"],
        )
