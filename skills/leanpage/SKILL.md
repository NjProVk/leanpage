---
name: leanpage
description: Load web pages through a real Chromium from the command line with leanpage - rendered HTML, Markdown-ready pages, screenshots, the JSON a page fetches, many pages or a whole site as JSON Lines. Use when a task needs the content of a web page that plain HTTP tools do not get right (pages built by JavaScript, sites that check for a browser), or to find a site's data API.
---

# leanpage on the command line

`leanpage` loads pages in a real Chromium and prints what came back. Install and check once:

```bash
pip install leanpage            # add "leanpage[parse]" for --selector
leanpage install                # a current Chrome for Testing, if the machine has no Chrome
leanpage doctor                 # JSON report; exit code 0 when ready
```

## One page

```bash
leanpage get URL                              # rendered HTML on stdout, a status line on stderr
leanpage get URL -o page.html
leanpage get URL --mode raw                   # the bytes the server sent: fastest, no rendering
leanpage get URL --mode status                # only the status code
leanpage get URL --wait-for ".price"          # wait for an element a script adds
leanpage get URL --eval "document.title"      # print a JavaScript value as JSON
leanpage get URL --selector "h1"              # texts of matching elements as JSON
leanpage get URL --extract '{"title": "h1", "links": ["a@href"]}'
leanpage get URL --screenshot page.png --full-page
leanpage get URL --capture "*/api/*"          # the page's own API responses as JSON
```

Choose the mode by what the page needs:

- `--mode raw` when the data is in the HTML the server sends (most articles, docs, sitemaps,
  JSON endpoints). Milliseconds, no rendering.
- default `fast` when scripts build the page: scripts run, images and fonts are skipped, the
  page is read once it is parsed. Add `--wait-for CSS` for content that arrives later.
- `--mode full` to read at the `load` event; `--wait-until networkidle` to wait for requests.

Exit codes: 0 a complete page below 400; 1 printed, but a status of 400 or more or still
loading at the timeout; 2 nothing to print (timeout, DNS, proxy, bad argument; reason on
stderr). Options that need a rendered page (`--eval`, `--screenshot`, `--wait-for`,
`--capture`) fail with 2 in raw mode.

## A page's data API

```bash
leanpage api URL --wait-for ".product"    # lists the JSON requests the page made, with sizes
leanpage get API_URL --mode raw           # then read the API directly
```

Prefer the API when there is one: it is structured, and a raw request takes milliseconds.

## Many pages, a site

```bash
leanpage fetch urls.txt -o out.jsonl --concurrency 8      # one JSON line per address
cat urls.txt | leanpage fetch - --text > pages.jsonl       # --text adds the HTML
leanpage crawl https://example.com/docs/ --max-pages 200 --allow "*/docs/*" -o site.jsonl
leanpage crawl https://example.com/ --robots --extract spec.json
```

Each line: `url`, `status`, `final_url`, `title`, `mode`, `elapsed`, `transferred`,
`complete`, and `data` / `captured` / `text` when asked; a failure is
`{"url": ..., "error": {"type": ..., "message": ...}}`. `fetch` and `crawl` default to
`--mode auto`: raw unless a script must build the page.

## Proxies, headers, retries

```bash
LEANPAGE_PROXY=http://user:pass@host:8080 leanpage get URL   # not --proxy: argv is visible
leanpage get URL --proxy-file proxies.txt --retry 3          # rotate, retry failures
leanpage get URL -H "Accept-Language: de" -b "session=abc"
leanpage get URL --timeout 60
```

## An HTTP API for other programs

```bash
LEANPAGE_TOKEN=secret leanpage serve --port 8000
curl -s localhost:8000/fetch -H "Authorization: Bearer secret" -d '{"url": "https://example.com", "mode": "raw"}'
```

It also answers Firecrawl's `/v2/scrape`, `/v2/crawl` and `/v2/map`, so Firecrawl's SDKs
work with `api_url="http://127.0.0.1:8000"`.

## In Python

When the task is code rather than a one-off fetch:

```python
from leanpage import Session

with Session() as session:
    response = session.get("https://example.com", wait_for="main")
    print(response.status_code, response.title)
    print(response.markdown())          # main content as Markdown
    print(response.links(internal=True))
```

Docs: https://njprovk.github.io/leanpage/ (CLI reference: docs/cli.md in the repository).
