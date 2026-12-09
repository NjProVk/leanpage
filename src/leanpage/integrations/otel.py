"""OpenTelemetry: one client span per request, when opentelemetry-api is installed.

    pip install "leanpage[otel]"

There is nothing to call. With opentelemetry-api installed, every `AsyncSession.request`,
and so every `get`, `post`, `map`, `stream`, `crawl` and `Session` call, is a span named
after its method ("GET"), a child of the span current where the request was made. The
application's tracer provider decides where spans go; without one they are dropped at once.
Without opentelemetry-api, requests are not wrapped at all.

Attributes: http.request.method, url.full (without credentials), server.address,
http.response.status_code, leanpage.mode (the mode used: "auto" says raw or fast),
leanpage.transferred (bytes received), leanpage.retries, leanpage.blocked (when a block
page answered) and leanpage.proxy (host:port only, never the user or password). A failed
request records its exception, error.type, and an error status; so do statuses of 400 and
above.
"""

import functools
import importlib.util
from urllib.parse import urlsplit, urlunsplit

from .. import __version__

__all__ = ["traced"]


def _available() -> bool:
    try:
        return importlib.util.find_spec("opentelemetry.trace") is not None
    except (ImportError, ValueError):
        return False


@functools.cache
def _tracer():
    from opentelemetry import trace

    return trace.get_tracer("leanpage", __version__)


def _safe_url(url: str) -> str:
    """The address without a user name or password in it."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.username is None and parts.password is None:
        return url
    host = parts.netloc.rpartition("@")[2]
    return urlunsplit(parts._replace(netloc="REDACTED:REDACTED@" + host))


def _before(session, method: str, url: str, options: dict) -> dict:
    found = {
        "http.request.method": method.upper(),
        "url.full": _safe_url(url),
        "leanpage.mode": options.get("mode") or session._mode,
    }
    host = urlsplit(url).hostname
    if host:
        found["server.address"] = host
    return found


def _after(response) -> dict:
    found = {
        "http.response.status_code": response.status_code,
        "leanpage.mode": response.mode,
        "leanpage.transferred": response.transferred,
        "leanpage.retries": max(0, response.attempts - 1),
    }
    if response.blocked:
        found["leanpage.blocked"] = response.blocked
    if response.proxy:
        found["leanpage.proxy"] = response.proxy.rpartition("@")[2]  # The label has no password.
    return found


def traced(request):
    """Wrap `AsyncSession.request` in a span; returned unchanged without opentelemetry-api."""
    if not _available():
        return request

    @functools.wraps(request)
    async def wrapper(session, method, url, **options):
        from opentelemetry.trace import SpanKind, Status, StatusCode

        with _tracer().start_as_current_span(
            method.upper(), kind=SpanKind.CLIENT, set_status_on_exception=False
        ) as span:
            recording = span.is_recording()
            if recording:
                span.set_attributes(_before(session, method, url, options))
            try:
                response = await request(session, method, url, **options)
            except BaseException as error:
                if recording:
                    span.set_attribute("error.type", type(error).__name__)
                    span.set_status(Status(StatusCode.ERROR, type(error).__name__))
                raise
            if recording:
                span.set_attributes(_after(response))
                if response.status_code >= 400:
                    span.set_status(Status(StatusCode.ERROR))
            return response

    return wrapper
