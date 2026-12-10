# Command line

```bash
leanpage <command> [options]
python -m leanpage <command> [options]      # the same, without the script on PATH
```

## `leanpage install`

Downloads Chrome for this machine: Google's "Chrome for Testing" builds, the regular Chrome
packaged for automation, for Linux (x64, and ARM64 from Chrome 153 on), Windows and macOS.
Elsewhere, such as 32-bit ARM, install Chromium from the system's packages.

```bash
leanpage install                  # current stable Chrome
leanpage install 129              # the newest build of version 129
leanpage install 158.0.8127.107   # exactly this one
leanpage install beta             # or dev, canary
leanpage install --with-deps      # Linux: also the system libraries it needs (see below)
leanpage install --list           # what is installed
leanpage install --force          # download again
leanpage install --shell          # chrome-headless-shell instead of Chrome (see below)
```

Browsers go to `~/.cache/leanpage/browsers` on Linux, `%LOCALAPPDATA%\leanpage\browsers` on
Windows and `~/Library/Caches/leanpage/browsers` on macOS; `LEANPAGE_BROWSERS_PATH` chooses
another folder. Sessions use the newest browser there before any browser of the system;
`LEANPAGE_EXECUTABLE` or `executable=` still win over both. Delete a version's folder to
remove it.

Run it as the user who runs your sessions: the browser goes to that user's folder. With
`--with-deps`, when Chrome lacks system libraries, it prints the `sudo apt-get satisfy ...`
command that installs them (Debian and Ubuntu), or runs it when it already runs as root.

Chrome for Testing names itself only "Chromium" to pages; sessions report Chrome's own
brand list for the same version, as for headless Chrome.

`--shell` installs `chrome-headless-shell` instead: Chrome's old headless mode as a program of
its own. Its download is smaller and it is a lighter program, but it only runs headless
(`headless=False` shows no window), and its fingerprint differs from Chrome's: it lacks parts
of the browser that pages can look for, so sites that check can tell it from a regular Chrome.
Use it for sites that do not check, where start-up time and size matter. It is kept next to
Chrome, in `chrome-headless-shell-<version>-<platform>`; sessions use the newest browser there
of either kind, Chrome when both have the same version. Delete the shell's folder, or set
`LEANPAGE_EXECUTABLE`, to go back.

## `leanpage doctor`

Checks that this machine can render pages: finds the browser, starts it the way a session
would, reads its version, stops it. Prints a JSON report and exits with 0 when everything is
ready, 1 otherwise. `problems` lists what is wrong in plain words.

```bash
leanpage doctor
leanpage doctor --no-launch       # only look, do not start Chromium
```

Run it first on every new server, and in the health check of a container image.

## `leanpage get URL`

Loads a page in a session and prints its HTML: rendered, or with `--mode raw` as the server
sent it.

```bash
leanpage get https://example.com
leanpage get https://example.com -o page.html
leanpage get https://example.com --mode raw
leanpage get https://example.com --mode status
leanpage get https://example.com --mode full --wait-for ".price"
leanpage get https://example.com --mode http
leanpage get https://search.example/?q=chrome --stop-when ".result"
leanpage get https://example.com --wait-for ".price" --timeout 20
leanpage get https://example.com --screenshot page.png --full-page --viewport 1280x800
leanpage get https://example.com --pdf page.pdf
leanpage get https://example.com --eval "document.title"
leanpage get https://example.com --selector "h1"
leanpage get https://example.com/article --markdown
leanpage get https://example.com/report.pdf --mode raw --markdown
leanpage get https://example.com -H "Accept-Language: de" -H "X-Token: abc"
leanpage get https://example.com --proxy-file proxies.txt --retry 3
```

