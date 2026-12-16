import sqlite3
from pathlib import Path

from websci.logging_utils import get_logger

logger = get_logger(__name__)


class MetricsRegistry:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).resolve()
        self._initialize_db()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), timeout=5.0)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_db(self):
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS application_metrics (
                    key TEXT PRIMARY KEY,
                    value REAL NOT NULL DEFAULT 0.0
                )
                """)

    def inc(self, key: str, amount: float = 1.0):
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO application_metrics (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = value + excluded.value
                """,
                (key, amount),
            )

    def set(self, key: str, value: float):
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO application_metrics (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def observe_latency(self, prefix: str, duration_sec: float):
        self.inc(f"{prefix}_latency_sum", duration_sec)
        self.inc(f"{prefix}_latency_count", 1.0)

    def get_all(self) -> dict[str, float]:
        raw = {}
        with self._connect() as connection:
            try:
                # 1. Fetch latency counters and explicit errors
                rows = connection.execute(
                    "SELECT key, value FROM application_metrics"
                ).fetchall()
                raw = {r["key"]: r["value"] for r in rows}

                # 2. Derive main counts from jobs
                job_aggs = connection.execute("""
                    SELECT 
                        SUM(pages_crawled) as pages_fetched,
                        SUM(pages_indexed) as pages_indexed,
                        SUM(new_pages) as new_pages,
                        SUM(updated_pages) as pages_updated,
                        SUM(unchanged_pages) as unchanged_pages,
                        SUM(duplicates) as duplicates
                    FROM crawl_jobs
                """).fetchone()
                if job_aggs and job_aggs["pages_fetched"] is not None:
                    raw["pages_fetched"] = job_aggs["pages_fetched"]
                    raw["pages_indexed"] = job_aggs["pages_indexed"]
                    raw["new_pages"] = job_aggs["new_pages"]
                    raw["pages_updated"] = job_aggs["pages_updated"]
                    raw["unchanged_pages"] = job_aggs["unchanged_pages"]
                    raw["duplicates"] = job_aggs["duplicates"]
                else:
                    raw["pages_fetched"] = 0
                    raw["pages_indexed"] = 0
                    raw["new_pages"] = 0
                    raw["pages_updated"] = 0
                    raw["unchanged_pages"] = 0
                    raw["duplicates"] = 0

                # 3. Frontier stats (pages discovered, retries)
                fc = connection.execute(
                    "SELECT COUNT(*) as discovered, SUM(retry_count) as retries FROM frontier"
                ).fetchone()
                if fc:
                    raw["pages_discovered"] = fc["discovered"] or 0
                    raw["retry_count"] = fc["retries"] or 0
                else:
                    raw["pages_discovered"] = 0
                    raw["retry_count"] = 0

            except sqlite3.OperationalError:
                pass

        metrics = {}
        for k in [
            "pages_discovered",
            "pages_fetched",
            "pages_indexed",
            "pages_updated",
            "unchanged_pages",
            "duplicates",
            "robots_blocked",
            "http_errors",
            "network_errors",
            "retry_count",
        ]:
            metrics[k] = int(raw.get(k, 0))

        def compute_avg_ms(prefix: str) -> float:
            count = raw.get(f"{prefix}_count", 0)
            total_sum = raw.get(f"{prefix}_sum", 0)
            if count > 0:
                return round((total_sum / count) * 1000.0, 1)
            return 0.0

        metrics["avg_fetch_ms"] = compute_avg_ms("fetch_latency")
        metrics["avg_extraction_ms"] = compute_avg_ms("extract_latency")
        metrics["avg_indexing_ms"] = compute_avg_ms("index_latency")
        return metrics


def get_metrics_registry(project_root: str | Path) -> MetricsRegistry:
    return MetricsRegistry(Path(project_root) / "data" / "db.sqlite")
