"""Hybrid search engine combining SQLite FTS5 keyword search and Chroma vector search."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websci.config import AppConfig
from websci.indexer import COLLECTION_NAME
from websci.logging_utils import get_logger

logger = get_logger(__name__)

DEFAULT_TOP_K = 10
DEFAULT_RRF_K = 60
SNIPPET_LENGTH = 200
SEMANTIC_MULTIPLIER = 2
_WHITESPACE_RE = re.compile(r"\s+")
_SPECIAL_CHARS_RE = re.compile(r"[^\w]+", re.UNICODE)


class SearchError(ValueError):
    """Raised when a search cannot be executed."""


@dataclass(frozen=True)
class FtsCandidate:
    url: str
    title: str
    text: str
    bm25_score: float
    rank: int


@dataclass(frozen=True)
class SemanticCandidate:
    url: str
    metadata: dict[str, Any]
    similarity_score: float
    distance: float
    rank: int


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    snippet: str
    fused_score: float
    keyword_score: float | None
    semantic_score: float | None
    fts_rank: int | None = None
    vector_rank: int | None = None


@dataclass(frozen=True)
class SearchRun:
    query: str
    results: list[SearchResult]
    fts_candidates: list[FtsCandidate]
    semantic_candidates: list[SemanticCandidate]
    fts_seconds: float
    semantic_seconds: float
    fusion_seconds: float
    snippet_seconds: float
    model_load_seconds: float
    total_seconds: float


class HybridSearchEngine:
    """Runs keyword, semantic, and fused hybrid searches against existing indexes."""

    def __init__(
        self,
        config: AppConfig,
        db_path: str | Path,
        chroma_path: str | Path,
        *,
        top_k: int = DEFAULT_TOP_K,
        rrf_k: int = DEFAULT_RRF_K,
    ):
        if top_k < 1:
            raise ValueError("top_k must be a positive integer.")
        if rrf_k < 1:
            raise ValueError("rrf_k must be a positive integer.")
        self.config = config
        self.db_path = Path(db_path).resolve()
        self.chroma_path = Path(chroma_path).resolve()
        self.top_k = top_k
        self.rrf_k = rrf_k
        self._model = None
        self._collection = None
        self._model_load_seconds = 0.0

    def search(self, query: str, top_k: int | None = None) -> SearchRun:
        """Run a hybrid search and return candidates plus fused results."""
        if top_k is None:
            top_k = self.top_k
        if top_k < 1:
            raise ValueError("top_k must be a positive integer.")

        normalized_query = _normalize_whitespace(query).strip()
        if not normalized_query:
            raise SearchError("Search query cannot be empty.")

        total_start = time.perf_counter()
        connection = self._connect()
        try:
            if not self._query_has_indexed_term(connection, normalized_query):
                total_seconds = time.perf_counter() - total_start
                logger.info("Returning top 0 results.")
                return SearchRun(
                    query=normalized_query,
                    results=[],
                    fts_candidates=[],
                    semantic_candidates=[],
                    fts_seconds=0.0,
                    semantic_seconds=0.0,
                    fusion_seconds=0.0,
                    snippet_seconds=0.0,
                    model_load_seconds=0.0,
                    total_seconds=total_seconds,
                )

            logger.info("Running FTS search...")
            fts_start = time.perf_counter()
            fts_candidates = self._keyword_search(connection, normalized_query, top_k)
            fts_seconds = time.perf_counter() - fts_start

            logger.info("Running semantic search...")
            model_cached = self._model is not None
            semantic_start = time.perf_counter()
            semantic_candidates = self._semantic_search(
                normalized_query, top_k * SEMANTIC_MULTIPLIER
            )
            semantic_seconds = time.perf_counter() - semantic_start
            model_load_seconds = 0.0 if model_cached else self._model_load_seconds

            logger.info("Applying Reciprocal Rank Fusion...")
            fusion_start = time.perf_counter()
            ranked_entries = self._fuse(fts_candidates, semantic_candidates, top_k)
            fusion_seconds = time.perf_counter() - fusion_start

            snippet_start = time.perf_counter()
            results = self._build_results(connection, normalized_query, ranked_entries)
            snippet_seconds = time.perf_counter() - snippet_start
        finally:
            connection.close()

        total_seconds = time.perf_counter() - total_start
        logger.info("Returning top %s results.", len(results))

        return SearchRun(
            query=normalized_query,
            results=results,
            fts_candidates=fts_candidates,
            semantic_candidates=semantic_candidates,
            fts_seconds=fts_seconds,
            semantic_seconds=semantic_seconds,
            fusion_seconds=fusion_seconds,
            snippet_seconds=snippet_seconds,
            model_load_seconds=model_load_seconds,
            total_seconds=total_seconds,
        )

    def _query_has_indexed_term(
        self, connection: sqlite3.Connection, query: str
    ) -> bool:
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pages_fts'"
        ).fetchone()
        if table_exists is None:
            raise SearchError("FTS index not found. Run: python main.py index first.")
        for raw_token in _WHITESPACE_RE.split(query.strip()):
            token = raw_token.replace('"', '""')
            if not re.search(r"\w", token):
                continue
            row = connection.execute(
                "SELECT 1 FROM pages_fts WHERE pages_fts MATCH ? LIMIT 1",
                (f'"{token}"',),
            ).fetchone()
            if row is not None:
                return True
        return False

    def _keyword_search(
        self, connection: sqlite3.Connection, query: str, limit: int
    ) -> list[FtsCandidate]:
        match_expression = self._build_match_expression(query)
        if not match_expression:
            return []

        rows = connection.execute(
            """
            SELECT
                pages.url,
                pages.title,
                pages.text,
                -bm25(pages_fts) AS bm25_score
            FROM pages_fts
            JOIN pages ON pages.rowid = pages_fts.rowid
            WHERE pages_fts MATCH ?
            ORDER BY bm25_score DESC
            LIMIT ?
            """,
            (match_expression, limit),
        ).fetchall()

        return [
            FtsCandidate(
                url=row["url"],
                title=row["title"] or "",
                text=row["text"],
                bm25_score=float(row["bm25_score"]),
                rank=index + 1,
            )
            for index, row in enumerate(rows)
        ]

    def _semantic_search(self, query: str, limit: int) -> list[SemanticCandidate]:
        collection = self._get_collection()
        embedding = self._embed_query(query)
        result = collection.query(
            query_embeddings=[embedding],
            n_results=limit,
            include=["metadatas", "documents", "distances"],
        )
        ids = result.get("ids") or [[]]
        if not ids or not ids[0]:
            return []
        distances = (result.get("distances") or [[]])[0]
        metadatas = (result.get("metadatas") or [[]])[0]
        candidates = []
        for index, url in enumerate(ids[0]):
            distance = float(distances[index])
            metadata = (
                dict(metadatas[index]) if metadatas and index < len(metadatas) else {}
            )
            candidates.append(
                SemanticCandidate(
                    url=url,
                    metadata=metadata,
                    similarity_score=round(1.0 / (1.0 + distance), 6),
                    distance=distance,
                    rank=index + 1,
                )
            )
        return candidates

    def _fuse(
        self,
        fts_candidates: list[FtsCandidate],
        semantic_candidates: list[SemanticCandidate],
        limit: int,
    ) -> list[dict[str, Any]]:
        fused: dict[str, dict[str, Any]] = {}

        for candidate in fts_candidates:
            fused[candidate.url] = {
                "url": candidate.url,
                "title": candidate.title,
                "text": candidate.text,
                "fused_score": 1.0 / (self.rrf_k + candidate.rank),
                "keyword_score": candidate.bm25_score,
                "semantic_score": None,
                "fts_rank": candidate.rank,
                "vector_rank": None,
            }

        for candidate in semantic_candidates:
            entry = fused.setdefault(
                candidate.url,
                {
                    "url": candidate.url,
                    "title": candidate.metadata.get("title") or "",
                    "text": "",
                    "fused_score": 0.0,
                    "keyword_score": None,
                    "semantic_score": candidate.similarity_score,
                    "fts_rank": None,
                    "vector_rank": candidate.rank,
                },
            )
            entry["fused_score"] += 1.0 / (self.rrf_k + candidate.rank)
            entry["vector_rank"] = candidate.rank
            if entry["semantic_score"] is None:
                entry["semantic_score"] = candidate.similarity_score

        return sorted(
            fused.values(), key=lambda entry: entry["fused_score"], reverse=True
        )[:limit]

    def _build_results(
        self,
        connection: sqlite3.Connection,
        query: str,
        ranked_entries: list[dict[str, Any]],
    ) -> list[SearchResult]:
        results = []
        for entry in ranked_entries:
            snippet = make_snippet(
                entry["text"] or self._fetch_text(connection, entry["url"]), query
            )
            results.append(
                SearchResult(
                    url=entry["url"],
                    title=entry["title"],
                    snippet=snippet,
                    fused_score=round(entry["fused_score"], 6),
                    keyword_score=entry["keyword_score"],
                    semantic_score=entry["semantic_score"],
                    fts_rank=entry["fts_rank"],
                    vector_rank=entry["vector_rank"],
                )
            )
        return results

    @staticmethod
    def _fetch_text(connection: sqlite3.Connection, url: str) -> str:
        row = connection.execute(
            "SELECT text FROM pages WHERE url = ?", (url,)
        ).fetchone()
        return row["text"] if row is not None else ""

    @staticmethod
    def _build_match_expression(query: str) -> str:
        tokens = []
        for raw_token in _WHITESPACE_RE.split(query.strip()):
            token = raw_token.replace('"', '""')
            if re.search(r"\w", token):
                tokens.append(f'"{token}"')
        return " AND ".join(tokens)

    def _embed_query(self, query: str) -> list[float]:
        model = self._load_model()
        embedding = model.encode([query], show_progress_bar=False).tolist()
        return embedding[0]

    def _load_model(self):
        if self._model is None:
            logger.info("Loading embedding model...")
            try:
                from sentence_transformers import SentenceTransformer
            except ImportError as exc:
                raise SearchError(
                    "sentence-transformers is required. Run: python -m pip install -r requirements.txt"
                ) from exc
            load_start = time.perf_counter()
            self._model = SentenceTransformer(self.config.embedding_model)
            self._model_load_seconds = time.perf_counter() - load_start
        return self._model

    def _get_collection(self):
        if self._collection is None:
            logger.info("Loading Chroma collection...")
            try:
                import chromadb
            except ImportError as exc:
                raise SearchError(
                    "chromadb is required. Run: python -m pip install -r requirements.txt"
                ) from exc
            client = chromadb.PersistentClient(path=str(self.chroma_path))
            try:
                self._collection = client.get_collection(name=COLLECTION_NAME)
            except Exception as exc:
                raise SearchError(
                    "Chroma collection not found. Run: python main.py index first."
                ) from exc
        return self._collection

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path))
        connection.row_factory = sqlite3.Row
        return connection


def make_snippet(text: str, query: str, max_chars: int = SNIPPET_LENGTH) -> str:
    """Build a readable snippet preferring the region around the best query term match."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return ""

    terms = [term for term in query.lower().split() if _SPECIAL_CHARS_RE.sub("", term)]
    lower = cleaned.lower()

    match_position = -1
    if terms:
        phrase = " ".join(terms)
        position = lower.find(phrase)
        if position != -1:
            match_position = position
        else:
            for term in sorted(terms, key=len, reverse=True):
                position = lower.find(term)
                if position != -1 and (
                    match_position == -1 or position < match_position
                ):
                    match_position = position

    if match_position < 0:
        snippet = cleaned[:max_chars].rstrip()
        return snippet + ("..." if len(cleaned) > max_chars else "")

    if match_position <= max_chars // 2:
        start = 0
        prefix = ""
    else:
        start = match_position - max_chars // 4
        boundary = cleaned.find(" ", start)
        if (
            boundary == -1
            or boundary + 1 >= len(cleaned)
            or boundary + 1 > match_position
        ):
            start = match_position
            prefix = "..."
        else:
            start = boundary + 1
            prefix = "..."
        start = min(start, match_position)

    end = min(len(cleaned), start + max_chars - len(prefix))
    if end < len(cleaned):
        cut = cleaned.rfind(" ", start, end)
        if cut > start + max_chars // 3:
            end = cut
        else:
            next_space = cleaned.find(" ", end)
            if next_space != -1:
                end = next_space
    snippet = cleaned[start:end].strip()
    if end < len(cleaned):
        snippet += "..."
    return f"{prefix}{snippet}"


def _normalize_whitespace(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text)
