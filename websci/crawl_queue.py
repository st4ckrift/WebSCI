"""The URL queue belonging to one crawl job."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from websci.db import connect
from websci.urls import domain_of


@dataclass(frozen=True)
class QueueItem:
    url: str
    domain: str
    depth: int
    attempts: int


class CrawlQueue:
    """Statuses: pending, active, done, failed, and alias for redirect targets."""

    def __init__(self, db_path: str | Path, job_id: str):
        self.db_path = db_path
        self.job_id = job_id

    def add(self, links: list[str], depth: int) -> None:
        with connect(self.db_path) as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO crawl_queue (job_id, url, domain, depth) VALUES (?, ?, ?, ?)",
                [(self.job_id, url, domain_of(url), depth) for url in links],
            )

    def claim_redirect_target(self, url: str, depth: int) -> bool:
        """Reserve a redirect's destination. False if it was already handled."""
        with connect(self.db_path) as connection:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO crawl_queue (job_id, url, domain, depth, status) "
                "VALUES (?, ?, ?, ?, 'alias')",
                (self.job_id, url, domain_of(url), depth),
            ).rowcount
            if inserted:
                return True
            return bool(
                connection.execute(
                    "UPDATE crawl_queue SET status = 'alias' "
                    "WHERE job_id = ? AND url = ? AND status = 'pending'",
                    (self.job_id, url),
                ).rowcount
            )

    def ready_domains(self) -> list[str]:
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT DISTINCT domain FROM crawl_queue "
                "WHERE job_id = ? AND status = 'pending' AND not_before <= ?",
                (self.job_id, time.time()),
            )
            return [row["domain"] for row in rows]

    def claim(self, domains: list[str]) -> QueueItem | None:
        marks = ", ".join("?" for _ in domains)
        with connect(self.db_path) as connection:
            row = connection.execute(
                f"SELECT url, domain, depth, attempts FROM crawl_queue WHERE job_id = ? "
                f"AND status = 'pending' AND not_before <= ? AND domain IN ({marks}) "
                f"ORDER BY depth, rowid LIMIT 1",
                (self.job_id, time.time(), *domains),
            ).fetchone()
            if row is None:
                return None
            self._update(connection, row["url"], "status = 'active'")
        return QueueItem(row["url"], row["domain"], row["depth"], row["attempts"])

    def finish(self, url: str, status: str) -> None:
        with connect(self.db_path) as connection:
            self._update(connection, url, "status = ?", status)

    def retry(self, url: str, delay: float) -> None:
        with connect(self.db_path) as connection:
            self._update(
                connection, url,
                "status = 'pending', attempts = attempts + 1, not_before = ?",
                time.time() + delay,
            )

    def requeue_active(self) -> None:
        with connect(self.db_path) as connection:
            connection.execute(
                "UPDATE crawl_queue SET status = 'pending' WHERE job_id = ? AND status = 'active'",
                (self.job_id,),
            )

    def next_ready_at(self) -> float | None:
        with connect(self.db_path) as connection:
            row = connection.execute(
                "SELECT MIN(not_before) AS at FROM crawl_queue WHERE job_id = ? AND status = 'pending'",
                (self.job_id,),
            ).fetchone()
        return row["at"]

    def counts(self) -> dict[str, int]:
        counts = {"pending": 0, "active": 0, "done": 0, "failed": 0, "alias": 0}
        with connect(self.db_path) as connection:
            for row in connection.execute(
                "SELECT status, COUNT(*) AS n FROM crawl_queue WHERE job_id = ? GROUP BY status",
                (self.job_id,),
            ):
                counts[row["status"]] = row["n"]
        return counts

    def _update(self, connection, url: str, assignment: str, *values) -> None:
        connection.execute(
            f"UPDATE crawl_queue SET {assignment} WHERE job_id = ? AND url = ?",
            (*values, self.job_id, url),
        )
