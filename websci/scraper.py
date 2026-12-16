from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import trafilatura
from bs4 import BeautifulSoup

from websci.config import AppConfig
from websci.frontier import AddResult, Frontier, FrontierError, normalize_url
from websci.logging_utils import get_logger

logger = get_logger(__name__)


class ScraperError(RuntimeError):
    """Raised when extraction cannot be completed."""


@dataclass(frozen=True)
class ScrapedPage:
    url: str
    title: str | None
    text: str
    author: str | None
    date: str | None


@dataclass(frozen=True)
class ScrapeResult:
    page: ScrapedPage | None
    links: list[str]
    discovered_count: int
    accepted_count: int
    rejected_count: int
    accepted_results: list[AddResult]
    rejected_results: list[AddResult]
    skipped_reason: str | None = None


class Scraper:
    def __init__(self, config: AppConfig):
        self.config = config

    def scrape(
        self, *, url: str, html_text: str, depth: int, frontier: Frontier
    ) -> ScrapeResult:
        page = self._extract_page(url=url, html_text=html_text)
        if page is None:
            text_length = 0
        else:
            text_length = len(page.text)

        logger.info("Extracted title:")
        logger.info("%s", page.title if page and page.title else "(none)")
        logger.info("Extracted text length:")
        logger.info("%s characters", text_length)

        if page is None or text_length < self.config.scraper.min_text_length:
            reason = f"Skipped extraction: text length {text_length} < min_text_length {self.config.scraper.min_text_length}"
            logger.warning(reason)
            logger.info("Discovered links:")
            logger.info("0")
            logger.info("Accepted:")
            logger.info("0")
            logger.info("Rejected:")
            logger.info("0")
            return ScrapeResult(
                page=None,
                links=[],
                discovered_count=0,
                accepted_count=0,
                rejected_count=0,
                accepted_results=[],
                rejected_results=[],
                skipped_reason=reason,
            )

        discovered_hrefs = list(self._discover_hrefs(html_text))
        accepted_results: list[AddResult] = []
        rejected_results: list[AddResult] = []

        for href in discovered_hrefs:
            try:
                result = frontier.add(href, depth=depth + 1, base_url=url)
            except FrontierError as exc:
                result = AddResult(
                    "rejected_invalid", None, f"Rejected (invalid): {href} ({exc})"
                )

            if result.outcome == "inserted":
                accepted_results.append(result)
            else:
                rejected_results.append(result)

        logger.info("Discovered links:")
        logger.info("%s", len(discovered_hrefs))
        logger.info("Accepted:")
        logger.info("%s", len(accepted_results))
        logger.info("Rejected:")
        logger.info("%s", len(rejected_results))
        for result in rejected_results[:10]:
            logger.info("%s", result.message)

        return ScrapeResult(
            page=page,
            links=[
                result.normalized_url
                for result in accepted_results
                if result.normalized_url is not None
            ],
            discovered_count=len(discovered_hrefs),
            accepted_count=len(accepted_results),
            rejected_count=len(rejected_results),
            accepted_results=accepted_results,
            rejected_results=rejected_results,
        )

    def _extract_page(self, *, url: str, html_text: str) -> ScrapedPage | None:
        extracted_text = trafilatura.extract(
            html_text,
            url=url,
            include_comments=False,
            include_tables=True,
            include_links=False,
            include_formatting=False,
            deduplicate=False,
        )
        metadata = trafilatura.extract_metadata(html_text, default_url=url)

        if extracted_text is None:
            return None

        cleaned_text = extracted_text.strip()
        if not cleaned_text:
            return None

        page_url = metadata.url if metadata and metadata.url else url
        canonical_url = normalize_url(page_url)
        title = metadata.title.strip() if metadata and metadata.title else None
        author = metadata.author.strip() if metadata and metadata.author else None
        date = metadata.date.strip() if metadata and metadata.date else None

        return ScrapedPage(
            url=canonical_url,
            title=title,
            text=cleaned_text,
            author=author,
            date=date,
        )

    @staticmethod
    def _discover_hrefs(html_text: str) -> Iterable[str]:
        soup = BeautifulSoup(html_text, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = anchor.get("href")
            if isinstance(href, str) and href.strip():
                yield href.strip()
