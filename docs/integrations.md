# Integrations

leanpage inside other tools. Each one is a module of `leanpage.integrations` and needs its
tool installed; `import leanpage` imports none of these tools. The Scrapy handler and the
loaders are imported when you name them; the OpenTelemetry hook only checks, once, whether
`opentelemetry-api` is installed.

| Module | For | Install |
| --- | --- | --- |
| `leanpage.integrations.scrapy` | a Scrapy download handler | `pip install "leanpage[scrapy]"` |
| `leanpage.integrations.langchain` | a LangChain document loader | `pip install "leanpage[langchain]"` |
| `leanpage.integrations.llamaindex` | a LlamaIndex reader | `pip install "leanpage[llamaindex]"` |
| `leanpage.integrations.otel` | OpenTelemetry spans per request | `pip install "leanpage[otel]"` |

The HTTP API of `leanpage serve` also answers Firecrawl's scrape, batch scrape, crawl and map
calls, actions included; see [serve.md](serve.md#firecrawl-compatible-endpoints).

## Scrapy

A download handler: Scrapy schedules, follows links, retries and stores items; leanpage's
Chromium loads the pages. Needs Scrapy 2.14 or newer on its default asyncio reactor.

```python
# settings.py
DOWNLOAD_HANDLERS = {
    "http": "leanpage.integrations.scrapy.LeanpageDownloadHandler",
    "https": "leanpage.integrations.scrapy.LeanpageDownloadHandler",
}
LEANPAGE_SESSION_OPTIONS = {"mode": "auto", "proxy": ["http://user:pw@a:8080", "http://user:pw@b:8080"]}
CONCURRENT_REQUESTS = 8          # more than max_pages only queues in leanpage
```

```python
# a spider
def start_requests(self):
    yield scrapy.Request(url, meta={"leanpage": {"wait_for": ".price", "screenshot": True}})

def parse(self, response):
    price = response.css(".price::text").get()        # Scrapy's selectors on the rendered page
    shot = response.meta["leanpage_response"].screenshot
```

- One `AsyncSession` serves the crawl, created from `LEANPAGE_SESSION_OPTIONS` (any session
  option: `mode`, `proxy`, `privacy`, `timeout`, `retry`, ...). Its cookies, proxy pool and
  browser are shared by every request.
- `meta["leanpage"]` holds request options for one request: `mode`, `wait_for`,
  `evaluate`, `screenshot`, `capture`, `extract`, ... The leanpage `Response` is in
  `response.meta["leanpage_response"]`.
- Headers set on a request are sent. Scrapy's defaults (`USER_AGENT`,
  `DEFAULT_REQUEST_HEADERS`, `Accept-Encoding`) are not: Chrome sends its own, and a
  Scrapy user agent on a Chrome request would stand out. To send a header of your own on
  every request, put it in `LEANPAGE_SESSION_OPTIONS["headers"]`.
- The Cookie header Scrapy's cookie middleware builds becomes cookies in the browser, so
  both cookie jars agree.
- Redirects are followed by the browser and the response has the final address. With
  `meta["dont_redirect"]` the redirect comes back as it is.
- Proxies go in `LEANPAGE_SESSION_OPTIONS`; `meta["proxy"]` is not used.
- Failures raise Scrapy's download exceptions (timeouts, refused connections, unknown
  hosts), which its retry middleware retries. Use either Scrapy's retries or leanpage's
  `retry`, not both.
- The body is decoded: no `Content-Encoding` reaches Scrapy. In fast and full mode it is the
  rendered document in UTF-8; in raw mode the bytes the server sent.

## LangChain

```python
from leanpage.integrations.langchain import LeanpageLoader

loader = LeanpageLoader(["https://example.com/a", "https://example.com/b"], mode="auto")
for document in loader.lazy_load():           # also load(), aload(), alazy_load()
    print(document.metadata["title"], len(document.page_content))
```

## LlamaIndex

```python
from leanpage.integrations.llamaindex import LeanpageLoader     # also LeanpageReader

documents = LeanpageLoader(mode="auto").load_data(["https://example.com/a"])
index = VectorStoreIndex.from_documents(documents)
```

