# Decisions

## URL canonicalization policy

The project now uses one canonical URL representation everywhere identifiers are derived from URLs.

Policy:
- lowercase scheme
- lowercase host
- remove fragments
- sort query parameters alphabetically
- preserve path case
- preserve trailing slash for non-root paths

Reason:
Preserving trailing slashes avoids collapsing URLs such as `/docs/` and `/docs` into the same identifier before we have site-specific evidence that they are equivalent. This makes the canonical URL safer to reuse later for frontier keys, raw file naming, database identifiers, vector IDs, and search results.

## Phase 8 indexing synchronization

SQLite FTS5 synchronization uses triggers on the existing `pages` table.

Reason:
Triggers keep `pages_fts` current whenever storage inserts, updates, or deletes a page without pushing indexing-specific writes into the storage layer. Chroma synchronization remains explicit in `src/indexer.py` because vector embeddings are expensive and should run in configurable batches.

## Phase 8 FTS population repair (Phase 9)

External-content FTS5 tables created after `pages` rows already exist are not populated by triggers, which only index future writes. The incremental `index` command therefore repairs the FTS index when it is stale.

Policy:
- After ensuring the FTS table and triggers, compare `pages_fts_docsize` (rows with a populated document size) against `COUNT(*) FROM pages`.
- Rebuild only when indexed rows are fewer than content rows: `INSERT INTO pages_fts(pages_fts) VALUES ('rebuild')`.

Reason:
`pages_fts_docsize` is a reliable population signal (0 when the index is empty, equal to the page count when fully indexed), unlike `integrity-check`, `MATCH '*'`, or shadow index row counts, which do not distinguish an empty index. This avoids rebuilding on every `index` run while still healing first-create and legacy-broken states, keeping triggers as the ongoing synchronization mechanism.

## Phase 9.2 snippet anchoring

Snippets anchor on the best query match rather than the document start.

Policy:
- Search for the full phrase first, then individual terms (longest first), taking the earliest hit.
- If a match exists beyond half the snippet length, start the window at the match offset minus a quarter of the length and snap to the next word boundary, prefixing `...`.
- If no term matches the text, fall back to the document beginning.

Reason:
FTS hits frequently occur hundreds of characters into long documentation pages. Anchoring on the document start produced snippets that never showed the matched term, so keyword results looked unrelated to the query.

## Phase 12 incremental crawl pipeline

### Conditional fetching

The fetcher sends `If-None-Match` and `If-Modified-Since` headers when stored ETag or Last-Modified values exist for a URL. HTTP 304 responses skip body download, scraping, and indexing.

### Content change detection

When conditional requests are unavailable or the server returns 200, the extracted content SHA-256 hash is compared against the stored hash. Matching hashes skip indexing; only the `fetched_at` timestamp and HTTP metadata are updated.

### Incremental crawl frontier

Subsequent crawls re-enqueue all previously-completed frontier URLs as pending via `mark_done_to_pending()` rather than resetting the frontier. This preserves link discovery from prior crawls and enables efficient re-checking.

### Resume support

Interrupted crawls leave pending URLs in the frontier. Resuming continues from where the interrupt occurred. The Frontier's existing `_recover_in_progress_rows()` resets any in-progress entries to pending on startup.

### Crawl statistics

Statistics now track `new_pages`, `updated_pages`, and `unchanged_pages` alongside existing `pages_indexed`, `duplicates`, `skipped`, and `failed` counters. The `crawl_job_urls` table records per-URL category assignments including the new categories.

### Database migration

New columns `etag TEXT` and `last_modified TEXT` are added to the `pages` table, and `new_pages`, `updated_pages`, `unchanged_pages` to `crawl_jobs`, via `ALTER TABLE ADD COLUMN` for backward compatibility with existing databases.

## Phase 13 production hardening

### Runtime metrics

Metrics are stored in a dedicated `application_metrics` table allowing atomic increment operations across jobs. The `GET /metrics` endpoint dynamically aggregates counts directly from the `crawl_jobs` and `application_metrics` tables to deliver structured telemetry including pages discovered, indexed, fetched, duplicates, failures, and operation latencies. 

### Deleted page detection

If a crawler encounters HTTP 404 or 410, it looks up the URL in storage. If present, it sets a `deleted = 1` flag in the `pages` table instead of dropping the row, which allows deleting from Chroma and FTS (via updated SQLite FTS triggers) while preserving metadata history. The document API surfaces this `deleted` flag.

### Command-line maintenance

Three new CLI commands were introduced in `src/maintenance.py`:
- `verify`: Checks referential integrity between `pages`, `pages_fts`, `chroma_db`, and raw HTML storage on disk.
- `repair`: Regenerates any missing FTS rows via standard insert and clears `page_index_state` for pages missing embeddings so that `indexer.index_incremental()` smoothly recovers them.
- `vacuum`: Reclaims database space (`VACUUM`), runs `ANALYZE`, and outputs SQLite's `pragma integrity_check`.

### Graceful shutdown

Interrupting crawls (`Ctrl+C` / `SIGINT`) is caught in `main.py`, logging the event before closing Playwright and HTTPx seamlessly via standard `try...finally` block flows. Similarly, `lifespan` in `api.py` safely cancels active crawl tasks upon Uvicorn shutdown.

## 2.0

- **One queue per crawl** (`crawl_queue`), so page limits and resume belong to a job. This replaces the shared frontier and "re-enqueue done URLs". The old `frontier` table is left in place, unused.
- **Page identity is the URL after redirects.** The declared canonical URL is ignored: sites set it wrongly, and lookups use the URL that was fetched.
- **HTTP first.** A browser is used only for scripted pages with too little text or unmatched fields. Browser-rendered pages are never requested conditionally, because an unchanged HTML shell says nothing about the data.
- **Conditional requests need saved links** (`fetch_signature`), so a 304 can still extend the crawl.
- **robots.txt follows RFC 9309:** 4xx allows, 5xx blocks.
- **Chunks of 200 tokens with 40 overlap,** because the default model reads at most 256.
- **Job liveness uses a process ID and heartbeat,** so one process cannot mark another's live crawl as failed.
- **Upgrade from 1.0 is in place:** columns are added, the keyword index is rebuilt once, and the old vector collection is removed only after the new one is filled.
