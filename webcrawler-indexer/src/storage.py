from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from src.frontier import normalize_url


@dataclass(frozen=True)
class RawPageRecord:
    canonical_url: str
    html_path: Path
    metadata_path: Path


def save_raw_page(
    *,
    canonical_url: str,
    original_url: str,
    final_url: str,
    status: int,
    content_type: str | None,
    encoding: str | None,
    headers: dict[str, str],
    html_text: str,
    raw_dir: str | Path,
) -> RawPageRecord:
    target_dir = Path(raw_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    filename = build_safe_filename(canonical_url)
    html_path = target_dir / f"{filename}.html"
    metadata_path = target_dir / f"{filename}.json"

    html_path.write_text(html_text, encoding="utf-8")
    metadata = {
        "canonical_url": canonical_url,
        "original_url": original_url,
        "final_url": final_url,
        "status": status,
        "content_type": content_type,
        "encoding": encoding,
        "headers": headers,
        "fetched_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
    }
    metadata_path.write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")

    return RawPageRecord(
        canonical_url=canonical_url,
        html_path=html_path,
        metadata_path=metadata_path,
    )


def build_safe_filename(url: str) -> str:
    canonical_url = normalize_url(url)
    split = urlsplit(canonical_url)
    parts = [split.hostname or "page"]

    path_parts = [segment for segment in split.path.split("/") if segment]
    parts.extend(path_parts)

    query_parts = []
    for key, value in parse_qsl(split.query, keep_blank_values=True):
        query_parts.append(key)
        if value:
            query_parts.append(value)
    parts.extend(query_parts)

    candidate = "_".join(parts)
    candidate = re.sub(r"[^A-Za-z0-9]+", "_", candidate).strip("_")
    return candidate or "page"
