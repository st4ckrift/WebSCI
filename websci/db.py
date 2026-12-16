"""SQLite access and schema."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    url TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    title TEXT,
    text TEXT NOT NULL,
    raw_html_path TEXT NOT NULL,
    fetched_at TIMESTAMP NOT NULL,
    http_status INTEGER NOT NULL,
    etag TEXT,
    last_modified TEXT,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS page_links (
    page_url TEXT NOT NULL,
    link TEXT NOT NULL,
    PRIMARY KEY (page_url, link)
);
CREATE TABLE IF NOT EXISTS url_aliases (
    requested TEXT PRIMARY KEY,
    final TEXT NOT NULL
);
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
    error TEXT
);
CREATE TABLE IF NOT EXISTS crawl_job_urls (
    job_id TEXT NOT NULL,
    url TEXT NOT NULL,
    category TEXT NOT NULL,
    reason TEXT,
    title TEXT,
    stored_at TIMESTAMP,
    PRIMARY KEY (job_id, url)
);
CREATE TABLE IF NOT EXISTS crawl_queue (
    job_id TEXT NOT NULL,
    url TEXT NOT NULL,
    domain TEXT NOT NULL,
    depth INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    not_before REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, url)
);
CREATE INDEX IF NOT EXISTS idx_crawl_queue_status ON crawl_queue(job_id, status, domain);
CREATE INDEX IF NOT EXISTS idx_crawl_jobs_created_at ON crawl_jobs(created_at);
CREATE TABLE IF NOT EXISTS page_index_state (
    url TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    indexed_at TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS application_metrics (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0.0
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after 1.0, applied to existing databases.
ADDED_COLUMNS = {
    "pages": {
        "etag": "TEXT",
        "last_modified": "TEXT",
        "deleted": "INTEGER NOT NULL DEFAULT 0",
        "author": "TEXT",
        "published": "TEXT",
        "fields": "TEXT",
        "fetch_signature": "TEXT",
        "rendered": "INTEGER NOT NULL DEFAULT 0",
    },
    "crawl_jobs": {
        "new_pages": "INTEGER NOT NULL DEFAULT 0",
        "updated_pages": "INTEGER NOT NULL DEFAULT 0",
        "unchanged_pages": "INTEGER NOT NULL DEFAULT 0",
        "options": "TEXT",
        "heartbeat": "REAL",
        "pid": "INTEGER",
    },
}

# The 'delete' command corrupts an external-content FTS5 index when the row was
# never indexed, so deleted pages are excluded from both halves of the update.
FTS = """
DROP TRIGGER IF EXISTS pages_ai;
DROP TRIGGER IF EXISTS pages_ad;
DROP TRIGGER IF EXISTS pages_au;
CREATE TRIGGER pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, title, text)
    SELECT new.rowid, new.title, new.text WHERE new.deleted = 0;
END;
CREATE TRIGGER pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
    SELECT 'delete', old.rowid, old.title, old.text WHERE old.deleted = 0;
END;
CREATE TRIGGER pages_au AFTER UPDATE OF title, text, deleted ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, title, text)
    SELECT 'delete', old.rowid, old.title, old.text WHERE old.deleted = 0;
    INSERT INTO pages_fts(rowid, title, text)
    SELECT new.rowid, new.title, new.text WHERE new.deleted = 0;
END;
"""

SCHEMA_VERSION = "2"


@contextmanager
def connect(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Yield a connection that commits on success and is always closed."""
    connection = sqlite3.connect(str(db_path), timeout=30.0)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def rebuild_fts(connection: sqlite3.Connection) -> None:
    # FTS5's own 'rebuild' would re-add deleted pages.
    connection.execute("INSERT INTO pages_fts(pages_fts) VALUES ('delete-all')")
    connection.execute(
        "INSERT INTO pages_fts(rowid, title, text) "
        "SELECT rowid, title, text FROM pages WHERE deleted = 0"
    )


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)
        for table, columns in ADDED_COLUMNS.items():
            present = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
            for name, declaration in columns.items():
                if name not in present:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        connection.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts "
            "USING fts5(title, text, content='pages', content_rowid='rowid')"
        )
        row = connection.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
        if row is None or row["value"] != SCHEMA_VERSION:
            connection.executescript(FTS)
            rebuild_fts(connection)
            connection.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)",
                (SCHEMA_VERSION,),
            )
