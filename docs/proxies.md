# Proxies

## One proxy per session

```python
from leanpage import Session

Session(proxy="http://user:password@host:8080")
Session(proxy="user:password@host:8080")          # http is assumed
Session(proxy="host:8080:user:password")          # the way proxy lists are often sold
Session(proxy="https://user:password@host:8443")
Session(proxy="socks5://host:1080")
Session(proxy=None)                               # direct; system proxy settings are ignored
Session(proxies={"https": "http://user:password@host:8080"})   # requests / curl_cffi form
```

Every session keeps its proxy for all its requests, including the scripts, images and XHR
the page loads, and its raw and status requests. A proxy failure never falls back to a direct
connection. Through a metered proxy, `mode="status"` is the cheapest check of an address: the
body is never downloaded.

Things to know:

- A password with special characters must be URL-encoded in the `user:password@host` forms.
- Chromium has no SOCKS authentication. `socks5://user:password@...` is rejected with a
  `ValueError` when the session is created, not later at the first request.
- Many accounts on one gateway address work side by side: sessions do not share credentials.
- Chromium's own background traffic does not go through your proxies. A test checks that a
  proxied session sends nothing but the pages you asked for.
- WebRTC is restricted so that it cannot reveal the server's address around the proxy.

Authentication needs no extension and no local helper. leanpage answers the proxy's challenge
for the page request; Chromium then remembers the credentials for that session, so the page's
other requests need no further handling.

## Many proxies: `ProxyPool`

```python
from leanpage import Session, ProxyPool

pool = ProxyPool.from_file("proxies.txt")       # or ProxyPool(["...", "..."])

with Session(proxy=pool, retry=3) as session:
    response = session.get("https://example.com")
    print(response.proxy, response.attempts)    # "user@host:8080", 1
```

`proxies.txt` holds one proxy per line in any of the formats above. Empty lines and lines
starting with `#` are skipped. Passing a plain list, `Session(proxy=[...])`, creates a pool with
the default settings.

### How it chooses

- Each request takes the next proxy in turn (`strategy="round_robin"`) or a random one
  (`strategy="random"`).
- A request that is retried goes through a proxy it has not used yet.
- A proxy that fails `max_failures` times in a row (default 3) **rests** for `cooldown`
  seconds (default 60) and is skipped meanwhile.
- When it returns it is **on probation**: one more failure sends it back to rest for twice as
  long, up to eight times the cooldown. One success clears its record.
- If every proxy is resting, the one due back soonest is used anyway. The pool never blocks
  and never goes direct.

```python
ProxyPool(proxies, strategy="round_robin", max_failures=3, cooldown=60.0, name=None)
```

`name` labels the pool in its [report](#statistics-per-proxy) and in
[metrics](serve.md#metrics); by default pools are called `pool1`, `pool2`, ...

### What counts as a failure

| Outcome | Counts against the proxy |
| --- | --- |
| `ProxyError`: connection refused, tunnel failed, credentials rejected | yes |
| `RequestTimeout`: no document in time | yes |
| Connection errors such as a reset | yes |
| Status 403, 407 or 429 | yes: this identity was refused |
| Certificate or DNS errors | no: another proxy would not help |
| Any other status, including 5xx | no: the proxy did its job |
| A protection's page, with `detect_blocks=True` | for that site only: the proxy rests for that site, longer each time, and stays in use for others |

Without `retry`, a failure is still recorded and raised to you. Rotation only becomes
self-healing together with `retry`.

### Cookies and identities

Each proxy of a pool is an identity of its own, with a separate cookie jar: a site never sees
one cookie arrive from two addresses. `session.get_cookies()` returns the cookies of all of them.

A session keeps at most 64 of these identities alive. With a larger pool the least recently
used idle one is dropped, together with its cookies.

For a login flow that must stay on one address, use a session with a single proxy.

### Inspecting and changing a pool

```python
for entry in pool.stats():
    print(entry.proxy, entry.succeeded, entry.failed, entry.resting, entry.average_seconds)

pool.available          # how many are not resting
len(pool)
pool.add("http://user:password@new-host:8080")
pool.remove("user@old-host:8080")       # by label, or by the string it was added with
```

`entry.proxy` is `user@host:port`. Passwords never appear in stats, in `response.proxy`,
in log messages or in the output of the command line.

### Sharing a pool

One pool can be given to several sessions, also across threads. They then share what it has
learned: a proxy that one session found dead is skipped by the others.

```python
pool = ProxyPool.from_file("proxies.txt")
sessions = [AsyncSession(proxy=pool, retry=2) for _ in range(10)]
```

## Statistics per proxy

A pool keeps a record of every proxy from the moment it was added: how often it answered,
how often it failed, how fast it was, and what went wrong last. `pool.report()` prints it as a
table:

```python
print(pool.report())
```

```
residential: 3 proxies, 2 available; round_robin, rest after 3 failures in a row, cooldown 60 s
proxy                      requests  ok  failed  in a row  403  429  5xx  avg s  received  blocked  state         last error
anna@gw.example.net:8080         41  40       1         1    0    1    0  0.660   12.4 MB        0  ready         HTTP 429
boris@gw.example.net:8080         1   1       0         0    0    0    1  1.200   48.1 kB        0  ready         -
10.0.0.7:3128                     3   0       3         3    0    0    0      -       0 B        0  resting 60 s  ProxyError: net::ERR_PROXY_CONNECTION_FAILED at http://ex...
```

`avg s` is the moving average of the response time. A long last error is shortened in the
table; `stats()` has it whole.

`pool.stats()` returns the same as one `ProxyStats` per proxy, in the order they were added:

```python
for entry in pool.stats():
    if entry.failures_in_a_row >= 3 or entry.status_429 > entry.succeeded:
        print(entry.proxy, entry.last_error)
```

| Field | Meaning |
| --- | --- |
| `proxy` | `user@host:port`, without the password. |
| `requests` | Outcomes recorded: `succeeded` plus `failed`. |
| `succeeded` | Answers that were accepted, 5xx included. |
| `failed` | Failures as listed in [What counts as a failure](#what-counts-as-a-failure). |
| `failures_in_a_row` | Failures since the last success. Unlike the count that decides a rest, a rest does not clear it. |
| `resting` | Seconds until the proxy is used again; 0 when it is available. |
| `resting_until` | Unix time at which the rest ends, or `None` when it is available. |
| `average_seconds` | Mean duration of its successful page loads, since it was added. |
| `moving_average_seconds` | Response time of its recent answers: each new answer counts for a fifth, so a proxy that became slow shows it after a few requests. Failures without an answer do not count. |
| `status_403`, `status_429`, `status_5xx` | Answers with these status codes. 403 and 429 are failures; 5xx answers are counted but are not failures. |
| `last_error` | The last failure, such as `"ProxyError: ..."`, `"RequestTimeout: ..."`, `"HTTP 429"` or `"blocked on shop.example: cloudflare"`; `None` until there is one. A success does not clear it. |
| `received` | Bytes its answers brought, as `Response.transferred` counts them. |
| `blocked` | Answers that `detect_blocks` recognised as a protection's page. |
| `blocked_on` | The sites it rests for after such an answer, until each rest ends. |

Records are kept in memory for the life of the pool. `remove()` drops a proxy's record with it.

Every pool that exists in the process is also exported as Prometheus metrics, labelled by the
pool's `name` and the proxy's `user@host:port`: see [serve.md](serve.md#metrics). Passwords
are never part of a report, a record, a metric or `last_error`.
