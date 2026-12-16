import sqlite3
import time
from pathlib import Path

from websci.config import load_config
from websci.indexer import PageIndexer


def run_verify(config_path: Path):
    config = load_config(config_path)
    db_path = config_path.parent / "data" / "db.sqlite"
    raw_dir = config_path.parent / "data" / "raw"
    chroma_path = config_path.parent / "chroma_db"

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    pages = set()
    deleted_pages = set()
    for row in conn.execute(
        "SELECT rowid, url, content_hash, raw_html_path, deleted FROM pages"
    ).fetchall():
        if row["deleted"]:
            deleted_pages.add(row["rowid"])
        else:
            pages.add(
                (row["rowid"], row["url"], row["content_hash"], row["raw_html_path"])
            )

    pages_count = len(pages)

    fts_rows = set()
    try:
        for row in conn.execute("SELECT rowid FROM pages_fts").fetchall():
            fts_rows.add(row["rowid"])
    except sqlite3.OperationalError:
        pass

    missing_fts = len([p for p in pages if p[0] not in fts_rows])
    orphans_fts = len(fts_rows - {p[0] for p in pages})

    indexer = PageIndexer(config, db_path, chroma_path)
    try:
        col = indexer._get_collection()
        all_ids = col.get()["ids"]
    except Exception:  # noqa: BLE001
        all_ids = []

    chroma_ids = set(all_ids)
    missing_embeddings = len([p for p in pages if p[1] not in chroma_ids])

    missing_html = 0
    for p in pages:
        path = raw_dir.parent.parent / p[3]
        if not path.exists():
            missing_html += 1

    conn.close()

    print(f"Pages checked: {pages_count}")
    print()
    print(f"Missing embeddings: {missing_embeddings}")
    print()
    print(f"Missing FTS rows: {missing_fts}")
    print()
    print(f"Missing HTML: {missing_html}")
    print()

    if (
        missing_embeddings == 0
        and missing_fts == 0
        and missing_html == 0
        and orphans_fts == 0
    ):
        print("Status:\nPASS")
    else:
        print("Status:\nFAIL")


def run_repair(config_path: Path):
    config = load_config(config_path)
    db_path = config_path.parent / "data" / "db.sqlite"
    chroma_path = config_path.parent / "chroma_db"

    conn = sqlite3.connect(str(db_path))

    # 1. Missing FTS rows
    missing_fts = conn.execute("""
        SELECT rowid, title, text FROM pages 
        WHERE deleted = 0 AND rowid NOT IN (SELECT rowid FROM pages_fts)
    """).fetchall()

    if missing_fts:
        conn.executemany(
            "INSERT INTO pages_fts(rowid, title, text) VALUES (?, ?, ?)", missing_fts
        )
        conn.commit()
        print(f"Repaired {len(missing_fts)} missing FTS rows.")

    # 2. Missing embeddings -> clear page_index_state for them so incremental indexer picks them up
    indexer = PageIndexer(config, db_path, chroma_path)
    col = indexer._get_collection()
    chroma_ids = set(col.get()["ids"])

    pages = conn.execute("SELECT url FROM pages WHERE deleted = 0").fetchall()
    missing_embs = [p[0] for p in pages if p[0] not in chroma_ids]

    if missing_embs:
        conn.executemany(
            "DELETE FROM page_index_state WHERE url = ?", [(u,) for u in missing_embs]
        )
        conn.commit()
        print(f"Marked {len(missing_embs)} missing embeddings for regeneration.")

    # 3. Call incremental indexing
    report = indexer.index_incremental()
    print(
        f"Repaired embeddings/indices: {report.embedded_pages} regenerated, {report.fts_pages} FTS total."
    )
    conn.close()


def run_vacuum(config_path: Path):
    db_path = config_path.parent / "data" / "db.sqlite"
    if not db_path.exists():
        print("Database not found.")
        return

    size_before = db_path.stat().st_size
    print(f"Size before: {size_before / 1024 / 1024:.2f} MB")

    t0 = time.perf_counter()
    conn = sqlite3.connect(str(db_path))
    conn.execute("VACUUM")
    conn.execute("ANALYZE")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    conn.close()
    duration = time.perf_counter() - t0

    size_after = db_path.stat().st_size
    print(f"Size after: {size_after / 1024 / 1024:.2f} MB")
    print(f"Timing: {duration:.2f}s")
    print(f"Integrity check: {integrity}")
