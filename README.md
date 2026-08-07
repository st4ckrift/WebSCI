# WebSCI (Web Crawler & Search Indexer)

WebSCI is an enterprise-grade, asynchronous web crawler, content extractor, and hybrid search engine. It discovers web pages concurrently, renders dynamic JavaScript single-page applications (SPAs) via headless Playwright Chromium, extracts clean text content using Trafilatura, maintains incremental state with HTTP conditional headers and SHA-256 content hashes, and powers multi-modal search via SQLite FTS5 (BM25 keyword search) and ChromaDB (dense vector embeddings).

---

## Key Features

- **CLI-First & Configurable Execution**: Supply target seed URLs directly via command line arguments (`python main.py crawl https://example.com`) or load environment settings from `config.yaml`.
- **Dynamic JavaScript Rendering**: Headless browser automation using Playwright Chromium with custom wait conditions and stabilization delays for heavy client-rendered Web apps.
- **Asynchronous Frontier Management**: Breadth-first URL traversal with domain politeness delays, per-domain concurrency semaphores, rate limiting, and configurable depth limiters.
- **Incremental Crawling & Conditional Fetching**: Smart re-crawling leveraging `If-None-Match` (ETags) and `If-Modified-Since` HTTP headers to yield HTTP 304 responses when pages have not changed, skipping redundant downloads and embedding recalculations.
- **Raw Storage Vault & Deduplication**: SQLite-backed document store paired with raw HTML compression, metadata retention, and SHA-256 hash collision detection.
- **Hybrid Search Engine**: Reciprocal Rank Fusion (RRF) combining sparse BM25 text rank (SQLite FTS5) and dense semantic vector similarity (`all-MiniLM-L6-v2` via ChromaDB).
- **Production REST API**: Built on FastAPI with asynchronous background crawl jobs, live telemetry tracking, document inspection, and unified search endpoints.
- **Database Maintenance Suite**: CLI utilities for index integrity checks (`verify`), orphaned document repair (`repair`), and WAL database compaction (`vacuum`).

---

## Architecture & Data Flow

```text
┌────────────────┐     ┌────────────────┐     ┌────────────────┐
│   CLI / API    │ ──> │  URL Frontier  │ ──> │ Playwright DOM │
└────────────────┘     └────────────────┘     └────────────────┘
                                                       │
┌────────────────┐     ┌────────────────┐              ▼
│ Hybrid Search  │ <── │  FTS5 & Vector │ <── ┌────────────────┐
│  (RRF Engine)  │     │    Indexers    │     │  Trafilatura   │
└────────────────┘     └────────────────┘     │   Scraper &    │
        │                                     │  Page Storage  │
        ▼                                     └────────────────┘
┌────────────────┐
│  FastAPI REST  │
└────────────────┘
```

1. **Frontier**: Queue management tracks pending, done, and skipped URLs. Respects `max_depth`, `max_pages`, and `allowed_domains`.
2. **Fetcher**: Uses Playwright Chromium to fetch and evaluate complete rendered HTML.
3. **Scraper**: Filters boilerplate (headers, footers, scripts) using Trafilatura to extract primary body text and outbound hyper-links.
4. **Storage**: Stores raw HTML and extracted document records in SQLite (`data/db.sqlite`). Computes SHA-256 hashes to prevent indexing duplicates.
5. **Indexer**: Generates SQLite FTS5 inverted text index and computes 384-dimensional vector embeddings stored in ChromaDB (`chroma_db/`).
6. **Search & API**: Exposes CLI search and FastAPI REST services executing Reciprocal Rank Fusion.

---

## Installation & Setup

### Prerequisites

- **Python**: 3.10 or higher
- **Operating System**: Linux, macOS, or Windows

### Step-by-Step Setup

1. **Clone Repository & Navigate to Directory**:
   ```bash
   git clone https://github.com/your-org/WebSCI.git
   cd WebSCI
   ```

2. **Create Virtual Environment**:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   # Windows PowerShell: .venv\Scripts\Activate.ps1
   ```

3. **Install Dependencies**:
   ```bash
   pip install --upgrade pip
   pip install -r requirements.txt
   ```

4. **Install Playwright Browsers**:
   ```bash
   python -m playwright install chromium
   ```

---

## Quick Start Guide

### Option 1: Crawl Target URL Directly via Command Line (No Config Edit Required)

You can crawl any website directly by specifying the target URL on the command line. WebSCI automatically extracts the allowed domain from the URL and applies runtime overrides:

```bash
# Crawl target URL up to 2 levels deep, max 30 pages
python main.py crawl https://fastapi.tiangolo.com/ --max-depth 2 --max-pages 30

# Build hybrid indexes (FTS5 + Vector Embeddings)
python main.py index

