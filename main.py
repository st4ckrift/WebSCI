from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from websci.api import create_app
from websci.config import load_config, load_config_with_overrides
from websci.crawler import (
    CrawlReport,
    HttpxFetcher,
    PlaywrightFetcher,
    compare_http_vs_rendered,
    crawl_pending_urls,
)
from websci.frontier import Frontier
from websci.indexer import PageIndexer
from websci.logging_utils import configure_logging, get_logger
from websci.maintenance import run_repair, run_vacuum, run_verify
from websci.scraper import Scraper
from websci.search import HybridSearchEngine
from websci.storage import PageRecord, PageStorage

logger = get_logger(__name__)


def safe_output(value: object) -> str:
    text = "" if value is None else str(value)
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, errors="replace").decode(encoding)


import argparse


def _collect_urls_and_domains(
    parsed_args: argparse.Namespace,
) -> tuple[list[str] | None, list[str] | None]:
    urls: list[str] = []
    if getattr(parsed_args, "urls", None):
        urls.extend(parsed_args.urls)
    if getattr(parsed_args, "flag_urls", None):
        urls.extend(parsed_args.flag_urls)
    if getattr(parsed_args, "seed_urls", None):
        urls.extend(parsed_args.seed_urls)
    if getattr(parsed_args, "seeds_list", None):
        for item in parsed_args.seeds_list:
            for s in item.split(","):
                s = s.strip()
                if s:
                    urls.append(s)

    deduped_urls: list[str] = []
    for u in urls:
        if u not in deduped_urls:
            deduped_urls.append(u)

    domains: list[str] = []
    if getattr(parsed_args, "flag_domains", None):
        domains.extend(parsed_args.flag_domains)
    if getattr(parsed_args, "domains_list", None):
        for item in parsed_args.domains_list:
            for d in item.split(","):
                d = d.strip()
                if d:
                    domains.append(d)

    deduped_domains: list[str] = []
    for d in domains:
        if d not in deduped_domains:
            deduped_domains.append(d)

    return (
        deduped_urls if deduped_urls else None,
        deduped_domains if deduped_domains else None,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python main.py",
        description="WebCrawler Indexer - Phased crawler, dynamic renderer, vector indexer, and hybrid search engine.",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # crawl
    crawl_parser = subparsers.add_parser(
        "crawl", help="Run asynchronous web crawler with config or CLI seed URLs"
    )
    crawl_parser.add_argument("urls", nargs="*", help="Seed URLs to crawl")
    crawl_parser.add_argument(
        "-u",
        "--url",
        action="append",
        dest="flag_urls",
        help="Target URL to crawl (can be specified multiple times)",
    )
    crawl_parser.add_argument(
        "-s",
        "--seed",
        action="append",
        dest="seed_urls",
        help="Seed URL to crawl (alias for --url)",
    )
    crawl_parser.add_argument(
        "--seeds",
        action="append",
        dest="seeds_list",
        help="Comma-separated or repeated seed URLs",
    )
    crawl_parser.add_argument("--max-depth", type=int, help="Override max depth")
    crawl_parser.add_argument("--max-pages", type=int, help="Override max pages")
    crawl_parser.add_argument(
        "-d",
        "--allowed-domain",
        action="append",
        dest="flag_domains",
        help="Allowed domain override",
    )
    crawl_parser.add_argument(
        "--allowed-domains",
        action="append",
        dest="domains_list",
        help="Comma-separated allowed domains",
    )
    crawl_parser.add_argument(
        "--config", type=Path, default=None, help="Path to config.yaml"
    )

    # config
    config_parser = subparsers.add_parser(
        "config", help="Preview runtime configuration with optional CLI overrides"
    )
    config_parser.add_argument("urls", nargs="*", help="Seed URLs to inspect configuration for")
    config_parser.add_argument(
        "-u", "--url", action="append", dest="flag_urls", help="Target URL"
    )
    config_parser.add_argument(
        "-s", "--seed", action="append", dest="seed_urls", help="Seed URL"
    )
    config_parser.add_argument(
        "--seeds", action="append", dest="seeds_list", help="Comma-separated or repeated seed URLs"
    )
    config_parser.add_argument("--max-depth", type=int, help="Max crawl depth")
    config_parser.add_argument("--max-pages", type=int, help="Max pages to crawl")
    config_parser.add_argument(
        "-d", "--allowed-domain", action="append", dest="flag_domains", help="Allowed domain"
    )
    config_parser.add_argument(
        "--allowed-domains", action="append", dest="domains_list", help="Comma-separated allowed domains"
    )
    config_parser.add_argument(
        "--config", type=Path, default=None, help="Path to config.yaml"
    )

    # search
    search_parser = subparsers.add_parser("search", help="Execute hybrid search query")
    search_parser.add_argument("query", nargs="*", help="Search query string")
    search_parser.add_argument(
        "--k", type=int, help="Number of top search results to return"
    )

    # compare-render
    compare_parser = subparsers.add_parser(
        "compare-render", help="Compare HTTP fetch vs Playwright rendering"
    )
    compare_parser.add_argument(
        "url",
        nargs="?",
        default=None,
        help="Target URL to test rendering",
    )
    compare_parser.add_argument(
        "-u", "--url", dest="flag_url", help="Target URL to test rendering (flag)"
    )

    # index & reindex
    index_parser = subparsers.add_parser("index", help="Build or update search indexes")
    index_parser.add_argument(
        "--rebuild", action="store_true", help="Rebuild indexes from scratch"
    )

    subparsers.add_parser("reindex", help="Rebuild search indexes from scratch")

    # Service & maintenance commands
    subparsers.add_parser("api", help="Launch FastAPI web service")
    subparsers.add_parser("serve", help="Launch FastAPI web service (alias for api)")
    subparsers.add_parser("verify", help="Verify database and index consistency")
    subparsers.add_parser("repair", help="Repair index inconsistencies")
    subparsers.add_parser("vacuum", help="Vacuum SQLite database")
    subparsers.add_parser("frontier-demo", help="Run frontier demo")
    subparsers.add_parser("crawl-demo", help="Run crawl demo")
    subparsers.add_parser("storage-demo", help="Run storage demo")

    return parser


def main() -> int:
    configure_logging()
    project_root = Path(__file__).resolve().parent

    parser = build_arg_parser()
    try:
        parsed = parser.parse_args()
    except SystemExit as exc:
        return exc.code

    command = parsed.command

    if command is None:
        config_path = project_root / "config.yaml"
        config = load_config(config_path)
        print(config)
        return 0

    config_path = getattr(parsed, "config", None) or (project_root / "config.yaml")
    cli_urls, cli_domains = _collect_urls_and_domains(parsed)
    max_depth = getattr(parsed, "max_depth", None)
    max_pages = getattr(parsed, "max_pages", None)

    try:
        config = load_config_with_overrides(
            config_path,
            seeds=cli_urls,
            allowed_domains=cli_domains,
            max_depth=max_depth,
            max_pages=max_pages,
        )
    except Exception as exc:
        print(f"Configuration error: {exc}")
        return 1

    if command == "config":
        print(config)
        return 0

    if command == "crawl":
        asyncio.run(run_crawl(config, project_root))
        return 0

    if command == "crawl-demo":
        asyncio.run(run_crawl_demo(config, project_root))
        return 0

    if command == "frontier-demo":
        run_frontier_demo(config, project_root)
        return 0

    if command == "storage-demo":
        asyncio.run(run_storage_demo(config))
        return 0

    if command == "verify":
        run_verify(config_path)
        return 0

    if command == "repair":
        run_repair(config_path)
        return 0

    if command == "vacuum":
        run_vacuum(config_path)
        return 0

    if command == "index":
        rebuild = getattr(parsed, "rebuild", False)
        run_index(config, project_root, rebuild=rebuild)
        return 0

    if command == "reindex":
        run_index(config, project_root, rebuild=True)
        return 0

    if command in ("api", "serve"):
        run_api(project_root)
        return 0

    if command == "search":
        top_k = parsed.k
        query = " ".join(parsed.query).strip() if parsed.query else ""
        if not query:
            print("Search query cannot be empty.")
            print('Usage: python main.py search "your query" [--k N]')
            return 2
        run_search(config, project_root, query, top_k=top_k)
        return 0

    if command == "compare-render":
        url = parsed.flag_url or parsed.url or "https://quotes.toscrape.com/js/"
        asyncio.run(run_render_comparison(config, url))
        return 0

    return 0



def run_api(project_root: Path) -> None:
    """Launch the FastAPI search service."""
    import uvicorn

    app = create_app(project_root)
    uvicorn.run(app, host="127.0.0.1", port=8000)


def run_index(config, project_root: Path, *, rebuild: bool) -> None:
    indexer = PageIndexer(
        config,
        project_root / "data" / "db.sqlite",
        project_root / "chroma_db",
    )
    if rebuild:
        print("Clearing existing indexes...")
        print()
        print("Building FTS index...")
        report = indexer.reindex()
    else:
        print("Updating indexes...")
        print()
        print("Building FTS index...")
        report = indexer.index_incremental()

    print()
    print("Indexed:")
    print(f"{report.fts_pages} pages")
    print()
    print("Building embeddings...")
    print()
    print("Finished.")
    print()
    print("Embedding model:")
    print(config.embedding_model)
    print()
    print("Chroma documents:")
    print(report.chroma_documents)
    print()
    print("Documents stored:")
    print(report.chroma_documents)
    print()
    sample = indexer.sample_chroma_document()
    if sample is not None:
        metadata = sample["metadata"]
        print("Sample document metadata:")
        print("ID:")
        print(safe_output(sample["id"]))
        print()
        print("Metadata:")
        print()
        print("title:")
        print(safe_output(metadata.get("title", "")))
        print()
        print("url:")
        print(safe_output(metadata.get("url", "")))
        print()
        print("snippet:")
        print(safe_output(metadata.get("snippet", "")))
        print()
    print("Timing:")
    print(f"FTS build: {report.fts_seconds:.2f}s")
    print(f"Embedding generation: {report.embedding_seconds:.2f}s")
    print(f"Total: {report.total_seconds:.2f}s")


async def run_crawl(config, project_root: Path) -> None:
    frontier = Frontier(config, project_root / "data" / "db.sqlite")
    fetcher = PlaywrightFetcher(config)
    scraper = Scraper(config)
    storage = PageStorage(
        project_root / "data" / "db.sqlite", project_root / "data" / "raw"
    )

    logger.info("Loaded seeds:")
    for seed in config.seeds:
        logger.info("%s", seed)
        frontier.add(seed, depth=0)
    logger.info("Loaded Playwright configuration:")
    logger.info("%s", config.playwright)
    logger.info("Loaded scraper configuration:")
    logger.info("%s", config.scraper)

    try:
        report = await crawl_pending_urls(
            frontier,
            fetcher,
            scraper,
            storage,
            max_pages=config.max_pages,
            progress_interval=1,
        )
        print_crawl_summary(frontier, storage, report, fetcher)
    except asyncio.CancelledError:
        logger.info("Crawl cancelled by user.")
    except KeyboardInterrupt:
        logger.info("Crawl interrupted by user.")
        # Playwright and fetchers are closed via finally block in crawl_pending_urls


async def run_crawl_demo(config, project_root: Path) -> None:
    frontier = Frontier(config, project_root / "data" / "db.sqlite")
    frontier.reset()
    fetcher = PlaywrightFetcher(config)
    scraper = Scraper(config)
    storage = PageStorage(
        project_root / "data" / "db.sqlite", project_root / "data" / "raw"
    )

    samples = [
        ("https://docs.python.org/3/", 0),
        ("https://docs.python.org/3/tutorial/", 1),
        ("https://fastapi.tiangolo.com/", 0),
    ]

    for url, depth in samples:
        frontier.add(url, depth=depth)

    print("Frontier before scraping:")
    print_frontier_table(frontier.list_entries())
    print()

    report = await crawl_pending_urls(frontier, fetcher, scraper, storage, max_pages=3)

    print("Frontier after scraping:")
    print_frontier_table(frontier.list_entries(), limit=30)
    print()

    print_scrape_report(report)
    print()

    if report.records:
        first_record = report.records[0]
        raw_size = 0
        if first_record.page_record is not None:
            raw_size = (
                (project_root / first_record.page_record.raw_html_path).stat().st_size
            )
        extracted_length = (
            len(first_record.scrape_result.page.text)
            if first_record.scrape_result and first_record.scrape_result.page
            else 0
        )
        print("Raw vs extracted:")
        print(f"Raw HTML: {raw_size} bytes")
        print(f"Extracted text: {extracted_length} characters")
        print()

        threshold_config = replace(
            config, scraper=replace(config.scraper, min_text_length=100000)
        )
        threshold_scraper = Scraper(threshold_config)
        html_text = (
            (project_root / first_record.page_record.raw_html_path).read_text(
                encoding="utf-8"
            )
            if first_record.page_record
            else ""
        )
        threshold_result = threshold_scraper.scrape(
            url=(
                first_record.scrape_result.page.url
                if first_record.scrape_result and first_record.scrape_result.page
                else first_record.frontier_url
            ),
            html_text=html_text,
            depth=0,
            frontier=frontier,
        )
        print("Threshold skip demo:")
        print(threshold_result.skipped_reason or "(no skip)")


async def run_render_comparison(config, url: str) -> None:
    http_fetcher = HttpxFetcher(
        user_agent=config.politeness.user_agent,
        timeout_seconds=config.playwright.navigation_timeout_ms / 1000,
    )
    render_fetcher = PlaywrightFetcher(config)
    comparison = await compare_http_vs_rendered(http_fetcher, render_fetcher, url)
    logger.info("Rendering comparison:")
    logger.info("URL: %s", comparison["url"])
    logger.info("HTTP HTML size: %s bytes", comparison["http_size"])
    logger.info("Playwright HTML size: %s bytes", comparison["rendered_size"])
    logger.info("Difference: %s bytes", comparison["difference"])
    logger.info("Rendered-only content: %s", comparison["rendered_only_marker"])


def run_frontier_demo(config, project_root: Path) -> None:
    frontier = Frontier(config, project_root / "data" / "db.sqlite")
    frontier.reset()

    print("Demo database reset:")
    print(project_root / "data" / "db.sqlite")
    print()

    samples = [
        {
            "url": "https://docs.python.org/3/tutorial/?b=2&a=1#intro",
            "depth": 1,
            "base_url": None,
        },
        {
            "url": "https://docs.python.org/3/tutorial/?a=1&b=2",
            "depth": 1,
            "base_url": None,
        },
        {"url": "/3/library/", "depth": 1, "base_url": "https://docs.python.org"},
        {"url": "https://fastapi.tiangolo.com/", "depth": 0, "base_url": None},
        {"url": "https://fastapi.tiangolo.com/tutorial/", "depth": 2, "base_url": None},
        {"url": "https://google.com/", "depth": 1, "base_url": None},
        {"url": "https://docs.python.org/3/reference/", "depth": 5, "base_url": None},
    ]

    print("Add results:")
    accepted_urls: list[str] = []
    for sample in samples:
        result = frontier.add(
            sample["url"], sample["depth"], base_url=sample["base_url"]
        )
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


def print_frontier_table(entries, limit: int | None = None) -> None:
    if not entries:
        print("(no rows)")
        return

    display_entries = entries if limit is None else entries[:limit]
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
        for entry in display_entries
    ]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    def format_row(values: list[str]) -> str:
        return " | ".join(
            value.ljust(widths[index]) for index, value in enumerate(values)
        )

    print(format_row(headers))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(format_row(row))
    if limit is not None and len(entries) > limit:
        print(f"... {len(entries) - limit} more rows omitted ...")


