"""The shortest useful programs: one page, blocking and with asyncio.

python examples/quickstart.py https://example.com
"""

import asyncio
import sys

from leanpage import AsyncSession, Session


def blocking(url: str) -> None:
    with Session(timeout=30) as session:
        response = session.get(url)
        print(f"blocking: HTTP {response.status_code}, {len(response.text)} characters")


async def with_asyncio(url: str) -> None:
    async with AsyncSession(timeout=30) as session:
        response = await session.get(url, evaluate="document.title")
        print(f"asyncio:  HTTP {response.status_code}, title {response.result!r}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://example.com"
    blocking(target)
    asyncio.run(with_asyncio(target))
