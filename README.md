# WebCrawler Indexer

WebCrawler Indexer is a robust, production-ready, phased crawler project that discovers pages, renders them dynamically via Playwright, extracts clean text using trafilatura, synchronizes incremental updates, and exposes a hybrid search mechanism backed by SQLite FTS5 and Chroma vector embeddings.

## Project Overview

A self-contained orchestration indexing system integrating an asynchronous execution frontier, incremental crawling logic with conditional fetching, and unified lifecycle management via a FastAPI REST service. 

## Features

- **Asynchronous Crawling:** Multi-domain concurrent fetches driven by a tunable state-preserving URL frontier.
- **Dynamic Rendering:** Headless browser orchestration utilizing Playwright for SPA-compatible JS rendering.
- **Robots.txt & Politeness:** Compliant robots parsing, domain-level rate limiting, and request jitter.
- **Robust Storage:** SQLite-backed raw extraction vault enabling offline inspection and automated deduplication via SHA-256 detection.
- **Incremental Crawls:** Conditional HTTP metadata fetch patterns (`If-None-Match`, `If-Modified-Since`) yielding automatic FTS / Embedding deltas on subsequent runs.
- **Hybrid Search Engine:** SQLite FTS5 Keyword querying intertwined semantically with sentence-transformers-driven ChromaDB Vectors.
- **Robust API Service:** A unified FastAPI service managing crawl job invocations, tracking pipeline telemetry, returning documents, and serving search requests.
- **Database Maintenance:** Automated vacuum, automated FTS/embedding repair routines, and structured data integrity validations via CLI.

## Architecture

```text
       Crawl Manager
             │
     Crawler (Playwright)
             │
   Storage (SQLite raw / dedupe)
             │
     Indexer (FTS & Chroma)
             │
       Hybrid Search
             │
          FastAPI
```

## Installation

```bash
# Clone the repository
git clone https://github.com/.../webcrawler-indexer.git
cd webcrawler-indexer

# Bootstrap isolated environment
python3 -m venv .venv
source .venv/bin/activate
# or .venv\Scripts\activate on Windows

# Install Python requirements
python -m pip install -r requirements.txt

# Install Playwright binaries for the crawler
python -m playwright install chromium
```

## Quick Start

Initialize the crawl and indices entirely straight from the console.

```bash
# Bootstrap incremental crawler locally
python main.py crawl

# Pre-compute and sync full FTS/Embeddings indices
python main.py index

# Launch the integrated Search API
python main.py serve
```

## CLI Commands

- `python main.py config` - Preview parsed settings
- `python main.py crawl` - Triggers asynchronous sync pipeline
- `python main.py index` - Performs incremental indexing
- `python main.py reindex` - Hard rebuild of indices entirely 
- `python main.py search "<query>"` - Inspect top hit console searches
- `python main.py api` / `serve` - Start Uvicorn frontend 
- `python main.py verify` - Diagnose SQLite to Chroma consistency
- `python main.py repair` - Resynchronize orphaned index relations
- `python main.py vacuum` - Compact DB and perform integrity scans

## API Endpoints

All APIs listen on localhost:8000.

- `GET /health` : Rapid availability check.
  `{ "status": "ok" }`
- `GET /stats` : Check operational metrics overview.
- `GET /metrics` : Detailed runtime latency accumulators and job counters.
- `GET /search?q=<query>&k=5` : Search payload return.
- `POST /crawl` : Remote orchestration trigger. 
  `{ "seeds": ["https://foo.com/"] }`
- `GET /crawl` : Historical job tracking.
- `GET /crawl/{id}` : Live inspection on active synchronization fetches.
- `GET /crawl/{id}/results` : Final granular categorization of URLs affected (new / updated / unchanged / duplicate / failed / skipped).
- `GET /documents` : Enumerable document traversal payload.
- `GET /documents/{id}` : Payload extracting direct context for display logic.

## Configuration

Control runtime configuration uniformly out of `config.yaml`:
- **seeds**: Base URIs the frontier executes initially
- **allowed_domains**: Permissible host validations
- **max_depth** / **max_pages**: Hard traversal limit guardrails
- **concurrency (global / per_domain)**: Asynchronous task semaphores
- **politeness (min_delay_seconds / user_agent)**: Domain-local lock throttling
- **fetch / playwright**: Stabilizations timeouts and wait conditions
- **scraper**: Text length heuristics gating noise ingestion
- **indexing**: Batch sizes over computationally heavy embedding transformations
- **embedding_model**: Target locally cached HuggingFace Transformer name

## Project Structure

- `main.py` - Core console CLI routing 
- `validate.py` - Isolated synthetic verification tests
- `src/`
    - `api.py` - FastAPI declaration routes 
    - `config.py` - Validated AppConfig schema loading 
    - `crawl_manager.py` - Orchestration pipeline and job DB synchronization
    - `crawler.py` - Playwright runner dispatching async fetches
    - `frontier.py` - Breadth URL traversal management 
    - `indexer.py` - Synchronizes SQLite records to FTS Virtual Tables & Chroma Vectors
    - `logging_utils.py` - Structured Deduplication Logger intercept 
    - `maintenance.py` - Verify / Repair / Vacuum commands
    - `metrics.py` - Persistent registry counting latencies
    - `scraper.py` - Trafilatura abstraction over retrieved raw html
    - `search.py` - Hybrid algorithmic synthesis class mapping keyword & semantic ranks
    - `storage.py` - SQLite operations vault handling structural mutations and deduplication mechanisms
