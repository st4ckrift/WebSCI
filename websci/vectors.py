"""The Chroma collection holding page chunks."""

from __future__ import annotations

from pathlib import Path

COLLECTION = "chunks"
# 1.0 stored one vector per page here.
LEGACY_COLLECTION = "pages"


def client(path: str | Path):
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False))


def names(store) -> set[str]:
    return {getattr(item, "name", item) for item in store.list_collections()}


def chunk_collection(store):
    return store.get_or_create_collection(name=COLLECTION, configuration={"hnsw": {"space": "cosine"}})
