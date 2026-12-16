import asyncio
from dataclasses import replace

import pytest
from conftest import FILLER, fast_config, page

from websci.config import Concurrency, Politeness, with_overrides
from websci.crawl_manager import (
    CrawlAlreadyRunningError,
    CrawlManager,
    CrawlManagerError,
)
from websci.db import connect
from websci.storage import PageStorage


def storage(project):
    return PageStorage(project.db_path, project.raw_dir)


def stored_urls(project):
    return [p.url for p in storage(project).list_pages()]


def test_follows_links_and_keeps_links_from_thin_pages(site, project, crawl):
    site.add("/", page("Index", "/a", "/b"))
    site.add("/a", page(f"Alpha {FILLER}"))
    site.add("/b", page(f"Beta {FILLER}"))
    job = crawl()
    assert (job.new_pages, job.skipped) == (2, 1)
    assert stored_urls(project) == [f"{site.url}/a", f"{site.url}/b"]


def test_requests_overlap_up_to_the_domain_limit(site, crawl):
    site.add("/", page(FILLER, *[f"/{i}" for i in range(6)]))
    for i in range(6):
        site.add(f"/{i}", page(f"{i} {FILLER}"))
    site.latency = 0.2
    crawl()
    assert site.peak == 2


def test_delay_spaces_requests_to_one_domain(site, crawl):
    site.add("/", page(FILLER, "/a", "/b"))
    site.add("/a", page(f"a {FILLER}"))
    site.add("/b", page(f"b {FILLER}"))
    crawl(config=fast_config(politeness=Politeness(min_delay_seconds=0.3)))
    times = sorted(t for path, t, _ in site.requests if path != "/robots.txt")
    assert min(b - a for a, b in zip(times, times[1:], strict=False)) > 0.2


def test_page_limit_applies_per_crawl(site, crawl):
    site.add("/", page(FILLER, "/a", "/b", "/c"))
    for name in "abcde":
        site.add(f"/{name}", page(f"{name} {FILLER}"))
    config = fast_config(max_pages=2, concurrency=Concurrency(5, 5))
    first = crawl(config=config)
    second = crawl("/d", config=config)
    assert first.new_pages == 2 and first.pending == 2
    assert second.new_pages == 1
    assert site.hits("/a") + site.hits("/b") + site.hits("/c") == 1


def test_recrawl_uses_304_and_still_follows_links(site, project, crawl):
    site.add("/", page(FILLER, "/a"), etag='"1"')
    site.add("/a", page(f"a {FILLER}"), etag='"2"')
    crawl()
    job = crawl()
    assert (job.unchanged_pages, job.new_pages) == (2, 0)
    assert site.hits("/a") == 2


def test_changed_page_is_updated(site, project, crawl):
    site.add("/", page(FILLER), etag='"1"')
    crawl()
    site.add("/", page(f"Fresh words. {FILLER}"), etag='"2"')
    assert crawl().updated_pages == 1
    assert "Fresh words" in storage(project).find_by_url(f"{site.url}/").text


def test_deleted_page_is_marked_and_can_return(site, project, crawl):
    site.add("/", page(FILLER))
    crawl()
    site.add("/", "gone", status=410)
    assert crawl().failed == 1
    assert stored_urls(project) == []
    site.add("/", page(FILLER))
    assert crawl().new_pages == 1
    assert stored_urls(project) == [f"{site.url}/"]


def test_redirect_is_stored_under_the_final_url(site, project, crawl):
    site.add("/", "", status=301, headers={"Location": "/home"})
    site.add("/home", page(FILLER, head='<link rel="canonical" href="https://elsewhere.example/">'), etag='"1"')
    crawl()
    assert stored_urls(project) == [f"{site.url}/home"]
    assert crawl().unchanged_pages == 1


def test_redirect_off_the_allowed_domains_is_not_followed(site, crawl):
    other = site.url.replace("127.0.0.1", "localhost")
    site.add("/", "", status=302, headers={"Location": f"{other}/secret"})
    job = crawl()
    assert job.skipped == 1 and site.hits("/secret") == 0


@pytest.mark.parametrize("status,hits", [(404, 1), (503, 2)])
def test_only_temporary_errors_are_retried(site, crawl, status, hits):
    site.add("/", "error", status=status)
    assert crawl().failed == 1
    assert site.hits("/") == hits


