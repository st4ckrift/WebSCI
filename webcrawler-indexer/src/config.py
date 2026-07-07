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
class AppConfig:
    seeds: list[str]
    allowed_domains: list[str]
    max_depth: int
    max_pages: int
    concurrency: ConcurrencyConfig
    politeness: PolitenessConfig
    retries: RetryConfig
    embedding_model: str


def _require_mapping(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"'{field_name}' must be a mapping.")
    return value


def _require_list_of_strings(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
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

    concurrency_data = _require_mapping(_require_key(data, "concurrency"), "concurrency")
    politeness_data = _require_mapping(_require_key(data, "politeness"), "politeness")
    retries_data = _require_mapping(_require_key(data, "retries"), "retries")

    return AppConfig(
        seeds=_require_list_of_strings(_require_key(data, "seeds"), "seeds"),
        allowed_domains=_require_list_of_strings(_require_key(data, "allowed_domains"), "allowed_domains"),
        max_depth=_require_int(_require_key(data, "max_depth"), "max_depth"),
        max_pages=_require_int(_require_key(data, "max_pages"), "max_pages"),
        concurrency=ConcurrencyConfig(
            global_limit=_require_int(_require_key(concurrency_data, "global", "concurrency"), "concurrency.global"),
            per_domain=_require_int(_require_key(concurrency_data, "per_domain", "concurrency"), "concurrency.per_domain"),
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
            max_retries=_require_int(_require_key(retries_data, "max_retries", "retries"), "retries.max_retries")
        ),
        embedding_model=_require_string(_require_key(data, "embedding_model"), "embedding_model"),
    )
