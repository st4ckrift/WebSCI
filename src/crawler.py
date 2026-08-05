from __future__ import annotations

import asyncio
import random
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Awaitable, Callable, Protocol
from typing import cast
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from playwright.async_api import Browser
from playwright.async_api import BrowserContext
from playwright.async_api import Playwright
from playwright.async_api import async_playwright

from src.config import AppConfig
from src.frontier import Frontier
from src.logging_utils import get_logger
from src.scraper import ScrapeResult, Scraper
from src.storage import PageRecord, PageStorage

logger = get_logger(__name__)


class FetchFailure(RuntimeError):
    """Raised when a fetch fails."""

    def __init__(self, *, category: str, url: str, message: str, status_code: int | None = None):
        super().__init__(message)
        self.category = category
        self.url = url
        self.message = message
        self.status_code = status_code


class BaseFetcher(Protocol):
    async def start(self) -> None:
        ...

    async def close(self) -> None:
        ...

    async def fetch(self, url: str) -> "FetchResult":
        ...


@dataclass(frozen=True)
class FetchResult:
    original_url: str
    final_url: str
    http_status: int
    headers: dict[str, str]
    content_type: str | None
    encoding: str | None
    html_text: str
    fetched_at: str


@dataclass
class RobotsPolicy:
    parser: RobotFileParser | None
    crawl_delay: float | None


@dataclass(frozen=True)
class CrawlRecord:
    frontier_url: str
    page_record: PageRecord | None
    scrape_result: ScrapeResult


@dataclass(frozen=True)
class CrawlEvent:
    """Lifecycle event emitted while a crawl runs."""

    kind: str  # one of: fetching, indexed, duplicate, skipped, failed
    url: str
    reason: str | None = None
    title: str | None = None


@dataclass(frozen=True)
class CrawlReport:
    processed_count: int
    stored_count: int
    duplicate_count: int
    skipped_count: int
    failed_count: int
    extracted_count: int
    total_extraction_length: int
    records: list[CrawlRecord]


class HttpxFetcher:
    def __init__(self, user_agent: str, timeout_seconds: float = 20.0):
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch(self, url: str) -> FetchResult:
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_seconds,
            ) as client:
                response = await client.get(url)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise FetchFailure(
                category="http_error",
                url=url,
                status_code=status,
                message=f"HTTP {status} while fetching {url}",
            ) from exc
        except httpx.ConnectTimeout as exc:
            raise FetchFailure(category="timeout", url=url, message=f"Timeout while fetching {url}") from exc
        except httpx.ReadTimeout as exc:
            raise FetchFailure(category="timeout", url=url, message=f"Timeout while fetching {url}") from exc
        except httpx.ConnectError as exc:
            category = _classify_connect_error(exc)
            raise FetchFailure(category=category, url=url, message=f"Connection failed while fetching {url}: {exc}") from exc
        except httpx.RequestError as exc:
            raise FetchFailure(category="connection_error", url=url, message=f"Request failed while fetching {url}: {exc}") from exc
        except Exception as exc:
            raise FetchFailure(category="unexpected_error", url=url, message=f"Unexpected error while fetching {url}: {exc}") from exc

        return FetchResult(
            original_url=url,
            final_url=str(response.url),
            http_status=response.status_code,
            headers=dict(response.headers.items()),
            content_type=response.headers.get("content-type"),
            encoding=response.encoding,
            html_text=response.text,
            fetched_at=_utc_now(),
        )


