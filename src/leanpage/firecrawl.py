"""Firecrawl's v2 scrape, crawl and map calls, answered by `leanpage serve`.

    POST   /v2/scrape                one page: markdown, html, rawHtml, links, screenshot
    POST   /v2/crawl                 start following a site's links; answers a job id
    GET    /v2/crawl/<id>            the job's status and the pages it has so far
    GET    /v2/crawl/<id>/errors     the pages that failed to load
    DELETE /v2/crawl/<id>            stop the job
    POST   /v2/map                   a site's addresses: its page's links and its sitemap

Request and response bodies follow Firecrawl's API (docs.firecrawl.dev/api-reference), so
its SDKs work with leanpage's address as their API URL and the server's token as the key.
What needs Firecrawl's own services is refused: formats such as json and summary, actions,
webhooks, prompts. See docs/serve.md.
"""

import asyncio
import base64
import contextlib
import datetime
import re
import time
import uuid
from collections import OrderedDict
from urllib.parse import urlsplit, urlunsplit

from .errors import JavaScriptError, NavigationError, RequestTimeout
from .response import is_html

FORMATS = ("markdown", "html", "rawHtml", "links", "screenshot")
CRAWL_LIMIT = 1000  # Pages of a crawl that does not say; Firecrawl's 10000 is a lot to hold.
MAX_CRAWL_LIMIT = 10_000
MAX_CRAWLS = 10  # Crawls running at the same time.
KEEP = 3600.0  # Seconds a finished crawl's pages are kept for its client to collect.
MAP_LIMIT = 5000
MAX_MAP_LIMIT = 100_000
# The page-load outcomes of /metrics for the codes of failed loads.
OUTCOMES = {
    "SCRAPE_TIMEOUT": "timeout",
    "SCRAPE_FAILED": "navigation_error",
    "UNKNOWN_ERROR": "error",
}


class Failure(Exception):
    """An answer of Firecrawl's error shape: {"success": false, "error": ..., "code": ...}."""

    def __init__(self, status: int, message: str, code: str = "BAD_REQUEST"):
        super().__init__(message)
        self.status = status
        self.code = code

    def body(self) -> dict:
        return {"success": False, "error": str(self), "code": self.code}


def failure_of(error: BaseException) -> Failure:
    """The Firecrawl error for a failed page load."""
    message = f"{type(error).__name__}: {error}"
    if isinstance(error, RequestTimeout):
        return Failure(408, message, "SCRAPE_TIMEOUT")
    if isinstance(error, NavigationError):
        return Failure(502, message, "SCRAPE_FAILED")
    if isinstance(error, (TypeError, ValueError, JavaScriptError)):
        return Failure(400, message, "BAD_REQUEST")
    return Failure(500, message, "UNKNOWN_ERROR")


def _url(body: dict) -> str:
    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise Failure(400, '"url" must be a non-empty string')
    return url.strip()


