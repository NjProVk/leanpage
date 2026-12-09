"""A Scrapy download handler: Scrapy's requests loaded by leanpage's Chromium.

    pip install "leanpage[scrapy]"

    # settings.py
    DOWNLOAD_HANDLERS = {
        "http": "leanpage.integrations.scrapy.LeanpageDownloadHandler",
        "https": "leanpage.integrations.scrapy.LeanpageDownloadHandler",
    }
    LEANPAGE_SESSION_OPTIONS = {"mode": "auto", "proxy": [...]}   # optional

    # a spider, per request
    yield scrapy.Request(url, meta={"leanpage": {"mode": "fast", "wait_for": ".price"}})

One `AsyncSession` serves the whole crawl, so cookies, the proxy pool and the browser are
shared, and at most `max_pages` tabs load at once; more requests wait for one. Needs
Scrapy 2.14 or newer, which awaits coroutine download handlers, on its default asyncio
reactor (or without a reactor). See docs/integrations.md.

What goes to leanpage: the method, the address, the body, headers set on the request, and
the Cookie header that Scrapy's cookie middleware built, as cookies. Scrapy's own defaults
(USER_AGENT, DEFAULT_REQUEST_HEADERS, Accept-Encoding) are left out: Chrome sends its own.
`meta["leanpage"]` holds request options (mode, wait_for, evaluate, screenshot, ...);
`meta["dont_redirect"]` returns a redirect as it is. The leanpage `Response` is in
`response.meta["leanpage_response"]`, for its screenshot, result, data and captures.
Proxies belong in LEANPAGE_SESSION_OPTIONS: `meta["proxy"]` is not used.
"""

import logging

from scrapy.exceptions import NotConfigured
from scrapy.http import Headers, TextResponse
from scrapy.responsetypes import responsetypes

from ..errors import NavigationError, RequestTimeout
from ..session import AsyncSession

__all__ = ["LeanpageDownloadHandler"]

log = logging.getLogger("leanpage")

# Set by Scrapy's middlewares or by HTTP itself; the browser decides these.
_LEFT_OUT = frozenset(
    {
        "accept-encoding",
        "connection",
        "content-length",
        "cookie",
        "host",
        "proxy-authorization",
        "transfer-encoding",
    }
)
# The body Scrapy gets is already decoded, its length is what it is.
_NOT_PASSED_ON = frozenset({"content-encoding", "content-length", "transfer-encoding"})


def _error(name: str, fallback: str):
    """Scrapy's own exception (2.15 and newer) or Twisted's, which older versions retry."""
    import scrapy.exceptions
    import twisted.internet.error

    return getattr(scrapy.exceptions, name, None) or getattr(twisted.internet.error, fallback)


class LeanpageDownloadHandler:
    lazy = False

    def __init__(self, crawler):
        self.crawler = crawler
        settings = crawler.settings
        options = settings.getdict("LEANPAGE_SESSION_OPTIONS")
        try:
            AsyncSession(**options)  # Rejects bad options when the crawl starts.
        except (TypeError, ValueError) as error:
            raise NotConfigured(f"LEANPAGE_SESSION_OPTIONS: {error}") from error
        self._options = options
        self._session: AsyncSession | None = None
        defaults = {"user-agent": settings.get("USER_AGENT")}
        for name, value in settings.getdict("DEFAULT_REQUEST_HEADERS").items():
            defaults[str(name).lower()] = value
        self._defaults = {name: str(value) for name, value in defaults.items() if value}

    @classmethod
    def from_crawler(cls, crawler):
        return cls(crawler)

    def _request_options(self, request) -> dict:
        headers: dict[str, str] = {}
        cookies: dict[str, str] = {}
        for raw_name, raw_values in request.headers.items():
            name = raw_name.decode("latin-1")
            values = [value.decode("latin-1") for value in raw_values]
            lowered = name.lower()
            if lowered == "cookie":
                for value in values:
                    for pair in value.split(";"):
                        key, equals, content = pair.strip().partition("=")
                        if equals and key:
                            cookies[key] = content
            elif lowered not in _LEFT_OUT and self._defaults.get(lowered) != ", ".join(values):
                headers[name] = ", ".join(values)
        options: dict = {}
        if headers:
            options["headers"] = headers
        if cookies:
            options["cookies"] = cookies
        if request.body:
            options["data"] = request.body
        if request.meta.get("dont_redirect"):
            options["allow_redirects"] = False
        own = request.meta.get("leanpage") or {}
        if not isinstance(own, dict):
            raise TypeError('meta["leanpage"] must be a dict of request options')
        return options | own

    async def download_request(self, request, spider=None):
        if self._session is None:
            self._session = AsyncSession(**self._options)
        try:
            response = await self._session.request(
                request.method, request.url, **self._request_options(request)
            )
        except RequestTimeout as error:
            raise _error("DownloadTimeoutError", "TimeoutError")(str(error)) from error
        except NavigationError as error:
            if "ERR_NAME_NOT_RESOLVED" in str(error):
                raise _error("CannotResolveHostError", "DNSLookupError")(str(error)) from error
            if "ERR_CONNECTION_REFUSED" in str(error):
                kind = _error("DownloadConnectionRefusedError", "ConnectionRefusedError")
                raise kind(str(error)) from error
            raise _error("DownloadFailedError", "ConnectError")(str(error)) from error
        request.meta["leanpage_response"] = response
        headers = Headers(
            {
                name: value.split("\n")
                for name, value in response.headers.items()
                if name.lower() not in _NOT_PASSED_ON
            }
        )
        body = response.content
        kind = responsetypes.from_args(headers=headers, url=response.url, body=body)
        extra = {"encoding": response.encoding} if issubclass(kind, TextResponse) else {}
        return kind(
            url=response.url,
            status=response.status_code,
            headers=headers,
            body=body,
            request=request,
            flags=["leanpage"],
            **extra,
        )

    async def close(self) -> None:
        if self._session is not None:
            session, self._session = self._session, None
            await session.close()