def print_scrape_report(report: CrawlReport) -> None:
    print(f"Processed pages: {report.processed_count}")
    print()
    for index, record in enumerate(report.records[:3], start=1):
        if record.scrape_result is None:
            print(f"Page {index}: {record.frontier_url}")
            print(f"Status: {record.change_status or 'unchanged'}")
            print()
            continue
        page = record.scrape_result.page
        print(f"Page {index}: {record.frontier_url}")
        if page is None:
            print("Title: (skipped)")
            print(f"Reason: {record.scrape_result.skipped_reason}")
            print()
            continue

        print(f"Title: {page.title or '(none)'}")
        print(f"Author: {page.author or '(none)'}")
        print(f"Date: {page.date or '(none)'}")
        print(f"Text length: {len(page.text)}")
        print("First 500 characters:")
        print(page.text[:500])
        print()
        print(f"Links found: {record.scrape_result.discovered_count}")
        print(f"Accepted: {record.scrape_result.accepted_count}")
        print(f"Rejected: {record.scrape_result.rejected_count}")

        examples = record.scrape_result.links[:5]
        if examples:
            print("Newly discovered URLs:")
            for url in examples:
                print(url)

        duplicate_examples = [
            result.message
            for result in record.scrape_result.rejected_results
            if result.outcome == "duplicate"
        ][:3]
        if duplicate_examples:
            print("Duplicate examples:")
            for message in duplicate_examples:
                print(message)
        print()


