"""Load URLs through a rotating pool of proxies, then show how each proxy did.

python examples/proxy_rotation.py proxies.txt https://example.com https://example.org

proxies.txt holds one proxy per line: http://user:password@host:port, user:password@host:port
or host:port:user:password. Lines starting with # are skipped.
"""

import argparse
import asyncio

from leanpage import AsyncSession, LeanpageError, ProxyPool, Retry


async def fetch(session: AsyncSession, url: str) -> str:
    try:
        response = await session.get(url)
    except LeanpageError as error:
        return f"{url}: failed, {type(error).__name__}: {error}"
    attempts = "" if response.attempts == 1 else f" after {response.attempts} attempts"
    return f"{url}: HTTP {response.status_code} via {response.proxy}{attempts}"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("proxy_file")
    parser.add_argument("urls", nargs="+")
    parser.add_argument("--retry", type=int, default=3, help="extra attempts per URL (3)")
    options = parser.parse_args()

    pool = ProxyPool.from_file(options.proxy_file, max_failures=2, cooldown=120)
    print(f"{len(pool)} proxies loaded")
    retry = Retry(options.retry)
    async with AsyncSession(proxy=pool, retry=retry, rate_limit=5, timeout=30) as session:
        for line in await asyncio.gather(*(fetch(session, url) for url in options.urls)):
            print(line)

    print("\nproxy                              ok  failed  resting  avg seconds")
    for entry in pool.stats():  # entry.proxy never contains the password.
        print(
            f"{entry.proxy:32s} {entry.succeeded:4d} {entry.failed:7d} "
            f"{entry.resting:7.0f}s {entry.average_seconds:10.2f}"
        )


if __name__ == "__main__":
    asyncio.run(main())