def _seconds(value, name: str) -> float | None:
    """Firecrawl's milliseconds as seconds."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise Failure(400, f'"{name}" must be a number of milliseconds')
    return value / 1000


def _count(value, name: str, default: int, most: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
        raise Failure(400, f'"{name}" must be a whole number from 1 to {most}')
    return value


def _flag(body: dict, name: str, default: bool) -> bool:
    value = body.get(name, default)
    if not isinstance(value, bool):
        raise Failure(400, f'"{name}" must be true or false')
    return value


class Scrape:
    """What a scrape body (or a crawl's scrapeOptions) asks for, in leanpage's terms."""

    def __init__(self, body: dict):
        if not isinstance(body, dict):
            raise Failure(400, "The scrape options must be a JSON object")
        self.formats, full_page = self._formats(body.get("formats"))
        self.main = _flag(body, "onlyMainContent", True)
        if body.get("actions"):
            raise Failure(400, "leanpage does not run Firecrawl actions", "UNSUPPORTED")
        options: dict = {}
        headers = body.get("headers")
        if headers is not None:
            valid = isinstance(headers, dict) and all(
                isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
            )
            if not valid:
                raise Failure(400, '"headers" must be an object of strings')
            options["headers"] = headers
        timeout = _seconds(body.get("timeout"), "timeout")
        if timeout:
            options["timeout"] = timeout
        if _flag(body, "skipTlsVerification", False):
            options["verify"] = False
        if "screenshot" in self.formats:
            options["screenshot"] = "full" if full_page else True
        wait = _seconds(body.get("waitFor"), "waitFor")
        if wait:  # A pause after the page is ready, before it is read.
            options["evaluate"] = f"new Promise(done => setTimeout(done, {round(wait * 1000)}))"
        own = body.get("leanpage") or {}
        if not isinstance(own, dict):
            raise Failure(400, '"leanpage" must be an object of request options')
        self.options = options | own

    @staticmethod
    def _formats(value) -> tuple[set[str], bool]:
        if value is None:
            return {"markdown"}, False
        if not isinstance(value, list):
            raise Failure(400, '"formats" must be a list')
        wanted, full_page = set(), False
        for item in value:
            kind = item.get("type") if isinstance(item, dict) else item
            if isinstance(item, dict) and kind == "screenshot":
                full_page = full_page or bool(item.get("fullPage"))
            if kind == "screenshot@fullPage":
                kind, full_page = "screenshot", True
            if kind not in FORMATS:
                raise Failure(
                    400,
                    f"leanpage does not make the format {kind!r}; it makes {', '.join(FORMATS)}",
                    "UNSUPPORTED_FORMAT",
                )
            wanted.add(kind)
        return wanted or {"markdown"}, full_page

    def document(self, response, url: str) -> dict:
        """Firecrawl's document for a loaded page."""
        found: dict = {}
        page = is_html(response.content_type)
        if "markdown" in self.formats:
            readable = page or response._pdf()
            found["markdown"] = response.markdown(main=self.main) if readable else response.text
        if "html" in self.formats:
            found["html"] = response.text
        if "rawHtml" in self.formats:
            found["rawHtml"] = response.text
        if "links" in self.formats:
            found["links"] = response.links()
        if "screenshot" in self.formats:
            shot = response.screenshot
            found["screenshot"] = (
                "data:image/png;base64," + base64.b64encode(shot).decode("ascii") if shot else None
            )
        found["metadata"] = metadata(response, url)
        return found


def metadata(response, url: str) -> dict:
    """Firecrawl's metadata: the page's own, then sourceURL, url, statusCode, contentType."""
    meta = response.meta
    found = {
        "title": meta["title"] or response.title,
        "description": meta["description"],
        "language": meta["lang"],
        "robots": meta["robots"],
    }
    for key, value in meta["og"].items():
        if ":" not in key:
            found["og" + key.title().replace("_", "")] = value
    for key, value in meta["twitter"].items():
        found[f"twitter:{key}"] = value
    found |= {
        "sourceURL": url,
        "url": response.url,
        "statusCode": response.status_code,
        "contentType": response.content_type or None,
    }
    return {key: value for key, value in found.items() if value is not None}


_RAW_OPTIONS = ("headers", "timeout", "verify")  # Those of a scrape that raw mode takes too.


async def with_pdf_bytes(session, response, url: str, options: dict):
    """`response`, or for a PDF that a browser mode showed without keeping its bytes, the
    same address loaded again in raw mode, which keeps them."""
    if response._body is not None or not response._pdf():
        return response
    raw = {name: value for name, value in options.items() if name in _RAW_OPTIONS}
    return await session.get(url, **raw, mode="raw")


async def scrape(session, body: dict) -> dict:
    url = _url(body)
    wanted = Scrape(body)
    try:
        response = await session.get(url, **wanted.options)
        response = await with_pdf_bytes(session, response, url, wanted.options)
    except Exception as error:
        raise failure_of(error) from None
    # Markdown of a big page takes a while: off the event loop, other tabs' traffic goes on.
    return {"success": True, "data": await asyncio.to_thread(wanted.document, response, url)}


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:  # A sitemap or a page can hold anything.
        return ""


def _without_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


async def _sitemap(session, url: str, options: dict) -> list[str]:
    """The addresses in the site's sitemaps: those robots.txt names, or its sitemap.xml,
    with the indexes and gzipped files they lead to (see sitemaps.py)."""
    from .sitemaps import sitemap_urls

    try:
        others = {name: value for name, value in options.items() if name != "mode"}
        return await sitemap_urls(session, url, limit=MAX_MAP_LIMIT, options=others)
    except Exception:  # No sitemap is no error: the page's own links remain.
        return []


async def map_site(session, body: dict) -> dict:
    url = _url(body)
    limit = _count(body.get("limit"), "limit", MAP_LIMIT, MAX_MAP_LIMIT)
    search = body.get("search")
    if search is not None and not isinstance(search, str):
        raise Failure(400, '"search" must be a string')
    sitemap = body.get("sitemap", "include")
    if sitemap not in ("include", "skip", "only"):
        raise Failure(400, '"sitemap" must be "include", "skip" or "only"')
    subdomains = _flag(body, "includeSubdomains", True)
    plain = _flag(body, "ignoreQueryParameters", True)
    options: dict = {"mode": "raw"}
    timeout = _seconds(body.get("timeout"), "timeout")
    if timeout:
        options["timeout"] = timeout
    found: list[str] = []
    titles: dict[str, str] = {}
    if sitemap != "only":
        try:
            page = await session.get(url, **options)
        except Exception as error:
            raise failure_of(error) from None
        found += [page.url, *page.links()]
        if page.title:
            titles[_without_query(page.url) if plain else page.url] = page.title
    if sitemap != "skip":
        found += await _sitemap(session, url, options)
    host = _host(url)
    site = host.removeprefix("www.")
    links: dict[str, None] = {}
    for link in found:
        there = _host(link)
        if there == host or there == site or (subdomains and there.endswith("." + site)):
            links[_without_query(link) if plain else link] = None
    ordered = list(links)
    if search:
        term = search.lower()
        ordered.sort(key=lambda link: term not in link.lower())  # Stable: matches first.
    return {
        "success": True,
        "links": [
            {"url": link, "title": titles[link]} if link in titles else {"url": link}
            for link in ordered[:limit]
        ],
    }


def _when(seconds: float) -> str:
    moment = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


class _Job:
    def __init__(self, url: str):
        self.id = str(uuid.uuid4())
        self.url = url
        self.status = "scraping"
        self.pages: list[dict] = []
        self.errors: list[dict] = []
        self.total = 0
        self.created = time.time()
        self.finished: float | None = None
        self.task: asyncio.Task | None = None


def _crawl_options(body: dict, start: str) -> dict:
    """session.crawl() arguments for a Firecrawl crawl body."""
    limit = _count(body.get("limit"), "limit", CRAWL_LIMIT, MAX_CRAWL_LIMIT)
    depth = body.get("maxDiscoveryDepth")
    if depth is not None and (isinstance(depth, bool) or not isinstance(depth, int) or depth < 0):
        raise Failure(400, '"maxDiscoveryDepth" must be a whole number, 0 or more')
    patterns = {}
    for name in ("includePaths", "excludePaths"):
        given = body.get(name) or []
        if not isinstance(given, list) or not all(isinstance(item, str) for item in given):
            raise Failure(400, f'"{name}" must be a list of regular expressions')
        try:
            patterns[name] = [re.compile(item) for item in given]
        except re.error as error:
            raise Failure(400, f'"{name}": {error}') from None
    whole = _flag(body, "regexOnFullURL", False)
    anywhere = _flag(body, "allowExternalLinks", False)
    entire = _flag(body, "crawlEntireDomain", False) or anywhere
    path = urlsplit(start).path or "/"
    under = path if path.endswith("/") else path + "/"

    def target(address: str) -> str:
        return address if whole else urlsplit(address).path or "/"

    def allowed(address: str) -> bool:
        own = urlsplit(address).path or "/"
        if not entire and own != path and not own.startswith(under):
            return False  # Firecrawl's default: only addresses under the start.
        return not patterns["includePaths"] or any(
            pattern.search(target(address)) for pattern in patterns["includePaths"]
        )

    def denied(address: str) -> bool:
        return any(pattern.search(target(address)) for pattern in patterns["excludePaths"])

    concurrency = body.get("maxConcurrency")
    if concurrency is not None:
        concurrency = _count(concurrency, "maxConcurrency", 1, 64)
    return {
        "max_pages": limit,
        "max_depth": depth,
        "scope": "all"
        if anywhere
        else "domain"
        if _flag(body, "allowSubdomains", False)
        else "host",
        "allow": allowed,
        "deny": denied,
        "robots": not _flag(body, "ignoreRobotsTxt", False),
        "concurrency": concurrency,
    }


class Crawls:
    """Crawl jobs in memory: each runs in its own session until done, stopped or cancelled.

    `hide` removes proxy passwords from messages.
    """

    def __init__(self, hide=lambda text: text):
        self._jobs: OrderedDict[str, _Job] = OrderedDict()
        self._hide = hide

    def _expire(self) -> None:
        now = time.time()
        for key, job in tuple(self._jobs.items()):
            if job.finished is not None and now - job.finished > KEEP:
                del self._jobs[key]

    def _job(self, job_id: str) -> _Job:
        self._expire()
        job = self._jobs.get(job_id)
        if job is None:
            raise Failure(404, f"There is no crawl {job_id!r}, or it has expired", "NOT_FOUND")
        return job

    def start(self, body: dict, new_session, base: str) -> dict:
        """Begin a crawl in a session from `new_session()`, closed when the crawl ends; answer
        Firecrawl's job. `base` is the address clients reach this server at."""
        self._expire()
        for name in ("prompt", "webhook"):
            if body.get(name):
                raise Failure(400, f'leanpage does not support "{name}" in crawls', "UNSUPPORTED")
        url = _url(body)
        wanted = Scrape(body.get("scrapeOptions") or {})
        options = _crawl_options(body, url)
        running = sum(job.status == "scraping" for job in self._jobs.values())
        if running >= MAX_CRAWLS:
            raise Failure(429, f"{MAX_CRAWLS} crawls are running; wait for one", "TOO_MANY_CRAWLS")
        session = new_session()
        job = _Job(url)
        self._jobs[job.id] = job
        job.task = asyncio.ensure_future(self._run(job, session, wanted, options))
        return {"success": True, "id": job.id, "url": f"{base}/v2/crawl/{job.id}"}

    async def _run(self, job: _Job, session, wanted: Scrape, options: dict) -> None:
        try:
            async for address, outcome in session.crawl(job.url, **options, **wanted.options):
                job.total += 1
                if not isinstance(outcome, Exception):
                    try:
                        outcome = await with_pdf_bytes(session, outcome, address, wanted.options)
                    except Exception as error:
                        outcome = error
                if isinstance(outcome, Exception):
                    job.errors.append(
                        {
                            "id": str(uuid.uuid4()),
                            "timestamp": _when(time.time()),
                            "url": address,
                            "error": self._hide(f"{type(outcome).__name__}: {outcome}"),
                        }
                    )
                else:
                    job.pages.append(await asyncio.to_thread(wanted.document, outcome, address))
            job.status = "completed"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as error:
            job.status = "failed"
            job.errors.append(
                {
                    "id": str(uuid.uuid4()),
                    "timestamp": _when(time.time()),
                    "url": job.url,
                    "error": self._hide(f"{type(error).__name__}: {error}"),
                }
            )
        finally:
            job.finished = time.time()
            await session.close()

    def status(self, job_id: str) -> dict:
        job = self._job(job_id)
        return {
            "success": True,
            "status": job.status,
            "total": max(job.total, len(job.pages)),
            "completed": len(job.pages),
            "creditsUsed": len(job.pages),
            "createdAt": _when(job.created),
            "expiresAt": _when((job.finished or time.time()) + KEEP),
            "next": None,
            "data": list(job.pages),
        }

    def errors(self, job_id: str) -> dict:
        return {"errors": list(self._job(job_id).errors), "robotsBlocked": []}

    def cancel(self, job_id: str) -> dict:
        job = self._job(job_id)
        if job.task is not None and not job.task.done():
            job.task.cancel()
            job.status = "cancelled"
        return {"success": True, "status": job.status}

    async def close(self) -> None:
        """Stop every crawl and wait until their sessions are closed."""
        tasks = [job.task for job in self._jobs.values() if job.task and not job.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
