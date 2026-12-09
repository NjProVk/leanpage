"""session.crawl(): follow a site's links from a start address, many pages at a time.

    async for url, response in session.crawl("https://example.com/", max_pages=200):
        if isinstance(response, Exception):
            continue
        print(url, response.title)

Each address is loaded once, with the session's cookies, proxy and options. robots.txt is
read only when asked for (`robots=True`): a crawl of a site of your own should not depend on
the file a production site serves.
"""

import asyncio
import fnmatch
import logging
import re
import time
from collections import deque
from urllib.parse import urldefrag, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from .errors import LeanpageError

log = logging.getLogger(__name__)

SCOPES = ("host", "domain", "all")
# Files, not pages: a browser would download them rather than show them.
_FILES = frozenset(
    {
        "7z", "apk", "avi", "bin", "bmp", "css", "csv", "dmg", "doc", "docx", "eot", "exe",
        "flac", "gif", "gz", "ico", "iso", "jpeg", "jpg", "js", "json", "m4a", "mjs", "mkv",
        "mov", "mp3", "mp4", "msi", "odt", "ogg", "otf", "pdf", "png", "ppt", "pptx", "rar",
        "rss", "svg", "tar", "tgz", "tif", "tiff", "ttf", "wav", "webm", "webp", "woff",
        "woff2", "xls", "xlsx", "xml", "zip",
    }
)  # fmt: skip


def normal(url: str) -> str:
    """The address as a crawl tells it apart: no fragment, lower-case scheme and host, no
    default port, "/" for an empty path."""
    url, _ = urldefrag(url)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    port = parts.port
    netloc = host if port in (None, default) else f"{host}:{port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))


def _domain(host: str) -> str:
    labels = host.split(".")
    if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in {"co", "com", "org", "net"}:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _matcher(rules, name: str):
    """A function telling whether an address matches `rules`: glob patterns ("*" for any
    text), compiled regular expressions, or functions of the address. None matches all."""
    if rules is None:
        return None
    if isinstance(rules, (str, re.Pattern)) or callable(rules):
        rules = [rules]
    tests = []
    for rule in rules:
        if isinstance(rule, re.Pattern):
            tests.append(lambda url, rule=rule: rule.search(url) is not None)
        elif isinstance(rule, str):
            tests.append(lambda url, rule=rule: fnmatch.fnmatchcase(url, rule))
        elif callable(rule):
            tests.append(rule)
        else:
            raise TypeError(f"{name} takes patterns, compiled expressions or functions")
    return lambda url: any(test(url) for test in tests)


class _Robots:
    """robots.txt per origin, read once, by the rules of RFC 9309."""

    def __init__(self, session, agent: str, options: dict):
        self.session = session
        self.agent = agent
        self.options = options
        self.parsers: dict[str, RobotFileParser] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.next_at: dict[str, float] = {}

    async def parser(self, url: str) -> RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        lock = self.locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin not in self.parsers:
                self.parsers[origin] = await self._read(origin)
        return self.parsers[origin]

    async def _read(self, origin: str) -> RobotFileParser:
        parser = RobotFileParser(origin + "/robots.txt")
        try:
            answer = await self.session.get(origin + "/robots.txt", mode="raw", **self.options)
        except LeanpageError as error:
            log.info("No robots.txt from %s (%s): nothing is crawled there", origin, error)
            parser.disallow_all = True  # Unreachable: RFC 9309 says assume complete disallow.
            return parser
        if answer.status_code >= 500 or answer.status_code == 429:
            parser.disallow_all = True
        elif answer.status_code >= 400:
            parser.allow_all = True  # No robots.txt: everything may be crawled.
        else:
            parser.parse(answer.text.splitlines())
        return parser

    async def allows(self, url: str) -> bool:
        return (await self.parser(url)).can_fetch(self.agent, url)

    async def pace(self, url: str) -> None:
        """Wait out the site's Crawl-delay before the next load there."""
        parser = await self.parser(url)
        delay = parser.crawl_delay(self.agent) or 0
        if not delay:
            return
        host = urlsplit(url).netloc
        now = time.monotonic()
        start = max(now, self.next_at.get(host, now))
        self.next_at[host] = start + float(delay)
        if start > now:
            await asyncio.sleep(start - now)


async def crawl(
    session,
    start: str,
    *,
    max_pages: int | None = 1000,
    max_depth: int | None = None,
    scope: str = "host",
    allow=None,
    deny=None,
    robots: bool | str = False,
    concurrency: int | None = None,
    options: dict,
):
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {list(SCOPES)}")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be at least 1, or None for no limit")
    if max_depth is not None and max_depth < 0:
        raise ValueError("max_depth cannot be negative")
    if concurrency is None:
        concurrency = session._attach().options.max_pages
    if concurrency < 1:
        raise ValueError("concurrency must be at least 1")
    start = normal(session._address(start))
    allowed = _matcher(allow, "allow")
    denied = _matcher(deny, "deny")
    agent = robots if isinstance(robots, str) else "*"
    rules = _Robots(session, agent, {"timeout": options.get("timeout")}) if robots else None
    if rules is not None and rules.options["timeout"] is None:
        del rules.options["timeout"]
    home = urlsplit(start).hostname or ""

    def follows(url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            return False
        host = parts.hostname or ""
        if scope == "host" and host != home:
            return False
        if scope == "domain" and _domain(host) != _domain(home):
            return False
        last = parts.path.rsplit("/", 1)[-1]
        if "." in last and last.rsplit(".", 1)[1].lower() in _FILES:
            return False
        if allowed is not None and not allowed(url):
            return False
        return denied is None or not denied(url)

    waiting: deque[tuple[str, int]] = deque([(start, 0)])
    seen = {start}
    running: dict[asyncio.Task, tuple[str, int]] = {}
    given = 0

    async def load(url: str):
        if rules is not None:
            await rules.pace(url)
        return await session.get(url, **options)

    try:
        while waiting or running:
            while (
                waiting
                and len(running) < concurrency
                and (max_pages is None or given + len(running) < max_pages)
            ):
                url, depth = waiting.popleft()
                if rules is not None and not await rules.allows(url):
                    log.debug("robots.txt disallows %s", url)
                    continue
                running[asyncio.ensure_future(load(url))] = (url, depth)
            if not running:
                break
            done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                url, depth = running.pop(task)
                try:
                    outcome = task.result()
                except Exception as exc:
                    outcome = exc
                given += 1
                yield url, outcome
                if isinstance(outcome, Exception) or outcome.status_code >= 400:
                    continue
                final = normal(outcome.url)
                if given == 1 and final != start:
                    home = urlsplit(final).hostname or home  # The site lives where it sent us.
                seen.add(final)
                if max_depth is not None and depth >= max_depth:
                    continue
                if rules is not None and "nofollow" in (outcome.meta.get("robots") or ""):
                    continue
                for link in outcome.links():
                    address = normal(link)
                    if address not in seen and follows(address):
                        seen.add(address)
                        waiting.append((address, depth + 1))
            if max_pages is not None and given >= max_pages:
                break
    finally:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
