"""How close to a plain HTTP request? The four modes against an HTTP client, same pages.

    python benchmarks/speed.py                       # a local page with realistic weight
    python benchmarks/speed.py https://example.com   # any URL you are allowed to load

The local page has a stylesheet, images, two scripts, a slow third-party-style script and
content that a script adds, each answered after a small artificial delay. Everything is on
loopback, so the numbers show what each mode waits for, not your network.

The HTTP baseline is curl_cffi if it is installed, otherwise urllib from the standard library.
"""

import argparse
import asyncio
import statistics
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import leanpage  # noqa: E402
from leanpage import AsyncSession  # noqa: E402
from servers import Origin  # noqa: E402


async def plain_http(url: str, rounds: int) -> tuple[str, list[float]]:
    try:
        from curl_cffi.requests import AsyncSession as Curl
    except ImportError:

        def once() -> None:
            with urllib.request.urlopen(url, timeout=30) as reply:
                reply.read()

        times = []
        for _ in range(rounds + 1):
            started = time.perf_counter()
            await asyncio.to_thread(once)
            times.append(time.perf_counter() - started)
        return "urllib (new connection each time)", times[1:]

    times = []
    async with Curl(impersonate="chrome") as client:
        for _ in range(rounds + 1):
            started = time.perf_counter()
            await client.get(url)
            times.append(time.perf_counter() - started)
    return "curl_cffi", times[1:]  # The first request pays for the connection.


async def measure(session: AsyncSession, url: str, rounds: int, **options) -> tuple[list, object]:
    await session.get(url, **options)  # Connection and tab are warm afterwards.
    times = []
    for _ in range(rounds):
        started = time.perf_counter()
        response = await session.get(url, **options)
        times.append(time.perf_counter() - started)
    return times, response


def row(label: str, times: list[float], note: str = "") -> None:
    median = statistics.median(times) * 1000
    fastest = min(times) * 1000
    print(f"{label:34s} {median:8.1f} ms   (best {fastest:6.1f})   {note}")


async def main(url: str | None, rounds: int, marker: str | None) -> None:
    origin = None
    if url is None:
        origin = await Origin().start()
        url, marker = origin.url("/shop"), 'id="data"'
        print("local page: stylesheet 60 ms, 4 images 80 ms, script 40 ms, a 300 ms async")
        print("third-party-style script, and data a script fetches (50 ms) and inserts\n")

    started = time.perf_counter()
    async with AsyncSession() as session:
        await session.warm()
        print(f"Chromium cold start: {(time.perf_counter() - started) * 1000:.0f} ms (once)\n")
        print(f"{'':34s} {'median':>8s}")
        name, times = await plain_http(url, rounds)
        row(f"plain HTTP ({name})", times, "raw HTML, no scripts")

        times, response = await measure(session, url, rounds, mode="status")
        row('mode="status"', times, f"status {response.status_code} only, body not downloaded")

        times, response = await measure(session, url, rounds, mode="raw")
        row('mode="raw"', times, f"raw HTML through Chromium, {len(response.content)} bytes")

        for mode in ("fast", "full"):
            times, response = await measure(session, url, rounds, mode=mode)
            has = "" if marker is None else f", script content: {marker in response.text}"
            row(f'mode="{mode}"', times, f"rendered{has}")
        if marker:
            selector = "#data" if origin else None
            if selector:
                options = {"mode": "fast", "wait_for": selector}
                times, response = await measure(session, url, rounds, **options)
                row('mode="fast", wait_for', times, f"script content: {marker in response.text}")

        if origin is None:
            return  # A hundred loads at once are for our own loopback page, not for a site.

        # A live page: opened once, then worked with real input, as a person would.
        form = origin.url("/form")
        opened, typed, clicked, read = [], [], [], []
        for _ in range(rounds):
            started = time.perf_counter()
            async with await session.open(form) as page:
                opened.append(time.perf_counter() - started)
                started = time.perf_counter()
                await page.type("#name", "leanpage")
                typed.append(time.perf_counter() - started)
                started = time.perf_counter()
                await page.click("#go")
                clicked.append(time.perf_counter() - started)
                started = time.perf_counter()
                await page.text("#out")
                read.append(time.perf_counter() - started)
        print()
        row("open(): new tab + page loaded", opened, "a form with two iframes")
        row('type("#name", 8 characters)', typed, "16 key events")
        row('click("#go")', clicked, "wait, scroll, mouse down and up")
        row('text("#out")', read, "one evaluation")
        # Throughput: one session per tab. A single session would be held back by Chromium's
        # limit of six connections per host, which says nothing about the engine.
        tabs = leanpage.stats()[0]["max_pages"]
        count = 96
        peers = [AsyncSession() for _ in range(tabs)]
        try:
            for mode in ("status", "raw", "fast"):
                await asyncio.gather(*(peer.get(url, mode=mode) for peer in peers))
                started = time.perf_counter()
                loads = (peers[index % tabs].get(url, mode=mode) for index in range(count))
                await asyncio.gather(*loads)
                rate = count / (time.perf_counter() - started)
                print(f'\n{count} loads, {tabs} sessions, mode="{mode}": {rate:.0f} pages/s')
        finally:
            await asyncio.gather(*(peer.close() for peer in peers))
    await origin.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", nargs="?", help="default: a local test page")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--marker", help="text that only appears once scripts have run")
    arguments = parser.parse_args()
    asyncio.run(main(arguments.url, arguments.rounds, arguments.marker))
