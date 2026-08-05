"""FastAPI service exposing the hybrid search engine."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from src.config import AppConfig, load_config
from src.indexer import COLLECTION_NAME
from src.logging_utils import configure_logging, get_logger
from src.search import HybridSearchEngine, SearchError

logger = get_logger(__name__)

API_VERSION = "1.0.0"
DEFAULT_K = 10


class ApiState:
    """Runtime state shared across requests."""

    def __init__(self, config: AppConfig, engine: HybridSearchEngine, project_root: Path):
        self.config = config
        self.engine = engine
        self.project_root = project_root


def _build_engine(project_root: Path) -> HybridSearchEngine:
    return HybridSearchEngine(
        load_config(project_root / "config.yaml"),
        project_root / "data" / "db.sqlite",
        project_root / "chroma_db",
    )


def _indexed_pages(db_path: Path) -> int:
    with sqlite3.connect(str(db_path)) as connection:
        row = connection.execute("SELECT COUNT(*) AS count FROM pages").fetchone()
    return int(row[0] if row is not None else 0)


def _indexed_vectors(chroma_path: Path) -> int:
    try:
        import chromadb
    except ImportError as exc:
        raise SearchError("chromadb is required. Run: python -m pip install -r requirements.txt") from exc
    client = chromadb.PersistentClient(path=str(chroma_path))
    try:
        collection = client.get_collection(name=COLLECTION_NAME)
    except Exception as exc:
        raise SearchError("Chroma collection not found. Run: python main.py index first.") from exc
    return int(collection.count())


def _result_payload(query: str, run: Any) -> dict[str, Any]:
    return {
        "query": query,
        "results": [
            {
                "title": result.title,
                "url": result.url,
                "snippet": result.snippet,
                "score": result.fused_score,
                "fts_rank": result.fts_rank,
                "vector_rank": result.vector_rank,
            }
            for result in run.results
        ],
        "count": len(run.results),
        "time_ms": round(run.total_seconds * 1000, 1),
    }


def create_app(project_root: str | Path) -> FastAPI:
    """Build the FastAPI application bound to the given project root."""

    root = Path(project_root).resolve()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging()
        config = load_config(root / "config.yaml")
        engine = _build_engine(root)
        app.state.api = ApiState(config=config, engine=engine, project_root=root)
        logger.info("Search API started (version=%s, model=%s).", API_VERSION, config.embedding_model)
        yield

    app = FastAPI(title="WebSCI Search API", version=API_VERSION, lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/search")
    async def search(
        request: Request,
        q: str = Query(..., description="Search query"),
        k: int | None = Query(None, description="Number of results to return"),
    ) -> JSONResponse:
        state: ApiState = request.app.state.api
        query = (q or "").strip()
        if not query:
            raise HTTPException(status_code=400, detail={"error": "Query parameter 'q' must not be empty."})
        top_k = k if k is not None else DEFAULT_K
        if top_k < 1:
            raise HTTPException(status_code=400, detail={"error": "Parameter 'k' must be a positive integer."})
        started = time.perf_counter()
        try:
            run = state.engine.search(query, top_k=top_k)
        except SearchError as exc:
            logger.exception("Search failed for query=%r.", query)
            raise HTTPException(status_code=500, detail={"error": str(exc)}) from exc
        except Exception as exc:
            logger.exception("Unexpected search failure for query=%r.", query)
            raise HTTPException(status_code=500, detail={"error": "Search failed."}) from exc
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.info("GET /search query=%s k=%s results=%d time=%.0f ms", query, top_k, len(run.results), elapsed_ms)
        return JSONResponse(content=_result_payload(query, run))

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        try:
            indexed_pages = _indexed_pages(state.project_root / "data" / "db.sqlite")
            indexed_vectors = _indexed_vectors(state.project_root / "chroma_db")
        except SearchError as exc:
            raise HTTPException(status_code=500, detail={"error": str(exc)}) from exc
        return {
            "version": API_VERSION,
            "indexed_pages": indexed_pages,
            "indexed_vectors": indexed_vectors,
            "embedding_model": state.config.embedding_model,
            "crawler": {
                "seeds": state.config.seeds,
                "allowed_domains": state.config.allowed_domains,
                "max_depth": state.config.max_depth,
                "max_pages": state.config.max_pages,
            },
        }

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logging.getLogger("uvicorn.error").exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"error": "Internal server error."})

    return app
