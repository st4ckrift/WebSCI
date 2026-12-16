"""REST API for crawl jobs, stored documents and search."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from websci import __version__, vectors
from websci.config import Project, load_config
from websci.crawl_manager import (
    CrawlAlreadyRunningError,
    CrawlManager,
    CrawlManagerError,
)
from websci.embeddings import Embedder
from websci.logging_utils import get_logger
from websci.metrics import MetricsRegistry
from websci.search import HybridSearchEngine, SearchError

logger = get_logger(__name__)


class CrawlRequest(BaseModel):
    seeds: list[str] = []
    resume_job_id: str | None = None


def _error(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": message})


def create_app(
    project_root: str | Path,
    config_path: str | Path | None = None,
    embedder: Embedder | None = None,
) -> FastAPI:
    project = Project.locate(project_root, config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = load_config(project.config_path)
        model = embedder or Embedder(config.embedding_model, config.embedding_batch_size)
        app.state.config = config
        app.state.manager = CrawlManager(project, model)
        app.state.engine = HybridSearchEngine(config, project.db_path, project.chroma_path, embedder=model)
        app.state.metrics = MetricsRegistry(project.db_path)
        yield
        await app.state.manager.shutdown()

    app = FastAPI(title="WebSCI API", version=__version__, lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/search", summary="Hybrid keyword and semantic search")
    async def search(request: Request, q: str = Query(...), k: int = Query(10, le=100)) -> dict[str, Any]:
        if not q.strip():
            raise _error(400, "Query parameter 'q' must not be empty.")
        if k < 1:
            raise _error(400, "Parameter 'k' must be a positive integer.")
        try:
            run = await run_in_threadpool(request.app.state.engine.search, q, k)
        except SearchError as exc:
            raise _error(500, str(exc)) from exc
        payload = {
            "query": run.query,
            "results": [
                {
                    "title": r.title,
                    "url": r.url,
                    "snippet": r.snippet,
                    "score": r.fused_score,
                    "fts_rank": r.fts_rank,
                    "vector_rank": r.vector_rank,
                }
                for r in run.results
            ],
            "count": len(run.results),
            "time_ms": round(run.total_seconds * 1000, 1),
        }
        if run.warning:
            payload["warning"] = run.warning
        return payload

    @app.get("/metrics")
    async def metrics(request: Request) -> dict[str, Any]:
        return request.app.state.metrics.get_all()

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        config = request.app.state.config

        def count_vectors() -> int:
            store = vectors.client(project.chroma_path)
            if vectors.COLLECTION not in vectors.names(store):
                return 0
            return vectors.chunk_collection(store).count()

        return {
            "version": __version__,
            "indexed_pages": request.app.state.manager.count_documents(),
            "indexed_vectors": await run_in_threadpool(count_vectors),
            "embedding_model": config.embedding_model,
            "crawler": {
                "seeds": config.seeds,
                "allowed_domains": config.allowed_domains,
                "max_depth": config.max_depth,
                "max_pages": config.max_pages,
            },
        }

    @app.post("/crawl", summary="Start a crawl, or resume one")
    async def start_crawl(request: Request, body: CrawlRequest) -> JSONResponse:
        try:
            job = request.app.state.manager.start_background(
                request.app.state.config, body.seeds, body.resume_job_id
            )
        except CrawlAlreadyRunningError as exc:
            raise _error(409, str(exc)) from exc
        except CrawlManagerError as exc:
            raise _error(400, str(exc)) from exc
        return JSONResponse(content={"job_id": job.job_id, "status": job.status})

    @app.get("/crawl")
    async def list_crawl_jobs(request: Request) -> dict[str, Any]:
        jobs = request.app.state.manager.list_jobs()
        return {"jobs": [job.to_dict() for job in jobs], "count": len(jobs)}

    @app.get("/crawl/{job_id}")
    async def crawl_status(request: Request, job_id: str) -> dict[str, Any]:
        job = request.app.state.manager.get_job(job_id)
        if job is None:
            raise _error(404, f"Unknown crawl job: {job_id}")
        return job.to_dict()

    @app.get("/crawl/{job_id}/results")
    async def crawl_results(request: Request, job_id: str) -> dict[str, Any]:
        results = request.app.state.manager.get_results(job_id)
        if results is None:
            raise _error(404, f"Unknown crawl job: {job_id}")
        return results

    @app.get("/documents")
    async def list_documents(
        request: Request, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)
    ) -> dict[str, Any]:
        manager = request.app.state.manager
        return {
            "total": manager.count_documents(),
            "page": page,
            "page_size": page_size,
            "items": manager.list_documents(page=page, page_size=page_size),
        }

    @app.get("/documents/{document_id}")
    async def document_details(request: Request, document_id: int) -> dict[str, Any]:
        document = request.app.state.manager.get_document(document_id)
        if document is None:
            raise _error(404, f"Unknown document: {document_id}")
        return document

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        logger.error("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(status_code=500, content={"error": "Internal server error."})

    return app
