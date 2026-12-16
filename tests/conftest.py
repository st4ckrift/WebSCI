import asyncio
import threading
import time
import zlib
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from websci.config import (
    AppConfig,
    Concurrency,
    Fetch,
    Politeness,
    Project,
    with_overrides,
)
from websci.crawl_manager import CrawlManager
from websci.embeddings import windows

FILLER = "This sentence is ordinary filler so that the page has enough text to keep. " * 4


def page(body: str, *links: str, title: str = "Page", head: str = "") -> str:
    anchors = "".join(f'<a href="{link}">{link}</a>' for link in links)
    return (
        f"<html><head><title>{title}</title>{head}</head><body><article><h1>{title}</h1>"
        f"<p>{body}</p></article><nav>{anchors}</nav></body></html>"
    )


class Site:
    """A tiny web site whose pages tests can change between crawls."""

    def __init__(self):
        self.pages: dict[str, dict] = {}
        self.requests: list[tuple[str, float, dict]] = []
        self.active = self.peak = 0
        self.latency = 0.0
        self._lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with site._lock:
                    site.requests.append((self.path, time.monotonic(), dict(self.headers)))
                    site.active += 1
                    site.peak = max(site.peak, site.active)
                try:
                    time.sleep(site.latency)
                    site.respond(self)
                finally:
                    with site._lock:
                        site.active -= 1

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, path: str, body: str = "", *, status: int = 200, **extra):
        self.pages[path] = {"body": body, "status": status, **extra}

    def respond(self, handler):
        entry = self.pages.get(handler.path)
        if entry is None:
            entry = {"body": "missing", "status": 404}
        statuses = entry.get("statuses")
        status = statuses.pop(0) if statuses else entry["status"]
        etag = entry.get("etag")
        if etag and handler.headers.get("If-None-Match") == etag:
            status = 304
        handler.send_response(status)
        for name, value in entry.get("headers", {}).items():
            handler.send_header(name, value)
        if etag:
            handler.send_header("ETag", etag)
        handler.send_header("Content-Type", entry.get("type", "text/html; charset=utf-8"))
        handler.end_headers()
        if status != 304:
            handler.wfile.write(entry["body"].encode())

    def hits(self, path: str) -> int:
        return sum(1 for p, _, _ in self.requests if p == path)


class FakeEmbedder:
    """Bag-of-words vectors: deterministic, instant and needs no download."""

    def __init__(self):
        self.encoded = 0

    def load(self):
        return self

    def chunks(self, text):
        offsets, position = [], 0
        for word in text.split():
            position = text.index(word, position)
            offsets.append((position, position + len(word)))
            position += len(word)
        return windows(text, offsets)

    def encode(self, texts):
        self.encoded += len(texts)
        vectors = []
        for text in texts:
            vector = [0.0] * 512
            for word in text.lower().split():
                vector[zlib.crc32(word.strip(".,?!").encode()) % 512] += 1.0
            vector[0] += 1e-6
            vectors.append(vector)
        return vectors


@pytest.fixture
def site():
    server = Site()
    yield server
    server.server.shutdown()


@pytest.fixture
def project(tmp_path):
    return Project.locate(tmp_path)


@pytest.fixture
def embedder():
    return FakeEmbedder()


def fast_config(**values) -> AppConfig:
    base = AppConfig(
        politeness=Politeness(min_delay_seconds=0.0),
        fetch=Fetch(jitter_seconds=0.0, max_retries=1),
        concurrency=Concurrency(5, 2),
        render="never",
        min_text_length=100,
    )
    return replace(base, **values)


@pytest.fixture
def crawl(site, project, embedder):
    """Run one crawl of the test site and return the finished job."""

    def run(*paths, config=None, index=False, **overrides):
        config = config or fast_config()
        seeds = [site.url + path for path in (paths or ["/"])]
        config = with_overrides(config, seeds=seeds, **overrides)
        manager = CrawlManager(project, embedder)
        job_id = manager.create_job(config, seeds)
        return asyncio.run(manager.run(job_id, config, index=index))

    return run
