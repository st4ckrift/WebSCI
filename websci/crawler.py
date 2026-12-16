"""The crawl loop: dispatch queued URLs to concurrent workers."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from websci.config import AppConfig
from websci.crawl_queue import CrawlQueue, QueueItem
from websci.extract import Extracted, extract, rules_apply, rules_signature
from websci.fetchers import (
    BrowserFetcher,
    DomainLimiter,
    FetchFailure,
    FetchResult,
    Gatekeeper,
    HttpFetcher,
)
from websci.logging_utils import get_logger
from websci.metrics import MetricsRegistry
from websci.storage import PageRecord, PageStorage, content_hash
from websci.urls import domain_allowed, domain_of, normalize_url

logger = get_logger(__name__)

REASON_SHORT_TEXT = "extraction_below_min_text_length"
SKIP_CATEGORIES = ("robots_disallowed", "not_html", "too_large", "redirected_off_site")
RENDERS_BEFORE_BROWSER_FIRST = 3


@dataclass(frozen=True)
class CrawlEvent:
    """kind is fetching, new, updated, unchanged, duplicate, skipped or failed."""

    kind: str
    url: str
    title: str | None = None
    reason: str | None = None


class Crawler:
    def __init__(
        self,
        config: AppConfig,
        storage: PageStorage,
        queue: CrawlQueue,
        on_event: Callable[[CrawlEvent], None] | None = None,
    ):
        self.config = config
        self.storage = storage
        self.queue = queue
        self.on_event = on_event or (lambda event: None)
        self.metrics = MetricsRegistry(storage.db_path)
        self.limiter = DomainLimiter(config.politeness.min_delay_seconds, config.fetch.jitter_seconds)
        self.signature = rules_signature(config.extract)
        self._useful_renders: Counter[str] = Counter()
        self._plain_successes: Counter[str] = Counter()
        self._warned_no_browser = False

    async def run(self) -> None:
        self.gate = Gatekeeper(self.config, self.limiter)
        self.http = HttpFetcher(self.config, self.limiter, self.gate.check)
        self.browser = BrowserFetcher(self.config, self.limiter, self.gate.check)
        self.queue.requeue_active()
        try:
            await self._dispatch()
        finally:
            self.queue.requeue_active()
            await self.browser.close()
            await self.http.close()
            await self.gate.close()

    async def _dispatch(self) -> None:
        workers: dict[asyncio.Task, str] = {}
        busy: Counter[str] = Counter()
        try:
            while True:
                done = self.queue.counts()["done"]
                while (
                    len(workers) < self.config.concurrency.global_limit
                    and done + len(workers) < self.config.max_pages
                ):
                    domains = [
                        d for d in self.queue.ready_domains()
                        if busy[d] < self.config.concurrency.per_domain and self.limiter.ready(d)
                    ]
                    item = self.queue.claim(domains) if domains else None
                    if item is None:
                        break
                    busy[item.domain] += 1
                    workers[asyncio.create_task(self._process(item))] = item.domain

                if workers:
                    finished, _ = await asyncio.wait(workers, timeout=0.1, return_when=asyncio.FIRST_COMPLETED)
                    for task in finished:
                        busy[workers.pop(task)] -= 1
                        task.result()
                    continue
                if done >= self.config.max_pages:
                    return
                next_at = self.queue.next_ready_at()
                if next_at is None:
                    return
                await asyncio.sleep(min(max(next_at - time.time(), 0.05), 1.0))
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _process(self, item: QueueItem) -> None:
        self.on_event(CrawlEvent("fetching", item.url))
        try:
            await self._crawl_one(item)
        except FetchFailure as failure:
            self._handle_failure(item, failure)
        except Exception as exc:
            logger.exception("Unexpected error on %s", item.url)
            self.queue.finish(item.url, "failed")
            self.on_event(CrawlEvent("failed", item.url, reason=f"unexpected_error: {exc}"))

    async def _crawl_one(self, item: QueueItem) -> None:
        existing = self.storage.lookup(item.url)
        started = time.perf_counter()
        result, content = await self._fetch(item, self._conditional_headers(existing))
        self.metrics.observe_latency("fetch", time.perf_counter() - started)

        final_url = normalize_url(result.final_url)
        if final_url != item.url:
            self.storage.set_alias(item.url, final_url)
            if not self.queue.claim_redirect_target(final_url, item.depth):
                self.queue.finish(item.url, "alias")
                return

        if result.not_modified:
            page = existing if existing and existing.url == final_url else self.storage.find_by_url(final_url)
            if page is None:
                result, content = await self._fetch(item, None)
            else:
                self.storage.touch(page.url, result.fetched_at, result.etag, result.last_modified)
                self._enqueue(self.storage.links(page.url), item.depth)
                self.queue.finish(item.url, "done")
                self.on_event(CrawlEvent("unchanged", page.url, title=page.title))
                return

        self._enqueue(content.links, item.depth)
        event = self._store(final_url, result, content)
        self.queue.finish(item.url, "done")
        self.on_event(event)

    async def _fetch(
        self, item: QueueItem, headers: dict[str, str] | None
    ) -> tuple[FetchResult, Extracted | None]:
        mode = self.config.render
        domain = item.domain
        wins = self._useful_renders[domain]
        browser_first = wins >= RENDERS_BEFORE_BROWSER_FIRST and wins > self._plain_successes[domain]
        if mode == "always" or (mode == "auto" and browser_first):
            try:
                rendered = await self.browser.fetch(item.url)
                return rendered, await self._extract(rendered)
            except FetchFailure as failure:
                if mode == "always" or failure.category != "browser_unavailable":
                    raise

        result = await self.http.fetch(item.url, headers)
        if result.not_modified:
            return result, None
        content = await self._extract(result)
        if mode != "auto" or not self._needs_browser(result, content):
            self._plain_successes[domain] += 1
            return result, content

        try:
            rendered = await self.browser.fetch(item.url)
        except FetchFailure as failure:
            if failure.category == "browser_unavailable" and not self._warned_no_browser:
                logger.warning(failure.message)
                self._warned_no_browser = True
            return result, content
        better = await self._extract(rendered)
        if len(better.text) > len(content.text) or len(better.fields) > len(content.fields):
            self._useful_renders[domain] += 1
            return rendered, better
        return result, content

    def _needs_browser(self, result: FetchResult, content: Extracted) -> bool:
        thin = len(content.text) < self.config.min_text_length
        missing_fields = not content.fields and rules_apply(result.final_url, self.config.extract)
        return (thin or missing_fields) and "<script" in result.html.lower()

    async def _extract(self, result: FetchResult) -> Extracted:
        started = time.perf_counter()
        content = await asyncio.to_thread(
            extract, result.html, normalize_url(result.final_url), self.config.extract
        )
        self.metrics.observe_latency("extract", time.perf_counter() - started)
        return content

    def _conditional_headers(self, page: PageRecord | None) -> dict[str, str] | None:
        # A browser-rendered page can change while its HTML shell does not.
        if page is None or page.deleted or page.rendered or page.fetch_signature != self.signature:
            return None
        headers = {}
        if page.etag:
            headers["If-None-Match"] = page.etag
        if page.last_modified:
            headers["If-Modified-Since"] = page.last_modified
        return headers or None

    def _enqueue(self, links: list[str], depth: int) -> None:
        if depth >= self.config.max_depth:
            return
        allowed = [link for link in links if domain_allowed(domain_of(link), self.config.allowed_domains)]
        self.queue.add(allowed, depth + 1)

    def _store(self, url: str, result: FetchResult, content: Extracted) -> CrawlEvent:
        if len(content.text) < self.config.min_text_length and not content.fields:
            return CrawlEvent("skipped", url, title=content.title, reason=REASON_SHORT_TEXT)
        previous = self.storage.find_by_url(url)
        digest = content_hash(content.text)
        if previous is None or previous.deleted:
            kind = "new"
        elif (previous.content_hash, previous.title, previous.fields) != (digest, content.title, content.fields):
            kind = "updated"
        else:
            kind = "unchanged"
        self.storage.save_page(
            url=url,
            title=content.title,
            text=content.text,
            html_text=result.html,
            fetched_at=result.fetched_at,
            http_status=result.status,
            etag=result.etag,
            last_modified=result.last_modified,
            author=content.author,
            published=content.published,
            fields=content.fields,
            fetch_signature=self.signature,
            rendered=result.rendered,
            links=content.links,
        )
        if kind != "unchanged" and content.text and self.storage.has_duplicate(url, digest):
            kind = "duplicate"
        return CrawlEvent(kind, url, title=content.title)

    def _handle_failure(self, item: QueueItem, failure: FetchFailure) -> None:
        if failure.category == "http_error":
            self.metrics.inc("http_errors")
        elif failure.category in ("timeout", "connection_error", "dns_failure"):
            self.metrics.inc("network_errors")
        elif failure.category == "robots_disallowed":
            self.metrics.inc("robots_blocked")

        if failure.retryable and item.attempts < self.config.fetch.max_retries:
            delay = failure.retry_after if failure.retry_after is not None else 2.0 ** (item.attempts + 1)
            logger.info("Retrying %s in %.0fs: %s", item.url, delay, failure.message)
            self.queue.retry(item.url, min(delay, 120.0))
            return

        logger.info(failure.message)
        if failure.status_code in (404, 410):
            page = self.storage.lookup(item.url)
            if page is not None:
                self.storage.mark_deleted(page.url)
        self.queue.finish(item.url, "failed")
        if failure.category in SKIP_CATEGORIES:
            self.on_event(CrawlEvent("skipped", item.url, reason=failure.category))
        else:
            reason = f"HTTP {failure.status_code}" if failure.status_code else failure.category
            self.on_event(CrawlEvent("failed", item.url, reason=reason))