class PlaywrightFetcher:
    def __init__(self, config: AppConfig):
        self.config = config
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._browser_instance_id: int | None = None
        self._client = httpx.AsyncClient(
            headers={"User-Agent": config.politeness.user_agent},
            follow_redirects=True,
            timeout=config.fetch.robots_timeout_seconds,
        )
        self._global_semaphore = asyncio.Semaphore(config.concurrency.global_limit)
        self._domain_semaphores: dict[str, asyncio.Semaphore] = {}
        self._robots_cache: dict[str, RobotsPolicy] = {}
        self._robots_fetch_count: dict[str, int] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    async def start(self) -> None:
        if self._browser is not None:
            logger.info("Using existing browser instance...")
            return

        logger.info("Launching Chromium...")
        logger.info("Using Playwright wait strategy:")
        logger.info("%s", self.config.playwright.wait_until)
        logger.info("Navigation timeout:")
        logger.info("%s ms", self.config.playwright.navigation_timeout_ms)
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)
        self._context = await self._browser.new_context(user_agent=self.config.politeness.user_agent)
        self._browser_instance_id = id(self._browser)
        logger.info("Browser started.")
        logger.info("Browser instance id: %s", self._browser_instance_id)

    async def close(self) -> None:
        if self._context is not None:
            logger.info("Closing browser...")
            await self._context.close()
            self._context = None
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
        await self._client.aclose()

    async def fetch(self, url: str) -> FetchResult:
        if self._browser is None or self._context is None:
            raise FetchFailure(category="unexpected_error", url=url, message="Playwright browser has not been started.")

        domain = _extract_domain(url)
        domain_semaphore = self._domain_semaphores.setdefault(
            domain, asyncio.Semaphore(self.config.concurrency.per_domain)
        )

        async with self._global_semaphore, domain_semaphore:
            logger.info("Using existing browser instance...")
            logger.info("Browser instance id: %s", self._browser_instance_id)
            await self._apply_robots_and_delay(url)
            page = await self._context.new_page()
            try:
                response = await page.goto(
                    url,
                    wait_until=self.config.playwright.wait_until,
                    timeout=self.config.playwright.navigation_timeout_ms,
                )
                await page.wait_for_load_state("load", timeout=self.config.playwright.navigation_timeout_ms)
                if self.config.playwright.stabilization_delay_ms > 0:
                    await page.wait_for_timeout(self.config.playwright.stabilization_delay_ms)
                if response is None:
                    raise FetchFailure(category="connection_error", url=url, message=f"No response received for {url}")

                status = response.status
                if status >= 400:
                    raise FetchFailure(
                        category="http_error",
                        url=url,
                        status_code=status,
                        message=f"HTTP {status} while fetching {url}",
                    )

                final_url = page.url
                html_text = await page.content()
                headers = await response.all_headers()
                content_type = headers.get("content-type")
                encoding = _extract_encoding(content_type)
                return FetchResult(
                    original_url=url,
                    final_url=final_url,
                    http_status=status,
                    headers=headers,
                    content_type=content_type,
                    encoding=encoding,
                    html_text=html_text,
                    fetched_at=_utc_now(),
                )
            except FetchFailure:
                raise
            except TimeoutError as exc:
                raise FetchFailure(
                    category="timeout",
                    url=url,
                    message=_format_timeout_message(
                        url=url,
                        wait_until=self.config.playwright.wait_until,
                        timeout_ms=self.config.playwright.navigation_timeout_ms,
                    ),
                ) from exc
            except Exception as exc:
                message = str(exc).lower()
                category = "timeout" if "timeout" in message else "unexpected_error"
                if category == "timeout":
                    raise FetchFailure(
                        category=category,
                        url=url,
                        message=_format_timeout_message(
                            url=url,
                            wait_until=self.config.playwright.wait_until,
                            timeout_ms=self.config.playwright.navigation_timeout_ms,
                        ),
                    ) from exc
                raise FetchFailure(category=category, url=url, message=f"Playwright fetch failed for {url}: {exc}") from exc
            finally:
                self._record_request_finished(domain)
                await page.close()

    async def _apply_robots_and_delay(self, url: str) -> None:
        domain = _extract_domain(url)
        policy = await self._get_robots_policy(domain, urlsplit(url).scheme)
        if policy.parser is not None and not policy.parser.can_fetch(self.config.politeness.user_agent, url):
            raise FetchFailure(category="robots_disallowed", url=url, message=f"robots.txt disallows {url}")

        delay_lock = self._domain_locks.setdefault(domain, asyncio.Lock())
        async with delay_lock:
            configured_delay = self.config.politeness.min_delay_seconds
            crawl_delay = policy.crawl_delay or 0.0
            jitter = random.uniform(0.0, self.config.fetch.jitter_seconds)
            required_delay = max(configured_delay, crawl_delay) + jitter
            now = time.monotonic()
            last_request_at = self._last_request_at.get(domain)
            if last_request_at is not None:
                elapsed = now - last_request_at
                wait_seconds = max(0.0, required_delay - elapsed)
                logger.info("Waiting %.2f seconds for %s", wait_seconds, domain)
                if wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)
            else:
                logger.info("Waiting %.2f seconds for %s", required_delay, domain)
                await asyncio.sleep(required_delay)

    async def _get_robots_policy(self, domain: str, scheme: str) -> RobotsPolicy:
        if domain in self._robots_cache:
            logger.info("Using cached robots rules:")
            logger.info("%s", domain)
            return self._robots_cache[domain]

        robots_url = f"{scheme}://{domain}/robots.txt"
        logger.info("Fetching robots.txt:")
        logger.info("%s", robots_url)
        self._robots_fetch_count[domain] = self._robots_fetch_count.get(domain, 0) + 1
        try:
            response = await self._client.get(robots_url)
            response.raise_for_status()
            parser = RobotFileParser()
            parser.set_url(robots_url)
            parser.parse(response.text.splitlines())
            crawl_delay = parser.crawl_delay(self.config.politeness.user_agent)
            policy = RobotsPolicy(parser=parser, crawl_delay=crawl_delay)
            self._robots_cache[domain] = policy
            logger.info("Cached robots rules.")
            return policy
        except Exception as exc:
            logger.warning("Failed to fetch robots.txt for %s: %s", domain, exc)
            policy = RobotsPolicy(parser=None, crawl_delay=None)
            self._robots_cache[domain] = policy
            return policy

    def _record_request_finished(self, domain: str) -> None:
        self._last_request_at[domain] = time.monotonic()

    @property
    def browser_instance_id(self) -> int | None:
        return self._browser_instance_id

    @property
    def robots_fetch_count(self) -> dict[str, int]:
        return dict(self._robots_fetch_count)


