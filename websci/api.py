"""FastAPI service exposing crawl management, indexed documents, and search."""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from websci.config import AppConfig, load_config
from websci.crawl_manager import CrawlAlreadyRunningError, CrawlManager, CrawlManagerError
from websci.indexer import COLLECTION_NAME
from websci.logging_utils import configure_logging, get_logger
from websci.metrics import get_metrics_registry
from websci.search import HybridSearchEngine, SearchError

logger = get_logger(__name__)

API_VERSION = "1.0.0"
DEFAULT_K = 10


class ApiState:
    """Runtime state shared across requests."""

    def __init__(
        self,
        config: AppConfig,
        engine: HybridSearchEngine,
        manager: CrawlManager,
        project_root: Path,
    ):
        self.config = config
        self.engine = engine
        self.manager = manager
        self.project_root = project_root
        self.metrics = get_metrics_registry(project_root)


class CrawlRequest(BaseModel):
    seeds: list[str]
    resume_job_id: str | None = None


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
        raise SearchError(
            "chromadb is required. Run: python -m pip install -r requirements.txt"
        ) from exc
    client = chromadb.PersistentClient(path=str(chroma_path))
    try:
        collection = client.get_collection(name=COLLECTION_NAME)
    except Exception as exc:
        raise SearchError(
            "Chroma collection not found. Run: python main.py index first."
        ) from exc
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
        manager = CrawlManager(config, root)
        metrics = get_metrics_registry(root)
        app.state.api = ApiState(
            config=config, engine=engine, manager=manager, project_root=root
        )
        app.state.api.metrics = metrics
        logger.info(
            "Search API started (version=%s, model=%s).",
            API_VERSION,
            config.embedding_model,
        )
        yield
        logger.info("Shutting down API...")
        import asyncio

        if manager._active_task is not None:
            logger.info("Cancelling active crawl job...")
            manager._active_task.cancel()
            try:
                await manager._active_task
            except asyncio.CancelledError:
                pass

    app = FastAPI(title="WebSCI Search API", version=API_VERSION, lifespan=lifespan)

    @app.get(
        "/health",
        summary="Health Check",
        description="Verify that the API service is running.",
    )
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get(
        "/search",
        summary="Hybrid Search Engine",
        description="Execute a hybrid keyword (FTS5) and semantic vector search query.",
    )
    async def search(
        request: Request,
        q: str = Query(..., description="Search query"),
        k: int | None = Query(None, description="Number of results to return"),
    ) -> JSONResponse:
        state: ApiState = request.app.state.api
        query = (q or "").strip()
        if not query:
            raise HTTPException(
                status_code=400,
                detail={"error": "Query parameter 'q' must not be empty."},
            )
        top_k = k if k is not None else DEFAULT_K
        if top_k < 1:
            raise HTTPException(
                status_code=400,
                detail={"error": "Parameter 'k' must be a positive integer."},
            )
        started = time.perf_counter()
        try:
            run = state.engine.search(query, top_k=top_k)
        except SearchError as exc:
            logger.exception("Search failed for query=%r.", query)
            raise HTTPException(status_code=500, detail={"error": str(exc)}) from exc
        except Exception as exc:
            logger.exception("Unexpected search failure for query=%r.", query)
            raise HTTPException(
                status_code=500, detail={"error": "Search failed."}
            ) from exc
        elapsed_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "GET /search query=%s k=%s results=%d time=%.0f ms",
            query,
            top_k,
            len(run.results),
            elapsed_ms,
        )
        return JSONResponse(content=_result_payload(query, run))

    @app.get(
        "/metrics",
        summary="Application Metrics",
        description="Retrieve runtime operational metrics and latency averages.",
    )
    async def metrics_endpoint(request: Request) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        return state.metrics.get_all()

    @app.get(
        "/stats",
        summary="System Statistics",
        description="Retrieve indexing status and crawler configuration details.",
    )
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

    @app.post(
        "/crawl",
        summary="Start Crawl Job",
        description="Trigger an asynchronous crawl job using provided seeds or resume a failed job.",
    )
    async def start_crawl(request: Request, body: CrawlRequest) -> JSONResponse:
        state: ApiState = request.app.state.api
        try:
            job = state.manager.start_crawl(
                body.seeds, resume_job_id=body.resume_job_id
            )
        except CrawlAlreadyRunningError as exc:
            raise HTTPException(status_code=409, detail={"error": str(exc)}) from exc
        except CrawlManagerError as exc:
            raise HTTPException(status_code=400, detail={"error": str(exc)}) from exc
        logger.info("POST /crawl job_id=%s status=%s", job.job_id, job.status)
        return JSONResponse(content={"job_id": job.job_id, "status": job.status})

    @app.get(
        "/crawl/{job_id}",
        summary="Crawl Job Status",
        description="Get execution status and live statistics for a specific crawl job.",
    )
    async def crawl_status(request: Request, job_id: str) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        job = state.manager.get_job(job_id)
        if job is None:
            raise HTTPException(
                status_code=404, detail={"error": f"Unknown crawl job: {job_id}"}
            )
        return job.to_dict()

    @app.get(
        "/crawl",
        summary="List Crawl Jobs",
        description="List all historical and active crawl jobs.",
    )
    async def list_crawl_jobs(request: Request) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        jobs = state.manager.list_jobs()
        return {"jobs": [job.to_dict() for job in jobs], "count": len(jobs)}

    @app.get(
        "/crawl/{job_id}/results",
        summary="Crawl Job Results",
        description="Get categorized URL breakdown (new, updated, unchanged, duplicate, failed, skipped) for a job.",
    )
    async def crawl_results(request: Request, job_id: str) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        results = state.manager.get_results(job_id)
        if results is None:
            raise HTTPException(
                status_code=404, detail={"error": f"Unknown crawl job: {job_id}"}
            )
        return results

    @app.get(
        "/documents",
        summary="List Indexed Documents",
        description="Retrieve paginated overview of all indexed document records.",
    )
    async def list_documents(
        request: Request,
        page: int = Query(1, ge=1, description="Page number, starting at 1"),
        page_size: int = Query(
            20, ge=1, le=100, description="Number of documents per page (max 100)"
        ),
    ) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        total = state.manager.count_documents()
        items = state.manager.list_documents(page=page, page_size=page_size)
        return {"total": total, "page": page, "page_size": page_size, "items": items}

    @app.get(
        "/documents/{document_id}",
        summary="Get Document Details",
        description="Fetch metadata and extracted text for a single document.",
    )
    async def document_details(request: Request, document_id: int) -> dict[str, Any]:
        state: ApiState = request.app.state.api
        document = state.manager.get_document(document_id)
        if document is None:
            raise HTTPException(
                status_code=404, detail={"error": f"Unknown document: {document_id}"}
            )
        return document

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logging.getLogger("uvicorn.error").exception(
            "Unhandled error on %s %s", request.method, request.url.path
        )
        return JSONResponse(
            status_code=500, content={"error": "Internal server error."}
        )

    return app
