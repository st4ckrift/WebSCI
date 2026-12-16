"""Turning HTML into text, metadata, links and configured fields."""

from __future__ import annotations

import hashlib
import json
import warnings
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from websci.config import ExtractRule, rule_to_dict
from websci.urls import UrlError, normalize_url

with warnings.catch_warnings():
    # trafilatura probes for optional SOCKS support when imported.
    warnings.filterwarnings("ignore", message="SOCKS support")
    import trafilatura

SKIPPED_EXTENSIONS = (
    ".7z", ".avi", ".bmp", ".css", ".csv", ".doc", ".docx", ".exe", ".gif", ".gz",
    ".ico", ".iso", ".jpeg", ".jpg", ".js", ".json", ".mov", ".mp3", ".mp4", ".pdf",
    ".png", ".ppt", ".pptx", ".rar", ".svg", ".tar", ".webm", ".webp", ".woff",
    ".woff2", ".xls", ".xlsx", ".zip",
)


@dataclass(frozen=True)
class Extracted:
    title: str | None = None
    text: str = ""
    author: str | None = None
    published: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)
    links: list[str] = field(default_factory=list)


def extract(html: str, url: str, rules: tuple[ExtractRule, ...] = ()) -> Extracted:
    soup = BeautifulSoup(html, "html.parser")
    base = soup.find("base", href=True)
    base_url = urljoin(url, base["href"]) if base else url
    text = trafilatura.extract(
        html, url=url, include_comments=False, include_tables=True, deduplicate=False
    )
    metadata = trafilatura.extract_metadata(html, default_url=url)
    title = metadata.title if metadata else None
    if not title and soup.title:
        title = soup.title.get_text(strip=True)
    return Extracted(
        title=title.strip() if title else None,
        text=(text or "").strip(),
        author=metadata.author if metadata else None,
        published=metadata.date if metadata else None,
        fields=_fields(soup, url, base_url, rules),
        links=_links(soup, base_url),
    )


def rules_apply(url: str, rules: tuple[ExtractRule, ...]) -> bool:
    return any(fnmatchcase(url, rule.match) for rule in rules)


def rules_signature(rules: tuple[ExtractRule, ...]) -> str:
    """Changes when the rules do, so stored pages are fetched in full again."""
    encoded = json.dumps([rule_to_dict(rule) for rule in rules], sort_keys=True)
    return "1:" + hashlib.sha256(encoded.encode()).hexdigest()[:16]


def _fields(soup: BeautifulSoup, url: str, base_url: str, rules: tuple[ExtractRule, ...]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for rule in rules:
        if not fnmatchcase(url, rule.match):
            continue
        for spec in rule.fields:
            elements = soup.select(spec.selector)
            values = []
            for element in elements if spec.all else elements[:1]:
                if spec.attr:
                    value = element.get(spec.attr)
                    if isinstance(value, list):
                        value = " ".join(value)
                    if value and spec.attr in ("href", "src"):
                        value = urljoin(base_url, value)
                else:
                    value = element.get_text(" ", strip=True)
                if value:
                    values.append(value)
            if values:
                found[spec.name] = values if spec.all else values[0]
    return found


def _links(soup: BeautifulSoup, base_url: str) -> list[str]:
    links: dict[str, None] = {}
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        if not href or href.startswith("#"):
            continue
        try:
            link = normalize_url(href, base_url=base_url)
        except UrlError:
            continue
        if not urlsplit(link).path.lower().endswith(SKIPPED_EXTENSIONS):
            links[link] = None
    return list(links)
