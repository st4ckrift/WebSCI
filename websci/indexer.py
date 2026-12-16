from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from websci.config import AppConfig
from websci.logging_utils import get_logger
from websci.metrics import get_metrics_registry

logger = get_logger(__name__)

COLLECTION_NAME = "pages"


@dataclass(frozen=True)
class IndexReport:
    fts_pages: int
    embedded_pages: int
    chroma_documents: int
    fts_seconds: float
    embedding_seconds: float
    total_seconds: float


class PageIndexer:
    def __init__(self, config: AppConfig, db_path: str | Path, chroma_path: str | Path):
        self.config = config
        self.db_path = Path(db_path).resolve()
        self.chroma_path = Path(chroma_path).resolve()

    def index_incremental(self) -> IndexReport:
        start = time.perf_counter()
        fts_start = time.perf_counter()
        with self._connect() as connection:
            self._ensure_fts(connection)
            self._ensure_index_state(connection)
            self._repair_fts_if_stale(connection)
            fts_pages = self._count_fts(connection)
        fts_seconds = time.perf_counter() - fts_start

        embedding_start = time.perf_counter()
        embedded_pages = self._sync_embeddings(rebuild=False)
        embedding_seconds = time.perf_counter() - embedding_start
        chroma_documents = self.count_chroma_documents()
        total_seconds = time.perf_counter() - start
        registry = get_metrics_registry(self.db_path.parent.parent)
        registry.observe_latency("index", total_seconds)
        return IndexReport(
            fts_pages=fts_pages,
            embedded_pages=embedded_pages,
            chroma_documents=chroma_documents,
            fts_seconds=fts_seconds,
            embedding_seconds=embedding_seconds,
            total_seconds=total_seconds,
        )

    def reindex(self) -> IndexReport:
        start = time.perf_counter()
        fts_start = time.perf_counter()
        with self._connect() as connection:
            self._ensure_index_state(connection)
            self._clear_fts(connection)
            self._ensure_fts(connection)
            self._rebuild_fts(connection)
            connection.execute("DELETE FROM page_index_state")
            fts_pages = self._count_fts(connection)
        fts_seconds = time.perf_counter() - fts_start

        embedding_start = time.perf_counter()
        self._clear_chroma_collection()
        embedded_pages = self._sync_embeddings(rebuild=True)
        embedding_seconds = time.perf_counter() - embedding_start
        chroma_documents = self.count_chroma_documents()
        total_seconds = time.perf_counter() - start
        registry = get_metrics_registry(self.db_path.parent.parent)
        registry.observe_latency("index", total_seconds)
        return IndexReport(
            fts_pages=fts_pages,
            embedded_pages=embedded_pages,
            chroma_documents=chroma_documents,
            fts_seconds=fts_seconds,
            embedding_seconds=embedding_seconds,
            total_seconds=total_seconds,
        )

    def count_chroma_documents(self) -> int:
        collection = self._get_collection()
        return int(collection.count())

    def sample_chroma_document(self) -> dict[str, Any] | None:
        collection = self._get_collection()
        result = collection.get(limit=1, include=["metadatas", "documents"])
        ids = result.get("ids") or []
        if not ids:
            return None
        return {
            "id": ids[0],
            "metadata": (result.get("metadatas") or [{}])[0],
            "document": (result.get("documents") or [""])[0],
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        return connection

    def _ensure_fts(self, connection: sqlite3.Connection) -> None:
        connection.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts
            USING fts5(
                title,
                text,
                content='pages',
                content_rowid='rowid'
            )
            """)
        connection.executescript("""
            CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
                INSERT INTO pages_fts(rowid, title, text)
                SELECT new.rowid, new.title, new.text WHERE new.deleted = 0;
            END;

            CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
                INSERT INTO pages_fts(pages_fts, rowid, title, text)
                VALUES ('delete', old.rowid, old.title, old.text);
            END;

            CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
                INSERT INTO pages_fts(pages_fts, rowid, title, text)
                VALUES ('delete', old.rowid, old.title, old.text);
                
                INSERT INTO pages_fts(rowid, title, text)
                SELECT new.rowid, new.title, new.text WHERE new.deleted = 0;
            END;
            """)

    def _clear_fts(self, connection: sqlite3.Connection) -> None:
        connection.executescript("""
            DROP TRIGGER IF EXISTS pages_ai;
            DROP TRIGGER IF EXISTS pages_ad;
            DROP TRIGGER IF EXISTS pages_au;
            DROP TABLE IF EXISTS pages_fts;
            """)

    def _rebuild_fts(self, connection: sqlite3.Connection) -> None:
        connection.execute("INSERT INTO pages_fts(pages_fts) VALUES ('delete-all')")
        connection.execute("""
            INSERT INTO pages_fts(rowid, title, text)
            SELECT rowid, title, text
            FROM pages
            WHERE deleted = 0
            """)

    def _repair_fts_if_stale(self, connection: sqlite3.Connection) -> None:
        pages_row = connection.execute("SELECT COUNT(*) AS count FROM pages").fetchone()
        pages_count = int(pages_row["count"]) if pages_row is not None else 0
        indexed_row = connection.execute(
            "SELECT COUNT(*) AS count FROM pages_fts_docsize"
        ).fetchone()
        indexed_count = int(indexed_row["count"]) if indexed_row is not None else 0
        if indexed_count < pages_count:
            logger.info(
                "FTS index is missing %s row(s); rebuilding.",
                pages_count - indexed_count,
            )
            connection.execute("INSERT INTO pages_fts(pages_fts) VALUES ('rebuild')")

    def _count_fts(self, connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT COUNT(*) AS count FROM pages_fts").fetchone()
        return int(row["count"] if row is not None else 0)

    def _ensure_index_state(self, connection: sqlite3.Connection) -> None:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS page_index_state (
                url TEXT PRIMARY KEY,
                content_hash TEXT NOT NULL,
                indexed_at TIMESTAMP NOT NULL
            )
            """)

    def _sync_embeddings(self, *, rebuild: bool) -> int:
        self.chroma_path.mkdir(parents=True, exist_ok=True)
        collection = self._get_collection()
        pages = self._pages_needing_embeddings(rebuild=rebuild)
        stale_urls = self._stale_indexed_urls()
        if stale_urls:
            collection.delete(ids=stale_urls)
            with self._connect() as connection:
                connection.executemany(
                    "DELETE FROM page_index_state WHERE url = ?",
                    [(url,) for url in stale_urls],
                )

        if not pages:
            logger.info("No new or changed pages to embed.")
            return 0

        logger.info("Embedding model:")
        logger.info("%s", self.config.embedding_model)
        model = self._load_embedding_model()
        embedded_count = 0
        batch_size = self.config.indexing.embedding_batch_size
        for batch_number, offset in enumerate(
            range(0, len(pages), batch_size), start=1
        ):
            batch = pages[offset : offset + batch_size]
            logger.info("Batch %s:", batch_number)
            logger.info("%s pages", len(batch))
            documents = [row["text"] for row in batch]
            embeddings = model.encode(
                documents, batch_size=batch_size, show_progress_bar=False
            ).tolist()
            ids = [row["url"] for row in batch]
            metadatas = [
                {
                    "title": row["title"] or "",
                    "url": row["url"],
                    "snippet": _snippet(row["text"]),
                }
                for row in batch
            ]
            collection.upsert(
                ids=ids, documents=documents, metadatas=metadatas, embeddings=embeddings
            )
            self._mark_indexed(batch)
            embedded_count += len(batch)
        return embedded_count

    def _pages_needing_embeddings(self, *, rebuild: bool) -> list[sqlite3.Row]:
        with self._connect() as connection:
            self._ensure_index_state(connection)
            if rebuild:
                rows = connection.execute("""
                    SELECT url, content_hash, title, text
                    FROM pages
                    WHERE deleted = 0
                    ORDER BY fetched_at ASC, url ASC
                    """).fetchall()
            else:
                rows = connection.execute("""
                    SELECT pages.url, pages.content_hash, pages.title, pages.text
                    FROM pages
                    LEFT JOIN page_index_state
                        ON page_index_state.url = pages.url
                    WHERE pages.deleted = 0 AND (page_index_state.url IS NULL
                        OR page_index_state.content_hash != pages.content_hash)
                    ORDER BY pages.fetched_at ASC, pages.url ASC
                    """).fetchall()
        return list(rows)

    def _stale_indexed_urls(self) -> list[str]:
        with self._connect() as connection:
            self._ensure_index_state(connection)
            rows = connection.execute("""
                SELECT page_index_state.url
                FROM page_index_state
                LEFT JOIN pages
                    ON pages.url = page_index_state.url
                WHERE pages.url IS NULL OR pages.deleted = 1
                """).fetchall()
        return [row["url"] for row in rows]

    def _mark_indexed(self, pages: list[sqlite3.Row]) -> None:
        indexed_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO page_index_state (url, content_hash, indexed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    indexed_at = excluded.indexed_at
                """,
                [(row["url"], row["content_hash"], indexed_at) for row in pages],
            )

    def _get_collection(self):
        chromadb = self._load_chromadb()
        client = chromadb.PersistentClient(path=str(self.chroma_path))
        return client.get_or_create_collection(name=COLLECTION_NAME)

    def _clear_chroma_collection(self) -> None:
        chromadb = self._load_chromadb()
        client = chromadb.PersistentClient(path=str(self.chroma_path))
        try:
            client.delete_collection(COLLECTION_NAME)
        except Exception:  # noqa: BLE001
            return

    @staticmethod
    def _load_chromadb():
        try:
            import chromadb
        except ImportError as exc:
            raise RuntimeError(
                "chromadb is required for Phase 8. Run: python -m pip install -r requirements.txt"
            ) from exc
        return chromadb

    def _load_embedding_model(self):
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError(
                "sentence-transformers is required for Phase 8. Run: python -m pip install -r requirements.txt"
            ) from exc
        return SentenceTransformer(self.config.embedding_model)


def _snippet(text: str) -> str:
    return " ".join(text.split())[:200]