Addresses go to `load_data()` (or `aload_data()`, `lazy_load_data()`), or to the
constructor. Each document's `id_` is its address.

### Options of both loaders

| Option | Default | Meaning |
| --- | --- | --- |
| `content` | `"markdown"` | `"markdown"`: the page as Markdown (see [parsing.md](parsing.md)); `"text"`: the text a reader sees (`innerText`; needs a rendered page, so not raw, status or http mode); `"html"`: the document. A body that is not HTML, such as JSON, is kept as it is. |
| `main_content` | `True` | Markdown of the main content only, without navigation, header and footer. |
| `raise_for_status` | `False` | Raise `HTTPError` for a status of 400 or above; otherwise such pages are documents too, with their `status_code`. |
| `continue_on_failure` | `False` | Log and skip pages that fail to load instead of raising. |
| `concurrency` | `max_pages` | Pages loading at once. |
| `session_options` | `{}` | For the session: `proxy`, `privacy`, `retry`, ... |
| any other | | Request options for every page: `mode`, `wait_for`, `timeout`, `headers`, ... |

Metadata: `source` (the address asked for), `url` (after redirects), `status_code`, `title`,
`description`, `language`, `content_type` and `mode`; what a page lacks is left out.
Documents come in the order pages finish. One session, closed afterwards, loads the pages
of one call.

## OpenTelemetry

With `opentelemetry-api` installed, every request is a client span; there is nothing to
call. The span is named after the method (`GET`) and is a child of the span current where
the request was made. Your tracer provider decides where spans go; without one configured
they cost next to nothing. Without `opentelemetry-api`, requests are not wrapped at all.

| Attribute | Value |
| --- | --- |
| `http.request.method` | `GET`, `POST`, ... |
| `url.full` | the address, with any user name and password replaced by `REDACTED` |
| `server.address` | its host |
| `http.response.status_code` | the status |
| `leanpage.mode` | the mode used; for `mode="auto"`, `raw` or `fast` |
| `leanpage.transferred` | bytes received, as `response.transferred` |
| `leanpage.retries` | attempts after the first |
| `leanpage.blocked` | with `detect_blocks`, what answered instead of the site |
| `leanpage.proxy` | `host:port` of the proxy, never its user or password |
| `error.type` | the exception's class, when the request failed |

A failed request records its exception and ends the span with an error status, as does a
status of 400 or above. Requests of the synchronous `Session` run on its own thread, so
their spans start new traces rather than continuing the caller's.

## Building a tool on leanpage

Besides `leanpage` itself, a few helpers in its modules are meant for tools that drive
pages of their own, such as another MCP server. Their names and what they do stay as they
are; a change to any of them is listed in the changelog first.

| Name | What it is |
| --- | --- |
| `Page.visible_html()` | The page's HTML without what a visitor does not see, read in leanpage's own JavaScript world after the page's stylesheets have arrived. |
| `leanpage.extract.markdown(html, url, visible=True)` | Markdown without what the HTML itself hides (`hidden`, `aria-hidden`, inline styles), for pages read without a browser. |
| `leanpage.locators.is_ref(selector)` | Whether a selector is a ref from `outline()`, such as `"@e3"`. |
| `leanpage.locators.query(selector, every=False)` | A JavaScript expression for the first element a selector matches (CSS, `text=`, `role=`, XPath), or with `every` all of them. |
| `leanpage.mobile.as_phone(identity)` | The User-Agent override of Chrome on Android, made from a desktop one (`Emulation.setUserAgentOverride` parameters). |
| `leanpage.mobile.PHONE_SIZE`, `PHONE_SCALE` | The window of the phone `mobile=True` stands for, in CSS pixels, and its device pixel ratio. |
| `leanpage.mobile.geolocation_of(value)` | `(latitude, longitude)` from what `geolocation=` takes, checked. |

The script behind `outline()` and its refs is not among them: its output is meant for
reading, and its format may change. Ask a page for its outline with `page.outline()`.
