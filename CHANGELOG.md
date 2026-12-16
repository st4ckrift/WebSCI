# Changelog

## 2.0.0

### Added
- `websci` command with live progress; `crawl` also indexes.
- `inspect`, `pages`, `show`, `export` (JSONL, CSV, Markdown), `jobs`, `doctor`, `init`.
- HTTP-first fetching with Chromium only when needed (`--render`).
- Field extraction with CSS selectors.
- Chunked embeddings, so search covers whole pages.
- Test suite and CI.

### Fixed
- Crawls ran one page at a time; concurrency settings now apply.
- `max_pages` counted pages from earlier crawls, and crawls shared one queue.
- Links on short pages were dropped.
- Pages were stored under their declared canonical URL, so re-crawl checks missed them.
- Redirects could leave the allowed domains.
- Permanent errors were retried, and retries had no backoff.
- `verify` and `repair` missed absent keyword rows, and rebuilding re-added deleted pages.
- Deleted pages that returned stayed hidden.
- Search returned nothing unless a query word matched literally.
- API search blocked other requests; `/stats` failed before the first index.
- Failed commands exited with status 0.

### Changed
- Python 3.11 or newer. The package is `websci` (was `src`).
- An unreachable or erroring `robots.txt` now blocks the site.
- See [upgrade notes](guide.md#14-upgrading-from-10).

### Removed
- Demo commands, `validate.py` (it erased the pages table), `demo.sh`, `release_summary.txt`.

## 1.0.0 - WebSCI Complete

### Phase 14: Final Validation
- End to end verification pass across local installation metrics
- README refresh to completely specify operational workflow and API footprint
- Clean script cleanup handling 

### Phase 13: Production Hardening 
- Robust logging formatter integrated
- New /metrics tracking endpoints capturing component specific time/latencies
- Verify/repair CLI mechanisms identifying orphaned relations
- Graceful shutdown task handling via FastAPI lifespan

### Phase 12: Incremental Crawl
- Implemented `If-None-Match`/`If-Modified-Since` metadata synchronization against Playwright
- Change delta classification (New, Updated, Unchanged) for storage

### Phase 11: Application API
- Deployed `/search` and `/documents` REST specifications via FastAPI
- Exposed structured crawling lifecycle boundaries remotely

### Phase 10: Hybrid Search
- Implemented Reciprocal Rank Fusion blending semantic similarities onto keyword FTS matches
- Snippet text abstraction 

### Phase 9: Search Engine Base
- Built abstract engine interface mapping results directly back from SQLite/Chroma datasets sequentially.

### Phase 8: Database Synchronisation
- Interleaved automated sentence-transformer embeddings indexing onto SQLite
- Embedded fast vector comparison stores

### Phase 7 - Raw Local FTS Extraction
- Built offline full text scan capabilities 

### Phase 4 - 6: Pipeline Infrastructure
- Centralised async concurrency boundaries backing Playwright fetcher routines
- Duplicate hash suppression over clean text payload extraction (Trafilatura)

### Phase 1 - 3: Execution Frontier
- Seed queue instantiation and normalisation filtering boundaries