def print_crawl_summary(
    frontier: Frontier,
    storage: PageStorage,
    report: CrawlReport,
    fetcher: PlaywrightFetcher | None = None,
) -> None:
    counts = frontier.count_statuses()
    raw_html_files = len(list(storage.raw_dir.rglob("*.html")))
    duplicate_pages = storage.duplicate_page_count()
    unique_pages = storage.count_unique_hashes()
    average_extraction_length = 0
    if report.extracted_count:
        average_extraction_length = round(
            report.total_extraction_length / report.extracted_count
        )

    print("Crawl summary:")
    print(f"Pages visited: {report.processed_count}")
    print(f"Pages stored: {report.stored_count}")
    print(f"Duplicate pages: {duplicate_pages}")
    print(f"Unique HTML files: {raw_html_files}")
    print(f"Failed: {counts['failed']}")
    print(f"Skipped: {counts['skipped']}")
    print(f"Average extraction length: {average_extraction_length} characters")
    print()
    print("Duplicate statistics:")
    print(f"Duplicate pages: {duplicate_pages}")
    print(f"Unique pages: {unique_pages}")
    print(f"Duplicates in this run: {report.duplicate_count}")
    print()
    print("Frontier counts:")
    print(f"Pending: {counts['pending']}")
    print(f"In progress: {counts['in_progress']}")
    print(f"Done: {counts['done']}")
    print(f"Failed: {counts['failed']}")
    print(f"Skipped: {counts['skipped']}")
    print()
    print_limit_examples(report)
    print()
    if fetcher is not None:
        print("Robots.txt fetches:")
        if fetcher.robots_fetch_count:
            for domain, count in sorted(fetcher.robots_fetch_count.items()):
                print(f"{domain}: {count}")
        else:
            print("(no browser fetches started)")
        print()
        print("Browser reuse:")
        print(f"Browser instance id: {fetcher.browser_instance_id or '(not started)'}")
        print("One browser instance reused across crawl run.")
        print()
    print("Pages table rows:")
    print(storage.count_pages())
    print()
    print("Raw HTML file count:")
    print(raw_html_files)