async def crawl_pending_urls(
    frontier: Frontier,
    fetcher: BaseFetcher,
    scraper: Scraper,
    storage: PageStorage,
    *,
    max_pages: int | None = None,
    progress_interval: int = 25,
    on_event: Callable[[CrawlEvent], Awaitable[None]] | None = None,
) -> CrawlReport:
    started = False
    processed_count = 0
    stored_count = 0
    duplicate_count = 0
    skipped_count = 0
    failed_count = 0
    extracted_count = 0
    total_extraction_length = 0
    records: list[CrawlRecord] = []
    try:
        while True:
            status_counts = frontier.count_statuses()
            persisted_processed_count = status_counts["done"] + status_counts["skipped"]
            if max_pages is not None and persisted_processed_count >= max_pages:
                logger.info("Reached crawl page limit:")
                logger.info("%s", max_pages)
                logger.info("No crawl work performed because max_pages has already been reached.")
                break

            batch = frontier.get_next_batch(1)
            if not batch:
                logger.info("No pending URLs remaining.")
                break

            if not started:
                await fetcher.start()
                started = True

            entry = batch[0]
            logger.info("Fetching:")
            logger.info("%s", entry.url)
            if on_event is not None:
                await on_event(CrawlEvent(kind="fetching", url=entry.url))

            try:
                result = await fetcher.fetch(entry.url)
                frontier.mark_done(entry.url, "done")
                logger.info("HTTP %s", result.http_status)
                scrape_result = scraper.scrape(
                    url=result.final_url,
                    html_text=result.html_text,
                    depth=entry.depth,
                    frontier=frontier,
                )
                page_record = None
                if scrape_result.page is not None:
                    extracted_count += 1
                    total_extraction_length += len(scrape_result.page.text)
                    storage_result = storage.save_page(
                        url=scrape_result.page.url,
                        title=scrape_result.page.title,
                        text=scrape_result.page.text,
                        html_text=result.html_text,
                        fetched_at=result.fetched_at,
                        http_status=result.http_status,
                    )
                    page_record = storage_result.page
                    stored_count += 1
                    if storage_result.duplicate:
                        duplicate_count += 1
                        if on_event is not None:
                            await on_event(
                                CrawlEvent(
                                    kind="duplicate",
                                    url=storage_result.page.url,
                                    title=storage_result.page.title,
                                )
                            )
                    elif on_event is not None:
                        await on_event(
                            CrawlEvent(
                                kind="indexed",
                                url=storage_result.page.url,
                                title=storage_result.page.title,
                            )
                        )
                    logger.info("Saved HTML:")
                    logger.info("%s", storage_result.page.raw_html_path)
                elif on_event is not None:
                    await on_event(
                        CrawlEvent(
                            kind="skipped",
                            url=result.final_url,
                            reason="extraction_below_min_text_length",
                        )
                    )
                frontier.mark_done(entry.url, "done")
                records.append(CrawlRecord(frontier_url=entry.url, page_record=page_record, scrape_result=scrape_result))
                processed_count += 1
                if progress_interval > 0 and processed_count % progress_interval == 0:
                    _log_progress(frontier, processed_count)
            except FetchFailure as exc:
                updated = frontier.mark_done(entry.url, "failed")
                logger.error("%s", exc.message)
                logger.error("Failure category: %s", exc.category)
                if exc.status_code is not None:
                    logger.error("HTTP status: %s", exc.status_code)
                logger.warning("Frontier status: %s", updated.status)
                logger.warning("Retry count: %s", updated.retry_count)
                failed_count += 1
                processed_count += 1
                if on_event is not None:
                    if exc.category == "robots_disallowed":
                        await on_event(CrawlEvent(kind="skipped", url=entry.url, reason="robots_disallowed"))
                    else:
                        await on_event(CrawlEvent(kind="failed", url=entry.url, reason=exc.category))
                if progress_interval > 0 and processed_count % progress_interval == 0:
                    _log_progress(frontier, processed_count)
    finally:
        if started:
            await fetcher.close()
    statuses = frontier.count_statuses()
    skipped_count = statuses.get("skipped", 0)
    _log_progress(frontier, processed_count)
    return CrawlReport(
        processed_count=processed_count,
        stored_count=storage.count_pages(),
        duplicate_count=duplicate_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        extracted_count=extracted_count,
        total_extraction_length=total_extraction_length,
        records=records,
    )


