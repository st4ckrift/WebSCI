"""Keeping the keyword and vector indexes in step with stored pages."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from websci import vectors
from websci.config import AppConfig
from websci.db import connect, init_db, rebuild_fts
from websci.embeddings import Embedder
from websci.logging_utils import get_logger
from websci.metrics import MetricsRegistry

logger = get_logger(__name__)


@dataclass(frozen=True)
class IndexReport:
    pages: int
    embedded_pages: int
    chunks: int
    seconds: float


@dataclass(frozen=True)
class IndexHealth:
    pages: int
    missing_keyword: int
    extra_keyword: int
    missing_vectors: int
    extra_vectors: int
    missing_html: int

    @property
    def ok(self) -> bool:
        return not any((self.missing_keyword, self.extra_keyword, self.missing_vectors, self.extra_vectors))


class PageIndexer:
    def __init__(
        self,
        config: AppConfig,
        db_path: str | Path,
        chroma_path: str | Path,
        embedder: Embedder | None = None,
    ):
        self.config = config
        self.db_path = Path(db_path).resolve()
        self.chroma_path = Path(chroma_path).resolve()
        self.embedder = embedder or Embedder(config.embedding_model, config.embedding_batch_size)
        init_db(self.db_path)

    @property
    def version(self) -> str:
        return f"2:{self.config.embedding_model}"

    def index(self, *, rebuild: bool = False) -> IndexReport:
        """Embed new and changed pages. A rebuild re-embeds everything."""
        started = time.perf_counter()
        store = vectors.client(self.chroma_path)
        with connect(self.db_path) as connection:
            row = connection.execute("SELECT value FROM meta WHERE key = 'index'").fetchone()
        if rebuild or row is None or row["value"] != self.version:
            # Load first so a missing model leaves the old index in place.
            self.embedder.load()
            self._reset(store)
        collection = vectors.chunk_collection(store)
        self._drop_stale(collection)
        embedded = self._embed_pending(collection)
        if vectors.LEGACY_COLLECTION in vectors.names(store):
            store.delete_collection(vectors.LEGACY_COLLECTION)
        with connect(self.db_path) as connection:
            pages = connection.execute("SELECT COUNT(*) FROM pages WHERE deleted = 0").fetchone()[0]
        seconds = time.perf_counter() - started
        MetricsRegistry(self.db_path).observe_latency("index", seconds)
        return IndexReport(pages, embedded, collection.count(), seconds)

    def health(self) -> IndexHealth:
        store = vectors.client(self.chroma_path)
        with connect(self.db_path) as connection:
            rows = connection.execute(
                "SELECT rowid, url, content_hash, text, raw_html_path FROM pages WHERE deleted = 0"
            ).fetchall()
            keyword = {r[0] for r in connection.execute("SELECT id FROM pages_fts_docsize")}
            state = dict(connection.execute("SELECT url, content_hash FROM page_index_state").fetchall())
        embedded: set[str] = set()
        if vectors.COLLECTION in vectors.names(store):
            metadatas = vectors.chunk_collection(store).get(include=["metadatas"])["metadatas"]
            embedded = {item["url"] for item in metadatas}
        live_ids = {r["rowid"] for r in rows}
        urls = {r["url"] for r in rows}
        root = self.db_path.parent.parent
        return IndexHealth(
            pages=len(rows),
            missing_keyword=len(live_ids - keyword),
            extra_keyword=len(keyword - live_ids),
            missing_vectors=sum(
                1 for r in rows
                if r["text"] and (r["url"] not in embedded or state.get(r["url"]) != r["content_hash"])
            ),
            extra_vectors=len(embedded - urls),
            missing_html=sum(1 for r in rows if not (root / r["raw_html_path"]).exists()),
        )

    def repair(self) -> IndexReport:
        with connect(self.db_path) as connection:
            rebuild_fts(connection)
        store = vectors.client(self.chroma_path)
        present: set[str] = set()
        if vectors.COLLECTION in vectors.names(store):
            metadatas = vectors.chunk_collection(store).get(include=["metadatas"])["metadatas"]
            present = {item["url"] for item in metadatas}
        with connect(self.db_path) as connection:
            indexed = [r["url"] for r in connection.execute("SELECT url FROM page_index_state")]
            connection.executemany(
                "DELETE FROM page_index_state WHERE url = ?",
                [(url,) for url in indexed if url not in present],
            )
            orphans = present - {r["url"] for r in connection.execute("SELECT url FROM pages WHERE deleted = 0")}
        if orphans:
            vectors.chunk_collection(store).delete(where={"url": {"$in": sorted(orphans)}})
        return self.index()

    def _reset(self, store) -> None:
        if vectors.COLLECTION in vectors.names(store):
            store.delete_collection(vectors.COLLECTION)
        with connect(self.db_path) as connection:
            connection.execute("DELETE FROM page_index_state")
            rebuild_fts(connection)
            connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('index', ?)", (self.version,))

    def _drop_stale(self, collection) -> None:
        with connect(self.db_path) as connection:
            stale = [
                r["url"] for r in connection.execute(
                    "SELECT s.url FROM page_index_state s LEFT JOIN pages p ON p.url = s.url "
                    "WHERE p.url IS NULL OR p.deleted = 1"
                )
            ]
        if not stale:
            return
        collection.delete(where={"url": {"$in": stale}})
        with connect(self.db_path) as connection:
            connection.executemany("DELETE FROM page_index_state WHERE url = ?", [(u,) for u in stale])

    def _embed_pending(self, collection) -> int:
        with connect(self.db_path) as connection:
            pages = connection.execute(
                "SELECT p.url, p.title, p.text, p.content_hash FROM pages p "
                "LEFT JOIN page_index_state s ON s.url = p.url "
                "WHERE p.deleted = 0 AND (s.url IS NULL OR s.content_hash != p.content_hash)"
            ).fetchall()
        for number, page in enumerate(pages, start=1):
            collection.delete(where={"url": page["url"]})
            chunks = self.embedder.chunks(page["text"])
            if chunks:
                title = page["title"] or ""
                collection.upsert(
                    ids=[f"{page['url']}#{i}" for i in range(len(chunks))],
                    documents=chunks,
                    embeddings=self.embedder.encode([f"{title}\n{chunk}".strip() for chunk in chunks]),
                    metadatas=[{"url": page["url"], "title": title} for _ in chunks],
                )
            with connect(self.db_path) as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO page_index_state (url, content_hash, indexed_at) VALUES (?, ?, ?)",
                    (page["url"], page["content_hash"], datetime.now(UTC).replace(microsecond=0).isoformat()),
                )
            logger.info("Embedded %s/%s: %s", number, len(pages), page["url"])
        return len(pages)
