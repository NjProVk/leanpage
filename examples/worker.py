"""A long-running worker: URLs come in on stdin, one per line; results go out as JSON lines.

printf 'https://example.com\nhttps://example.org\n' | python examples/worker.py
python examples/worker.py --proxy-file proxies.txt < urls.txt > results.jsonl

One session stays open for the whole run, so Chromium is started once. Several consumers
share it; `max_pages` decides how many pages load at the same time. Progress and the engine's
state are logged to stderr.
"""

import argparse
import asyncio
import json
import logging
import sys

import leanpage
from leanpage import AsyncSession, LeanpageError, ProxyPool, Retry

log = logging.getLogger("worker")


async def consume(session: AsyncSession, queue: asyncio.Queue) -> None:
    while True:
        url = await queue.get()
        try:
            response = await session.get(url)
            record = {
                "url": url,
                "status": response.status_code,
                "complete": response.complete,
                "attempts": response.attempts,
                "proxy": response.proxy,
                "html": response.text,
            }
        except LeanpageError as error:
            record = {"url": url, "error": f"{type(error).__name__}: {error}"}
        except Exception as error:  # A bad URL must not end the consumer that met it.
            record = {"url": url, "error": f"{type(error).__name__}: {error}"}
        # ASCII-only JSON: safe for any terminal or pipe encoding, lossless for the reader.
        print(json.dumps(record), flush=True)
        queue.task_done()


async def report(every: float) -> None:
    while True:
        await asyncio.sleep(every)
        for state in leanpage.stats():
            log.info(
                "tabs %d/%d, queued %d, loaded %d, chromium starts %d",
                state["open_tabs"],
                state["max_pages"],
                state["queued"],
                state["pages_loaded"],
                state["chromium_starts"],
            )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--proxy-file", help="rotate through the proxies in this file")
    parser.add_argument("--consumers", type=int, default=16, help="requests in flight (16)")
    parser.add_argument("--rate", type=float, help="page loads per second and host")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(name)s: %(message)s")

    proxy = ProxyPool.from_file(options.proxy_file) if options.proxy_file else None
    queue: asyncio.Queue = asyncio.Queue(maxsize=options.consumers * 4)
    async with AsyncSession(
        proxy=proxy, retry=Retry(3), rate_limit=options.rate, timeout=30
    ) as session:
        helpers = [asyncio.ensure_future(consume(session, queue)) for _ in range(options.consumers)]
        helpers.append(asyncio.ensure_future(report(10.0)))
        try:
            while line := await asyncio.to_thread(sys.stdin.readline):
                if url := line.strip():
                    await queue.put(url)  # Blocks when the queue is full: natural backpressure.
            await queue.join()
        finally:
            for helper in helpers:
                helper.cancel()
            await asyncio.gather(*helpers, return_exceptions=True)
    # Leaving the block closed the session: Chromium is stopped and its profile removed.


if __name__ == "__main__":
    asyncio.run(main())
