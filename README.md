# leanpage

Load web pages through a real Chromium with the ease of an HTTP client.
Built for servers: one browser for the whole process, a different proxy per session, and
nothing left behind when you are done, or when your process is killed. Four modes trade
completeness for speed, down to the bare status code in a few milliseconds.

```python
from leanpage import Session

with Session(proxy="http://user:password@host:8080", timeout=30) as session:
    response = session.get("https://example.com")
    print(response.status_code)
    print(response.text)        # the HTML after the page's scripts ran
```

The same call with `asyncio`:

```python
import asyncio
from leanpage import AsyncSession

async def main():
    async with AsyncSession(proxy="http://user:password@host:8080") as session:
        response = await session.get("https://example.com")
        print(response.status_code, len(response.text))

asyncio.run(main())
```

## Why

Driving a headless browser from a long-running service usually ends in the same handful of
problems. leanpage exists to make them go away.

| The problem | What leanpage does |
| --- | --- |
| Browser processes pile up after crashes, timeouts and restarts | Every tab is closed, also on cancellation. Chromium and its helpers are stopped when the last session closes, at interpreter exit, and by a watchdog if Python is killed |
| `/tmp` fills with abandoned browser profiles | The profile is removed with the browser. Profiles orphaned by a killed process are recognised and swept |
| One browser per proxy eats the server's memory | One Chromium, one isolated context per session at about 2 MB each, at most `max_pages` tabs at a time |
| Proxies need a login, and each task needs its own | Any number of authenticated proxies side by side, no extension and no helper process |
| Proxies die, sites answer 429 | `ProxyPool` rotates, rests failing proxies and retries through another one. `Retry` and `RateLimit` do the rest |
| "It works on my laptop" | `leanpage doctor` tells you what is missing on the server, in words |
| A browser is too slow for bulk work | Pages are read as soon as their content exists, by default. `mode="raw"` fetches through Chromium's own network stack in a few milliseconds, as the same identity; `mode="status"` stops at the headers and never downloads the body. Tabs are reused between requests |
| A simple page load needs twenty lines of browser automation | `session.get(url)` returns status, headers and rendered HTML. Screenshot, PDF and your own JavaScript are options on the same call |

## Install

leanpage needs Python 3.11 or newer and an installed Chrome, Chromium or Edge.
It does not download a browser.

```bash
pip install leanpage                 # sessions: the only dependency is `websockets`
pip install "leanpage[parse]"        # + response.css() selectors
pip install "leanpage[full]"         # + the interactive browser API and plain-HTTP mode
```

On a Debian or Ubuntu server:

```bash
sudo apt install ./google-chrome-stable_current_amd64.deb   # or: sudo apt install chromium
pip install leanpage
leanpage doctor
```

`leanpage doctor` starts the browser once and reports what it found. If something is wrong
it says what, for example a missing system library or a sandbox that cannot start in a container.

## What a session gives you

```python
from leanpage import Session, ProxyPool, Retry

pool = ProxyPool.from_file("proxies.txt")          # one proxy per line, several formats

with Session(proxy=pool, retry=3, rate_limit=2, timeout=30) as session:
    response = session.get(
        "https://example.com/catalog",
        wait_for=".product",                       # wait for content a script inserts
        evaluate="document.querySelectorAll('.product').length",
        screenshot="full",
    )

response.status_code      # 200
response.text             # rendered HTML
response.result           # value of the evaluate script
response.screenshot       # PNG bytes
response.proxy            # "user@host:port" that served it; never the password
response.attempts         # 1 unless a retry was needed
response.complete         # False if the page was still loading at the timeout
```

Four modes decide how much of a browser a request uses:

```python
session.get(url, wait_for=".price")           # mode="fast": the page as soon as its content exists
session.get(url, mode="full")                 # the completely loaded page
session.get(api_url, mode="raw").json()       # no rendering: the server's bytes
session.get(url, mode="status").status_code   # only the status and headers; no body
```

