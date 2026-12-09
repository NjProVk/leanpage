# Coming from Playwright, Scrapling or Crawl4AI

leanpage is closest to an HTTP client: a session, `get()`, a response. What another tool does
with a browser object, a context and a page, leanpage does inside `get()`; a page you keep and
work with is `session.open()`. This page maps the common calls. Measurements of the same page
in every tool are in [comparison.md](comparison.md).

## From Playwright

| Playwright | leanpage |
| --- | --- |
| `async_playwright()`, `chromium.launch()` | Nothing: the first request starts Chromium, the last session's end stops it. `leanpage.configure(...)` sets process-wide options. |
| `browser.new_context(proxy=..., user_agent=..., locale=...)` | `AsyncSession(proxy=..., headers=..., locale=...)`: a session is a browser context with its own cookies, cache and proxy. |
| `page.goto(url, wait_until="domcontentloaded")`, `page.content()` | `response = await session.get(url)`; `response.text` is the rendered HTML. |
| `page.goto(url, wait_until="load")` | `session.get(url, mode="full")` |
| `page.wait_for_selector(".price")` | `session.get(url, wait_for=".price")` |
| `page.evaluate("document.title")` | `session.get(url, evaluate="document.title")`, then `response.result` |
| `page.screenshot(full_page=True)`, `page.pdf()` | `session.get(url, screenshot="full")`, `pdf=True`: `response.screenshot`, `response.pdf` |
| `page.route("**/*", abort images)` | Images, media and fonts are blocked already; `block_resources=` and `block_urls=` change it. |
| `page.on("response", ...)` to read a JSON API | `session.get(url, capture="*/api/*")`: `response.captured` |
| `page.click()`, `page.fill()`, `page.type()`, frames | `async with await session.open(url) as page:` with `click`, `fill`, `type`, `press`, `select`, `frame(...)`; see [pages.md](pages.md). |
| `request.get(url)` (APIRequestContext) | `session.get(url, mode="raw")`: the browser's network stack and cookies, no rendering; `mode="http"` without a tab. |
| `asyncio.gather` over pages, a semaphore | `session.stream(urls)` or `session.map(urls)`; `max_pages` bounds the tabs. |
| `browser.close()` | `async with AsyncSession() as session:`, or `await session.close()` |

```python
# Playwright
async with async_playwright() as p:
    browser = await p.chromium.launch(proxy={"server": "http://host:8080"})
    page = await browser.new_page()
    await page.goto("https://example.com/item", wait_until="domcontentloaded")
    await page.wait_for_selector(".price")
    price = await page.inner_text(".price")
    await browser.close()

# leanpage
async with AsyncSession(proxy="http://host:8080") as session:
    response = await session.get("https://example.com/item", wait_for=".price")
    price = response.css_first(".price").text()      # pip install "leanpage[parse]"
```

What changes besides the calls: each `get()` gets a fresh tab (kept for a few seconds for the
session's next request), pages are read at `DOMContentLoaded` by default rather than `load`,
and closing everything, profiles included, is leanpage's job even when the process is killed
([cleanup.md](cleanup.md)).

## From Scrapling

| Scrapling | leanpage |
| --- | --- |
| `Fetcher.get(url)`, `AsyncFetcher.get(url)` (curl_cffi) | `session.get(url, mode="http")` with `leanpage[http]`: the same Chrome TLS handshake, with the headers and client hints of the browser of the session. `mode="raw"` sends it from Chrome itself. |
| `StealthyFetcher.fetch(url)`, `AsyncStealthySession` | `session.get(url)` in fast mode; `privacy=True` for a consistent generated device profile; `humanize=True` to look around the page first. |
| `network_idle=True`, `wait_selector=".x"` | `wait_until="networkidle"`, `wait_for=".x"` |
| `disable_resources=True` | The default; `block_resources=()` loads everything. |
| `page.css(".price::text")`, `page.xpath(...)` | `response.css(".price")` with selectolax (CSS only), or an `extract=` spec: `{"price": ".price"}`. XPath is not supported. |
| `page.status`, `page.body` | `response.status_code` (or `status`), `response.content` |
| `solve_cloudflare=True` | `AsyncBrowser(auto_turnstile=True)` in the interactive API; see [browser-api.md](browser-api.md). |
| Adaptive selectors (`auto_save`, `adaptive`) | No equivalent: leanpage does not store element fingerprints. |
| Spiders | `session.crawl(start, ...)`, or the Scrapy handler in [integrations.md](integrations.md). |

```python
# Scrapling
async with AsyncStealthySession(headless=True, network_idle=True) as session:
    page = await session.fetch("https://example.com/item")
    price = page.css(".price::text").get()

# leanpage
async with AsyncSession() as session:
    response = await session.get(
        "https://example.com/item", wait_until="networkidle", extract={"price": ".price"}
    )
    price = response.data["price"]
```

## From Crawl4AI

| Crawl4AI | leanpage |
| --- | --- |
| `AsyncWebCrawler(config=BrowserConfig(...))` | `AsyncSession(...)` |
| `crawler.arun(url, config=CrawlerRunConfig(...))` | `await session.get(url, ...)` |
| `result.markdown` | `response.markdown()`; `markdown(main=False)` for the whole page. See [parsing.md](parsing.md). |
| `result.html`, `result.cleaned_html` | `response.text` (the rendered document; nothing is cleaned) |
| `result.links` | `response.links()`, `response.links(internal=True)` |
| `result.metadata` | `response.meta`, `response.json_ld()` |
| `result.screenshot` (base64) | `session.get(url, screenshot=True)`: `response.screenshot` as PNG bytes |
| `crawler.arun_many(urls, dispatcher=...)` | `session.stream(urls, concurrency=...)` |
| `JsonCssExtractionStrategy(schema)` | `extract={"items": [{"_": ".item", "name": "h2", "url": "a@href"}]}`; see [parsing.md](parsing.md#specs-pick-fields-from-a-page). |
| `LLMExtractionStrategy` | No equivalent: hand `response.markdown()` to your model. |
| `BFSDeepCrawlStrategy(max_depth=2)` | `session.crawl(start, max_depth=2)` |
| `CacheMode` | No page cache by default; `StaticCache` keeps scripts and styles, `dev_cache=` whole pages while you develop. |
| The Crawl4AI server and its `/crawl` API | `leanpage serve`; it also answers Firecrawl's `/v2/scrape`, `/v2/crawl` and `/v2/map`. See [serve.md](serve.md). |
| LangChain or LlamaIndex documents | `leanpage.integrations.langchain` and `.llamaindex`; see [integrations.md](integrations.md). |

```python
# Crawl4AI
async with AsyncWebCrawler() as crawler:
    result = await crawler.arun("https://example.com/docs", config=CrawlerRunConfig())
    text = result.markdown

# leanpage
async with AsyncSession() as session:
    response = await session.get("https://example.com/docs")
    text = response.markdown()
```
