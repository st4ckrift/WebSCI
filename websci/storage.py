"""Stored pages, their links and raw HTML files."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from websci.db import connect, init_db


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
    author: str | None = None
    published: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    fetch_signature: str | None = None
    rendered: bool = False
    id: int | None = None


def content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


class PageStorage:
    def __init__(self, db_path: str | Path, raw_dir: str | Path):
        self.db_path = Path(db_path).resolve()
        self.raw_dir = Path(raw_dir).resolve()
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        init_db(self.db_path)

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
        author: str | None = None,
        published: str | None = None,
        fields: dict[str, Any] | None = None,
        fetch_signature: str | None = None,
        rendered: bool = False,
        links: list[str] | None = None,
    ) -> None:
        text = text.strip()
        digest = content_hash(text)
        relative = self._raw_html_path(url, digest)
        absolute = self.raw_dir.parent.parent / relative
        if not absolute.exists():
            absolute.parent.mkdir(parents=True, exist_ok=True)
            absolute.write_text(html_text, encoding="utf-8", errors="replace")

        values = {
            "url": url,
            "content_hash": digest,
            "title": title,
            "text": text,
            "raw_html_path": relative.as_posix(),
            "fetched_at": fetched_at,
            "http_status": http_status,
            "etag": etag,
            "last_modified": last_modified,
            "deleted": 0,
            "author": author,
            "published": published,
            "fields": json.dumps(fields, ensure_ascii=False) if fields else None,
            "fetch_signature": fetch_signature,
            "rendered": int(rendered),
        }
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        updates = ", ".join(f"{name} = excluded.{name}" for name in values if name != "url")
        with connect(self.db_path) as connection:
            connection.execute(
                f"INSERT INTO pages ({columns}) VALUES ({marks}) "
                f"ON CONFLICT(url) DO UPDATE SET {updates}",
                list(values.values()),
            )
            if links is not None:
                connection.execute("DELETE FROM page_links WHERE page_url = ?", (url,))
                connection.executemany(
                    "INSERT OR IGNORE INTO page_links (page_url, link) VALUES (?, ?)",
                    [(url, link) for link in links],
                )

    def touch(self, url: str, fetched_at: str, etag: str | None, last_modified: str | None) -> None:
        with connect(self.db_path) as connection:
            connection.execute(
                "UPDATE pages SET fetched_at = ?, etag = COALESCE(?, etag), "
                "last_modified = COALESCE(?, last_modified) WHERE url = ?",
                (fetched_at, etag, last_modified, url),
            )

    def set_alias(self, requested: str, final: str) -> None:
        with connect(self.db_path) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO url_aliases (requested, final) VALUES (?, ?)",
                (requested, final),
            )

    def lookup(self, requested: str) -> PageRecord | None:
        """Find the page last stored for a URL, following its recorded redirect."""
        with connect(self.db_path) as connection:
            alias = connection.execute(
                "SELECT final FROM url_aliases WHERE requested = ?", (requested,)
            ).fetchone()
        return self.find_by_url(alias["final"] if alias else requested)

    def find_by_url(self, url: str) -> PageRecord | None:
        return self._one("url = ?", url)

    def find_by_id(self, page_id: int) -> PageRecord | None:
        return self._one("rowid = ?", page_id)

    def links(self, url: str) -> list[str]:
        with connect(self.db_path) as connection:
            rows = connection.execute("SELECT link FROM page_links WHERE page_url = ?", (url,))
            return [row["link"] for row in rows]

    def has_duplicate(self, url: str, digest: str) -> bool:
        with connect(self.db_path) as connection:
            row = connection.execute(
                "SELECT 1 FROM pages WHERE content_hash = ? AND url != ? AND deleted = 0 LIMIT 1",
                (digest, url),
            ).fetchone()
        return row is not None

    def mark_deleted(self, url: str) -> None:
        with connect(self.db_path) as connection:
            connection.execute("UPDATE pages SET deleted = 1 WHERE url = ?", (url,))

    def list_pages(
        self,
        *,
        domain: str | None = None,
        job_id: str | None = None,
        include_deleted: bool = False,
    ) -> list[PageRecord]:
        clauses, parameters = [], []
        if not include_deleted:
            clauses.append("deleted = 0")
        if job_id:
            clauses.append(
                "url IN (SELECT url FROM crawl_job_urls WHERE job_id = ? "
                "AND category NOT IN ('failed', 'skipped'))"
            )
            parameters.append(job_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with connect(self.db_path) as connection:
            rows = connection.execute(
                f"SELECT rowid AS id, * FROM pages {where} ORDER BY url", parameters
            ).fetchall()
        pages = [self._record(row) for row in rows]
        if domain:
            wanted = domain.lower().removeprefix("www.")
            pages = [p for p in pages if (urlsplit(p.url).hostname or "").removeprefix("www.") == wanted]
        return pages

    def _one(self, clause: str, value: Any) -> PageRecord | None:
        with connect(self.db_path) as connection:
            row = connection.execute(f"SELECT rowid AS id, * FROM pages WHERE {clause}", (value,)).fetchone()
        return self._record(row) if row else None

    @staticmethod
    def _record(row: Any) -> PageRecord:
        return PageRecord(
            url=row["url"],
            content_hash=row["content_hash"],
            title=row["title"],
            text=row["text"],
            raw_html_path=Path(row["raw_html_path"]),
            fetched_at=row["fetched_at"],
            http_status=row["http_status"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            deleted=bool(row["deleted"]),
            author=row["author"],
            published=row["published"],
            fields=json.loads(row["fields"]) if row["fields"] else {},
            fetch_signature=row["fetch_signature"],
            rendered=bool(row["rendered"]),
            id=row["id"],
        )

    @staticmethod
    def _raw_html_path(url: str, digest: str) -> Path:
        split = urlsplit(url)
        host = split.hostname or "unknown-site"
        if split.port is not None:
            host = f"{host}_{split.port}"
        safe = "".join(c if c.isalnum() or c in ".-_" else "_" for c in host).strip("._")
        return Path("data") / "raw" / (safe or "unknown-site") / f"{digest}.html"
