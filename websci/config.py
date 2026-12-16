"""Configuration loading and project paths."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import soupsieve
import yaml

from websci.urls import UrlError, domain_of, normalize_url

USER_AGENT = "WebSCI/2.0 (+https://github.com/st4ckrift/WebSCI)"
RENDER_MODES = ("auto", "always", "never")
WAIT_STATES = ("commit", "domcontentloaded", "load", "networkidle")


class ConfigError(ValueError):
    """Raised when configuration is missing or invalid."""


@dataclass(frozen=True)
class Concurrency:
    global_limit: int = 5
    per_domain: int = 2


@dataclass(frozen=True)
class Politeness:
    min_delay_seconds: float = 1.5
    user_agent: str = USER_AGENT


@dataclass(frozen=True)
class Fetch:
    timeout_seconds: float = 20.0
    robots_timeout_seconds: float = 10.0
    jitter_seconds: float = 0.5
    max_retries: int = 2
    max_bytes: int = 5_000_000


@dataclass(frozen=True)
class Browser:
    wait_until: str = "domcontentloaded"
    navigation_timeout_ms: int = 30000
    stabilization_delay_ms: int = 1000


@dataclass(frozen=True)
class FieldSpec:
    name: str
    selector: str
    attr: str | None = None
    all: bool = False


@dataclass(frozen=True)
class ExtractRule:
    match: str
    fields: tuple[FieldSpec, ...]


@dataclass(frozen=True)
class AppConfig:
    seeds: list[str] = field(default_factory=list)
    allowed_domains: list[str] = field(default_factory=list)
    max_depth: int = 3
    max_pages: int = 500
    render: str = "auto"
    concurrency: Concurrency = Concurrency()
    politeness: Politeness = Politeness()
    fetch: Fetch = Fetch()
    playwright: Browser = Browser()
    min_text_length: int = 200
    extract: tuple[ExtractRule, ...] = ()
    embedding_model: str = "all-MiniLM-L6-v2"
    embedding_batch_size: int = 32
    min_similarity: float = 0.2

    def __post_init__(self) -> None:
        checks = [
            (self.max_pages > 0, "max_pages must be > 0"),
            (self.max_depth >= 0, "max_depth must be >= 0"),
            (self.render in RENDER_MODES, f"render must be one of {', '.join(RENDER_MODES)}"),
            (self.concurrency.global_limit > 0, "concurrency.global must be > 0"),
            (self.concurrency.per_domain > 0, "concurrency.per_domain must be > 0"),
            (self.politeness.min_delay_seconds >= 0, "politeness.min_delay_seconds must be >= 0"),
            (self.fetch.jitter_seconds >= 0, "fetch.jitter_seconds must be >= 0"),
            (self.fetch.timeout_seconds > 0, "fetch.timeout_seconds must be > 0"),
            (self.fetch.max_retries >= 0, "fetch.max_retries must be >= 0"),
            (self.fetch.max_bytes > 0, "fetch.max_bytes must be > 0"),
            (self.playwright.wait_until in WAIT_STATES, f"playwright.wait_until must be one of {', '.join(WAIT_STATES)}"),
            (self.playwright.navigation_timeout_ms >= 0, "playwright.navigation_timeout_ms must be >= 0"),
            (self.playwright.stabilization_delay_ms >= 0, "playwright.stabilization_delay_ms must be >= 0"),
            (self.embedding_batch_size > 0, "indexing.embedding_batch_size must be > 0"),
            (bool(self.embedding_model.strip()), "embedding_model must not be empty"),
        ]
        for ok, message in checks:
            if not ok:
                raise ConfigError(f"{message}.")
        for seed in self.seeds:
            try:
                normalize_url(seed)
            except UrlError as exc:
                raise ConfigError(f"Invalid seed: {exc}") from exc

    def as_dict(self) -> dict[str, Any]:
        """The effective settings in config.yaml's layout."""
        return {
            "seeds": list(self.seeds),
            "allowed_domains": list(self.allowed_domains),
            "max_depth": self.max_depth,
            "max_pages": self.max_pages,
            "render": self.render,
            "concurrency": {"global": self.concurrency.global_limit, "per_domain": self.concurrency.per_domain},
            "politeness": asdict(self.politeness),
            "fetch": asdict(self.fetch),
            "playwright": asdict(self.playwright),
            "scraper": {"min_text_length": self.min_text_length},
            "extract": [rule_to_dict(rule) for rule in self.extract],
            "indexing": {"embedding_batch_size": self.embedding_batch_size},
            "embedding_model": self.embedding_model,
            "search": {"min_similarity": self.min_similarity},
        }


@dataclass(frozen=True)
class Project:
    """Where one crawl collection keeps its configuration and data."""

    root: Path
    config_path: Path

    @classmethod
    def locate(cls, root: str | Path | None = None, config: str | Path | None = None) -> Project:
        if root is None:
            root = Path(config).resolve().parent if config else Path.cwd()
        root = Path(root).resolve()
        return cls(root, Path(config).resolve() if config else root / "config.yaml")

    @property
    def db_path(self) -> Path:
        return self.root / "data" / "db.sqlite"

    @property
    def raw_dir(self) -> Path:
        return self.root / "data" / "raw"

    @property
    def chroma_path(self) -> Path:
        return self.root / "chroma_db"


def field_spec(name: str, value: Any) -> FieldSpec:
    if isinstance(value, str):
        value = {"selector": value}
    if not isinstance(value, dict) or not isinstance(value.get("selector"), str):
        raise ConfigError(f"Field '{name}' needs a CSS selector.")
    try:
        soupsieve.compile(value["selector"])
    except Exception as exc:
        raise ConfigError(f"Field '{name}' has an invalid CSS selector: {value['selector']!r}") from exc
    return FieldSpec(str(name), value["selector"], value.get("attr"), bool(value.get("all", False)))


