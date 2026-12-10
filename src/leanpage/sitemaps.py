"""The addresses a site lists in its sitemaps, read without rendering.

    urls = await session.site_urls("https://example.com/")

Sitemaps are found where robots.txt names them (`Sitemap:` lines), else at /sitemap.xml and
/sitemap_index.xml. Sitemap indexes are followed, gzip files decompressed, and RSS, Atom and
plain-text sitemaps read as well. Every file is loaded in raw mode, as the session.
"""

import asyncio
import datetime
import html
import logging
import re
import zlib
from urllib.parse import urljoin, urlsplit

from .crawl import SCOPES, admits, matcher, normal
from .errors import LeanpageError

log = logging.getLogger(__name__)

MAX_SITEMAPS = 500  # Files read for one site, indexes included.
_MAX_SIZE = 64 * 1024 * 1024  # Bytes of one decompressed file; the protocol allows 50 MB.
_SITEMAP_LINE = re.compile(r"^[ \t]*sitemap[ \t]*:[ \t]*(\S+)", re.IGNORECASE | re.MULTILINE)
_INDEX = re.compile(r"<(?:[\w-]+:)?sitemapindex[\s>]", re.IGNORECASE)
_URLSET = re.compile(r"<(?:[\w-]+:)?urlset[\s>]", re.IGNORECASE)
# <loc> of a <url> or a <sitemap>; never <image:loc> or <video:loc>, which name media.
_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[\s*(.*?)\s*\]\]>|([^<]*?))\s*</loc>", re.I | re.S)
_FEED = re.compile(r"<(?:rss|feed)[\s>]", re.IGNORECASE)
_RSS_LINK = re.compile(
    r"<item\b.*?<link>\s*(?:<!\[CDATA\[)?\s*([^<\]]+?)\s*(?:\]\]>)?\s*</link>", re.I | re.S
)
_ATOM_LINK = re.compile(r"<entry\b.*?<link\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)", re.I | re.S)
# An <url> or a <sitemap> entry, for its <lastmod>: read only when `since` asks for it.
_ENTRY = re.compile(r"<(?:[\w-]+:)?(url|sitemap)\b[^>]*>(.*?)</(?:[\w-]+:)?\1\s*>", re.I | re.S)
_LASTMOD = re.compile(r"<lastmod>\s*([^<]+?)\s*</lastmod>", re.I)
# W3C Datetime, as sitemaps write it: 2026, 2026-12, 2026-12-10, 2026-12-10T09:30:00+01:00.
_W3C = re.compile(
    r"(\d{4})(?:-(\d{2})(?:-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?)?)?)?$",
    re.I,
)


