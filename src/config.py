from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


@dataclass(frozen=True)
class ConcurrencyConfig:
    global_limit: int
    per_domain: int


@dataclass(frozen=True)
class PolitenessConfig:
    min_delay_seconds: float
    user_agent: str


@dataclass(frozen=True)
class RetryConfig:
    max_retries: int


@dataclass(frozen=True)
class FetchConfig:
    robots_timeout_seconds: float
    jitter_seconds: float


@dataclass(frozen=True)
class PlaywrightConfig:
    wait_until: str
    navigation_timeout_ms: int
    stabilization_delay_ms: int


@dataclass(frozen=True)
class ScraperConfig:
    min_text_length: int


@dataclass(frozen=True)
class IndexingConfig:
    embedding_batch_size: int


@dataclass(frozen=True)
class AppConfig:

    def __post_init__(self):
        from urllib.parse import urlparse

        if self.max_pages <= 0:
            raise ConfigError("max_pages must be > 0.")
        if self.max_depth < 0:
            raise ConfigError("max_depth must be >= 0.")
        if self.concurrency.global_limit <= 0:
            raise ConfigError("concurrency.global_limit must be > 0.")
        if self.concurrency.per_domain <= 0:
            raise ConfigError("concurrency.per_domain must be > 0.")
        if self.politeness.min_delay_seconds < 0:
            raise ConfigError("politeness.min_delay_seconds must be >= 0.")
        if self.fetch.jitter_seconds < 0:
            raise ConfigError("fetch.jitter_seconds must be >= 0.")
        if self.fetch.robots_timeout_seconds < 0:
            raise ConfigError("fetch.robots_timeout_seconds must be >= 0.")
        if self.playwright.navigation_timeout_ms < 0:
            raise ConfigError("playwright.navigation_timeout_ms must be >= 0.")
        if self.playwright.stabilization_delay_ms < 0:
            raise ConfigError("playwright.stabilization_delay_ms must be >= 0.")
        if self.indexing.embedding_batch_size <= 0:
            raise ConfigError("indexing.embedding_batch_size must be > 0.")

        allowed_set = set()
        for domain in self.allowed_domains:
            if domain in allowed_set:
                raise ConfigError(f"Duplicate allowed domain: {domain}")
            allowed_set.add(domain)

        for seed in self.seeds:
            parsed = urlparse(seed)
            if not parsed.scheme or not parsed.netloc:
                raise ConfigError(f"Malformed URL in seeds: {seed}")

        if not self.embedding_model.strip():
            raise ConfigError("embedding_model must be a valid non-empty string.")
        # If it's a completely bogus string like "%%$$!!", models will crash, but let's at least enforce format:
        import string

        allowed_chars = set(string.ascii_letters + string.digits + "-_./")
        if not set(self.embedding_model).issubset(allowed_chars):
            raise ConfigError("embedding_model name contains invalid characters.")

    seeds: list[str]
    allowed_domains: list[str]
    max_depth: int
    max_pages: int
    concurrency: ConcurrencyConfig
    politeness: PolitenessConfig
    retries: RetryConfig
    fetch: FetchConfig
    playwright: PlaywrightConfig
    scraper: ScraperConfig
    indexing: IndexingConfig
    embedding_model: str


def _require_mapping(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"'{field_name}' must be a mapping.")
    return value


def _require_list_of_strings(value: Any, field_name: str) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise ConfigError(f"'{field_name}' must be a non-empty list of strings.")
    return value


def _require_int(value: Any, field_name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"'{field_name}' must be an integer.")
    return value


