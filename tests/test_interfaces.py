import csv
import io
import json
import time

from conftest import FILLER, FakeEmbedder, page
from fastapi.testclient import TestClient

from websci import export
from websci.api import create_app
from websci.cli import main
from websci.storage import PageStorage


def seed_page(project, **values):
    data = {
        "url": "http://a.test/",
        "title": "=HYPERLINK(1)",
        "text": "solar panels",
        "html_text": "<p>solar</p>",
        "fetched_at": "2026-01-01T00:00:00+00:00",
        "http_status": 200,
        "fields": {"price": "42", "url": "x", "tags": ["a", "b"]},
    }
    data.update(values)
    storage = PageStorage(project.db_path, project.raw_dir)
    storage.save_page(**data)
    return storage.list_pages()


def render(pages, kind):
    out = io.StringIO()
    export.write(pages, kind, out)
    return out.getvalue()


def test_export_formats(project):
    pages = seed_page(project)
    assert json.loads(render(pages, "jsonl"))["fields"]["tags"] == ["a", "b"]
    row = next(csv.DictReader(io.StringIO(render(pages, "csv"))))
    assert (row["price"], row["tags"], row["field_url"]) == ("42", "a; b", "x")
    assert row["title"].startswith("'=")
    assert "- **price:** 42" in render(pages, "md")


def test_cli_exit_codes_and_commands(project, capsys, tmp_path):
    root = ["--project", str(project.root)]
    assert main([*root, "search", "anything"]) == 1
    assert main([*root, "search"]) == 2
    assert main([*root, "init"]) == 0
    assert main([*root, "init"]) == 1
    assert main([*root, "config"]) == 0
    seed_page(project)
    target = tmp_path / "out.csv"
    assert main([*root, "export", "-o", str(target)]) == 0
    assert target.read_text().startswith("url,title")
    assert main(["pages", *root]) == 0
    assert main(["show", "1", *root]) == 0
    assert main(["show", "99", *root]) == 1
    assert main(["vacuum", *root]) == 0
    capsys.readouterr()


def test_cli_crawl(site, project, capsys):
    site.add("/", page(f"Harbour. {FILLER}"))
    args = ["--project", str(project.root), "crawl", site.url, "--no-index", "--delay", "0", "--render", "never"]
    assert main(args) == 0
    assert "1 new" in capsys.readouterr().out


def test_select_overrides_a_configured_field(site, project, capsys):
    site.add("/", page('<span class="a">from config</span><span class="b">from flag</span>'))
    project.config_path.write_text("extract: [{fields: {x: '.a'}}]\n")
    args = ["--project", str(project.root), "crawl", site.url, "--select", "x=.b"]
    assert main([*args, "--no-index", "--delay", "0", "--render", "never"]) == 0
    [stored] = PageStorage(project.db_path, project.raw_dir).list_pages()
    assert stored.fields == {"x": "from flag"}


def test_api(site, project):
    site.add("/", page(f"Harbour lights. {FILLER}"))
    project.config_path.write_text(
        "allowed_domains: ['127.0.0.1']\nrender: never\npoliteness: {min_delay_seconds: 0}\n"
    )
    with TestClient(create_app(project.root, embedder=FakeEmbedder())) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/stats").json()["indexed_vectors"] == 0
        assert client.post("/crawl", json={"seeds": ["http://nope.test/"]}).status_code == 400
        job_id = client.post("/crawl", json={"seeds": [site.url]}).json()["job_id"]
        for _ in range(100):
            job = client.get(f"/crawl/{job_id}").json()
            if job["status"] != "running":
                break
            time.sleep(0.1)
        assert job["status"] == "completed" and job["statistics"]["new_pages"] == 1
        assert client.get("/crawl").json()["count"] == 1
        assert client.get(f"/crawl/{job_id}/results").json()["new"]
        assert client.get("/search", params={"q": "harbour"}).json()["count"] == 1
        assert client.get("/search", params={"q": " "}).status_code == 400
        assert client.get("/documents").json()["total"] == 1
        assert "Harbour" in client.get("/documents/1").json()["text"]
        assert client.get("/documents/9").status_code == 404
        assert client.get("/metrics").json()["pages_indexed"] == 1
        assert client.post("/crawl", json={"resume_job_id": job_id}).status_code == 400