def moment(value) -> float | None:
    """A point in time as seconds since the epoch: a datetime (naive ones are UTC), a date,
    a number, or a W3C Datetime text as sitemaps write it; None when it is none of these."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return value.timestamp()
    if isinstance(value, datetime.date):
        return datetime.datetime(
            value.year, value.month, value.day, tzinfo=datetime.timezone.utc
        ).timestamp()
    found = _W3C.match(str(value).strip())
    if found is None:
        return None
    year, month, day, hour, minute, second, zone = found.groups()
    offset = datetime.timedelta(0)
    if zone and zone.upper() != "Z":
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        offset = sign * datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    try:
        when = datetime.datetime(
            int(year), int(month or 1), int(day or 1), int(hour or 0), int(minute or 0),
            int(second or 0), tzinfo=datetime.timezone(offset),
        )  # fmt: skip
    except ValueError:
        return None
    return when.timestamp()


def _unpacked(body: bytes) -> bytes:
    """A gzip file decompressed, at most _MAX_SIZE of it; anything else as it is."""
    if body[:2] != b"\x1f\x8b":
        return body
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = inflater.decompress(body, _MAX_SIZE)
    except zlib.error as error:
        raise ValueError(f"a broken gzip file: {error}") from None
    if inflater.unconsumed_tail:
        log.warning("A sitemap larger than %d bytes was cut there", _MAX_SIZE)
    return out


def parse(body: bytes, url: str, since: float | None = None) -> tuple[list[str], list[str]]:
    """(sitemaps, pages) a sitemap file names: an index names sitemaps, the rest pages.
    With `since` (seconds since the epoch), entries whose <lastmod> is older are left out;
    those without one are kept."""
    text = _unpacked(body).decode("utf-8", errors="replace")
    if since is not None and (_INDEX.search(text[:4096]) or _URLSET.search(text)):
        text = _changed(text, since)

    def found(matches) -> list[str]:
        addresses = []
        for match in matches:
            value = match if isinstance(match, str) else (match[0] or match[1])
            value = html.unescape(value).strip()
            if value:
                addresses.append(urljoin(url, value))
        return addresses

    head = text[:4096]
    if _INDEX.search(head) or (not _URLSET.search(head) and _INDEX.search(text)):
        return found(_LOC.findall(text)), []
    if _URLSET.search(text):
        return [], found(_LOC.findall(text))
    if _FEED.search(head):
        return [], found(_RSS_LINK.findall(text) or _ATOM_LINK.findall(text))
    lines = (line.strip() for line in text.splitlines())
    return [], [line for line in lines if line.startswith(("http://", "https://"))]


def _changed(text: str, since: float) -> str:
    """The sitemap without its entries that have not changed since `since`."""

    def kept(entry: re.Match) -> str:
        found = _LASTMOD.search(entry[2])
        when = moment(found[1]) if found else None
        return entry[0] if when is None or when >= since else ""

    return _ENTRY.sub(kept, text)


def _plain(session) -> str:
    return getattr(session, "_auto_first", "raw")


def named_in_robots(text: str, origin: str) -> list[str]:
    """The sitemaps a robots.txt names, absolute."""
    return list(
        dict.fromkeys(urljoin(origin + "/", found) for found in _SITEMAP_LINE.findall(text))
    )


async def _get(session, url: str, options: dict):
    """The body of a file, read without a tab where curl_cffi is installed (as auto mode
    reads first), else in raw mode; None when there is none to read."""
    try:
        response = await session.get(url, mode=_plain(session), **options)
    except (LeanpageError, TimeoutError, ValueError) as error:
        log.info("Sitemap %s not read: %s", url, error)
        return None
    if response.status_code >= 400:
        # Many sites have no sitemap or robots.txt: nothing worth telling about.
        quiet = response.status_code in (404, 410)
        (log.debug if quiet else log.info)(
            "Sitemap %s not read: HTTP %d", url, response.status_code
        )
        return None
    return response.content


async def sitemap_urls(
    session,
    start: str,
    *,
    keep=None,
    limit: int | None = None,
    concurrency: int = 4,
    options: dict | None = None,
    since=None,
) -> list[str]:
    """The page addresses of the site's sitemaps, in their order, each once, at most `limit`.

    `keep(url)` says which addresses count; `options` go to every request (a timeout, say).
    `since` (a datetime, a date, a timestamp or "2026-12-01") leaves out the pages, and the
    sitemaps of an index, whose <lastmod> is older; those without one are kept.
    """
    options = dict(options or {})
    changed = None
    if since is not None:
        changed = moment(since)
        if changed is None:
            raise ValueError(
                f"since takes a datetime, a date, a timestamp or a date text: {since!r}"
            )
    parts = urlsplit(start)
    origin = f"{parts.scheme}://{parts.netloc}"
    robots = await _get(session, origin + "/robots.txt", options)
    pending = named_in_robots(robots.decode("utf-8", "replace"), origin) if robots else []
    fallback = not pending
    if fallback:
        pending = [origin + "/sitemap.xml"]
    read: set[str] = set()
    pages: dict[str, None] = {}
    gate = asyncio.Semaphore(max(1, concurrency))

    async def one(url: str):
        async with gate:
            body = await _get(session, url, options)
        if body is None:
            return [], []
        try:
            return parse(body, url, changed)
        except ValueError as error:
            log.info("Sitemap %s not read: %s", url, error)
            return [], []

    while pending and len(read) < MAX_SITEMAPS:
        batch = [url for url in dict.fromkeys(pending) if url not in read]
        batch = batch[: MAX_SITEMAPS - len(read)]
        read.update(batch)
        pending = []
        for url, (maps, found) in zip(batch, await asyncio.gather(*map(one, batch)), strict=True):
            pending.extend(maps)
            for page in map(normal, found):
                if page not in pages and (keep is None or keep(page)):
                    pages[page] = None
                    if limit is not None and len(pages) >= limit:
                        return list(pages)
            if fallback and url == origin + "/sitemap.xml" and not maps and not found:
                pending.append(origin + "/sitemap_index.xml")
    return list(pages)


async def site_urls(
    session,
    start: str,
    *,
    limit: int | None = 10_000,
    scope: str = "host",
    allow=None,
    deny=None,
    links: bool = True,
    options: dict | None = None,
    since=None,
) -> list[str]:
    """A site's addresses without rendering: those of its sitemaps, then the start page and
    its links that the sitemaps lack. Within `scope` and `allow`/`deny` as for a crawl;
    files (PDFs, images) are listed too. At most `limit` (None: all). With `since`, only
    the sitemaps' pages changed since then, and no links: a link says nothing of when."""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {list(SCOPES)}")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1, or None for no limit")
    options = dict(options or {})
    start = normal(session._address(start))
    allowed, denied = matcher(allow, "allow"), matcher(deny, "deny")
    # Where the start leads first: a site that moves to www. lists its pages there.
    page = None
    try:
        page = await session.get(start, mode="raw" if links else "status", **options)
    except (LeanpageError, TimeoutError) as error:
        log.info("The start page %s was not read: %s", start, error)
    base = normal(page.url) if page is not None and page.status_code < 400 else start
    home = urlsplit(base).hostname or ""

    def keep(url: str) -> bool:
        return admits(url, home, scope, allowed, denied, files=True)

    found = dict.fromkeys(
        await sitemap_urls(session, base, keep=keep, limit=limit, options=options, since=since)
    )
    if links and since is None and page is not None and page.status_code < 400:
        for url in [base, *map(normal, page.links())]:
            if keep(url):
                found.setdefault(url)
    addresses = list(found)
    return addresses if limit is None else addresses[:limit]
