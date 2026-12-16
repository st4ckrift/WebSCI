"""Counters and latency averages reported by GET /metrics."""

from __future__ import annotations

from pathlib import Path

from websci.db import connect, init_db


class MetricsRegistry:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).resolve()
        init_db(self.db_path)

    def inc(self, key: str, amount: float = 1.0) -> None:
        with connect(self.db_path) as connection:
            connection.execute(
                "INSERT INTO application_metrics (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
                (key, amount),
            )

    def observe_latency(self, prefix: str, seconds: float) -> None:
        self.inc(f"{prefix}_latency_sum", seconds)
        self.inc(f"{prefix}_latency_count")

    def get_all(self) -> dict[str, float]:
        with connect(self.db_path) as connection:
            raw = {r["key"]: r["value"] for r in connection.execute("SELECT key, value FROM application_metrics")}
            jobs = connection.execute(
                "SELECT SUM(pages_crawled) AS pages_fetched, SUM(pages_indexed) AS pages_indexed, "
                "SUM(updated_pages) AS pages_updated, SUM(unchanged_pages) AS unchanged_pages, "
                "SUM(duplicates) AS duplicates FROM crawl_jobs"
            ).fetchone()
            queue = connection.execute(
                "SELECT COUNT(*) AS pages_discovered, SUM(attempts) AS retry_count FROM crawl_queue"
            ).fetchone()
        raw.update({key: jobs[key] or 0 for key in jobs.keys()})
        raw.update({key: queue[key] or 0 for key in queue.keys()})

        counters = (
            "pages_discovered", "pages_fetched", "pages_indexed", "pages_updated",
            "unchanged_pages", "duplicates", "robots_blocked", "http_errors",
            "network_errors", "retry_count",
        )
        metrics: dict[str, float] = {key: int(raw.get(key, 0)) for key in counters}
        for label, prefix in (("fetch", "fetch"), ("extraction", "extract"), ("indexing", "index")):
            count = raw.get(f"{prefix}_latency_count", 0)
            total = raw.get(f"{prefix}_latency_sum", 0)
            metrics[f"avg_{label}_ms"] = round(total / count * 1000, 1) if count else 0.0
        return metrics
