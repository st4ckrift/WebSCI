# WebSCI

[![CI](https://github.com/st4ckrift/WebSCI/actions/workflows/ci.yml/badge.svg)](https://github.com/st4ckrift/WebSCI/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![Playwright](https://img.shields.io/badge/rendering-Playwright-2EAD33?logo=playwright&logoColor=white)
![SQLite FTS5](https://img.shields.io/badge/keyword-SQLite%20FTS5-003B57?logo=sqlite&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)

Crawl a website, keep its text and the fields you care about, and search it on your own machine.

```console
$ websci crawl quotes.toscrape.com --max-pages 8 --max-depth 1
      new https://quotes.toscrape.com/
  skipped https://quotes.toscrape.com/login (extraction_below_min_text_length)
      new https://quotes.toscrape.com/tag/change/page/1/
      ...
Crawl a368c9ad49bf completed in 28.7s: 7 new, 0 updated, 0 unchanged, 0 duplicate, 1 skipped, 0 failed

$ websci search "what did Einstein say about miracles" -k 2

1. Quotes to Scrape
   https://quotes.toscrape.com/
   ...without changing our thinking.” by Albert Einstein (about) Tags: change deep-thoughts...

2. Quotes to Scrape
   http://quotes.toscrape.com/author/Albert-Einstein/
   Albert Einstein Born: March 14, 1879 in Ulm, Germany Description: In 1879, Albert...
```

## Install

You need Python 3.11 or newer.

```bash
git clone https://github.com/st4ckrift/WebSCI.git
cd WebSCI
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install .
playwright install chromium        # only needed for JavaScript pages
```

On Linux without an NVIDIA GPU, install the much smaller CPU build of PyTorch first:

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu
```

The first crawl downloads the embedding model (`all-MiniLM-L6-v2`).

## Quick start

```bash
websci crawl https://example.com        # fetch, extract and index
websci search "your question"
websci export -o pages.csv
```

Data is written to `data/` and `chroma_db/` in the directory you run from.

## What it does

- Fetches several pages at once, waits between requests to one site and obeys `robots.txt`.
- Uses plain HTTP, and opens headless Chromium only for pages that need JavaScript.
- Extracts the main text with Trafilatura, plus any fields you describe with CSS selectors.
- On a re-crawl, skips unchanged pages (HTTP 304 or identical text) and marks removed ones.
- Searches by keyword (SQLite FTS5) and by meaning (chunked vector embeddings), ranked together.
- Exports to JSONL, CSV or Markdown, and serves a REST API.

## Commands

| Command | What it does |
| :-- | :-- |
| `websci init` | Write a commented `config.yaml` |
| `websci crawl URL...` | Crawl and index. `--resume` continues an unfinished crawl |
| `websci inspect URL` | Show what a crawl would get from one page |
| `websci search "..."` | Search. `--json`, `--explain` |
| `websci pages`, `websci show ID` | Browse stored pages |
| `websci export` | Write pages to JSONL, CSV or Markdown |
| `websci jobs [ID]` | Past crawls, and why URLs were skipped or failed |
| `websci index`, `doctor`, `vacuum` | Maintain the indexes and database |
| `websci serve` | REST API on `http://127.0.0.1:8000` (docs at `/docs`) |
| `websci config` | Print the effective settings |

`python main.py <command>` also works from a checkout.

## Documentation

- [guide.md](guide.md): every feature, every setting and troubleshooting.
- [CHANGELOG.md](CHANGELOG.md): what changed in 2.0, including upgrade notes.
- [DECISIONS.md](DECISIONS.md): why it works the way it does.

## Development

```bash
pip install -e ".[dev]"
ruff check .
pytest
```

The tests run a local web server and a stand-in for the embedding model, so they need no network or Chromium.

## License

[MIT](LICENSE)
