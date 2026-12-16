"""Fetching pages over plain HTTP or with a headless browser."""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.robotparser import RobotFileParser

import httpx

from websci.config import AppConfig
from websci.logging_utils import get_logger
from websci.urls import UrlError, domain_allowed, domain_of, normalize_url, origin_of

logger = get_logger(__name__)

HTML_TYPES = ("text/html", "application/xhtml+xml")
MAX_REDIRECTS = 10
MAX_CRAWL_DELAY = 60.0
INSTALL_HINT = "Chromium is not available. Run: playwright install chromium (or use --render never)"


class FetchFailure(RuntimeError):
    def __init__(
        self,
        category: str,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.category = category
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    status: int
    html: str
    headers: dict[str, str] = field(default_factory=dict)
    not_modified: bool = False
    rendered: bool = False
    fetched_at: str = field(default_factory=lambda: utc_now())

    @property
    def etag(self) -> str | None:
        return self.headers.get("etag")

    @property
    def last_modified(self) -> str | None:
        return self.headers.get("last-modified")


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class DomainLimiter:
    """Spaces out the start of requests to each domain."""

    def __init__(self, min_delay: float, jitter: float):
        self.min_delay = min_delay
        self.jitter = jitter
        self._delays: dict[str, float] = {}
        self._next: dict[str, float] = {}

    def set_crawl_delay(self, domain: str, delay: float) -> None:
        self._delays[domain] = max(self.min_delay, min(delay, MAX_CRAWL_DELAY))

    def ready(self, domain: str) -> bool:
        return self._next.get(domain, 0.0) <= time.monotonic() + 0.05

    async def wait(self, domain: str) -> None:
        now = time.monotonic()
        start = max(now, self._next.get(domain, 0.0))
        self._next[domain] = start + self._delays.get(domain, self.min_delay) + random.uniform(0.0, self.jitter)
        if start > now:
            await asyncio.sleep(start - now)


class Gatekeeper:
    """Decides whether a URL may be requested: allowed domain and robots.txt."""

    def __init__(self, config: AppConfig, limiter: DomainLimiter):
        self.config = config
        self.limiter = limiter
        self._client = httpx.AsyncClient(
            headers={"User-Agent": config.politeness.user_agent},
            follow_redirects=True,
            timeout=config.fetch.robots_timeout_seconds,
        )
        self._policies: dict[str, RobotFileParser | None] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def check(self, url: str) -> None:
        domain = domain_of(url)
        if not domain_allowed(domain, self.config.allowed_domains):
            raise FetchFailure("redirected_off_site", f"Redirected to a domain that is not allowed: {url}")
        policy = await self.policy(url)
        if policy is not None and not policy.can_fetch(self.config.politeness.user_agent, url):
            raise FetchFailure("robots_disallowed", f"robots.txt disallows {url}")

    async def policy(self, url: str) -> RobotFileParser | None:
        """None means the site publishes no rules."""
        origin = origin_of(url)
        async with self._locks.setdefault(origin, asyncio.Lock()):
            if origin not in self._policies:
                self._policies[origin] = await self._load(origin, domain_of(url))
            return self._policies[origin]

    async def _load(self, origin: str, domain: str) -> RobotFileParser | None:
        robots_url = f"{origin}/robots.txt"
        try:
            response = await self._client.get(robots_url)
        except httpx.HTTPError as exc:
            raise _network_failure(robots_url, exc) from exc
        # RFC 9309: a missing file allows everything, a server error allows nothing.
        if response.status_code == 429 or response.status_code >= 500:
            raise FetchFailure(
                "robots_unreachable",
                f"HTTP {response.status_code} for {robots_url}; not crawling until it loads",
                status_code=response.status_code,
                retryable=True,
            )
        if response.status_code >= 400:
            return None
        parser = RobotFileParser(robots_url)
        parser.parse(response.text.splitlines())
        delay = parser.crawl_delay(self.config.politeness.user_agent)
        if delay:
            self.limiter.set_crawl_delay(domain, float(delay))
        return parser

    async def close(self) -> None:
        await self._client.aclose()


class HttpFetcher:
    def __init__(self, config: AppConfig, limiter: DomainLimiter, check: Callable[[str], Awaitable[None]]):
        self.config = config
        self.limiter = limiter
        self.check = check
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": config.politeness.user_agent,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            },
            timeout=config.fetch.timeout_seconds,
        )

    async def fetch(self, url: str, headers: dict[str, str] | None = None) -> FetchResult:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            await self.check(current)
            await self.limiter.wait(domain_of(current))
            try:
                async with self._client.stream("GET", current, headers=headers) as response:
                    status = response.status_code
                    if status == 304 and headers:
                        return FetchResult(url, current, 304, "", dict(response.headers), not_modified=True)
                    location = response.headers.get("location")
                    if status in (301, 302, 303, 307, 308) and location:
                        current = normalize_url(location, base_url=current)
                        continue
                    if status >= 400:
                        raise _status_failure(current, status, response.headers.get("retry-after"))
                    _require_html(current, response.headers.get("content-type"))
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > self.config.fetch.max_bytes:
                            raise FetchFailure("too_large", f"Response exceeds {self.config.fetch.max_bytes} bytes: {current}")
                    html = _decode(bytes(body), response.charset_encoding)
                    return FetchResult(url, current, status, html, dict(response.headers))
            except httpx.HTTPError as exc:
                raise _network_failure(current, exc) from exc
            except (UrlError, httpx.InvalidURL, UnicodeError) as exc:
                raise FetchFailure("invalid_url", f"Invalid URL while fetching {current}: {exc}") from exc
        raise FetchFailure("too_many_redirects", f"Too many redirects from {url}")

    async def close(self) -> None:
        await self._client.aclose()