def rule_to_dict(rule: ExtractRule) -> dict[str, Any]:
    fields = {}
    for spec in rule.fields:
        entry: dict[str, Any] = {"selector": spec.selector}
        if spec.attr:
            entry["attr"] = spec.attr
        if spec.all:
            entry["all"] = True
        fields[spec.name] = entry
    return {"match": rule.match, "fields": fields}


def parse_rules(raw: Any) -> tuple[ExtractRule, ...]:
    if raw in (None, []):
        return ()
    if not isinstance(raw, list):
        raise ConfigError("'extract' must be a list of rules.")
    rules = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("fields"), dict):
            raise ConfigError("Each 'extract' rule needs 'match' and 'fields'.")
        specs = tuple(field_spec(name, value) for name, value in item["fields"].items())
        rules.append(ExtractRule(str(item.get("match", "*")), specs))
    return tuple(rules)


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}' must be a mapping.")
    return value


def _typed(data: dict[str, Any], key: str, default: Any, label: str) -> Any:
    value = data.get(key, default)
    kind = type(default)
    if kind is float and isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    if type(value) is not kind:
        expected = {int: "an integer", float: "a number", str: "text"}[kind]
        raise ConfigError(f"'{label}' must be {expected}.")
    return value


def _strings(data: dict[str, Any], key: str) -> list[str]:
    value = data.get(key) or []
    if not isinstance(value, list) or not all(isinstance(i, str) and i.strip() for i in value):
        raise ConfigError(f"'{key}' must be a list of strings.")
    return [item.strip() for item in value]


def _build(cls: type, data: dict[str, Any], section: str) -> Any:
    defaults = cls()
    return cls(**{
        name: _typed(data, name, default, f"{section}.{name}")
        for name, default in asdict(defaults).items()
    })


def load_config(path: str | Path) -> AppConfig:
    """Load config.yaml. Every setting is optional, and so is the file."""
    path = Path(path)
    if not path.exists():
        return AppConfig()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping.")

    defaults = AppConfig()
    concurrency = _section(data, "concurrency")
    fetch_data = dict(_section(data, "fetch"))
    # 1.0 kept the retry limit in its own section.
    if "max_retries" in _section(data, "retries"):
        fetch_data.setdefault("max_retries", data["retries"]["max_retries"])
    return AppConfig(
        seeds=_strings(data, "seeds"),
        allowed_domains=_strings(data, "allowed_domains"),
        max_depth=_typed(data, "max_depth", defaults.max_depth, "max_depth"),
        max_pages=_typed(data, "max_pages", defaults.max_pages, "max_pages"),
        render=_typed(data, "render", defaults.render, "render"),
        concurrency=Concurrency(
            _typed(concurrency, "global", 5, "concurrency.global"),
            _typed(concurrency, "per_domain", 2, "concurrency.per_domain"),
        ),
        politeness=_build(Politeness, _section(data, "politeness"), "politeness"),
        fetch=_build(Fetch, fetch_data, "fetch"),
        playwright=_build(Browser, _section(data, "playwright"), "playwright"),
        min_text_length=_typed(_section(data, "scraper"), "min_text_length", defaults.min_text_length, "scraper.min_text_length"),
        extract=parse_rules(data.get("extract")),
        embedding_model=_typed(data, "embedding_model", defaults.embedding_model, "embedding_model"),
        embedding_batch_size=_typed(_section(data, "indexing"), "embedding_batch_size", 32, "indexing.embedding_batch_size"),
        min_similarity=_typed(_section(data, "search"), "min_similarity", defaults.min_similarity, "search.min_similarity"),
    )


def with_overrides(
    config: AppConfig,
    *,
    seeds: list[str] | None = None,
    allowed_domains: list[str] | None = None,
    **values: Any,
) -> AppConfig:
    """Apply command-line settings. New seeds bring their own domains."""
    changes = {key: value for key, value in values.items() if value is not None}
    if seeds:
        changes["seeds"] = list(seeds)
        changes["allowed_domains"] = list(dict.fromkeys(domain_of(seed) for seed in seeds))
    if allowed_domains:
        changes["allowed_domains"] = list(allowed_domains)
    return replace(config, **changes)


TEMPLATE = """\
# WebSCI settings. Every line is optional.

# Used by `websci crawl` when no URL is given.
seeds: []
# Hosts the crawler may visit. URLs given on the command line add their own.
# The REST API only crawls hosts listed here.
allowed_domains: []

max_depth: 3
max_pages: 500

# auto: plain HTTP, with a browser only for pages that need JavaScript.
render: auto

concurrency:
  global: 5
  per_domain: 2

politeness:
  min_delay_seconds: 1.5
  user_agent: "WebSCI/2.0 (+https://github.com/st4ckrift/WebSCI)"

fetch:
  timeout_seconds: 20.0
  robots_timeout_seconds: 10.0
  jitter_seconds: 0.5
  max_retries: 2
  max_bytes: 5000000

playwright:
  wait_until: domcontentloaded
  navigation_timeout_ms: 30000
  stabilization_delay_ms: 1000

scraper:
  min_text_length: 200

# Pull named values out of matching pages with CSS selectors.
extract: []
#  - match: "https://example.com/products/*"
#    fields:
#      price: ".price"
#      image: {selector: "img.main", attr: src}
#      tags: {selector: ".tag", all: true}

embedding_model: all-MiniLM-L6-v2

indexing:
  embedding_batch_size: 32

search:
  min_similarity: 0.2
"""
