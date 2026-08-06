# Changelog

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

