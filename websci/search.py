"""Hybrid search: SQLite FTS5 keywords fused with Chroma vector similarity."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from websci import vectors
from websci.config import AppConfig
from websci.db import connect, init_db
from websci.embeddings import Embedder
from websci.logging_utils import get_logger

logger = get_logger(__name__)

DEFAULT_TOP_K = 10
DEFAULT_RRF_K = 60
SNIPPET_LENGTH = 200
CHUNKS_PER_RESULT = 5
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
    title: str
    chunk: str
    similarity_score: float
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
    total_seconds: float
    warning: str | None = None


class HybridSearchEngine:
    def __init__(
        self,
        config: AppConfig,
        db_path: str | Path,
        chroma_path: str | Path,
        *,
        embedder: Embedder | None = None,
        rrf_k: int = DEFAULT_RRF_K,
    ):
        self.config = config
        self.db_path = Path(db_path).resolve()
        self.chroma_path = Path(chroma_path).resolve()
        self.embedder = embedder or Embedder(config.embedding_model)
        self.rrf_k = rrf_k
        init_db(self.db_path)

    def search(self, query: str, top_k: int = DEFAULT_TOP_K) -> SearchRun:
        if top_k < 1:
            raise SearchError("The number of results must be at least 1.")
        query = _WHITESPACE_RE.sub(" ", query).strip()
        if not query:
            raise SearchError("Search query cannot be empty.")

        started = time.perf_counter()
        warning = None
        with connect(self.db_path) as connection:
            keyword = self._keyword_search(connection, query, top_k)
            try:
                semantic = self._semantic_search(query, top_k)
            except Exception as exc:
                logger.debug("Semantic search failed", exc_info=True)
                semantic, warning = [], f"Keyword results only: {exc}"
            results = self._build_results(connection, query, self._fuse(keyword, semantic), top_k)
        return SearchRun(query, results, time.perf_counter() - started, warning)

    def _keyword_search(self, connection: sqlite3.Connection, query: str, limit: int) -> list[FtsCandidate]:
        tokens = self._tokens(query)
        if not tokens:
            return []
        rows = []
        # Require every word first; fall back to any word.
        for operator in (" AND ", " OR "):
            rows = connection.execute(
                "SELECT pages.url, pages.title, pages.text, -bm25(pages_fts) AS score "
                "FROM pages_fts JOIN pages ON pages.rowid = pages_fts.rowid "
                "WHERE pages_fts MATCH ? AND pages.deleted = 0 ORDER BY score DESC LIMIT ?",
                (operator.join(tokens), limit),
            ).fetchall()
            if rows:
                break
        return [
            FtsCandidate(r["url"], r["title"] or "", r["text"], float(r["score"]), rank)
            for rank, r in enumerate(rows, start=1)
        ]

    def _semantic_search(self, query: str, limit: int) -> list[SemanticCandidate]:
        store = vectors.client(self.chroma_path)
        if vectors.COLLECTION not in vectors.names(store):
            raise SearchError("no vector index yet; run `websci index`")
        collection = vectors.chunk_collection(store)
        count = collection.count()
        if not count:
            return []
        result = collection.query(
            query_embeddings=self.embedder.encode([query]),
            n_results=min(count, limit * CHUNKS_PER_RESULT),
            include=["metadatas", "documents", "distances"],
        )
        best: dict[str, SemanticCandidate] = {}
        for metadata, chunk, distance in zip(
            result["metadatas"][0], result["documents"][0], result["distances"][0], strict=True
        ):
            url, similarity = metadata["url"], 1.0 - float(distance)
            if url in best or similarity < self.config.min_similarity:
                continue
            best[url] = SemanticCandidate(url, metadata.get("title", ""), chunk, round(similarity, 6), len(best) + 1)
        return list(best.values())[:limit]

    def _fuse(
        self, keyword: list[FtsCandidate], semantic: list[SemanticCandidate]
    ) -> list[dict[str, Any]]:
        """Reciprocal Rank Fusion of the two ranked lists."""
        fused: dict[str, dict[str, Any]] = {}
        for candidate in keyword:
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
        for candidate in semantic:
            entry = fused.setdefault(
                candidate.url,
                {
                    "url": candidate.url,
                    "title": candidate.title,
                    "text": candidate.chunk,
                    "fused_score": 0.0,
                    "keyword_score": None,
                    "fts_rank": None,
                },
            )
            entry["fused_score"] += 1.0 / (self.rrf_k + candidate.rank)
            entry["semantic_score"] = candidate.similarity_score
            entry["vector_rank"] = candidate.rank
        return sorted(fused.values(), key=lambda entry: entry["fused_score"], reverse=True)

    def _build_results(
        self, connection: sqlite3.Connection, query: str, ranked: list[dict[str, Any]], limit: int
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        for entry in ranked:
            live = connection.execute(
                "SELECT 1 FROM pages WHERE url = ? AND deleted = 0", (entry["url"],)
            ).fetchone()
            if not live:
                continue
            results.append(
                SearchResult(
                    url=entry["url"],
                    title=entry["title"],
                    snippet=make_snippet(entry["text"], query),
                    fused_score=round(entry["fused_score"], 6),
                    keyword_score=entry["keyword_score"],
                    semantic_score=entry["semantic_score"],
                    fts_rank=entry["fts_rank"],
                    vector_rank=entry["vector_rank"],
                )
            )
            if len(results) == limit:
                break
        return results

    @staticmethod
    def _tokens(query: str) -> list[str]:
        return [
            '"' + token.replace('"', '""') + '"'
            for token in query.split(" ")
            if re.search(r"\w", token)
        ]


def make_snippet(text: str, query: str, max_chars: int = SNIPPET_LENGTH) -> str:
    """A short excerpt around the first match; long pages rarely match at the start."""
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
