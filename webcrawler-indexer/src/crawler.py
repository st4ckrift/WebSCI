from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from typing import Mapping

import httpx

from src.frontier import Frontier
from src.logging_utils import get_logger
from src.storage import RawPageRecord, save_raw_page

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
    def fetch(self, url: str) -> "FetchResult":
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


class HttpxFetcher:
    def __init__(self, user_agent: str, timeout_seconds: float = 20.0):
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds

    def fetch(self, url: str) -> FetchResult:
        try:
            with httpx.Client(
                follow_redirects=True,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_seconds,
            ) as client:
                response = client.get(url)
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
            message = str(exc).lower()
            category = "dns_failure" if "getaddrinfo" in message or "name or service not known" in message else "connection_error"
            raise FetchFailure(category=category, url=url, message=f"Connection failed while fetching {url}: {exc}") from exc
        except httpx.RequestError as exc:
            raise FetchFailure(category="connection_error", url=url, message=f"Request failed while fetching {url}: {exc}") from exc
        except Exception as exc:
            raise FetchFailure(category="unexpected_error", url=url, message=f"Unexpected error while fetching {url}: {exc}") from exc

        return FetchResult(
            original_url=url,
            final_url=str(response.url),
            http_status=response.status_code,
            headers=_normalize_headers(response.headers),
            content_type=response.headers.get("content-type"),
            encoding=response.encoding,
            html_text=response.text,
        )


def crawl_pending_urls(frontier: Frontier, fetcher: BaseFetcher, raw_dir: str | Path) -> None:
    while True:
        batch = frontier.get_next_batch(1)
        if not batch:
            logger.info("No pending URLs remaining.")
            break

        entry = batch[0]
        logger.info("Fetching:")
        logger.info("%s", entry.url)

        try:
            result = fetcher.fetch(entry.url)
            record: RawPageRecord = save_raw_page(
                canonical_url=entry.url,
                original_url=result.original_url,
                final_url=result.final_url,
                status=result.http_status,
                content_type=result.content_type,
                encoding=result.encoding,
                headers=result.headers,
                html_text=result.html_text,
                raw_dir=raw_dir,
            )
            frontier.mark_done(entry.url, "done")
            logger.info("HTTP %s", result.http_status)
            logger.info("Saved HTML:")
            logger.info("%s", record.html_path)
            logger.info("Saved metadata:")
            logger.info("%s", record.metadata_path)
        except FetchFailure as exc:
            updated = frontier.mark_done(entry.url, "failed")
            logger.error("%s", exc.message)
            logger.error("Failure category: %s", exc.category)
            if exc.status_code is not None:
                logger.error("HTTP status: %s", exc.status_code)
            logger.warning("Frontier status: %s", updated.status)
            logger.warning("Retry count: %s", updated.retry_count)


def _normalize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items()}
