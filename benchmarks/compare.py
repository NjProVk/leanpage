"""leanpage against Playwright, Selenium, Crawlee, Scrapling and Crawl4AI: the same page,
the same Chrome.

    pip install -e . playwright selenium "crawlee[playwright,beautifulsoup]" psutil curl_cffi
    pip install "scrapling[fetchers]" crawl4ai      # optional: two more tools
    python benchmarks/compare.py --pages 40 --concurrency 8 --output results.md

Every tool loads the same local page: a stylesheet, four images, a script, a slow
third-party-style script and data a script fetches, each answered after a small delay, all on
loopback. Each one is measured three ways:

    start         launching the browser and loading the first page
    one by one    the median of `pages` loads, one at a time, in the started browser
    at once       `pages` loads, `concurrency` at a time: pages per second
    memory        the most the tool's processes held during "at once" (PSS on Linux, else USS)

Browser tools run the Chrome that is installed (Playwright, Crawlee and Crawl4AI with
channel="chrome", Scrapling with real_chrome=True), so the browsers are the same and only the
tools differ. Each tool reads the page at DOMContentLoaded, as leanpage's fast mode does;
Selenium with the "eager" page load strategy. Scrapling's browser waits for `load` whatever it
is told, and Crawl4AI also turns every page into Markdown: that is how they work. A tool that
is not installed is listed as such.
"""

import argparse
import asyncio
import contextlib
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from servers import Origin  # noqa: E402

BLOCKED = {"image", "media", "font"}  # What leanpage's fast mode leaves out.


class Peak:
    """The most memory the processes started by this one held, sampled while it runs."""

    def __init__(self):
        self.most = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def __enter__(self):
        self._measure()
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        self._measure()  # A run shorter than one interval still gets measured.

    def _sample(self) -> None:
        while not self._stop.wait(0.2):
            self._measure()

    def _measure(self) -> None:
        try:
            import psutil
        except ImportError:
            return
        total = 0
        for child in psutil.Process().children(recursive=True):
            try:
                if sys.platform.startswith("linux"):
                    rollup = Path(f"/proc/{child.pid}/smaps_rollup").read_text()
                    total += 1024 * next(
                        int(line.split()[1]) for line in rollup.splitlines() if "Pss:" in line
                    )
                else:
                    total += child.memory_full_info().uss
            except (psutil.Error, OSError, StopIteration):
                continue
        self.most = max(self.most, total)


async def leanpage_tool(url: str, pages: int, concurrency: int, mode: str) -> dict:
    from leanpage import AsyncSession

    started = time.perf_counter()
    async with AsyncSession(mode=mode) as session:
        await session.get(url + "?start")
        start = time.perf_counter() - started
        one = []
        for index in range(pages):
            began = time.perf_counter()
            await session.get(f"{url}?one={index}")
            one.append(time.perf_counter() - began)
        with Peak() as peak:
            began = time.perf_counter()
            urls = [f"{url}?many={index}" for index in range(pages)]
            await session.map(urls, concurrency=concurrency, return_exceptions=False)
            many = time.perf_counter() - began
    return {"start": start, "one": one, "many": many, "memory": peak.most}


async def playwright_tool(url: str, pages: int, concurrency: int, block: bool) -> dict:
    from playwright.async_api import async_playwright

    started = time.perf_counter()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome")
        context = await browser.new_context()
        if block:
            await context.route(
                "**/*",
                lambda route: (
                    route.abort() if route.request.resource_type in BLOCKED else route.continue_()
                ),
            )

        async def load(address: str) -> None:
            page = await context.new_page()
            try:
                await page.goto(address, wait_until="domcontentloaded")
                await page.content()
            finally:
                await page.close()

        await load(url + "?start")
        start = time.perf_counter() - started
        one = []
        for index in range(pages):
            began = time.perf_counter()
            await load(f"{url}?one={index}")
            one.append(time.perf_counter() - began)
        gate = asyncio.Semaphore(concurrency)

        async def limited(index: int) -> None:
            async with gate:
                await load(f"{url}?many={index}")

        with Peak() as peak:
            began = time.perf_counter()
            await asyncio.gather(*(limited(index) for index in range(pages)))
            many = time.perf_counter() - began
        await browser.close()
    return {"start": start, "one": one, "many": many, "memory": peak.most}


