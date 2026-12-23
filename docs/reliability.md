# Reliability: retries, rate limits, crashes, queueing

## Retries

By default a request is attempted once. Ask for more with a number or with a `Retry`:

```python
from leanpage import Session, Retry

Session(retry=3)                                         # up to 3 more attempts
Session(retry=Retry(5, statuses={403, 429, 503}))        # your own rules
session.get(url, retry=0)                                # this request: no retries
```

| `Retry` option | Default | Meaning |
| --- | --- | --- |
| `total` | 2 | Attempts after the first one. |
| `statuses` | 429, 500, 502, 503, 504 | Answers worth repeating. |
| `backoff` | 0.5 | Seconds before the first repeat. It doubles each time, with random jitter between half and the full value, so that sessions which failed together do not return together. |
| `max_backoff` | 30 | Ceiling for the pause, and for a `Retry-After` header. |
| `methods` | `GET` | Methods that may be repeated. A POST is not repeated: it may have been delivered. |
| `timeouts` | `True` | Repeat when no document arrived in time. |
| `errors` | `True` | Repeat on proxy and connection failures. |

What is repeated and what is not:

| Outcome | Repeated |
| --- | --- |
| A status in `statuses` | yes. When attempts run out, the last response is returned, not an exception. |
| `RequestTimeout` | yes, unless `timeouts=False` |
| `ProxyError`, connection reset and similar | yes, unless `errors=False` |
| Certificate errors, DNS failures, invalid addresses | no: another attempt cannot change them |
| A page that arrived but did not finish (`complete == False`) | no: you already have its content |
| `JavaScriptError`, invalid arguments | no |

When attempts run out on an exception, that exception is raised with a note saying how many
attempts were made. `response.attempts` tells how many a successful request needed.

A `Retry-After` header with a number of seconds is honoured, up to `max_backoff`.
With a [`ProxyPool`](proxies.md), each repeat goes through a proxy this request has not used yet.

The `timeout` applies to each attempt, not to all of them together. To bound the total, use
`asyncio.timeout` around the call, or a deadline in your own code for the blocking API.

A proxy that never answers would use up a whole attempt before the next proxy gets its turn.
`proxy_timeout` bounds that wait alone: the attempt ends with `ProxyError` after so many
seconds, and the page keeps its `timeout` (see
[proxies.md](proxies.md#a-proxy-that-says-nothing)).

## Rate limits

```python
from leanpage import AsyncSession, RateLimit

AsyncSession(rate_limit=2)              # this session: at most 2 page loads per second per host

limit = RateLimit(2, burst=5)           # one budget for several sessions
first, second = AsyncSession(rate_limit=limit), AsyncSession(rate_limit=limit)
```

The limit is per host: loads to different hosts do not wait for each other. `burst` loads may
start at once before the pacing begins. Waiting for the limit happens before a tab is taken,
so a paced request does not occupy one of the `max_pages` slots. Retries wait for it too.

## Concurrency and queueing

`max_pages` bounds how many tabs load at the same time across all sessions. It is the main
control over memory and CPU: every open tab is a renderer process. Emptied tabs that wait for
their session's next request count toward the same limit.

```python
import leanpage

leanpage.configure(max_pages=4)        # or LEANPAGE_MAX_PAGES=4
```

Requests beyond the limit queue in arrival order. Queue time is not part of `timeout`, so a
busy engine does not turn into a wave of false timeouts. `leanpage.stats()` shows the queue:

```python
state = leanpage.stats()[0]
state["open_tabs"], state["queued"]
```

If your callers need an overall deadline including the queue, wrap the call:

```python
async with asyncio.timeout(60):
    response = await session.get(url)
```

A cancelled request leaves the queue, or closes its tab if it already had one.

## When Chromium dies

Chromium can be killed by the kernel's OOM killer or crash on a page. leanpage notices,
removes what is left of it, and starts a new one on the next request.

- A `GET` that was in flight is repeated once on the new Chromium, without counting as a retry.
- Other requests in flight raise `BrowserClosedError`.
- Sessions stay usable. Their cookies are gone: a new browser has new, empty contexts.
- `leanpage.stats()[0]["chromium_starts"]` goes up by one, and a warning is logged.

A single tab that crashes, typically from memory pressure, fails only its own request.

## A pattern that holds up

```python
import asyncio
import leanpage
from leanpage import AsyncSession, ProxyPool, ProxyError, RequestTimeout, Retry

pool = ProxyPool.from_file("proxies.txt", max_failures=2, cooldown=120)

async def fetch(session, url):
    try:
        response = await session.get(url, wait_for="main")
    except (ProxyError, RequestTimeout) as error:
        return url, None, str(error)          # every proxy it tried failed
    return url, response.status_code, response.text

async def main(urls):
    async with AsyncSession(proxy=pool, retry=Retry(3), rate_limit=5, timeout=30) as session:
        return await asyncio.gather(*(fetch(session, url) for url in urls))
```

`asyncio.gather` over thousands of URLs is fine: only `max_pages` of them hold a tab at a time,
the rest are cheap waiting coroutines.