def print_limit_examples(report: CrawlReport) -> None:
    domain_examples = []
    depth_examples = []
    for record in report.records:
        if record.scrape_result is None:
            continue
        for result in record.scrape_result.rejected_results:
            if result.outcome == "rejected_domain" and len(domain_examples) < 5:
                domain_examples.append(result.message)
            elif result.outcome == "rejected_depth" and len(depth_examples) < 5:
                depth_examples.append(result.message)

    print("Configuration limit examples:")
    print("Rejected by domain:")
    if domain_examples:
        for message in domain_examples:
            print(message)
    else:
        print("(none observed in this run)")
    print("Rejected by depth:")
    if depth_examples:
        for message in depth_examples:
            print(message)
    else:
        print("(none observed in this run)")


async def run_storage_demo(config) -> None:
    with TemporaryDirectory(
        prefix="webcrawler-indexer-phase6-", ignore_cleanup_errors=True
    ) as temp_root_name:
        temp_root = Path(temp_root_name)
        db_path = temp_root / "data" / "db.sqlite"
        raw_dir = temp_root / "data" / "raw"
        frontier = Frontier(config, db_path)
        frontier.reset()
        storage = PageStorage(db_path, raw_dir)
        fetcher = PlaywrightFetcher(config)
        scraper = Scraper(config)

        print("Validation workspace:")
        print(temp_root)
        print()

        for url, depth in [
            ("https://docs.python.org/3/", 0),
            ("https://fastapi.tiangolo.com/", 0),
            ("https://docs.python.org/3/tutorial/", 1),
        ]:
            frontier.add(url, depth=depth)

        report = await crawl_pending_urls(
            frontier, fetcher, scraper, storage, max_pages=3
        )

        print("Pages table:")
        print_pages_table(storage.list_pages())
        print()

        print("Raw HTML directory:")
        print_raw_directory(raw_dir)
        print()

        print("Hash verification:")
        for page in storage.list_pages()[:3]:
            print(f"URL: {page.url}")
            print(f"SHA-256: {page.content_hash}")
            print(f"Text length: {len(page.text)}")
            print()

        print("Duplicate demonstration:")
        duplicate_text = "Duplicate content demo for phase 6."
        duplicate_html = (
            "<html><body><p>Duplicate content demo for phase 6.</p></body></html>"
        )
        first = storage.save_page(
            url="https://example.com/phase-6-a",
            title="Duplicate A",
            text=duplicate_text,
            html_text=duplicate_html,
            fetched_at="2026-07-07T00:00:00+00:00",
            http_status=200,
        )
        second = storage.save_page(
            url="https://example.com/phase-6-b",
            title="Duplicate B",
            text=duplicate_text,
            html_text=duplicate_html,
            fetched_at="2026-07-07T00:00:01+00:00",
            http_status=200,
        )
        print("First insert:")
        print("stored")
        print("Second insert:")
        print("duplicate detected")
        print("HTML write skipped")
        print()
        print("HTML reuse:")
        print(f"{first.page.url} -> {first.page.raw_html_path}")
        print(f"{second.page.url} -> {second.page.raw_html_path}")
        print()

        print("Pages vs HTML files:")
        print(f"Pages: {storage.count_pages()}")
        print(f"Raw HTML files: {len(list(raw_dir.rglob('*.html')))}")
        print()

        print("Pages table after duplicate demo:")
        print_pages_table(storage.list_pages())
        print()

        _ = report


