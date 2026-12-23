# Proxies

## One proxy per session

```python
from leanpage import Session

Session(proxy="http://user:password@host:8080")
Session(proxy="user:password@host:8080")          # http is assumed
Session(proxy="host:8080:user:password")          # the way proxy lists are often sold
Session(proxy="https://user:password@host:8443")
Session(proxy="socks5://user:password@host:1080")   # names looked up by the proxy
Session(proxy="socks5h://host:1080")              # the same: Chrome sends SOCKS5 proxies names
Session(proxy="socks4://user@host:1080")          # names looked up here; user as SOCKS4 user id
Session(proxy="socks4a://host:1080")              # names looked up by the proxy
Session(proxy=None)                               # direct; system proxy settings are ignored
Session(proxies={"https": "http://user:password@host:8080"})   # requests / curl_cffi form
```

Every session keeps its proxy for all its requests, including the scripts, images and XHR
the page loads, and its raw and status requests. A proxy failure never falls back to a direct
connection. Through a metered proxy, `mode="status"` is the cheapest check of an address: the
body is never downloaded.

Things to know:

- A password with special characters must be URL-encoded in the `user:password@host` forms.
- Chromium cannot log in to a SOCKS proxy and does not speak SOCKS4a. For those, leanpage
  runs a small SOCKS5 relay on 127.0.0.1 for the session: Chromium connects to it without a
  password, the relay logs in to your proxy and passes the bytes on. TLS still runs between
  Chromium and the site, so the site sees the same browser. On Linux an HTTP proxy with a
  login goes through the relay too, which saves round trips to it (see
  [A proxy far away](#a-proxy-far-away)). Other proxies go to Chromium as they are.
- An address leanpage cannot use, such as `ftp://...`, is rejected with a `ValueError` when
  the session is created, not later at the first request.
- Many accounts on one gateway address work side by side: sessions do not share credentials.
- Chromium's own background traffic does not go through your proxies: the preconnection to
  its default search engine and the AI Mode check it makes for every profile are switched
  off. A test checks that a proxied session sends nothing but the pages you asked for.
- WebRTC is restricted so that it cannot reveal the server's address around the proxy.

Authentication needs no extension. Through the relay, the login goes with every request
before the proxy asks for it; without it (`configure(proxy_relay=False)`, and by default on
Windows and macOS), leanpage answers the proxy's challenge for the page request and Chromium
then remembers the credentials for that session, so the page's other requests need no
further handling.

## A proxy far away

A proxy 50 to 200 ms away costs a round trip to it for every step a new browser context
takes: the connection, the tunnel (`CONNECT`), TLS with the site, the request. Chromium sends
an HTTP proxy's login only once the proxy has asked for it with a 407, a round trip more for
every new context, and two when the proxy closes the connection as it asks, as many do. A
proxy checker opens a context for every proxy, so it pays this on every check.

`leanpage.configure(proxy_relay=True)`, the default on Linux, sends HTTP proxies with a login
through the relay on 127.0.0.1. Chromium speaks HTTP to it, and every request goes on as
Chromium sent it, with the login added where Chromium puts it after a 407: the proxy never
has to ask. Before the page's tab is ready, the relay already connects to the proxy and asks it
for the tunnel to the first page's site, so that page waits for neither: while the proxy's
place is looked up (`timezone="auto"`) and the context and tab are made, or, when the request
waits for a tab, about a second before its turn. TLS is still Chromium's own. A proxy that
cannot be reached, refuses the login or refuses the tunnel is known then: the request raises
`ProxyError` before the page loads, and the context goes, instead of Chromium making a page
of the error.

What the proxy sees: one `CONNECT` instead of a refused one and a second, with the same
headers in the same order, and with the User-Agent of the page instead of Chromium's own,
which names a headless browser. A request for an `http://` page stays one in absolute form,
as Chromium sends it. A proxy that wants another kind of login than Basic (Digest, NTLM) is
answered by Chromium through the relay, as without it. The site sees nothing different; its
connection opens a moment before Chromium's TLS starts in it, at most 5 seconds, after which a
tunnel nobody took is closed. The relay costs Python CPU, about 3 ms a check on the checker in
[scaling.md](scaling.md), most of it for each connection it makes, and on Windows and macOS it
cannot tell whose a connection is: there any program on the machine could use the proxy's
login through it while the session is open, which is why it is off there by default.
`LEANPAGE_PROXY_RELAY=0` or `1` sets it for the process.

On that checker, with the proxy 150 ms away and 30 checks in flight, the median check went
from 2.58 to 3.08 s down to 2.11 to 2.76 s over HTTP/1.1, and from 2.56 to 2.99 s down to 1.89
to 2.25 s over HTTP/2; checks a second from 9.6 to 11.4 up to 11.2 to 13.9, and from 9.9 to
11.5 up to 12.9 to 15.4, over four runs each. With 8 tabs for 30 checks, over HTTP/2, the
tunnel opened before the tab's turn took the navigation from 542 to 550 ms down to 319 to 328
ms, and checks a second from 7.1 to 7.3 up to 7.6 to 8.3. A dead proxy took 6 ms of CPU and
73 ms instead of 132 to 136 ms and 1.2 s; a refused login 74 ms of CPU and 1.0 s instead of 95
to 97 ms and 1.2 to 1.4 s.

## A proxy that says nothing

A proxy that is down usually refuses the connection, and the request ends at once. A silent
one takes the connection, or lets it hang, and never answers: the request waits for it until
its `timeout`, or for 15 seconds where the relay carries the proxy. `proxy_timeout` ends that
wait sooner, and leaves the page the time it had:

```python
AsyncSession(proxy=proxy, timeout=30, proxy_timeout=3)
AsyncSession(proxy=proxy, timeout=(3, 27))        # the same, as requests and curl_cffi take it
await session.get(url, proxy_timeout=5)           # for this request
```

These are the seconds the proxy has to be connected to, to take the login and to answer
`CONNECT` (or a SOCKS request), all together. When they are over the request raises
`ProxyError`, which is retried, and counts against the proxy in a `ProxyPool`, like any other.
Once the proxy has answered, only `timeout` counts: a slow page behind it is not cut off. Of
`timeout=(connect, read)` the whole budget is the sum of the two, and the first is this limit.

Give a slow proxy room: it answers `CONNECT` only after it has reached the site itself, so a
site far from it, or one that does not take its connection, looks like a silent proxy. Names
that leanpage looks up through [`dns`](#dns-servers-of-your-own) are not in its time.

The relay keeps this limit, as Chromium has no setting for it. So it depends on the proxy:

| Proxy | `proxy_timeout` |
| --- | --- |
| HTTP with a login, SOCKS with a login, SOCKS4a, SOCKS with `dns` | They go through the relay anyway. It holds for a session or for one request. |
| HTTP and SOCKS without a login | Chromium connects to them itself. A session with `proxy_timeout` sends them through the relay instead; given to a request alone, it does nothing. |
| `https://` proxies, and any proxy with `browser_url` | Nothing: Chromium connects to them itself, and only `timeout` ends the wait for a silent one. |
| any, with `mode="http"` | It is curl's limit for a connection, and curl counts the TLS handshake with the site in it: a proxy that answered in time still fails when the handshake ends too late. |

On Windows and macOS the relay carries HTTP proxies, and SOCKS ones without a login, only with
`leanpage.configure(proxy_relay=True)`; without it the limit does nothing for them there
(see [A proxy far away](#a-proxy-far-away)).

More to know:

- An `http://` page through an HTTP proxy needs no `CONNECT`. The limit is for the connection
  to the proxy; when the proxy has taken that and says nothing, it cannot be told from a slow
  site, and the request waits for its `timeout`.
- Every connection of a page has this limit, not only the first. A file whose connection the
  proxy does not open in time is missing from the page, as when its server is down.
- Given to a request, the limit holds for connections to the site of its page. Connections to
  other hosts, for the page's files or after a redirect, keep the session's, and so do pages
  from `open()`.
- `timezone`, `locale` and `geo` set to `"auto"` ask for the proxy's place through the proxy
  too. The tunnel to an `https://` page opens beside that, so a silent proxy ends both. For an
  `http://` page, or where the relay does not open the tunnel ahead, the lookup comes first and
  has its own 5 seconds.

How much a proxy checker gains is in [scaling.md](scaling.md#choosing-the-numbers).

## DNS servers of your own

```python
Session(dns="1.1.1.1")
Session(dns=["1.1.1.1", "8.8.8.8:53"])                    # the next one when one does not answer
Session(dns="https://cloudflare-dns.com/dns-query")       # DNS over HTTPS
Session(proxy="socks5://user:password@host:1080", dns="1.1.1.1")
```

Names are then looked up through these servers instead of the system's, for the pages,
everything they load, and http mode. Chromium has no DNS setting per browser context, so this
goes through the same relay as a SOCKS login: Chromium hands it the names, and the relay
looks them up. Answers are kept for their TTL; `localhost` is always 127.0.0.1.

Without `dns`, a SOCKS5 or SOCKS4a proxy, or an HTTP proxy, looks names up itself, which is
usually what you want: the lookups come from the proxy's country, not from your server. With
`dns` and a SOCKS proxy, the relay looks names up and hands the proxy addresses; the lookups
then leave from your server. An HTTP proxy always looks names up itself, so `dns` does not
apply to it. A name the servers do not know fails with `NavigationError`
(`net::ERR_NAME_NOT_RESOLVED`), which is not retried and does not count against the proxy.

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

### Gateways that rotate

```python
pool = ProxyPool.sticky("http://user-session-{id}-country-de:pw@gw.example:7777", size=50)
```

Residential and mobile providers usually sell one gateway, with a session id (and often a
country) in the user name; each id keeps one exit address for a while. `sticky()` makes
`size` identities of such an address: `{id}` becomes a different random id in each, so each
has its own exit address and, in a session, its own browser context and cookies. One that a
site answers with a status in `renew_on` (default 403 and 429), or with a page
`detect_blocks` names, is replaced at once by a new id: a new address, and sessions drop the
context and cookies they had for the old one, which a site may have marked. A plain pool
instead rests a failing proxy, which with a gateway would stop all traffic. Other options are
those of `ProxyPool`.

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
| `ProxyError`: connection refused, no answer in time, tunnel failed, credentials rejected or missing | yes |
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
