# `mode="http"`: Chrome's request without Chrome

A raw request goes through a tab of the session's Chrome: a few milliseconds, and one of the
`max_pages` tabs while it runs. In http mode the same request is sent by
[curl_cffi](https://github.com/lexiforest/curl_cffi), which reproduces Chrome's TLS and HTTP/2
handshakes, with the headers that this very Chrome sends, in its order, and with the cookies of
the session's browser context. No tab is used; on loopback a request takes about a
millisecond.

```bash
pip install "leanpage[http]"      # curl_cffi 0.17 or newer
```

```python
from leanpage import Session

with Session(proxy="http://user:password@host:8080") as session:
    session.get("https://shop.example/catalog")              # fast mode: scripts run, cookies set
    items = session.get(
        "https://shop.example/api/items?page=2",
        mode="http",
        fetch_from="https://shop.example/catalog",            # as the catalog's script asks
    ).json()
```

The browser and http mode share one cookie jar: cookies a page set are sent by http mode, and
cookies an http-mode answer sets are in the browser for the next rendered page. Retries,
proxy pools, rate limits, `extract=`, `debug_dir` and `dev_cache` work as in the other modes.
Options that need a rendered page (`wait_for`, `stop_when`, `evaluate`, `capture`,
`screenshot`, `pdf`, `viewport`, `humanize`) are refused.

## What is the same as in Chrome

| | How |
| --- | --- |
| TLS handshake | curl_cffi's newest Chrome profile that is not newer than the session's Chrome |
| HTTP/2 settings, window update, pseudo-header order | the same profile |
| Header names, spelling, order and values | learnt from the session's Chrome (see below) |
| HTTP/1.1 and HTTP/2 | `Host` and `Connection` only over HTTP/1.1; `priority` only over HTTP/2; over HTTP/2 each cookie in a field of its own, over HTTP/1.1 one `Cookie` line |
| Cookies | the browser context's jar, chosen by domain, path, `Secure`, expiry and `SameSite`, longest paths first; `Set-Cookie` written back, refused where Chrome refuses it |
| `Referer` | Chrome's default policy, strict-origin-when-cross-origin |
| `Sec-Fetch-Site` | `none` for an address typed in; otherwise from the page, the least related one along redirects |
| `Accept-Language` | the session's `locale`, with Chrome's q-values: `de-DE,de;q=0.9` |
| Client hints | those a site asked for with `Accept-CH`, kept per site as Chrome keeps them; a `Critical-CH` answer is asked again, once, with them |
| CORS preflight | sent when Chrome would send one, as Chrome sends it; when the site refuses it, the request is not sent and `NavigationError` says why |
| Redirects | followed one hop at a time, at most 20, each with its own cookies; POST becomes GET after 301, 302 and 303 |
| Compression | gzip, deflate, br and zstd, decoded |
| JSON bodies | written as `JSON.stringify` writes them: `{"a":1}` |

Checked against Chrome 158: on a local server that records requests, an address typed in,
the same with client hints, a script's `fetch()` with a header of its own, a `fetch()` POST
with JSON, a cross-origin preflight and the request after it all arrive byte for byte as
Chrome sent them (`tests/test_httpmode.py`). At tls.peet.ws the JA4 fingerprint
(`t13d1517h2_8daaf6152771_cb7bf5808d99`), the HTTP/2 fingerprint
(`1:65536;2:0;4:6291456;6:262144|15663105|0|m,a,s,p`) and the list of HTTP/2 headers were the
same as Chrome's.

## Kinds of request

| You send | It goes out as |
| --- | --- |
| `get(url, mode="http")` | an address typed into the address bar |
| `get(url, mode="http", headers={"Referer": page})` | a link clicked on `page` |
| `post(url, data=..., mode="http")` | a form sent from the `Referer` page, or from `url` itself |
| `get(url, mode="http", fetch_from=page)` | `fetch(url)` called by a script of `page` |
| `post(url, json=..., mode="http", fetch_from=page)` | `fetch(url, {method: "POST", ...})` from `page` |
| `request("PUT", url, mode="http")` | `fetch()` from the site's home page, unless `fetch_from` names a page |

A `fetch_from` request sends the cookies Chrome sends with `credentials: "include"`: all of
them to the page's own site, only `SameSite=None` ones to other sites. Headers you add go
where Chrome puts the headers a script adds.

## How the headers are learnt

Nothing about Chrome's headers is written into leanpage. The first http-mode request of a
browser opens a page of leanpage's own, served on 127.0.0.1, in that browser: it types the
address in twice (the second time with every client hint asked for), clicks a link and sends
a form, and keeps what Chrome sent. A script's `fetch()` is learnt per shape: Chrome orders
the headers a script sets by a hash of their names, so for every new set of header names,
method and kind of body leanpage asks its Chrome once more, about 0.1 s, and keeps the answer
while that browser runs. A new Chrome version brings its new headers by itself.

## Errors

Failures are the errors a browser load raises: `NavigationError` with Chrome's names
(`net::ERR_NAME_NOT_RESOLVED`, `net::ERR_CONNECTION_REFUSED`, `net::ERR_CERT_AUTHORITY_INVALID`,
...), `RequestTimeout` and `ProxyError`. Retries treat them the same way. Messages never
contain a proxy's password.

## Limits

- `proxy_timeout`, or the first number of `timeout=(connect, read)`, is curl's limit for a
  new connection through the proxy: the TLS handshake with the site counts in it, which it
  does not in the browser modes. Over it, the request raises `ProxyError`.
- Nothing on the page runs. For content a script builds, use fast mode, or ask the API the
  script asks, with `fetch_from`.
- Which protocol a site speaks is known after its first answer, or from a page of it loaded
  in fast or full mode. Before that an HTTPS site is taken to speak HTTP/2, as nearly all do;
  one that speaks only HTTP/1.1 gets several cookies as several `Cookie` lines on that first
  request.
- HTTP/3 is not used. Chrome switches to it for sites that offer it.
- `impersonate=` is ignored: the profile follows the session's Chrome.
- In fast, full and raw mode a session with `locale=` sends `Accept-Language` right after
  `User-Agent`. That is Chrome's DevTools language override, and an installed Chrome with
  that language would send it after `Accept-Encoding`. Http mode writes it there.