class BrowserFetcher:
    """Renders pages in headless Chromium, started on first use."""

    def __init__(self, config: AppConfig, limiter: DomainLimiter, check: Callable[[str], Awaitable[None]]):
        self.config = config
        self.limiter = limiter
        self.check = check
        self._playwright = None
        self._browser = None
        self._context = None
        self._unavailable = False
        self._lock = asyncio.Lock()

    async def _start(self) -> None:
        async with self._lock:
            if self._context is not None:
                return
            if self._unavailable:
                raise FetchFailure("browser_unavailable", INSTALL_HINT)
            try:
                from playwright.async_api import async_playwright

                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(headless=True)
                self._context = await self._browser.new_context(
                    user_agent=self.config.politeness.user_agent, accept_downloads=False
                )
            except Exception as exc:
                self._unavailable = True
                logger.debug("Chromium failed to start: %s", exc)
                raise FetchFailure("browser_unavailable", INSTALL_HINT) from exc

    async def fetch(self, url: str) -> FetchResult:
        from playwright.async_api import Error, TimeoutError

        await self.check(url)
        await self._start()
        await self.limiter.wait(domain_of(url))
        settings = self.config.playwright
        page = await self._context.new_page()
        try:
            response = await page.goto(url, wait_until=settings.wait_until, timeout=settings.navigation_timeout_ms)
            if response is None:
                raise FetchFailure("connection_error", f"No response from {url}", retryable=True)
            if response.status >= 400:
                raise _status_failure(url, response.status, response.headers.get("retry-after"))
            headers = await response.all_headers()
            _require_html(url, headers.get("content-type"))
            try:
                await page.wait_for_load_state("load", timeout=settings.navigation_timeout_ms)
            except TimeoutError:
                logger.debug("Load event did not fire for %s; using the current DOM", url)
            if settings.stabilization_delay_ms:
                await page.wait_for_timeout(settings.stabilization_delay_ms)
            final_url = normalize_url(page.url)
            if final_url != url:
                await self.check(final_url)
            html = await page.content()
            if len(html) > self.config.fetch.max_bytes:
                raise FetchFailure("too_large", f"Page exceeds {self.config.fetch.max_bytes} bytes: {url}")
            return FetchResult(url, final_url, response.status, html, headers, rendered=True)
        except TimeoutError as exc:
            raise FetchFailure("timeout", f"Browser timed out loading {url}", retryable=True) from exc
        except Error as exc:
            text = str(exc)
            if "Download is starting" in text:
                raise FetchFailure("not_html", f"Not a web page: {url}") from exc
            if "ERR_NAME_NOT_RESOLVED" in text:
                raise FetchFailure("dns_failure", f"Unknown host: {url}") from exc
            raise FetchFailure("connection_error", f"Browser failed on {url}: {text.splitlines()[0]}", retryable=True) from exc
        finally:
            await page.close()

    async def close(self) -> None:
        if self._context is not None:
            await self._context.close()
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._context = self._browser = self._playwright = None


def _require_html(url: str, content_type: str | None) -> None:
    kind = (content_type or "").split(";")[0].strip().lower()
    if kind and kind not in HTML_TYPES:
        raise FetchFailure("not_html", f"Not a web page ({kind}): {url}")


def _decode(body: bytes, header_charset: str | None) -> str:
    charset = header_charset
    if not charset:
        match = re.search(rb"<meta[^>]+charset=[\"']?([A-Za-z0-9_-]+)", body[:4096], re.IGNORECASE)
        charset = match.group(1).decode("ascii") if match else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value)
    try:
        return max(0.0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError):
        return None


def _status_failure(url: str, status: int, retry_after: str | None) -> FetchFailure:
    return FetchFailure(
        "http_error",
        f"HTTP {status} for {url}",
        status_code=status,
        retryable=status == 429 or status >= 500,
        retry_after=_retry_after(retry_after),
    )


def _network_failure(url: str, exc: httpx.HTTPError) -> FetchFailure:
    if isinstance(exc, httpx.TimeoutException):
        return FetchFailure("timeout", f"Timed out fetching {url}", retryable=True)
    text = str(exc).lower()
    if any(s in text for s in ("getaddrinfo", "name or service not known", "nodename nor servname", "no address associated")):
        return FetchFailure("dns_failure", f"Unknown host: {url}")
    return FetchFailure("connection_error", f"Could not fetch {url}: {exc}", retryable=True)