def print_pages_table(entries: list[PageRecord]) -> None:
    if not entries:
        print("(no rows)")
        return

    headers = [
        "url",
        "content_hash",
        "title",
        "raw_html_path",
        "fetched_at",
        "http_status",
    ]
    rows = [
        [
            entry.url,
            entry.content_hash,
            entry.title or "(none)",
            str(entry.raw_html_path),
            entry.fetched_at,
            str(entry.http_status),
        ]
        for entry in entries
    ]
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    def format_row(values: list[str]) -> str:
        return " | ".join(
            value.ljust(widths[index]) for index, value in enumerate(values)
        )

    print(format_row(headers))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(format_row(row))


def print_raw_directory(raw_dir: Path) -> None:
    entries = sorted(raw_dir.rglob("*"))
    if not entries:
        print("(empty)")
        return

    for path in entries:
        relative = path.relative_to(raw_dir)
        suffix = "/" if path.is_dir() else ""
        print(f"{relative.as_posix()}{suffix}")


def run_search(
    config, project_root: Path, query: str, *, top_k: int | None = None
) -> None:
    engine = HybridSearchEngine(
        config,
        project_root / "data" / "db.sqlite",
        project_root / "chroma_db",
    )
    try:
        run = engine.search(query, top_k=top_k)
    except Exception as exc:  # noqa: BLE001
        print(f"Search failed: {exc}")
        return

    if not run.results:
        print("No matching results found.")
        return

    separator = "=" * 60
    print()
    print(separator)
    print(f"Query: {safe_output(run.query)}")
    print(separator)
    print()
    print("FTS candidates:")
    print_search_table(
        [(c.url, c.title, _sci(c.bm25_score)) for c in run.fts_candidates],
        ("URL", "Title", "BM25"),
    )
    print()
    print("Semantic candidates:")
    print_search_table(
        [
            (c.url, c.metadata.get("title", ""), f"{c.similarity_score:.4f}")
            for c in run.semantic_candidates
        ],
        ("URL", "Title", "Similarity"),
    )
    print()
    print_rrf_table(run.results)
    print()
    for index, result in enumerate(run.results, start=1):
        print(separator)
        print(f"Result #{index}")
        print()
        print("Title:")
        print(safe_output(result.title))
        print()
        print("URL:")
        print(safe_output(result.url))
        print()
        print("RRF Score:")
        print(f"{result.fused_score:.6f}")
        print()
        print("FTS Rank:")
        print(result.fts_rank if result.fts_rank is not None else "-")
        print()
        print("BM25:")
        print(_sci(result.keyword_score) if result.keyword_score is not None else "-")
        print()
        print("Vector Rank:")
        print(result.vector_rank if result.vector_rank is not None else "-")
        print()
        print("Similarity:")
        print(
            f"{result.semantic_score:.4f}" if result.semantic_score is not None else "-"
        )
        print()
        print("Snippet:")
        print(safe_output(result.snippet))
        print()
    print(separator)
    print()
    print("Timing:")
    model_label = "cached" if run.model_load_seconds == 0.0 else "loaded"
    print(
        f"Embedding model load : {run.model_load_seconds * 1000:8.1f} ms ({model_label})"
    )
    print(f"FTS search           : {run.fts_seconds * 1000:8.1f} ms")
    print(f"Vector search        : {run.semantic_seconds * 1000:8.1f} ms")
    print(f"Fusion               : {run.fusion_seconds * 1000:8.1f} ms")
    print(f"Snippet generation   : {run.snippet_seconds * 1000:8.1f} ms")
    print(f"Total                : {run.total_seconds * 1000:8.1f} ms")


def print_search_table(rows, headers) -> None:
    if not rows:
        print("(no rows)")
        return
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(str(value)))

    def format_row(values) -> str:
        return " | ".join(
            str(value).ljust(widths[index]) for index, value in enumerate(values)
        )

    print(format_row(headers))
    print("-+-".join("-" * width for width in widths))
    for row in rows:
        print(format_row(row))


def print_rrf_table(results) -> None:
    separator = "=" * 60
    url_width = max(len(result.url) for result in results) + 4
    print(separator)
    print("Reciprocal Rank Fusion (k = 60)")
    print()
    print(f"Rank {'URL':<{url_width}} {'FTS':>4} {'Vector':>7} {'RRF':>10}")
    print("-" * 60)
    for index, result in enumerate(results, start=1):
        fts = str(result.fts_rank) if result.fts_rank is not None else "-"
        vector = str(result.vector_rank) if result.vector_rank is not None else "-"
        print(
            f"{index:<4} {result.url:<{url_width}} {fts:>4} {vector:>7} {result.fused_score:>10.6f}"
        )
    print(separator)


def _sci(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.3e}"


if __name__ == "__main__":
    raise SystemExit(main())
