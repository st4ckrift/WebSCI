# WebCrawler Indexer

WebCrawler Indexer is a phased crawler project that discovers pages, renders them with Playwright, extracts clean text, and stores crawl state in SQLite.

## Requirements

- Python 3.11+
- Chromium available through Playwright
- Internet access for crawling the configured seed sites

## Installation

From the project root:

```powershell
cd C:\Projects\WebSCI\webcrawler-indexer
python -m pip install -r requirements.txt
python -m playwright install chromium
```

## Configuration

Edit [`config.yaml`](./config.yaml) to set:

- `seeds`
- `allowed_domains`
- `max_depth`
- `max_pages`
- `concurrency`
- `politeness`
- `retries`
- `playwright`
- `scraper`
- `embedding_model`

The default configuration is already populated with:

- `https://fastapi.tiangolo.com/`
- `https://docs.python.org/3/`

## Usage

### Print the parsed configuration

```powershell
python main.py
python main.py config
```

### Run the frontier demo

Shows URL normalization, duplicate handling, batch retrieval, and retry transitions.

```powershell
python main.py frontier-demo
```

### Run the crawl

This loads seeds into the frontier, fetches pages with Playwright, extracts content, and saves raw HTML plus metadata.

```powershell
python main.py crawl
```

### Run the crawl demo

Runs a small controlled crawl and prints frontier and extraction details.

```powershell
python main.py crawl-demo
```

### Run the storage demo

Shows raw storage, content hashing, and duplicate detection behavior.

```powershell
python main.py storage-demo
```

### Compare HTTP vs rendered HTML

Compares a direct HTTP fetch with Playwright-rendered output.

```powershell
python main.py compare-render
python main.py compare-render https://quotes.toscrape.com/js/
```

## Project Layout

```text
webcrawler-indexer/
├── config.yaml
├── requirements.txt
├── DECISIONS.md
├── main.py
├── data/
│   └── raw/
├── chroma_db/
└── src/
    ├── __init__.py
    ├── config.py
    ├── frontier.py
    ├── crawler.py
    ├── scraper.py
    ├── storage.py
    ├── indexer.py
    ├── search.py
    └── api.py
```

## What It Does

- Stores crawl state in SQLite
- Reuses a Playwright browser instance during crawls
- Respects robots.txt and politeness delays
- Extracts clean text with `trafilatura`
- Discovers new links with `BeautifulSoup`
- Deduplicates stored content by hash

## Notes

- Crawl state is persisted under `data/db.sqlite`.
- Raw HTML and metadata are written under `data/raw/`.
- Later phases will add indexing, embeddings, search, and API layers.