def selenium_tool(url: str, pages: int, concurrency: int) -> dict:
    from selenium import webdriver

    def driver():
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new")
        options.page_load_strategy = "eager"  # DOMContentLoaded, like the others.
        return webdriver.Chrome(options=options)

    started = time.perf_counter()
    first = driver()
    try:
        first.get(url + "?start")
        _ = first.page_source
        start = time.perf_counter() - started
        one = []
        for index in range(pages):
            began = time.perf_counter()
            first.get(f"{url}?one={index}")
            _ = first.page_source
            one.append(time.perf_counter() - began)
    finally:
        first.quit()
    # Selenium drives one page per browser: `concurrency` browsers, each on its own thread.
    with Peak() as peak:
        began = time.perf_counter()
        drivers = [driver() for _ in range(concurrency)]
        try:
            chunks = [range(start, pages, concurrency) for start in range(concurrency)]

            def work(pair) -> None:
                own, indexes = pair
                for index in indexes:
                    own.get(f"{url}?many={index}")
                    _ = own.page_source

            with ThreadPoolExecutor(concurrency) as pool:
                list(pool.map(work, zip(drivers, chunks, strict=True)))
            many = time.perf_counter() - began
        finally:
            for each in drivers:
                each.quit()
    return {"start": start, "one": one, "many": many, "memory": peak.most}


async def crawlee_tool(url: str, pages: int, concurrency: int, kind: str) -> dict:
    os.environ.setdefault("CRAWLEE_STORAGE_DIR", tempfile.mkdtemp(prefix="crawlee-"))
    from crawlee import ConcurrencySettings

    async def run(urls: list[str], parallel: int) -> float:
        settings = ConcurrencySettings(
            min_concurrency=parallel, desired_concurrency=parallel, max_concurrency=parallel
        )
        if kind == "playwright":
            from crawlee.crawlers import PlaywrightCrawler

            crawler = PlaywrightCrawler(
                concurrency_settings=settings,
                headless=True,
                browser_launch_options={"channel": "chrome"},
            )

            @crawler.router.default_handler
            async def handle(context) -> None:
                await context.page.content()

        else:
            from crawlee.crawlers import BeautifulSoupCrawler

            crawler = BeautifulSoupCrawler(concurrency_settings=settings)

            @crawler.router.default_handler
            async def handle(context) -> None:
                context.soup.title  # noqa: B018

        began = time.perf_counter()
        await crawler.run(urls)
        return time.perf_counter() - began

    start = await run([url + "?start"], 1)
    sequential = await run([f"{url}?one={index}" for index in range(pages)], 1)
    with Peak() as peak:
        many = await run([f"{url}?many={index}" for index in range(pages)], concurrency)
    return {"start": start, "one": [sequential / pages], "many": many, "memory": peak.most}


async def scrapling_tool(url: str, pages: int, concurrency: int, kind: str) -> dict:
    gate = asyncio.Semaphore(concurrency)
    started = time.perf_counter()
    if kind == "browser":
        from scrapling.fetchers import AsyncStealthySession

        session = AsyncStealthySession(
            headless=True, real_chrome=True, disable_resources=True, max_pages=concurrency
        )
    else:
        from scrapling.fetchers import AsyncFetcher

        session = contextlib.nullcontext(AsyncFetcher)
    async with session as fetcher:
        load = fetcher.fetch if kind == "browser" else fetcher.get

        async def one(address: str) -> None:
            async with gate:
                page = await load(address)
            if page.status >= 400:
                raise RuntimeError(f"HTTP {page.status}")

        await one(url + "?start")
        start = time.perf_counter() - started
        times = []
        for index in range(pages):
            began = time.perf_counter()
            await one(f"{url}?one={index}")
            times.append(time.perf_counter() - began)
        with Peak() as peak:
            began = time.perf_counter()
            await asyncio.gather(*(one(f"{url}?many={index}") for index in range(pages)))
            many = time.perf_counter() - began
    return {"start": start, "one": times, "many": many, "memory": peak.most}


