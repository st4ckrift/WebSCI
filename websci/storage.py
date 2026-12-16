from __future__ import annotations

import hashlib
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from websci.frontier import normalize_url
from websci.logging_utils import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class PageRecord:
    url: str
    content_hash: str
    title: str | None
    text: str
    raw_html_path: Path
    fetched_at: str
    http_status: int
    etag: str | None = None
    last_modified: str | None = None
    deleted: bool = False


@dataclass(frozen=True)
class SavePageResult:
    page: PageRecord
    duplicate: bool
    existing_url: str | None
    html_written: bool
    content_changed: bool = False


class PageStorage:
    def __init__(self, db_path: str | Path, raw_dir: str | Path):
        self.db_path = Path(db_path).resolve()
        self.raw_dir = Path(raw_dir).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self._initialize_db()
        self._organize_existing_raw_files()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize_db(self) -> None:
        with self._connect() as connection:
            connection.execute("""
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
                )
                """)
            table_info = [
                row["name"]
                for row in connection.execute("PRAGMA table_info(pages)").fetchall()
            ]
            if "etag" not in table_info:
                connection.execute("ALTER TABLE pages ADD COLUMN etag TEXT")
            if "last_modified" not in table_info:
                connection.execute("ALTER TABLE pages ADD COLUMN last_modified TEXT")
            if "deleted" not in table_info:
                connection.execute(
                    "ALTER TABLE pages ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0"
                )

    def save_page(
        self,
        *,
        url: str,
        title: str | None,
        text: str,
        html_text: str,
        fetched_at: str,
        http_status: int,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> SavePageResult:
        normalized_url = normalize_url(url)
        cleaned_text = text.strip()
        content_hash = hashlib.sha256(cleaned_text.encode("utf-8")).hexdigest()
        raw_html_rel_path = self._raw_html_rel_path(normalized_url, content_hash)
        raw_html_path = self._absolute_raw_html_path(raw_html_rel_path)
        html_preexisted = raw_html_path.exists()

        logger.info("Computed SHA-256:")
        logger.info("%s", content_hash)

        existing_by_url = self.find_by_url(normalized_url)
        content_changed = (
            existing_by_url is not None and existing_by_url.content_hash != content_hash
        )

        existing_by_hash = self.find_by_hash(content_hash)
        duplicate = (
            existing_by_hash is not None and existing_by_hash.url != normalized_url
        )
        existing_url = existing_by_hash.url if duplicate and existing_by_hash else None

        if duplicate:
            logger.info("Duplicate content detected.")
            logger.info("Original:")
            logger.info("%s", existing_by_hash.url if existing_by_hash else "(unknown)")
            logger.info("Duplicate:")
            logger.info("%s", normalized_url)
            logger.info("Content hash:")
            logger.info("%s", content_hash)
            logger.info("Skipping HTML write.")
            logger.info("Updating URL mapping.")

        if not html_preexisted:
            raw_html_path.parent.mkdir(parents=True, exist_ok=True)
            raw_html_path.write_text(html_text, encoding="utf-8")

        record = PageRecord(
            url=normalized_url,
            content_hash=content_hash,
            title=title,
            text=cleaned_text,
            raw_html_path=raw_html_rel_path,
            fetched_at=fetched_at,
            http_status=http_status,
            etag=etag,
            last_modified=last_modified,
        )

        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO pages (
                    url, content_hash, title, text, raw_html_path, fetched_at, http_status, etag, last_modified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    title = excluded.title,
                    text = excluded.text,
                    raw_html_path = excluded.raw_html_path,
                    fetched_at = excluded.fetched_at,
                    http_status = excluded.http_status,
                    etag = excluded.etag,
                    last_modified = excluded.last_modified
                """,
                (
                    record.url,
                    record.content_hash,
                    record.title,
                    record.text,
                    str(record.raw_html_path),
                    record.fetched_at,
                    record.http_status,
                    record.etag,
                    record.last_modified,
                ),
            )

        logger.info("Stored page:")
        logger.info("%s", normalized_url)
        logger.info("Raw HTML:")
        logger.info("%s", raw_html_rel_path)

        return SavePageResult(
            page=record,
            duplicate=duplicate,
            existing_url=existing_url,
            html_written=not html_preexisted,
            content_changed=content_changed,
        )

    def mark_deleted(self, url: str) -> None:
        normalized_url = normalize_url(url)
        with self._connect() as connection:
            connection.execute(
                "UPDATE pages SET deleted = 1 WHERE url = ?",
                (normalized_url,),
            )

    def find_by_url(self, url: str) -> PageRecord | None:
        normalized_url = normalize_url(url)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT url, content_hash, title, text, raw_html_path, fetched_at, http_status, etag, last_modified
                FROM pages
                WHERE url = ?
                """,
                (normalized_url,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def update_fetched_at(
        self,
        url: str,
        fetched_at: str,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> PageRecord | None:
        normalized_url = normalize_url(url)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE pages
                SET fetched_at = ?,
                    etag = COALESCE(?, etag),
                    last_modified = COALESCE(?, last_modified)
                WHERE url = ?
                """,
                (fetched_at, etag, last_modified, normalized_url),
            )
        return self.find_by_url(normalized_url)

    def find_by_hash(self, content_hash: str) -> PageRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT url, content_hash, title, text, raw_html_path, fetched_at, http_status, etag, last_modified
                FROM pages
                WHERE content_hash = ?
                ORDER BY fetched_at ASC, url ASC
                LIMIT 1
                """,
                (content_hash,),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_record(row)

    def list_pages(self) -> list[PageRecord]:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT url, content_hash, title, text, raw_html_path, fetched_at, http_status, etag, last_modified
                FROM pages
                ORDER BY fetched_at ASC, url ASC
                """).fetchall()
        return [self._row_to_record(row) for row in rows]

    def count_pages(self) -> int:
        with self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS count FROM pages").fetchone()
        return int(row["count"] if row is not None else 0)

    def count_unique_hashes(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(DISTINCT content_hash) AS count FROM pages"
            ).fetchone()
        return int(row["count"] if row is not None else 0)

    def duplicate_page_count(self) -> int:
        return self.count_pages() - self.count_unique_hashes()

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> PageRecord:
        keys = row.keys()
        return PageRecord(
            url=row["url"],
            content_hash=row["content_hash"],
            title=row["title"],
            text=row["text"],
            raw_html_path=Path(row["raw_html_path"]),
            fetched_at=row["fetched_at"],
            http_status=row["http_status"],
            etag=row["etag"] if "etag" in keys else None,
            last_modified=row["last_modified"] if "last_modified" in keys else None,
            deleted=bool(row["deleted"]) if "deleted" in keys else False,
        )

    def _organize_existing_raw_files(self) -> None:
        with self._connect() as connection:
            rows = connection.execute("""
                SELECT url, content_hash, raw_html_path
                FROM pages
                """).fetchall()

            updates: list[tuple[str, str]] = []
            for row in rows:
                normalized_url = normalize_url(row["url"])
                desired_rel_path = self._raw_html_rel_path(
                    normalized_url, row["content_hash"]
                )
                current_rel_path = Path(row["raw_html_path"])
                current_abs_path = self._absolute_raw_html_path(current_rel_path)
                desired_abs_path = self._absolute_raw_html_path(desired_rel_path)
                legacy_abs_path = self.raw_dir / f"{row['content_hash']}.html"
                desired_abs_path.parent.mkdir(parents=True, exist_ok=True)

                if current_rel_path == desired_rel_path and desired_abs_path.exists():
                    continue

                if current_abs_path.exists() and current_abs_path != desired_abs_path:
                    shutil.move(str(current_abs_path), str(desired_abs_path))
                    current_json = current_abs_path.with_suffix(".json")
                    desired_json = desired_abs_path.with_suffix(".json")
                    if current_json.exists() and not desired_json.exists():
                        shutil.move(str(current_json), str(desired_json))
                elif not desired_abs_path.exists() and current_abs_path.exists():
                    shutil.move(str(current_abs_path), str(desired_abs_path))
                elif not desired_abs_path.exists() and legacy_abs_path.exists():
                    shutil.move(str(legacy_abs_path), str(desired_abs_path))
                    legacy_json = legacy_abs_path.with_suffix(".json")
                    desired_json = desired_abs_path.with_suffix(".json")
                    if legacy_json.exists() and not desired_json.exists():
                        shutil.move(str(legacy_json), str(desired_json))

                updates.append((str(desired_rel_path), normalized_url))

            if updates:
                connection.executemany(
                    """
                    UPDATE pages
                    SET raw_html_path = ?
                    WHERE url = ?
                    """,
                    updates,
                )

    def _raw_html_rel_path(self, normalized_url: str, content_hash: str) -> Path:
        site_folder = self._site_folder_name(normalized_url)
        return Path("data") / "raw" / site_folder / f"{content_hash}.html"

    def _absolute_raw_html_path(self, relative_path: Path) -> Path:
        return self.raw_dir.parent.parent / relative_path

    @staticmethod
    def _site_folder_name(url: str) -> str:
        hostname = normalize_url(url)
        from urllib.parse import urlsplit

        split = urlsplit(hostname)
        host = split.hostname or "unknown-site"
        if split.port is not None:
            default_port = (split.scheme == "http" and split.port == 80) or (
                split.scheme == "https" and split.port == 443
            )
            if not default_port:
                host = f"{host}_{split.port}"
        safe = []
        for character in host.lower():
            if character.isalnum() or character in {".", "-", "_"}:
                safe.append(character)
            else:
                safe.append("_")
        folder = "".join(safe).strip("._")
        return folder or "unknown-site"