async def compare_http_vs_rendered(http_fetcher: HttpxFetcher, render_fetcher: PlaywrightFetcher, url: str) -> dict[str, str | int]:
    await render_fetcher.start()
    try:
        http_result = await http_fetcher.fetch(url)
        rendered_result = await render_fetcher.fetch(url)
    finally:
        await render_fetcher.close()

    http_size = len(http_result.html_text.encode("utf-8"))
    rendered_size = len(rendered_result.html_text.encode("utf-8"))
    rendered_only_marker = _find_rendered_only_marker(http_result.html_text, rendered_result.html_text)

    return {
        "url": url,
        "http_size": http_size,
        "rendered_size": rendered_size,
        "difference": rendered_size - http_size,
        "rendered_only_marker": rendered_only_marker,
    }


def _find_rendered_only_marker(http_html: str, rendered_html: str) -> str:
    markers = [
        'class="quote"',
        "Quotes to Scrape",
        'id="quote"',
        'data-reactroot',
        '<div class="quote"',
    ]
    for marker in markers:
        if marker not in http_html and marker in rendered_html:
            return marker

    quote_match = re.search(r"<span class=\"text\"[^>]*>(.*?)</span>", rendered_html, re.DOTALL)
    if quote_match and quote_match.group(0) not in http_html:
        return quote_match.group(1).strip()

    return "No rendered-only marker found"


def _extract_domain(url: str) -> str:
    return cast(str, urlsplit(url).hostname)


def _extract_encoding(content_type: str | None) -> str | None:
    if not content_type:
        return None
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type)
    if match:
        return match.group(1)
    return None


def _classify_connect_error(exc: httpx.ConnectError) -> str:
    message = str(exc).lower()
    if "getaddrinfo" in message or "name or service not known" in message or "nodename nor servname provided" in message:
        return "dns_failure"
    return "connection_error"


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _format_timeout_message(*, url: str, wait_until: str, timeout_ms: int) -> str:
    return "\n".join(
        [
            "Timeout while loading:",
            "",
            "URL:",
            url,
            "",
            "wait_until:",
            wait_until,
            "",
            "timeout:",
            f"{timeout_ms} ms",
        ]
    )


def _log_progress(frontier: Frontier, processed_count: int) -> None:
    counts = frontier.count_statuses()
    logger.info("Pages processed: %s", processed_count)
    logger.info("Pending: %s", counts["pending"])
    logger.info("In progress: %s", counts["in_progress"])
    logger.info("Done: %s", counts["done"])
    logger.info("Skipped: %s", counts["skipped"])
    logger.info("Failed: %s", counts["failed"])