# Execute a hybrid search query
python main.py search "async dependency injection" --k 5
```

### Option 2: Crawl Using Config File (`config.yaml`)

Edit `config.yaml` with your target seeds and limits, then execute standard commands:

```bash
# Run crawler using config.yaml settings
python main.py crawl

# Incremental indexing
python main.py index

# Launch the FastAPI REST service
python main.py serve
```

---

## Command Line Usage Guidelines

WebSCI provides a comprehensive CLI interface in `main.py`.

### 1. `crawl` — Asynchronous Web Crawler

Initiates a web crawl session. Accepts target seed URLs and parameters as command-line arguments, or falls back to `config.yaml`.

#### Syntax
```bash
python main.py crawl [urls...] [options]
```

#### Arguments & Flags
- `urls...` *(positional)*: One or more seed URLs to crawl.
- `-u, --url <URL>`: Target seed URL (can be specified multiple times).
- `-s, --seed <URL>`: Seed URL alias (can be specified multiple times).
- `--seeds <URL1,URL2>`: Comma-separated list of seed URLs.
- `--max-depth <N>`: Maximum depth allowed for link traversal.
- `--max-pages <N>`: Maximum total number of pages to process.
- `-d, --allowed-domain <DOMAIN>`: Allowed domain host filter (can be specified multiple times).
- `--allowed-domains <D1,D2>`: Comma-separated list of allowed domains.
- `--config <PATH>`: Custom path to YAML configuration file (default: `config.yaml`).

#### Usage Examples
```bash
# Crawl a single target URL
python main.py crawl https://docs.python.org/3/

# Crawl multiple URLs with explicit depth and page count limits
python main.py crawl https://docs.python.org/3/ https://fastapi.tiangolo.com/ --max-depth 2 --max-pages 100

# Crawl using flags for seeds and explicit domain filter
python main.py crawl -u https://news.ycombinator.com/ -d news.ycombinator.com --max-pages 50

# Crawl using comma-separated seed list
python main.py crawl --seeds https://docs.python.org/3/,https://fastapi.tiangolo.com/
```

---

### 2. `config` — Preview Effective Configuration

Prints the parsed runtime configuration object, reflecting any command-line overrides without starting a crawl.

#### Usage Examples
```bash
# View default config loaded from config.yaml
python main.py config

# View effective configuration when overriding seed URL and limits
python main.py config https://example.com/ --max-depth 4 --max-pages 250
```

---

### 3. `index` & `reindex` — Build & Sync Search Indexes

Generates or updates FTS5 keyword indices in SQLite and dense vector embeddings in ChromaDB.

#### Usage Examples
```bash
# Incremental indexing (indexes only newly crawled or updated pages)
python main.py index

# Rebuild all indices from scratch (clears and regenerates vector collection)
python main.py index --rebuild
# or
python main.py reindex
```

---

### 4. `search` — Hybrid Search Engine

Executes a hybrid search query using SQLite FTS5 (BM25) and ChromaDB vector similarity fused with Reciprocal Rank Fusion (RRF).

#### Syntax
```bash
python main.py search "<query>" [--k N]
```

#### Usage Examples
```bash
# Search top 10 results for a query
python main.py search "asynchronous web framework"

# Limit output to top 3 results
python main.py search "sqlite full text search" --k 3
```

---

### 5. `compare-render` — Test Dynamic Rendering

Compares raw HTTP response content against JavaScript DOM output rendered by Playwright for a given URL. Useful for diagnosing dynamic SPA rendering behavior.

#### Usage Examples
```bash
# Compare rendering on default test URL
python main.py compare-render

# Compare rendering for a specific target URL
python main.py compare-render https://quotes.toscrape.com/js/
python main.py compare-render -u https://react.dev/
```

---

### 6. `api` / `serve` — Launch REST API Server

Starts the Uvicorn ASGI web service hosting the REST API endpoints on `http://127.0.0.1:8000`.

#### Usage Examples
```bash
python main.py serve
# or
python main.py api
```

---

### 7. Maintenance Commands

WebSCI includes administrative tools for database integrity and performance tuning.

```bash
# Verify SQLite records against ChromaDB vector document consistency
python main.py verify

# Repair orphaned vector index records or out-of-sync documents
python main.py repair

# Reindex FTS tables, vacuum SQLite WAL database file, and optimize storage
python main.py vacuum
```

---

### 8. Pipeline Demonstrations

Runs isolated component demonstrations:

```bash
python main.py frontier-demo   # Demonstrates URL normalization and frontier queue logic
python main.py crawl-demo      # Executes synthetic crawl pipeline simulation
python main.py storage-demo    # Demonstrates database inserts, extraction, and deduplication
```

---

## Configuration Reference (`config.yaml`)

Runtime parameters are declared in `config.yaml`. Any parameters can be overridden at runtime via CLI arguments.