def _require_float(value: Any, field_name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ConfigError(f"'{field_name}' must be a number.")
    return float(value)


def _require_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{field_name}' must be a non-empty string.")
    return value


def _require_key(data: dict[str, Any], key: str, parent: str = "config") -> Any:
    if key not in data:
        raise ConfigError(f"Missing required field '{parent}.{key}'.")
    return data[key]


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"Config file not found: {config_path}")

    with config_path.open("r", encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)

    data = _require_mapping(raw, "config")

    concurrency_data = _require_mapping(
        _require_key(data, "concurrency"), "concurrency"
    )
    politeness_data = _require_mapping(_require_key(data, "politeness"), "politeness")
    retries_data = _require_mapping(_require_key(data, "retries"), "retries")
    fetch_data = data.get("fetch", {})
    fetch_data = _require_mapping(fetch_data, "fetch")
    playwright_data = data.get("playwright", {})
    playwright_data = _require_mapping(playwright_data, "playwright")
    scraper_data = data.get("scraper", {})
    scraper_data = _require_mapping(scraper_data, "scraper")
    indexing_data = data.get("indexing", {})
    indexing_data = _require_mapping(indexing_data, "indexing")

    return AppConfig(
        seeds=_require_list_of_strings(_require_key(data, "seeds"), "seeds"),
        allowed_domains=_require_list_of_strings(
            _require_key(data, "allowed_domains"), "allowed_domains"
        ),
        max_depth=_require_int(_require_key(data, "max_depth"), "max_depth"),
        max_pages=_require_int(_require_key(data, "max_pages"), "max_pages"),
        concurrency=ConcurrencyConfig(
            global_limit=_require_int(
                _require_key(concurrency_data, "global", "concurrency"),
                "concurrency.global",
            ),
            per_domain=_require_int(
                _require_key(concurrency_data, "per_domain", "concurrency"),
                "concurrency.per_domain",
            ),
        ),
        politeness=PolitenessConfig(
            min_delay_seconds=_require_float(
                _require_key(politeness_data, "min_delay_seconds", "politeness"),
                "politeness.min_delay_seconds",
            ),
            user_agent=_require_string(
                _require_key(politeness_data, "user_agent", "politeness"),
                "politeness.user_agent",
            ),
        ),
        retries=RetryConfig(
            max_retries=_require_int(
                _require_key(retries_data, "max_retries", "retries"),
                "retries.max_retries",
            )
        ),
        fetch=FetchConfig(
            robots_timeout_seconds=_require_float(
                fetch_data.get("robots_timeout_seconds", 10.0),
                "fetch.robots_timeout_seconds",
            ),
            jitter_seconds=_require_float(
                fetch_data.get("jitter_seconds", 0.5), "fetch.jitter_seconds"
            ),
        ),
        playwright=PlaywrightConfig(
            wait_until=_require_string(
                playwright_data.get("wait_until", "domcontentloaded"),
                "playwright.wait_until",
            ),
            navigation_timeout_ms=_require_int(
                playwright_data.get("navigation_timeout_ms", 30000),
                "playwright.navigation_timeout_ms",
            ),
            stabilization_delay_ms=_require_int(
                playwright_data.get("stabilization_delay_ms", 1000),
                "playwright.stabilization_delay_ms",
            ),
        ),
        scraper=ScraperConfig(
            min_text_length=_require_int(
                scraper_data.get("min_text_length", 200), "scraper.min_text_length"
            )
        ),
        indexing=IndexingConfig(
            embedding_batch_size=_require_int(
                indexing_data.get("embedding_batch_size", 32),
                "indexing.embedding_batch_size",
            )
        ),
        embedding_model=_require_string(
            _require_key(data, "embedding_model"), "embedding_model"
        ),
    )


def load_config_with_overrides(
    path: str | Path,
    *,
    seeds: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    max_depth: int | None = None,
    max_pages: int | None = None,
) -> AppConfig:
    from dataclasses import replace
    from urllib.parse import urlparse

    config_path = Path(path)
    if config_path.exists():
        config = load_config(config_path)
    else:
        config = AppConfig(
            seeds=seeds or ["https://fastapi.tiangolo.com/"],
            allowed_domains=allowed_domains or ["fastapi.tiangolo.com"],
            max_depth=3,
            max_pages=500,
            concurrency=ConcurrencyConfig(global_limit=5, per_domain=2),
            politeness=PolitenessConfig(
                min_delay_seconds=1.5,
                user_agent="WebCrawlerIndexer/0.1 (+contact: your-email@example.com)",
            ),
            retries=RetryConfig(max_retries=2),
            fetch=FetchConfig(robots_timeout_seconds=10.0, jitter_seconds=0.5),
            playwright=PlaywrightConfig(
                wait_until="domcontentloaded",
                navigation_timeout_ms=30000,
                stabilization_delay_ms=1000,
            ),
            scraper=ScraperConfig(min_text_length=200),
            indexing=IndexingConfig(embedding_batch_size=32),
            embedding_model="all-MiniLM-L6-v2",
        )

    new_seeds = list(seeds) if seeds else list(config.seeds)
    new_allowed_domains = (
        list(allowed_domains) if allowed_domains else list(config.allowed_domains)
    )

    if seeds and not allowed_domains:
        extracted: list[str] = []
        for seed in seeds:
            parsed = urlparse(seed)
            hostname = parsed.hostname or (
                parsed.netloc.split(":")[0] if parsed.netloc else ""
            )
            if hostname and hostname not in extracted:
                extracted.append(hostname)
        if extracted:
            new_allowed_domains = extracted

    return replace(
        config,
        seeds=new_seeds,
        allowed_domains=new_allowed_domains,
        max_depth=max_depth if max_depth is not None else config.max_depth,
        max_pages=max_pages if max_pages is not None else config.max_pages,
    )