| Option | Meaning |
| --- | --- |
| `-o`, `--output FILE` | Write the HTML to a file instead of stdout. |
| `--mode` | `fast` (default), `full`, `raw`, `status`, `auto` or `http`. With `status`, the status code is printed instead of HTML. `http` needs `leanpage[http]`. See [speed.md](speed.md). |
| `--wait-until` | `commit`, `domcontentloaded`, `load`, `networkidle` or `settled`. Default: `domcontentloaded` in fast mode, `load` in full mode. |
| `--no-redirects` | Return a redirect as it is instead of following it. |
| `--wait-for CSS` | Wait until this selector appears. |
| `--stop-when CSS` | Read the page as soon as this selector matches and stop the rest of its loading. |
| `--humanize` | Look around the page with the mouse and the wheel, as a person does, before reading it. See [sessions.md](sessions.md#looking-around-first). |
| `--timeout SECONDS` | Per attempt. Default 30. |
| `--retry N`, `--retries N` | Extra attempts on failure. Default 0. |
| `--proxy PROXY` | One proxy. Default: `$LEANPAGE_PROXY`. |
| `--proxy-file FILE` | A file with one proxy per line, rotated. |
| `-H`, `--header "Name: value"` | A request header. Repeatable. |
| `-b`, `--cookie name=value` | A cookie for this address. Repeatable. |
| `--insecure` | Accept invalid TLS certificates. |
| `--all-resources` | Block no resource type: also load images, media and fonts, and in fast mode stylesheets. |
| `--viewport WxH` | Page size in CSS pixels. |
| `--screenshot PNG` | Save a screenshot. With `--full-page`, of the whole page. |
| `--pdf PDF` | Save the page as PDF. |
| `--eval JS` | Run JavaScript in the page and print its JSON result instead of the HTML. |
| `--selector CSS` | Print the text of matching elements as JSON. Needs the `parse` extra. |
| `--capture PATTERN` | Print the page's own responses whose URL matches (`*` wildcards) as JSON instead of the HTML. Repeatable. |
| `--extract SPEC` | Print what an extraction spec found, as JSON. The spec is JSON or a `.json` file; see [parsing.md](parsing.md). |
| `--markdown` | Print the page's main content as Markdown instead of the HTML, as `response.markdown()` gives it. A PDF gives its text, in raw or http mode and with `leanpage[pdf]`; see [parsing.md](parsing.md#pdfs). |

`--eval`, `--screenshot`, `--pdf`, `--viewport`, `--capture`, `--wait-for`, `--stop-when` and
`--humanize` need a rendered page: with `--mode raw`, `status` or `http` they end with exit code 2 before anything
is loaded.

A line on stderr reports what happened:

```
leanpage: HTTP 200; 0.42s; 2 attempts; via user@host:8080
```

Prefer `LEANPAGE_PROXY` over `--proxy` for a proxy with a password: command-line arguments
are visible to every user of the machine in the process list. The password is never printed.

### Exit codes

| Code | Meaning |
| --- | --- |
| 0 | A complete page with a status below 400. |
| 1 | The page was printed, but its status is 400 or more, or it was still loading at the timeout. |
| 2 | Nothing to print: timeout, proxy failure, invalid argument. The reason is on stderr. |
| 130 | Interrupted with Ctrl+C. |

## `leanpage fetch FILE`

Loads every address of a file (one per line, `#` for comments; `-` reads standard input), at
the same time up to `--concurrency`, and writes one JSON line per address as it finishes:

```bash
leanpage fetch urls.txt -o out.jsonl --concurrency 8
leanpage fetch urls.txt --mode fast --wait-for ".price" --text > pages.jsonl
cat urls.txt | leanpage fetch - --proxy-file proxies.txt --retries 2
```

```json
{"url": "https://shop.example/a", "status": 200, "final_url": "https://shop.example/a", "title": "A", "mode": "raw", "elapsed": 0.012, "transferred": 5321, "complete": true}
{"url": "https://shop.example/gone", "error": {"type": "NavigationError", "message": "net::ERR_NAME_NOT_RESOLVED"}}
```

The default mode is `auto`. `--text` adds the HTML, `--markdown` the main content as Markdown
(as `markdown`), `--capture PATTERN` the page's own API responses, `--extract SPEC` the fields a
spec picks (as `data`), `--humanize` renders every page and looks around it first. Progress goes
to standard error. The exit code is 0 when every address loaded, 1 otherwise. A page whose
Markdown could not be made (a PDF without `leanpage[pdf]`) has an `error` and counts as failed.

## `leanpage crawl URL`

Follows a site's links from an address and writes one JSON line per page, in the format of
`fetch`:

```bash
leanpage crawl https://example.com/ -o site.jsonl
leanpage crawl https://example.com/docs/ --max-pages 300 --max-depth 3 --allow "*/docs/*"
leanpage crawl https://example.com/ --scope domain --deny "*/login*" --robots --extract spec.json
```

| Option | Meaning |
| --- | --- |
| `--max-pages N` | Stop after this many pages. Default 1000. |
| `--max-depth N` | How many links away from the start to go. Default: no limit. |
| `--scope` | `host` (default): the start's host; `domain`: its subdomains too; `all`: anywhere. |
| `--allow PATTERN`, `--deny PATTERN` | Follow only, or never, addresses matching these `*` patterns. Repeatable. |
| `--robots` | Keep to the site's robots.txt, its Crawl-delay and `nofollow` pages. Off by default. |
| `--sitemaps` | Also start from every page the site's sitemaps list. |
| `--checkpoint FILE` | Keep the queue in FILE. Run the same command again after a stop to go on where it stopped; the output file is then appended to, not replaced. |

Every option of `fetch` works too: `--mode` (default `auto`), `--concurrency`, proxies,
`--extract`, `--capture`, `--text`, `--markdown`, `--stop-when`, `--humanize`. The last line on
stderr counts the pages and the failures. See [sessions.md](sessions.md#crawling-a-site).

With `--markdown` and `-o DIR`, `-o` names a folder instead: each page goes to a `.md` file in
it, and the JSON lines go to standard output, each with `file`, the file it wrote, instead of
`markdown`. Without `--markdown`, `-o` is the JSON Lines file as before.

```bash
leanpage crawl https://example.com/docs/ --markdown -o docs-md > pages.jsonl
```

A file is named after the page's address: its path with `/` as `_`, then its query
(`docs/intro.html` becomes `docs_intro.md`, `/` becomes `index.md`, a page on another host
starts with the host). Characters that are not letters, digits, `.`, `-` or `_` become `_`, and
names are cut at 100 characters. No two pages get the same name, in any case: the second one
gets `-2`, the next `-3`. Files from an earlier run are overwritten, except with `--checkpoint`,
where the run goes on from an earlier one and its files are kept.

```bash
leanpage crawl https://example.com/ --sitemaps --checkpoint crawl.state -o site.jsonl
# ... stopped with Ctrl+C, killed, or the machine restarted; then the same again:
leanpage crawl https://example.com/ --sitemaps --checkpoint crawl.state -o site.jsonl
```

## `leanpage sitemap URL`

Prints a site's addresses, one per line, without rendering: those its sitemaps list, then the
start page and its links that the sitemaps lack. See
[sessions.md](sessions.md#a-sites-addresses).

```bash
leanpage sitemap https://example.com/ > urls.txt
leanpage sitemap https://example.com/ --no-links --allow "*/blog/*" --limit 500
leanpage sitemap https://example.com/ | leanpage fetch - -o pages.jsonl
```

| Option | Meaning |
| --- | --- |
| `--limit N` | At most this many. Default 10000. |
| `--scope`, `--allow`, `--deny` | As for `crawl`. |
| `--no-links` | Only what the sitemaps list. |
| `-o FILE` | Write the list to a file instead of stdout. |
| `--proxy`, `--proxy-file`, `-H`, `--timeout`, `--insecure` | As for `get`. |

The last line on stderr counts the addresses. The exit code is 0 when there was at least one,
1 when there was none.

## `leanpage watch FILE`

Tells which pages of a list changed since the last run. The pages are remembered in a JSON
file next to the list (`urls.txt.watch.json`, or `--state FILE`); see
[sessions.md](sessions.md#watching-pages-for-changes).

```bash
leanpage watch urls.txt
leanpage watch urls.txt --json > changes.jsonl
leanpage watch urls.txt --mode http --all --no-diff
```

```text
changed   https://shop.example/terms
    -Returns are accepted within 30 days.
    +Returns are accepted within 14 days.
new       https://shop.example/privacy
```

| Option | Meaning |
| --- | --- |
| `--state FILE` | The file that remembers the pages. Default: the list's name with `.watch.json`. |
| `--mode` | `raw` (default) and `http` send conditional requests, which a server can answer with 304 and no body; other modes compare the content only. |
| `--content` | `markdown` (default): the main content; `text`: the whole body. |
| `--all` | Also list unchanged pages. |
| `--json` | One JSON line per page: `url`, `status`, `http_status`, `diff`, or `error`. |
| `--no-diff` | Print no diff. |
| `-c`, `--concurrency N` | Pages at a time. Default 4. |
| `--proxy`, `--proxy-file`, `-H`, `--timeout`, `--retry`, `--insecure` | As for `get`. |

The last line on stderr counts the pages per outcome. The exit code is 0 when nothing changed,
1 when a page changed or is new, and 2 when a page could not be loaded.

## `leanpage api URL`

Loads a page and lists the requests it made for its data, with their method, status and size,
and the command that reads one directly. Then the JSON the page carries in its own HTML for its
scripts (`__NEXT_DATA__`, `__NUXT_DATA__`, `window.__INITIAL_STATE__`, ...), a line per source
with its size in bytes; `response.page_data()` reads it, see
[parsing.md](parsing.md#page_data).

```bash
leanpage api https://shop.example/catalog --wait-for ".product"
leanpage api https://shop.example/catalog --json      # the responses themselves
```

```text
METHOD  STATUS KIND      SIZE  URL
GET     200    json      5321  https://shop.example/api/products?page=1

Read one directly, without rendering (a few milliseconds):
  leanpage get 'https://shop.example/api/products?page=1' --mode raw

JSON in the page itself, for its scripts (bytes):
  __NEXT_DATA__        48213
  __APOLLO_STATE__     12077
```

The exit code is 0 when it found either, 1 when it found neither. `--json` prints only the
captured responses.

## `leanpage serve`

Answers an HTTP API, so that programs in any language can use leanpage: `POST /fetch`,
`POST /batch` (JSON Lines as results arrive), `GET /health`, `GET /metrics` (Prometheus), and
Firecrawl's `POST /v2/scrape`, `/v2/batch/scrape`, `/v2/crawl` and `/v2/map`, for Firecrawl's
SDKs and tools.

```bash
LEANPAGE_TOKEN=change-me leanpage serve --port 8000 --proxy-file proxies.txt
curl -s localhost:8000/fetch -H "Authorization: Bearer change-me"      -d '{"url": "https://example.com", "extract": {"title": "h1"}}'
```

It listens on 127.0.0.1 unless `--host` says otherwise. Every endpoint, flag and answer is in
[serve.md](serve.md).

## `leanpage mcp`

A Model Context Protocol server on stdin and stdout, which an MCP client such as Claude Code,
Claude Desktop or Cursor starts: tools to read pages, pick data, list links and addresses,
take screenshots and work pages with clicks and forms. Private addresses are refused unless
`--allow-private` is given.

```bash
claude mcp add leanpage -- leanpage mcp
```

The tools, the client settings and the safety rules are in [mcp.md](mcp.md).

## `leanpage sweep`

Removes browser profiles left behind by processes that were killed. A profile whose owner is
alive is never touched. Without `--temp-dir` it looks where sessions would create theirs.

```bash
leanpage sweep
leanpage sweep --temp-dir /var/tmp/leanpage
```

Every Chromium start does this anyway; the command is for a cron job or for a look after an
incident. See [cleanup.md](cleanup.md).

## Commands of the interactive API

These need `pip install "leanpage[full]"` and are described in [browser-api.md](browser-api.md).

```bash
leanpage http URL                    # plain HTTP request, no browser
leanpage render URL --privacy        # a page with a generated privacy profile
leanpage render URL --auto-turnstile --turnstile-timeout 25
leanpage fingerprint --seed demo     # print the profile a seed generates
```
