"""Writing stored pages out as JSONL, CSV or Markdown."""

from __future__ import annotations

import csv
import json
from typing import Any, TextIO

from websci.storage import PageRecord

FORMATS = ("jsonl", "csv", "md")
BASE_COLUMNS = ("url", "title", "author", "published", "fetched_at", "text")
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def page_dict(page: PageRecord) -> dict[str, Any]:
    data = {name: getattr(page, name) for name in BASE_COLUMNS}
    data["fields"] = page.fields
    return data


def write(pages: list[PageRecord], kind: str, out: TextIO) -> None:
    if kind == "jsonl":
        for page in pages:
            out.write(json.dumps(page_dict(page), ensure_ascii=False) + "\n")
    elif kind == "csv":
        _write_csv(pages, out)
    elif kind == "md":
        for page in pages:
            out.write(f"# {page.title or page.url}\n\n<{page.url}>\n\n")
            for name, value in page.fields.items():
                out.write(f"- **{name}:** {_flat(value)}\n")
            out.write(f"\n{page.text}\n\n---\n\n")
    else:
        raise ValueError(f"Unknown export format: {kind}")


def _write_csv(pages: list[PageRecord], out: TextIO) -> None:
    names = list(dict.fromkeys(name for page in pages for name in page.fields))
    headers = [f"field_{name}" if name in BASE_COLUMNS else name for name in names]
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow([*BASE_COLUMNS, *headers])
    for page in pages:
        row = [getattr(page, name) for name in BASE_COLUMNS]
        row += [_flat(page.fields.get(name)) for name in names]
        writer.writerow([_safe_cell(value) for value in row])


def _flat(value: Any) -> str:
    if isinstance(value, list):
        return "; ".join(value)
    return "" if value is None else str(value)


def _safe_cell(value: Any) -> str:
    # Spreadsheets run cells that start like a formula, and this text is from the web.
    text = _flat(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text