- **Sessions** are isolated: own cookies, cache and proxy. Create as many as you have identities.
- **`Session`** blocks and can be used from many threads. **`AsyncSession`** is the same thing for
  `asyncio`. Both share one hidden Chromium.
- **`leanpage.get(url)`** is a one-shot for scripts: start, load, stop.
- **Familiar names** from requests, httpx, aiohttp and curl_cffi work: `response.status`,
  `reason`, `history`, `is_redirect`; `retries=`, `allow_redirects=` or `follow_redirects=`,
  `cookies=`, `base_url=`. See [Coming from another HTTP client](https://github.com/NjProVk/leanpage/blob/main/docs/sessions.md#coming-from-another-http-client).

| Topic | Read |
| --- | --- |
| All options, `Response`, waiting, timeouts, errors | [docs/sessions.md](https://github.com/NjProVk/leanpage/blob/main/docs/sessions.md) |
| Modes, measured speed, what makes a request cheap | [docs/speed.md](https://github.com/NjProVk/leanpage/blob/main/docs/speed.md) |
| Proxy formats, `ProxyPool`, rotation rules | [docs/proxies.md](https://github.com/NjProVk/leanpage/blob/main/docs/proxies.md) |
| `Retry`, `RateLimit`, crash recovery, queueing | [docs/reliability.md](https://github.com/NjProVk/leanpage/blob/main/docs/reliability.md) |
| Screenshots, PDF, JavaScript, CSS selectors | [docs/capture.md](https://github.com/NjProVk/leanpage/blob/main/docs/capture.md) |
| What is cleaned up, when, and how | [docs/cleanup.md](https://github.com/NjProVk/leanpage/blob/main/docs/cleanup.md) |
| Linux, Docker, systemd, memory, monitoring, troubleshooting | [docs/server.md](https://github.com/NjProVk/leanpage/blob/main/docs/server.md) |
| The command line | [docs/cli.md](https://github.com/NjProVk/leanpage/blob/main/docs/cli.md) |
| Pages you click, fill and keep open; plain-HTTP mode | [docs/browser-api.md](https://github.com/NjProVk/leanpage/blob/main/docs/browser-api.md) |

## Nothing left behind

| Situation | Processes | Temporary profile |
| --- | --- | --- |
| `with` block ends, also by an exception or cancellation | stopped | removed |
| A request is cancelled or times out | its tab is closed | n/a |
| Sessions never closed, interpreter exits | stopped at exit | removed at exit |
| Sessions never closed, their event loop ended | stopped by the next request | removed then |
| Python is killed on Linux (`SIGKILL`, `SIGTERM`, OOM killer) | stopped by the watchdog | removed by the watchdog |
| Python is killed on Windows | stopped by the OS (job object) | removed by a later start |
| Chromium itself is killed | replaced on the next request | removed |

Every row is covered by a test, most of them in [tests/test_cleanup.py](https://github.com/NjProVk/leanpage/blob/main/tests/test_cleanup.py),
and the suite passes on Windows and Linux. When Python runs as PID 1, as in a container
without an init process, leanpage also collects the orphaned processes it inherits, so no
defunct entries pile up. How all of this works is described in [docs/cleanup.md](https://github.com/NjProVk/leanpage/blob/main/docs/cleanup.md).

## What it costs

Measured on Linux (WSL2, 16 cores, Chrome 158) against small local pages, so that the numbers
show the engine and not the network.

**Speed**, with [benchmarks/speed.py](https://github.com/NjProVk/leanpage/blob/main/benchmarks/speed.py): a page with a stylesheet, images,
scripts, a slow third-party script and content a script fetches; medians on a warm session.

| | Local page | example.com |
| --- | --- | --- |
| Plain HTTP client (`curl_cffi`) | 0.3 to 0.5 ms | 36 ms |
| `mode="status"` | about 7 ms | 43 ms |
| `mode="raw"` | 4 to 9 ms | 43 ms |
| `mode="fast"` (default) | 57 to 74 ms | 62 ms |
| `mode="full"` | 320 to 380 ms | 62 ms |

On a 20 MB response, `mode="status"` took 9 ms and `mode="raw"` 350 to 390 ms: the body is cut
off after the headers instead of being downloaded.

**Memory**, with [benchmarks/memory.py](https://github.com/NjProVk/leanpage/blob/main/benchmarks/memory.py): each session through its own
authenticated proxy account, PSS summed over every Chromium process.

| | Processes | Memory |
| --- | --- | --- |
| Chromium idle, 1 session | 10 | about 275 MB |
| 40 sessions idle | 10 | about 345 MB |
| 100 sessions idle | 10 | about 450 MB |
| 40 sessions loading 160 pages, 8 tabs at a time | 10 + one per open tab | 440 to 470 MB at the peak |
| Just after that, emptied tabs waiting for their sessions | 18 | about 480 MB, back to idle after 3 s |
| After the last session closed | 0 | 0, profile removed |

The 10 processes are Chromium's 9 and the 1 MB watchdog. Real pages need far more memory per
open tab than the test page, typically 50 to 300 MB; that is what `max_pages` bounds. How the
modes differ, what each skips, and what made requests cheaper is in [docs/speed.md](https://github.com/NjProVk/leanpage/blob/main/docs/speed.md).

## Command line

```bash
leanpage doctor                                     # can this machine render pages?
leanpage get https://example.com                    # rendered HTML to stdout
leanpage get https://example.com --mode raw          # the server's HTML, nothing rendered
leanpage get https://example.com --mode status       # just the status code
leanpage get https://example.com --screenshot page.png --full-page --pdf page.pdf
leanpage get https://example.com --eval "document.title"
leanpage get https://example.com --proxy-file proxies.txt --retry 3 -o page.html
leanpage sweep                                      # remove profiles of killed processes
```

Exit code 0 means a complete page with a status below 400, 1 an error status or an unfinished
page, 2 a failure such as a timeout or an unreachable proxy.

## Docker

```bash
docker build -t leanpage .
docker run --rm leanpage doctor
docker run --rm leanpage get https://example.com
```

The image runs as an unprivileged user with Chromium's own sandbox off, because the container is
the boundary. No `--init` and no `--shm-size` are required. Details, a systemd unit and memory
tuning are in [docs/server.md](https://github.com/NjProVk/leanpage/blob/main/docs/server.md).

## Honest limits

- In fast and full mode `response.text` is the document after scripts ran, not the bytes the
  server sent; `mode="raw"` gives those bytes, and then nothing on the page ran.
- Fast mode, the default, reads a page before its stylesheets and trackers and before `load`;
  a script that depends on them behaves differently, and content that appears late needs
  `wait_for` or `mode="full"`. [docs/speed.md](https://github.com/NjProVk/leanpage/blob/main/docs/speed.md) lists the trade-offs and how to undo each.
- Custom `headers` go with the page request and its redirects, not with scripts or XHR the page loads.
- Sessions hide the automation flag and the `HeadlessChrome` User-Agent. They are not an
  anti-bot toolkit, and sites that fingerprint browsers can still tell. The interactive API has
  more options; see its documentation for what they can and cannot do.
- Chromium has no SOCKS authentication. Such a proxy is rejected when the session is created.
- macOS is untested, and the watchdog does not run there: after a killed Python, Chromium
  keeps running until it is stopped.
- The Dockerfile and the systemd unit are starting points. The CI workflow builds the image
  and loads a page in it; neither has a long-running production deployment behind it.

Please load pages the way you would want your own site to be loaded: respect `robots.txt`,
terms of service and rate limits. `RateLimit` exists for that.

## Development

```bash
pip install -e ".[dev]"
pytest                       # needs Chrome/Chromium; uses only loopback servers
ruff check . && ruff format --check .
```

See [CONTRIBUTING.md](https://github.com/NjProVk/leanpage/blob/main/CONTRIBUTING.md). Changes are listed in [CHANGELOG.md](https://github.com/NjProVk/leanpage/blob/main/CHANGELOG.md).

## License

MIT. See [LICENSE](https://github.com/NjProVk/leanpage/blob/main/LICENSE).
