from __future__ import annotations

import sys
from pathlib import Path

from src.crawler import HttpxFetcher, crawl_pending_urls
from src.config import load_config
from src.frontier import Frontier
from src.logging_utils import configure_logging, get_logger

logger = get_logger(__name__)


def main() -> int:
    configure_logging()
    args = sys.argv[1:]
    if args and args not in (["config"], ["frontier-demo"], ["crawl"]):
        print("Usage: python main.py [config|frontier-demo|crawl]")
        return 1

    config_path = Path(__file__).resolve().parent / "config.yaml"
    config = load_config(config_path)

    if args == ["frontier-demo"]:
        run_frontier_demo(config, config_path.parent)
        return 0

    if args == ["crawl"]:
        run_crawl(config, config_path.parent)
        return 0

    print(config)
    return 0


def run_crawl(config, project_root: Path) -> None:
    frontier = Frontier(config, project_root / "data" / "db.sqlite")
    fetcher = HttpxFetcher(user_agent=config.politeness.user_agent)
    raw_dir = project_root / "data" / "raw"

    logger.info("Loaded seeds:")
    for seed in config.seeds:
        logger.info("%s", seed)
        frontier.add(seed, depth=0)
    crawl_pending_urls(frontier, fetcher, raw_dir)


def run_frontier_demo(config, project_root: Path) -> None:
    frontier = Frontier(config, project_root / "data" / "db.sqlite")
    frontier.reset()

    print("Demo database reset:")
    print(project_root / "data" / "db.sqlite")
    print()

    samples = [
        {"url": "https://docs.python.org/3/tutorial/?b=2&a=1#intro", "depth": 1, "base_url": None},
        {"url": "https://docs.python.org/3/tutorial/?a=1&b=2", "depth": 1, "base_url": None},
        {"url": "/3/library/", "depth": 1, "base_url": "https://docs.python.org"},
        {"url": "https://fastapi.tiangolo.com/", "depth": 0, "base_url": None},
        {"url": "https://fastapi.tiangolo.com/tutorial/", "depth": 2, "base_url": None},
        {"url": "https://google.com/", "depth": 1, "base_url": None},
        {"url": "https://docs.python.org/3/reference/", "depth": 5, "base_url": None},
    ]

    print("Add results:")
    accepted_urls: list[str] = []
    for sample in samples:
        result = frontier.add(sample["url"], sample["depth"], base_url=sample["base_url"])
        print(result.message)
        if result.outcome == "inserted" and result.normalized_url is not None:
            accepted_urls.append(result.normalized_url)
    print()

    print("Accepted normalized URLs:")
    for url in accepted_urls:
        print(url)
    print()

    print("Frontier table after add:")
    print_frontier_table(frontier.list_entries())
    print()

    print("get_next_batch(3):")
    batch = frontier.get_next_batch(3)
    print_frontier_table(batch)
    print()

    print("Frontier table after get_next_batch(3):")
    print_frontier_table(frontier.list_entries())
    print()

    if len(batch) < 3:
        raise RuntimeError("Demo expected at least 3 queued URLs.")

    print(f"mark_done('{batch[0].url}', 'done'):")
    frontier.mark_done(batch[0].url, "done")
    print_frontier_table(frontier.list_entries())
    print()

    print(f"mark_done('{batch[1].url}', 'failed'):")
    frontier.mark_done(batch[1].url, "failed")
    print_frontier_table(frontier.list_entries())
    print()

    print(f"mark_done('{batch[2].url}', 'failed'):")
    frontier.mark_done(batch[2].url, "failed")
    print_frontier_table(frontier.list_entries())
    print()

    print(f"mark_done('{batch[2].url}', 'failed') again:")
    frontier.mark_done(batch[2].url, "failed")
    print_frontier_table(frontier.list_entries())
    print()

    print(f"mark_done('{batch[2].url}', 'failed') final:")
    frontier.mark_done(batch[2].url, "failed")
    print_frontier_table(frontier.list_entries())


def print_frontier_table(entries) -> None:
    if not entries:
        print("(no rows)")
        return

    headers = [
        "url",
        "domain",
        "depth",
        "status",
        "discovered_at",
        "last_crawled_at",
        "retry_count",
    ]
    rows = [
        [
            entry.url,
            entry.domain,
            str(entry.depth),
            entry.status,
            entry.discovered_at,
            entry.last_crawled_at or "NULL",
            str(entry.retry_count),
        ]
        for entry in entries
    ]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    def format_row(values: list[str]) -> str:
        return " | ".join(value.ljust(widths[index]) for index, value in enumerate(values))

    print(format_row(headers))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(format_row(row))


if __name__ == "__main__":
    raise SystemExit(main())