```yaml
# Target seed URLs to initiate crawling
seeds:
  - https://fastapi.tiangolo.com/
  - https://docs.python.org/3/

# Permissible host domains to prevent off-site crawling
allowed_domains:
  - fastapi.tiangolo.com
  - docs.python.org

# Crawl depth limit (0 = seed page only)
max_depth: 3

# Maximum total pages to fetch across all seeds
max_pages: 500

# Concurrency semaphores
concurrency:
  global: 5         # Total simultaneous requests across all domains
  per_domain: 2     # Simultaneous requests per host domain

# Politeness and rate limiting
politeness:
  min_delay_seconds: 1.5
  user_agent: "WebCrawlerIndexer/0.1 (+contact: your-email@example.com)"

# HTTP request retry policy
retries:
  max_retries: 2

# HTTP fetcher settings
fetch:
  robots_timeout_seconds: 10.0
  jitter_seconds: 0.5

# Playwright browser rendering configuration
playwright:
  wait_until: "domcontentloaded"   # DOM lifecycle event (load, domcontentloaded, networkidle)
  navigation_timeout_ms: 30000     # Browser navigation timeout
  stabilization_delay_ms: 1000     # Wait delay for JS execution after load

# Scraper text length threshold
scraper:
  min_text_length: 200             # Minimum character count to accept document

# Indexing & Vector Embeddings
indexing:
  embedding_batch_size: 32         # Batch size for sentence-transformers encoding

embedding_model: "all-MiniLM-L6-v2" # HuggingFace embedding model name
```

---

## REST API Reference

The FastAPI service runs on `http://localhost:8000`.

| Endpoint | Method | Description |
| :--- | :--- | :--- |
| `/health` | `GET` | System health check endpoint. |
| `/stats` | `GET` | Indexed document counters, vector counts, and active configuration. |
| `/metrics` | `GET` | Granular performance accumulators, response latencies, and status metrics. |
| `/search` | `GET` | Execute hybrid search (`?q=query&k=10`). |
| `/crawl` | `POST` | Trigger asynchronous background crawl job (`{"seeds": [...]}`). |
| `/crawl` | `GET` | List all historical and active crawl jobs. |
| `/crawl/{id}` | `GET` | Inspect live status and progress of a specific crawl job. |
| `/crawl/{id}/results` | `GET` | Detailed categorized result breakdown for a finished crawl job. |
| `/documents` | `GET` | Paginated listing of all indexed documents (`?page=1&page_size=20`). |
| `/documents/{id}` | `GET` | Retrieve metadata and raw text for a specific document ID. |

### API Request & Response Examples

#### Start a Background Crawl Job
```bash
curl -X POST -H "Content-Type: application/json" \
  -d '{"seeds": ["https://fastapi.tiangolo.com/"]}' \
  http://localhost:8000/crawl
```
*Response*:
```json
{
  "job_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "status": "queued"
}
```

#### Query Hybrid Search API
```bash
curl -s "http://localhost:8000/search?q=dependency+injection&k=2"
```
*Response*:
```json
{
  "query": "dependency injection",
  "results": [
    {
      "title": "Dependencies - First Steps - FastAPI",
      "url": "https://fastapi.tiangolo.com/tutorial/dependencies/",
      "snippet": "FastAPI has a very powerful but intuitive Dependency Injection system...",
      "score": 0.032786,
      "fts_rank": 1,
      "vector_rank": 1
    }
  ],
  "count": 1,
  "time_ms": 45.2
}
```

---

## Incremental Synchronization & Hybrid Search Engine

### Incremental Crawling Logic
WebSCI minimizes bandwidth and GPU/CPU compute by keeping track of HTTP headers:
- Stores `ETag` and `Last-Modified` timestamps per URL in `data/db.sqlite`.
- On subsequent crawl runs, issues conditional GET requests containing `If-None-Match` and `If-Modified-Since`.
- Handles `304 Not Modified` responses instantly without downloading body bytes or re-embedding.
- Computes SHA-256 hashes of extracted text to detect identical content across different URLs.

### Reciprocal Rank Fusion (RRF)
Hybrid search results combine FTS5 BM25 keyword matching and dense vector similarity using RRF:

$$\text{RRF Score}(d) = \frac{1}{60 + \text{Rank}_{\text{FTS}}(d)} + \frac{1}{60 + \text{Rank}_{\text{Vector}}(d)}$$

This ensures that documents performing well in both exact term matching and conceptual semantic similarity rank at the top of results.

---

## Testing & Validation Suite

Run offline synthetic pipeline tests to verify crawler state machine, conditional HTTP fetches, incremental indexing, interrupt/resume capability, and database assertions:

```bash
python validate.py
```

Runs 13 automated assertions covering:
- New document ingestion
- HTTP 304 Not Modified handling
- Content mutation re-indexing
- Interrupted crawl resume safety
- Database relation consistency

---

## License

This project is licensed under the MIT License. See `LICENSE` for full details.
