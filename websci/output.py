"""Terminal rendering. All page-derived text is escaped before printing."""

from __future__ import annotations

from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from websci.crawl_manager import CrawlJob
from websci.crawler import CrawlEvent
from websci.search import SearchRun

console = Console(highlight=False)
errors = Console(stderr=True, highlight=False)

STYLES = {"new": "green", "updated": "cyan", "unchanged": "dim", "duplicate": "yellow", "skipped": "yellow", "failed": "red"}


def clean(value: object) -> str:
    """Strip control characters, which would otherwise drive the terminal."""
    text = "" if value is None else str(value)
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def safe(value: object) -> str:
    return escape(clean(value))


class CrawlProgress:
    """A live bar with one line printed per finished page."""

    def __init__(self, max_pages: int, verbose: bool):
        self.verbose = verbose
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            BarColumn(),
            TextColumn("{task.completed} pages"),
            TimeElapsedColumn(),
            console=errors,
            transient=True,
        )
        self.task = self.progress.add_task("Crawling", total=max_pages)

    def __enter__(self) -> CrawlProgress:
        self.progress.start()
        return self

    def __exit__(self, *exc) -> None:
        self.progress.stop()

    def event(self, event: CrawlEvent) -> None:
        if event.kind == "fetching":
            return
        if event.kind != "unchanged" or self.verbose:
            reason = f" [dim]({safe(event.reason)})[/]" if event.reason else ""
            style = STYLES.get(event.kind, "")
            self.progress.console.print(f"[{style}]{event.kind:>9}[/] {safe(event.url)}{reason}", soft_wrap=True)
        if event.kind != "failed":
            self.progress.advance(self.task)

    def indexing(self) -> None:
        self.progress.update(self.task, description="Indexing", total=None)


def crawl_summary(job: CrawlJob) -> None:
    console.print(
        f"\nCrawl [bold]{job.job_id}[/] {job.status} in {job.duration_seconds or 0:.1f}s: "
        f"[green]{job.new_pages} new[/], {job.updated_pages} updated, {job.unchanged_pages} unchanged, "
        f"{job.duplicates} duplicate, {job.skipped} skipped, [red]{job.failed} failed[/]"
    )
    if job.error:
        errors.print(f"[yellow]Warning:[/] {safe(job.error)}")
    if job.pending:
        console.print(f"{job.pending} URLs left. Continue with: websci crawl --resume {job.job_id} --max-pages N")


def search_results(run: SearchRun, explain: bool) -> None:
    if run.warning:
        errors.print(f"[yellow]{safe(run.warning)}[/]")
    if not run.results:
        console.print("No matching pages.")
        return
    for number, result in enumerate(run.results, start=1):
        console.print(f"\n[bold]{number}. {safe(result.title) or '(untitled)'}[/]")
        console.print(f"   [blue]{safe(result.url)}[/]", soft_wrap=True)
        console.print(f"   {safe(result.snippet)}")
        if explain:
            similarity = "-" if result.semantic_score is None else f"{result.semantic_score:.3f}"
            console.print(
                f"   [dim]score {result.fused_score:.4f} | keyword rank {result.fts_rank or '-'} | "
                f"meaning rank {result.vector_rank or '-'} | similarity {similarity}[/]"
            )
    if explain:
        console.print(f"\n[dim]{run.total_seconds * 1000:.0f} ms[/]")


def table(columns: list[str], rows: list[list[object]]) -> None:
    grid = Table(box=None, pad_edge=False, header_style="bold")
    for column in columns:
        grid.add_column(column, overflow="fold")
    for row in rows:
        grid.add_row(*(safe(cell) for cell in row))
    console.print(grid)
