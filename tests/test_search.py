import asyncio
import sqlite3

from conftest import FILLER, fast_config, page

from websci import vectors
from websci.db import connect
from websci.indexer import PageIndexer
from websci.search import HybridSearchEngine, make_snippet
from websci.storage import PageStorage


def engine(project, embedder, **values):
    return HybridSearchEngine(fast_config(**values), project.db_path, project.chroma_path, embedder=embedder)


def save(project, url, text):
    PageStorage(project.db_path, project.raw_dir).save_page(
        url=url, title="T", text=text, html_text=text, fetched_at="2026-01-01T00:00:00+00:00", http_status=200
    )


def indexer(project, embedder):
    return PageIndexer(fast_config(), project.db_path, project.chroma_path, embedder)


def test_finds_text_far_beyond_the_first_chunk(project, embedder):
    save(project, "http://a.test/", " ".join(["padding"] * 700) + " zebra migration patterns")
    save(project, "http://b.test/", "cooking recipes for dinner")
    report = indexer(project, embedder).index()
    assert report.chunks > 3
    run = engine(project, embedder, min_similarity=0.05).search("zebra migration")
    assert run.results[0].url == "http://a.test/"
    assert "zebra" in run.results[0].snippet


def test_meaning_search_needs_no_literal_keyword_match(project, embedder):
    save(project, "http://a.test/", "solar panels")
    indexer(project, embedder).index()
    run = engine(project, embedder).search("solar panels unrelatedword")
    assert [r.url for r in run.results] == ["http://a.test/"]


def test_keyword_search_still_works_without_vectors(project, embedder):
    save(project, "http://a.test/", "solar panels")
    run = engine(project, embedder).search("solar")
    assert run.results and "websci index" in run.warning


def test_only_new_and_changed_pages_are_embedded(project, embedder):
    save(project, "http://a.test/", "one")
    assert indexer(project, embedder).index().embedded_pages == 1
    assert indexer(project, embedder).index().embedded_pages == 0
    save(project, "http://a.test/", "two")
    assert indexer(project, embedder).index().embedded_pages == 1


def test_health_and_repair(project, embedder):
    save(project, "http://a.test/", "alpha")
    save(project, "http://b.test/", "bravo")
    index = indexer(project, embedder)
    index.index()
    assert index.health().ok
    with connect(project.db_path) as connection:
        connection.execute("INSERT INTO pages_fts(pages_fts) VALUES ('delete-all')")
    vectors.chunk_collection(vectors.client(project.chroma_path)).delete(where={"url": "http://a.test/"})
    broken = index.health()
    assert (broken.missing_keyword, broken.missing_vectors) == (2, 1)
    index.repair()
    assert index.health().ok


def test_deleted_pages_stay_out_of_both_indexes(project, embedder):
    save(project, "http://a.test/", "alpha")
    index = indexer(project, embedder)
    index.index()
    PageStorage(project.db_path, project.raw_dir).mark_deleted("http://a.test/")
    index.index(rebuild=True)
    index.repair()
    assert index.health().ok
    assert engine(project, embedder).search("alpha").results == []


def test_upgrades_a_1_0_database(project, embedder, tmp_path):
    project.db_path.parent.mkdir(parents=True)
    with sqlite3.connect(project.db_path) as old:
        old.executescript(
            "CREATE TABLE pages (url TEXT PRIMARY KEY, content_hash TEXT NOT NULL, title TEXT, text TEXT NOT NULL,"
            " raw_html_path TEXT NOT NULL, fetched_at TIMESTAMP NOT NULL, http_status INTEGER NOT NULL);"
            "INSERT INTO pages VALUES ('http://a.test/', 'h', 'Old', 'kept text', 'x.html', '2026-01-01', 200);"
        )
    store = vectors.client(project.chroma_path)
    store.get_or_create_collection("pages")
    assert indexer(project, embedder).index().embedded_pages == 1
    assert vectors.names(vectors.client(project.chroma_path)) == {"chunks"}
    assert engine(project, embedder).search("kept").results[0].title == "Old"


def test_crawl_indexes_what_it_finds(site, project, crawl, embedder):
    site.add("/", page(f"Lighthouse keeping. {FILLER}"))
    crawl(index=True)
    assert embedder.encoded
    assert asyncio.run(asyncio.to_thread(engine(project, embedder).search, "lighthouse")).results


def test_snippet_centres_on_the_match():
    text = "start " * 100 + "needle " + "end " * 100
    assert "needle" in make_snippet(text, "needle")