async def crawl4ai_tool(url: str, pages: int, concurrency: int) -> dict:
    from crawl4ai import (
        AsyncWebCrawler,
        BrowserConfig,
        CacheMode,
        CrawlerRunConfig,
        SemaphoreDispatcher,
    )

    browser = BrowserConfig(
        browser_type="chromium", channel="chrome", chrome_channel="chrome", verbose=False
    )
    run = CrawlerRunConfig(
        cache_mode=CacheMode.BYPASS, wait_until="domcontentloaded", verbose=False
    )

    def check(result) -> None:
        if not result.success:
            raise RuntimeError(f"{result.url}: {result.error_message}")

    started = time.perf_counter()
    async with AsyncWebCrawler(config=browser) as crawler:
        check(await crawler.arun(url + "?start", config=run))
        start = time.perf_counter() - started
        one = []
        for index in range(pages):
            began = time.perf_counter()
            check(await crawler.arun(f"{url}?one={index}", config=run))
            one.append(time.perf_counter() - began)
        with Peak() as peak:
            began = time.perf_counter()
            results = await crawler.arun_many(
                [f"{url}?many={index}" for index in range(pages)],
                config=run,
                dispatcher=SemaphoreDispatcher(semaphore_count=concurrency),
            )
            many = time.perf_counter() - began
        for result in results:
            check(result)
    return {"start": start, "one": one, "many": many, "memory": peak.most}


TOOLS = {
    "leanpage, fast mode": lambda u, n, c: leanpage_tool(u, n, c, "fast"),
    "leanpage, raw mode": lambda u, n, c: leanpage_tool(u, n, c, "raw"),
    "leanpage, http mode": lambda u, n, c: leanpage_tool(u, n, c, "http"),
    "Playwright": lambda u, n, c: playwright_tool(u, n, c, block=False),
    "Playwright, images blocked": lambda u, n, c: playwright_tool(u, n, c, block=True),
    "Selenium": lambda u, n, c: asyncio.to_thread(selenium_tool, u, n, c),
    "Crawlee, PlaywrightCrawler": lambda u, n, c: crawlee_tool(u, n, c, "playwright"),
    "Crawlee, BeautifulSoupCrawler": lambda u, n, c: crawlee_tool(u, n, c, "http"),
    "Scrapling, StealthySession": lambda u, n, c: scrapling_tool(u, n, c, "browser"),
    "Scrapling, AsyncFetcher": lambda u, n, c: scrapling_tool(u, n, c, "http"),
    "Crawl4AI": crawl4ai_tool,
}


async def main(pages: int, concurrency: int, only: list[str] | None) -> list[tuple]:
    origin = await Origin().start()
    url = origin.url("/shop")
    rows = []
    try:
        for name, tool in TOOLS.items():
            if only and not any(name.lower().startswith(word.lower()) for word in only):
                continue
            print(f"{name} ...", file=sys.stderr)
            try:
                result = await tool(url, pages, concurrency)
            except ImportError as error:
                rows.append((name, f"not installed ({error.name or error})"))
                continue
            except Exception as error:
                rows.append((name, f"failed: {type(error).__name__}: {error}"[:120]))
                continue
            rows.append(
                (
                    name,
                    f"{result['start']:.2f} s",
                    f"{statistics.median(result['one']) * 1000:.0f} ms",
                    f"{pages / result['many']:.1f}",
                    f"{result['memory'] / 1_000_000:.0f} MB" if result["memory"] else "-",
                )
            )
    finally:
        await origin.close()
    return rows


def versions() -> str:
    """The versions of the packages compared, and of the Chrome they ran."""
    from importlib import metadata

    found = []
    for name in (
        "leanpage",
        "playwright",
        "selenium",
        "crawlee",
        "scrapling",
        "crawl4ai",
        "curl_cffi",
    ):
        try:
            found.append(f"{name} {metadata.version(name)}")
        except metadata.PackageNotFoundError:
            continue
    try:
        from leanpage.chromium import find_browser

        reply = subprocess.run(
            [find_browser(), "--version"], capture_output=True, text=True, timeout=30
        )
        found.append(reply.stdout.strip())
    except Exception:  # Only a note: a browser that does not say its version is no failure.
        pass
    return ", ".join(part for part in found if part)


def table(rows: list[tuple], pages: int, concurrency: int) -> str:
    header = ("tool", "start", "one by one", f"pages/s, {concurrency} at once", "memory")
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for row in rows:
        cells = list(row) + [""] * (len(header) - len(row))
        lines.append("| " + " | ".join(cells) + " |")
    note = f"{pages} loads of a local test page per tool; see benchmarks/compare.py."
    return "\n".join(lines) + "\n\n" + note + "\n\n" + versions() + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pages", type=int, default=40)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--only", action="append", help="run tools whose name starts so")
    parser.add_argument("--output", type=Path, help="also write the table to this file")
    args = parser.parse_args()
    rows = asyncio.run(main(args.pages, args.concurrency, args.only))
    text = table(rows, args.pages, args.concurrency)
    print(text)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
