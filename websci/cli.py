"""The `websci` command."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import sys
from argparse import SUPPRESS
from pathlib import Path

import yaml

from websci import __version__, export, output
from websci.config import (
    RENDER_MODES,
    TEMPLATE,
    AppConfig,
    ConfigError,
    ExtractRule,
    Project,
    field_spec,
    load_config,
    with_overrides,
)
from websci.crawl_manager import CrawlManager, CrawlManagerError
from websci.extract import extract
from websci.fetchers import (
    BrowserFetcher,
    DomainLimiter,
    FetchFailure,
    Gatekeeper,
    HttpFetcher,
)
from websci.indexer import PageIndexer
from websci.logging_utils import configure_logging
from websci.output import console, errors, safe
from websci.search import HybridSearchEngine, SearchError
from websci.storage import PageStorage
from websci.urls import UrlError, domain_of, normalize_url, with_scheme

ALIASES = {"api": "serve", "reindex": "index", "verify": "doctor", "repair": "doctor", "compare-render": "inspect"}


class CliError(Exception):
    """A problem to report without a traceback."""


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False, argument_default=SUPPRESS)
    common.add_argument("--project", type=Path, help="directory holding config.yaml and data/ (default: current)")
    common.add_argument("--config", type=Path, help="path to config.yaml")
    common.add_argument("-v", "--verbose", action="count", help="show log messages (-vv for debug)")

    parser = argparse.ArgumentParser(
        prog="websci", parents=[common], description="Crawl websites and search them locally."
    )
    parser.add_argument("--version", action="version", version=f"websci {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")

    def add(name: str, help_text: str, aliases: tuple[str, ...] = ()) -> argparse.ArgumentParser:
        return commands.add_parser(name, help=help_text, description=help_text, parents=[common], aliases=list(aliases))

    add("init", "Write a commented config.yaml")

    crawl = add("crawl", "Crawl websites and index what is found")
    crawl.add_argument("urls", nargs="*", help="start URLs (default: seeds from config.yaml)")
    crawl.add_argument("-u", "--url", "-s", "--seed", action="append", dest="urls_flag", help=SUPPRESS)
    crawl.add_argument("--seeds", action="append", help=SUPPRESS)
    crawl.add_argument("--max-depth", type=int, help="link hops to follow from the start URLs")
    crawl.add_argument("--max-pages", type=int, help="pages to fetch before stopping")
    crawl.add_argument("-d", "--allowed-domain", "--allowed-domains", action="append", dest="domains",
                       help="host the crawler may visit (repeatable or comma-separated)")
    crawl.add_argument("--render", choices=RENDER_MODES, help="when to use a browser")
    crawl.add_argument("--delay", type=float, help="seconds between requests to one site")
    crawl.add_argument("--select", action="append", metavar="NAME=CSS[@ATTR]", help="extract a field (repeatable)")
    crawl.add_argument("--resume", nargs="?", const="", metavar="JOB", help="continue an unfinished crawl")
    crawl.add_argument("--no-index", action="store_true", help="store pages without embedding them")

    inspect = add("inspect", "Show what a crawl would get from one page", ("compare-render",))
    inspect.add_argument("url", nargs="?")
    inspect.add_argument("-u", "--url", dest="url_flag", help=SUPPRESS)
    inspect.add_argument("--select", action="append", metavar="NAME=CSS[@ATTR]", help="test a selector (repeatable)")

    search = add("search", "Search stored pages")
    search.add_argument("query", nargs="*")
    search.add_argument("-k", "--k", "--limit", type=int, default=10, help="results to show")
    search.add_argument("--json", action="store_true", help="print JSON")
    search.add_argument("--explain", action="store_true", help="show ranks, scores and timing")

    pages = add("pages", "List stored pages")
    pages.add_argument("--domain")

    show = add("show", "Show one stored page")
    show.add_argument("page", help="page ID from `websci pages`, or its URL")

    export_cmd = add("export", "Export stored pages")
    export_cmd.add_argument("--format", choices=export.FORMATS, help="default: from the file name, else jsonl")
    export_cmd.add_argument("-o", "--output", type=Path, help="write to this file instead of the terminal")
    export_cmd.add_argument("--domain")
    export_cmd.add_argument("--job", help="only pages from this crawl")

    jobs = add("jobs", "List past crawls")
    jobs.add_argument("job", nargs="?", help="show one crawl's skipped and failed URLs")

    index = add("index", "Embed new and changed pages", ("reindex",))
    index.add_argument("--rebuild", action="store_true", help="embed everything again")

    doctor = add("doctor", "Check the installation and indexes", ("verify", "repair"))
    doctor.add_argument("--fix", action="store_true", help="repair index problems")

    add("vacuum", "Compact the database")

    serve = add("serve", "Run the REST API", ("api",))
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    add("config", "Print the effective settings")
    return parser


def main(argv: list[str] | None = None, *, default_project: Path | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command is None:
        parser.print_help()
        return 0

    verbosity = getattr(args, "verbose", 0)
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    if not verbosity:
        os.environ.setdefault("HF_HUB_VERBOSITY", "error")
    configure_logging(verbosity)

    invoked = args.command
    args.command = ALIASES.get(invoked, invoked)
    if invoked == "reindex":
        args.rebuild = True
    if invoked == "repair":
        args.fix = True

    config_path = getattr(args, "config", None)
    root = getattr(args, "project", None) or (None if config_path else default_project)
    project = Project.locate(root, config_path)
    try:
        if args.command == "init":
            return _init(project)
        if config_path and not project.config_path.exists():
            raise CliError(f"Config file not found: {project.config_path}")
        return COMMANDS[args.command](args, project, load_config(project.config_path))
    except (CliError, ConfigError, CrawlManagerError, SearchError, UrlError) as exc:
        errors.print(f"[red]Error:[/] {safe(exc)}")
        return 1
    except KeyboardInterrupt:
        hint = " Continue with: websci crawl --resume" if args.command == "crawl" else ""
        errors.print(f"\nInterrupted.{hint}")
        return 130


def _init(project: Project) -> int:
    if project.config_path.exists():
        raise CliError(f"{project.config_path} already exists.")
    project.config_path.parent.mkdir(parents=True, exist_ok=True)
    project.config_path.write_text(TEMPLATE, encoding="utf-8")
    console.print(f"Wrote {safe(project.config_path)}")
    return 0


def _select_rule(selections: list[str]) -> ExtractRule:
    specs = []
    for item in selections:
        name, separator, selector = item.partition("=")
        if not separator or not name or not selector:
            raise CliError(f"--select takes NAME=CSS or NAME=CSS@ATTR, not {item!r}")
        css, at, attr = selector.rpartition("@")
        value = {"selector": css, "attr": attr} if at and css and attr.replace("-", "").isalnum() else selector
        specs.append(field_spec(name.strip(), value))
    return ExtractRule("*", tuple(specs))


def _split(values: list[str] | None) -> list[str]:
    return list(dict.fromkeys(part.strip() for value in values or [] for part in value.split(",") if part.strip()))


def _crawl(args, project: Project, config: AppConfig) -> int:
    urls = [*args.urls, *(getattr(args, "urls_flag", None) or []), *_split(getattr(args, "seeds", None))]
    urls = list(dict.fromkeys(normalize_url(with_scheme(url)) for url in urls))
    overrides = {
        "max_depth": args.max_depth,
        "max_pages": args.max_pages,
        "render": args.render,
        "allowed_domains": _split(args.domains) or None,
    }
    if args.select:
        overrides["extract"] = (_select_rule(args.select), *config.extract)
    if args.delay is not None:
        from dataclasses import replace

        config = replace(config, politeness=replace(config.politeness, min_delay_seconds=args.delay))

    manager = CrawlManager(project)
    if args.resume is not None:
        if urls:
            raise CliError("--resume continues an old crawl and takes no URLs.")
        job_id, config = manager.resume_job(args.resume or None, config, **overrides)
    else:
        config = with_overrides(config, seeds=urls or None, **overrides)
        seeds = urls or [normalize_url(seed) for seed in config.seeds]
        if not seeds:
            raise CliError("No URL to crawl. Try: websci crawl https://example.com")
        if not config.allowed_domains:
            from dataclasses import replace

            config = replace(config, allowed_domains=list(dict.fromkeys(domain_of(s) for s in seeds)))
        job_id = manager.create_job(config, seeds)

    with output.CrawlProgress(config.max_pages, getattr(args, "verbose", 0) > 0) as progress:
        job = asyncio.run(
            manager.run(job_id, config, index=not args.no_index, on_event=progress.event, on_indexing=progress.indexing)
        )
    output.crawl_summary(job)
    if job.new_pages + job.updated_pages + job.unchanged_pages + job.duplicates:
        console.print('Search with: websci search "your question"')
        return 0
    errors.print("No pages were stored. See why with: websci jobs " + job.job_id)
    return 1


def _inspect(args, project: Project, config: AppConfig) -> int:
    url = args.url_flag if getattr(args, "url_flag", None) else args.url
    if not url:
        raise CliError("Give a URL to inspect.")
    url = normalize_url(with_scheme(url))
    rules = (_select_rule(args.select), *config.extract) if args.select else config.extract
    config = with_overrides(config, seeds=[url])
    return asyncio.run(_inspect_page(url, config, rules))


async def _inspect_page(url: str, config: AppConfig, rules) -> int:
    limiter = DomainLimiter(0.5, 0.0)
    gate = Gatekeeper(config, limiter)
    fetchers = {
        "plain HTTP": HttpFetcher(config, limiter, gate.check),
        "browser": BrowserFetcher(config, limiter, gate.check),
    }
    status = 1
    try:
        for label, fetcher in fetchers.items():
            console.rule(label)
            try:
                result = await fetcher.fetch(url)
            except FetchFailure as failure:
                errors.print(f"[red]{safe(failure.message)}[/]")
                continue
            status = 0
            content = extract(result.html, result.final_url, rules)
            console.print(f"Status    {result.status}   {safe(result.final_url)}", soft_wrap=True)
            console.print(f"Title     {safe(content.title) or '(none)'}")
            console.print(f"HTML      {len(result.html):,} characters")
            console.print(f"Text      {len(content.text):,} characters, {len(content.links)} links")
            for name, value in content.fields.items():
                console.print(f"Field     {safe(name)} = {safe(value)}")
            preview = " ".join(content.text.split())[:300]
            console.print(f"[dim]{safe(preview)}[/]")
    finally:
        for fetcher in fetchers.values():
            await fetcher.close()
        await gate.close()
    return status


def _search(args, project: Project, config: AppConfig) -> int:
    query = " ".join(args.query).strip()
    if not query:
        errors.print('Usage: websci search "your question"')
        return 2
    if not project.db_path.exists():
        raise CliError("Nothing has been crawled here yet. Start with: websci crawl https://example.com")
    engine = HybridSearchEngine(config, project.db_path, project.chroma_path)
    run = engine.search(query, args.k)
    if args.json:
        results = [
            {"title": r.title, "url": r.url, "snippet": r.snippet, "score": r.fused_score} for r in run.results
        ]
        print(json.dumps({"query": run.query, "results": results, "warning": run.warning}, ensure_ascii=False, indent=2))
    else:
        output.search_results(run, args.explain)
    return 0


def _storage(project: Project) -> PageStorage:
    if not project.db_path.exists():
        raise CliError("Nothing has been crawled here yet. Start with: websci crawl https://example.com")
    return PageStorage(project.db_path, project.raw_dir)


def _pages(args, project: Project, config: AppConfig) -> int:
    pages = _storage(project).list_pages(domain=args.domain)
    if not pages:
        console.print("No stored pages.")
        return 0
    output.table(["ID", "Title", "URL"], [[p.id, p.title or "(untitled)", p.url] for p in pages])
    return 0


def _show(args, project: Project, config: AppConfig) -> int:
    storage = _storage(project)
    if args.page.isdigit():
        page = storage.find_by_id(int(args.page))
    else:
        page = storage.lookup(normalize_url(with_scheme(args.page)))
    if page is None:
        raise CliError(f"No stored page matches {args.page}")
    console.print(f"[bold]{safe(page.title) or '(untitled)'}[/]")
    console.print(safe(page.url), soft_wrap=True)
    console.print(f"[dim]fetched {page.fetched_at}{' | deleted from the site' if page.deleted else ''}[/]")
    for name, value in page.fields.items():
        console.print(f"[cyan]{safe(name)}[/]: {safe(value)}")
    console.print()
    console.print(safe(page.text))
    return 0


def _export(args, project: Project, config: AppConfig) -> int:
    pages = _storage(project).list_pages(domain=args.domain, job_id=args.job)
    suffix = args.output.suffix.lstrip(".").lower() if args.output else ""
    kind = args.format or (suffix if suffix in export.FORMATS else "jsonl")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8", newline="") as handle:
            export.write(pages, kind, handle)
        errors.print(f"Exported {len(pages)} pages to {safe(args.output)}")
    else:
        buffer = io.StringIO()
        export.write(pages, kind, buffer)
        sys.stdout.write(output.clean(buffer.getvalue()) if sys.stdout.isatty() else buffer.getvalue())
    return 0


def _jobs(args, project: Project, config: AppConfig) -> int:
    manager = CrawlManager(project)
    if args.job:
        results = manager.get_results(args.job)
        if results is None:
            raise CliError(f"Unknown crawl job: {args.job}")
        rows = [[kind, e["url"], e.get("reason", "")] for kind in ("failed", "skipped") for e in results[kind]]
        if rows:
            output.table(["Result", "URL", "Reason"], rows)
        else:
            console.print("Nothing was skipped and nothing failed.")
        return 0
    jobs = manager.list_jobs()
    if not jobs:
        console.print("No crawls yet.")
        return 0
    output.table(
        ["Job", "Status", "Started", "Stored", "Failed", "Left", "Start URL"],
        [
            [j.job_id, j.status, (j.start_time or "")[:16].replace("T", " "),
             j.new_pages + j.updated_pages + j.unchanged_pages + j.duplicates, j.failed, j.pending,
             j.seeds[0] if j.seeds else ""]
            for j in jobs
        ],
    )
    return 0


def _index(args, project: Project, config: AppConfig) -> int:
    _storage(project)
    indexer = PageIndexer(config, project.db_path, project.chroma_path)
    with console.status("Indexing"):
        report = indexer.index(rebuild=args.rebuild)
    console.print(
        f"{report.pages} pages, {report.embedded_pages} embedded now, "
        f"{report.chunks} chunks in total ({report.seconds:.1f}s)"
    )
    return 0


def _doctor(args, project: Project, config: AppConfig) -> int:
    problems = 0

    def report(ok: bool, label: str, hint: str = "") -> None:
        nonlocal problems
        problems += not ok
        console.print(f"{'[green]ok[/]  ' if ok else '[red]FAIL[/]'} {safe(label)}" + (f"  ({safe(hint)})" if hint and not ok else ""))

    report(_chromium_installed(), "Chromium for JavaScript pages", "run: playwright install chromium")
    if not project.db_path.exists():
        console.print("No crawl data here yet.")
        return 1 if problems else 0
    indexer = PageIndexer(config, project.db_path, project.chroma_path)
    if args.fix:
        indexer.repair()
    health = indexer.health()
    fix = "run: websci doctor --fix"
    report(not health.missing_keyword and not health.extra_keyword, f"Keyword index ({health.pages} pages)", fix)
    report(
        not health.missing_vectors and not health.extra_vectors,
        f"Vector index ({health.missing_vectors} missing, {health.extra_vectors} stale)",
        fix,
    )
    if health.missing_html:
        console.print(f"[yellow]note[/] {health.missing_html} saved HTML files are gone; text and search still work.")
    return 1 if problems else 0


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            playwright.chromium.launch(headless=True).close()
        return True
    except Exception:
        return False


def _vacuum(args, project: Project, config: AppConfig) -> int:
    from websci.db import connect, init_db, rebuild_fts

    _storage(project)
    init_db(project.db_path)
    before = project.db_path.stat().st_size
    with connect(project.db_path) as connection:
        connection.execute("VACUUM")
        # VACUUM may renumber rows, which the keyword index is keyed on.
        rebuild_fts(connection)
        connection.execute("ANALYZE")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    after = project.db_path.stat().st_size
    console.print(f"{before / 1e6:.2f} MB -> {after / 1e6:.2f} MB, integrity: {integrity}")
    return 0 if integrity == "ok" else 1


def _serve(args, project: Project, config: AppConfig) -> int:
    import uvicorn

    from websci.api import create_app

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        errors.print("[yellow]Warning:[/] the API has no authentication. Anyone who can reach it can crawl and read.")
    uvicorn.run(create_app(project.root, project.config_path), host=args.host, port=args.port)
    return 0


def _config(args, project: Project, config: AppConfig) -> int:
    print(yaml.safe_dump(config.as_dict(), sort_keys=False, allow_unicode=True), end="")
    return 0


COMMANDS = {
    "crawl": _crawl,
    "inspect": _inspect,
    "search": _search,
    "pages": _pages,
    "show": _show,
    "export": _export,
    "jobs": _jobs,
    "index": _index,
    "doctor": _doctor,
    "vacuum": _vacuum,
    "serve": _serve,
    "config": _config,
}

if __name__ == "__main__":
    raise SystemExit(main())
