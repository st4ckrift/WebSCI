# WebSCI guide

Everything the tool does, from the first crawl to the REST API.

- [1. Install and check](#1-install-and-check)
- [2. Your first crawl](#2-your-first-crawl)
- [3. Choosing what gets crawled](#3-choosing-what-gets-crawled)
- [4. JavaScript sites](#4-javascript-sites)
- [5. Extracting fields](#5-extracting-fields)
- [6. Searching](#6-searching)
- [7. Browsing and exporting](#7-browsing-and-exporting)
- [8. Re-crawling and resuming](#8-re-crawling-and-resuming)
- [9. Settings](#9-settings)
- [10. REST API](#10-rest-api)
- [11. Maintenance and data](#11-maintenance-and-data)
- [12. Crawling responsibly](#12-crawling-responsibly)
- [13. Troubleshooting](#13-troubleshooting)
- [14. Upgrading from 1.0](#14-upgrading-from-10)

## 1. Install and check

Follow [the install steps in the README](README.md#install), then run:

```console
$ websci doctor
ok   Chromium for JavaScript pages
No crawl data here yet.
```

Before your first crawl, `doctor` can only check for Chromium. Afterwards it checks the search indexes too.

Every command accepts these options, before or after the command name:

| Option | Meaning |
| :-- | :-- |
| `--project DIR` | Folder holding `config.yaml`, `data/` and `chroma_db/`. Default: the current folder |
| `--config FILE` | Use this config file. Data then lives beside it |
| `-v`, `-vv` | Show log messages, or debug messages |

`websci <command> --help` lists the options of one command. With `python main.py`, the default project folder is the checkout.

## 2. Your first crawl

```console
$ websci crawl quotes.toscrape.com --max-pages 8 --max-depth 1
      new https://quotes.toscrape.com/
  skipped https://quotes.toscrape.com/login (extraction_below_min_text_length)
      new https://quotes.toscrape.com/tag/change/page/1/
      new https://quotes.toscrape.com/tag/deep-thoughts/page/1/
      new https://quotes.toscrape.com/tag/thinking/page/1/
      new http://quotes.toscrape.com/author/Albert-Einstein/
      new https://quotes.toscrape.com/tag/world/page/1/
      new http://quotes.toscrape.com/author/J-K-Rowling/

Crawl a368c9ad49bf completed in 28.7s: 7 new, 0 updated, 0 unchanged, 0 duplicate, 1 skipped, 0 failed
39 URLs left. Continue with: websci crawl --resume a368c9ad49bf --max-pages N
Search with: websci search "your question"
```

A bare host gets `https://` added. The crawl stores pages and then indexes them. Add `--no-index` to skip indexing and run `websci index` later.

| Result | Meaning |
| :-- | :-- |
| `new` | Stored for the first time |
| `updated` | The text, title or fields changed |
| `unchanged` | Same as last time (shown only with `-v`) |
| `duplicate` | Stored, but another URL has identical text |
| `skipped` | Deliberately not stored. The reason is in brackets |
| `failed` | Could not be fetched |

`a368c9ad49bf` is the job ID. `websci jobs a368c9ad49bf` lists what was skipped or failed and why.

Press Ctrl+C to stop. What was fetched is kept, and `websci crawl --resume` continues.

## 3. Choosing what gets crawled

```bash
websci crawl https://example.com --max-depth 2 --max-pages 100
websci crawl https://example.com https://example.org
websci crawl https://example.com -d example.com,docs.example.com
```

| Option | Meaning |
| :-- | :-- |
| `--max-depth N` | Link hops from the start URLs. `0` fetches only the start URLs |
| `--max-pages N` | Stop after this many pages. Skipped pages count, failed ones do not |
| `-d`, `--allowed-domain` | Hosts that may be visited. Replaces the default, so include the start host |
| `--delay SECONDS` | Minimum time between requests to one site |
| `--render MODE` | See [JavaScript sites](#4-javascript-sites) |
| `--select NAME=CSS` | See [Extracting fields](#5-extracting-fields) |

By default the crawler stays on the hosts of the URLs you give. `www.example.com` and `example.com` count as one site; other subdomains do not. A redirect to a host outside the list is not followed. Links to files such as PDFs and images are ignored.

Without URLs, `websci crawl` uses `seeds` from `config.yaml`.

## 4. JavaScript sites

| `--render` | Behaviour |
| :-- | :-- |
| `auto` (default) | Plain HTTP first. Chromium only if the page has scripts and too little text, or a field rule matched nothing |
| `always` | Every page goes through Chromium. Slower |
| `never` | Never start a browser |

In `auto` mode, a site where Chromium keeps paying off is soon fetched with Chromium directly.

If a page has plenty of text in its HTML and loads the part you want with JavaScript, `auto` cannot tell. Use `--render always`.

`inspect` shows both views of one page without storing anything:

```console
$ websci inspect https://quotes.toscrape.com/js/ --select first=span.text
──────────────────────────────── plain HTTP ────────────────────────────────
Status    200   https://quotes.toscrape.com/js/
Title     Quotes to Scrape
HTML      5,806 characters
Text      29 characters, 5 links
Quotes to Scrape Login Next →
───────────────────────────────── browser ──────────────────────────────────
Status    200   https://quotes.toscrape.com/js/
Title     Quotes to Scrape
HTML      8,940 characters
Text      1,134 characters, 5 links
Field     first = “The world as we have created it is a process of our thinking. ...
```

## 5. Extracting fields

For one-off use, pass selectors on the command line. `@attr` reads an attribute instead of the text:

```bash
websci crawl https://example.com --select price=.price --select image=img.main@src
```

To keep rules, put them in `config.yaml`:

```yaml
extract:
  - match: "https://example.com/products/*"
    fields:
      price: ".price"
      image: {selector: "img.main", attr: src}
      tags: {selector: ".tag", all: true}
```

- `match` is a URL pattern where `*` matches anything, including `/`. Leave it out to match every page.
- `all: true` collects every match as a list. Otherwise you get the first.
- Relative `href` and `src` values become full URLs.
- A page with at least one matched field is stored even if its text is short.
- `--select` wins over a configured field with the same name.
- Changing the rules makes the next crawl download pages in full again.

Test selectors with `websci inspect URL --select name=css` before a long crawl.

## 6. Searching

```bash
websci search "what did Einstein say about miracles"
websci search miracles -k 3 --explain
websci search miracles --json
```

Two searches run and their rankings are combined (Reciprocal Rank Fusion):

- Keyword search looks for pages with all your words, and falls back to any of them.
- Meaning search compares your query with chunks of each page, so it can find pages that use different words.

`-k` sets how many results you get (default 10). `--explain` adds the rank from each search:

```text
   score 0.0328 | keyword rank 1 | meaning rank 1 | similarity 0.297
```

Loading the model takes several seconds in each `websci search` run. `websci serve` loads it once, on the first search.

If you expect more meaning-based matches, lower `search.min_similarity`. If unrelated pages appear, raise it.

## 7. Browsing and exporting

```bash
websci pages                        # ID, title, URL
websci pages --domain example.com
websci show 3                       # or: websci show https://example.com/page
websci export -o pages.csv          # format follows the file name
websci export --format jsonl        # to the terminal or a pipe
websci export --job a368c9ad49bf -o job.md
websci export --domain example.com -o site.jsonl
```

Each record has `url`, `title`, `author`, `published`, `fetched_at`, `text` and your fields. JSONL nests them under `fields`. CSV gives each field a column (prefixed `field_` if it clashes with a built-in name) and joins lists with `; `.

CSV cells starting with `=`, `+`, `-` or `@` get a leading `'`, so a spreadsheet does not run web text as a formula.

## 8. Re-crawling and resuming

Run the same `crawl` command again to refresh. The crawler sends the saved `ETag` and `Last-Modified` values, and compares text when the server sends neither. A page that now returns 404 or 410 is marked deleted and leaves search and export. A crawl only notices this for URLs it reaches again.

```bash
websci jobs                         # every crawl, newest first
websci jobs a368c9ad49bf            # its skipped and failed URLs
websci crawl --resume               # latest unfinished crawl
websci crawl --resume a368c9ad49bf --max-pages 100
```

A resumed crawl keeps its original depth, domains, render mode and field rules. If it stopped at the page limit, give a higher `--max-pages`.

Only one crawl runs at a time per project folder. If a crawling process is killed, the next command releases its job.

Timeouts, connection errors, HTTP 429 and 5xx are retried with growing delays, honouring `Retry-After`. Other errors are not.

## 9. Settings

`websci init` writes a commented `config.yaml`. The file and every line in it are optional. Command-line options override it, and `websci config` prints the result.

| Setting | Default | Meaning |
| :-- | :-- | :-- |
| `seeds` | `[]` | Start URLs when none are given |
| `allowed_domains` | `[]` | Hosts that may be visited. URLs on the command line replace it. Required for the API |
| `max_depth` | `3` | Link hops from a start URL |
| `max_pages` | `500` | Pages per crawl |
| `render` | `auto` | `auto`, `always` or `never` |
| `concurrency.global` | `5` | Pages in flight at once |
| `concurrency.per_domain` | `2` | Pages in flight per site |
| `politeness.min_delay_seconds` | `1.5` | Gap between requests to one site. A longer `Crawl-delay` in `robots.txt` wins, up to 60 s |
| `politeness.user_agent` | `WebSCI/2.0 (+repo URL)` | How you identify yourself |
| `fetch.timeout_seconds` | `20` | HTTP request timeout |
| `fetch.robots_timeout_seconds` | `10` | `robots.txt` timeout |
| `fetch.jitter_seconds` | `0.5` | Random extra delay, up to this |
| `fetch.max_retries` | `2` | Retries for temporary errors |
| `fetch.max_bytes` | `5000000` | Larger pages are skipped |
| `playwright.wait_until` | `domcontentloaded` | `commit`, `domcontentloaded`, `load` or `networkidle` |
| `playwright.navigation_timeout_ms` | `30000` | Browser page timeout |
| `playwright.stabilization_delay_ms` | `1000` | Extra wait for scripts to finish |
| `scraper.min_text_length` | `200` | Shorter pages are not stored (their links are still followed) |
| `extract` | `[]` | [Field rules](#5-extracting-fields) |
| `indexing.embedding_batch_size` | `32` | Chunks embedded per batch |
| `embedding_model` | `all-MiniLM-L6-v2` | Any sentence-transformers model. Changing it re-embeds everything |
| `search.min_similarity` | `0.2` | Cut-off for meaning matches |

## 10. REST API

```bash
websci serve                        # http://127.0.0.1:8000, interactive docs at /docs
websci serve --port 9000
```

The API reads `config.yaml` when it starts. It only crawls hosts in `allowed_domains`, so set that first:

```yaml
allowed_domains: [quotes.toscrape.com]
```

| Endpoint | Method | Returns |
| :-- | :-- | :-- |
| `/health` | GET | `{"status": "ok"}` |
| `/crawl` | POST | Starts `{"seeds": [...]}` or resumes `{"resume_job_id": "..."}` |
| `/crawl` | GET | All crawl jobs |
| `/crawl/{id}` | GET | Status and counts |
| `/crawl/{id}/results` | GET | URLs grouped by result |
| `/search?q=...&k=10` | GET | Results (`k` up to 100) |
| `/documents?page=1&page_size=20` | GET | Stored pages |
| `/documents/{id}` | GET | One page with text and fields |
| `/stats` | GET | Page and vector counts, settings |
| `/metrics` | GET | Counters and average timings |

```bash
curl -X POST localhost:8000/crawl -H "Content-Type: application/json" \
  -d '{"seeds": ["https://quotes.toscrape.com/"]}'
curl "localhost:8000/search?q=friendship&k=3"
```

Errors: `400` bad request, `404` unknown job or page, `409` a crawl is already running.

The API has no authentication. Keep it on `127.0.0.1`. If you use `--host` to expose it, put it behind something that checks who is calling.

## 11. Maintenance and data

| Path | Contents |
| :-- | :-- |
| `data/db.sqlite` | Pages, crawl history, keyword index |
| `data/raw/` | Original HTML |
| `chroma_db/` | Vector index |

```bash
websci index                        # embed new and changed pages
websci index --rebuild              # embed everything again
websci doctor                       # check Chromium and both indexes
websci doctor --fix                 # repair the indexes
websci vacuum                       # compact the database
```

To start over, delete `data/` and `chroma_db/`. To back up, copy both while no crawl is running.

For an offline machine, run one crawl or `websci index` while online so the model is cached, and set `HF_HUB_OFFLINE=1`.

## 12. Crawling responsibly

- Check the site's terms before crawling it, and whether it offers an API or data download.
- Keep the delay. Raise it for small sites.
- Put a way to reach you in `politeness.user_agent`, so an operator can contact you instead of blocking you.
- WebSCI obeys `robots.txt`. If the file returns a server error, the site is not crawled until it loads.
- Stored pages can contain personal data. Treat `data/` accordingly.

## 13. Troubleshooting

| Message | What to do |
| :-- | :-- |
| `Chromium is not available` | `playwright install chromium`, or use `--render never`. On Linux, `playwright install-deps chromium` adds system libraries |
| `No pages were stored` | Run `websci jobs <id>` to see the reasons |
| `skipped (extraction_below_min_text_length)` | The page has little text. Try `--render always`, add a field rule, or lower `scraper.min_text_length` |
| `skipped (robots_disallowed)` | The site asks crawlers not to fetch it |
| `skipped (redirected_off_site)` | Add the destination host with `-d` |
| `skipped (not_html)` / `(too_large)` | Not a web page, or bigger than `fetch.max_bytes` |
| `failed (HTTP 403)` | The site refuses the request |
| `failed (dns_failure)` | Check the address and your connection |
| `A crawl is already running` | Wait for it, or stop that process |
| `already reached max_pages` | Resume with a higher `--max-pages` |
| `Keyword results only` | Run `websci index`. The message gives the cause |
| `Pages were stored but not embedded` | Usually the model could not download. Run `websci index` once online |
| `No allowed_domains are configured` | Add them to `config.yaml` (API only) |
| `Nothing has been crawled here yet` | Run from the folder you crawled in, or pass `--project` |

Add `-v` or `-vv` to any command to see what it is doing.

## 14. Upgrading from 1.0

Install 2.0 and point it at the same folder. Stored pages are kept.

- The first `index` or `crawl` re-embeds all pages into the new chunked index, then removes the old one.
- The first re-crawl downloads each page in full once.
- The old crawl queue is not carried over. Finish any half-done 1.0 crawl by starting it again.
- Your `config.yaml` still works, including `retries.max_retries`. If it has the old placeholder `user_agent`, replace it.

| 1.0 | 2.0 |
| :-- | :-- |
| `crawl`, then `index` | `crawl` does both |
| `compare-render` | `inspect` |
| `verify`, `repair` | `doctor`, `doctor --fix` (old names still work) |
| `reindex`, `api` | Still work |
| `frontier-demo`, `crawl-demo`, `storage-demo` | Removed (two of them erased the crawl queue) |

API differences: resuming keeps the same job ID and needs no `seeds`, and job statistics include `pending`.