def test_retry_can_succeed(site, crawl):
    site.add("/", page(FILLER), statuses=[503], headers={"Retry-After": "0"})
    assert crawl().new_pages == 1


def test_robots_rules(site, crawl):
    site.add("/robots.txt", "User-agent: *\nDisallow: /private", type="text/plain")
    site.add("/", page(FILLER, "/private"))
    job = crawl()
    assert job.skipped == 1 and site.hits("/private") == 0


def test_robots_server_error_blocks_the_site(site, crawl):
    site.add("/robots.txt", "boom", status=500)
    site.add("/", page(FILLER))
    assert crawl().failed == 1
    assert site.hits("/") == 0


def test_non_html_is_skipped(site, crawl):
    site.add("/", page(FILLER, "/data"))
    site.add("/data", "{}", type="application/json")
    assert crawl().skipped == 1


def test_fields_are_extracted_and_rule_changes_refetch(site, project, crawl):
    from websci.config import ExtractRule, field_spec

    site.add("/", page('<span class="price">42</span>'), etag='"1"')
    rule = ExtractRule("*", (field_spec("price", ".price"),))
    crawl(config=fast_config(extract=(rule,)))
    assert storage(project).find_by_url(f"{site.url}/").fields == {"price": "42"}

    wider = ExtractRule("*", (field_spec("price", ".price"), field_spec("heading", "h1")))
    job = crawl(config=fast_config(extract=(wider,)))
    assert job.updated_pages == 1


def test_interrupted_crawl_resumes(site, project, embedder):
    paths = [f"/{i}" for i in range(6)]
    site.add("/", page(FILLER, *paths))
    for path in paths:
        site.add(path, page(f"{path} {FILLER}"))
    site.latency = 0.2
    config = with_overrides(fast_config(), seeds=[site.url])
    manager = CrawlManager(project, embedder)
    job_id = manager.create_job(config, [site.url])

    async def interrupt():
        task = asyncio.create_task(manager.run(job_id, config, index=False))
        await asyncio.sleep(0.7)
        with pytest.raises(CrawlAlreadyRunningError):
            manager.create_job(config, [site.url])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupt())
    interrupted = manager.get_job(job_id)
    assert interrupted.status == "failed" and interrupted.pending > 0

    resumed_id, resumed_config = manager.resume_job(None, fast_config())
    job = asyncio.run(manager.run(resumed_id, resumed_config, index=False))
    assert resumed_id == job_id and job.pending == 0
    assert len(stored_urls(project)) == 7


def test_job_of_a_dead_process_is_released(project, embedder):
    manager = CrawlManager(project, embedder)
    config = with_overrides(fast_config(), seeds=["http://example.test/"])
    job_id = manager.create_job(config, ["http://example.test/"])
    with connect(project.db_path) as connection:
        connection.execute("UPDATE crawl_jobs SET pid = 999999999")
    assert CrawlManager(project, embedder).get_job(job_id).status == "failed"


def test_seeds_outside_allowed_domains_are_refused(project, embedder):
    manager = CrawlManager(project, embedder)
    config = replace(fast_config(), allowed_domains=["example.com"])
    with pytest.raises(CrawlManagerError):
        manager.create_job(config, ["http://127.0.0.1/"])


class FakeBrowser:
    """Stands in for Chromium, returning the page as it looks after scripts ran."""

    def __init__(self, config, limiter, check):
        self.check = check

    async def fetch(self, url):
        from websci.fetchers import FetchResult

        await self.check(url)
        return FetchResult(url, url, 200, page(f"Rendered {FILLER}"), rendered=True)

    async def close(self):
        pass


def test_browser_is_used_only_for_pages_that_need_it(site, project, crawl, monkeypatch):
    monkeypatch.setattr("websci.crawler.BrowserFetcher", FakeBrowser)
    site.add("/", '<html><body><div id="root"></div><script src="app.js"></script><a href="/static">s</a></body></html>')
    site.add("/static", page(f"Static {FILLER}"))
    crawl("/", "/static", config=fast_config(render="auto"))
    assert storage(project).find_by_url(f"{site.url}/").rendered
    assert not storage(project).find_by_url(f"{site.url}/static").rendered
