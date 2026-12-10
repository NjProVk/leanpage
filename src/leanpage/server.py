"""A small HTTP API in front of leanpage sessions, for programs in any language.

    import leanpage.server
    leanpage.server.run(port=8000)              # until Ctrl+C or SIGTERM

    curl -s 127.0.0.1:8000/fetch -d '{"url": "https://example.com"}'

POST   /fetch             one page load: JSON in, JSON out
POST   /batch             many page loads, answered as JSON Lines in the order they finish
DELETE /sessions/<name>   close a named session now
GET    /health            {"ok": true, "version": ...}
GET    /metrics           Prometheus text format, see `leanpage.metrics`
POST   /v2/scrape, /v2/batch/scrape, /v2/crawl, /v2/map;
GET, DELETE /v2/batch/scrape/<id>, /v2/crawl/<id>
                          Firecrawl's API, for its SDKs and tools: see `leanpage.firecrawl`

Standard library only: asyncio streams and json. It listens on 127.0.0.1 unless told
otherwise; with a token every request needs `Authorization: Bearer <token>`.
See docs/serve.md.
"""

import asyncio
import base64
import contextlib
import dataclasses
import hmac
import ipaddress
import json
import logging
import re
import signal
import threading
import time
from collections import OrderedDict
from http import HTTPStatus
from urllib.parse import unquote, urlsplit

from . import __version__, compat
from .engine import configure
from .errors import JavaScriptError, NavigationError, ProxyError, RequestTimeout
from .metrics import CONTENT_TYPE as METRICS_TYPE
from .metrics import metrics_text, server_counters
from .proxy import Proxy
from .proxypool import ProxyPool, hide_passwords
from .retry import RateLimit
from .session import AsyncSession

log = logging.getLogger("leanpage")

MAX_BODY = 1024 * 1024  # Bytes of a request body: room for a batch of several thousand URLs.
MAX_HEAD = 32 * 1024  # Bytes of the request line and headers together.
MAX_HEADERS = 100
MAX_CONCURRENCY = 64  # Page loads at once for one batch; `max_pages` bounds them anyway.
IDLE_TIMEOUT = 15.0  # Seconds a connection may take to send its next request head.
BODY_TIMEOUT = 30.0  # Seconds a client may take to send a body.
WRITE_TIMEOUT = 60.0  # Seconds a client may take to take an answer off our hands.
LINGER_TIMEOUT = 2.0  # Seconds to read what a refused client still sends before closing.
_HANGUP_POLL = 0.5  # Seconds between checks whether the client of a page load is still there.

_JSON = "application/json"
_LINES = "application/x-ndjson"
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CHUNK = re.compile(rb"[0-9A-Fa-f]{1,8}")
# Headers that must not come twice: two lengths or two credentials are an attack or a bug.
_SINGLE = frozenset({"content-length", "transfer-encoding", "authorization", "host"})
_KINDS = {
    400: "BadRequest",
    401: "Unauthorized",
    403: "Forbidden",
    404: "NotFound",
    405: "MethodNotAllowed",
    409: "Conflict",
    413: "PayloadTooLarge",
    431: "HeadersTooLarge",
    501: "NotImplemented",
    503: "TooManySessions",
    505: "VersionNotSupported",
}
_TEXT_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/ecmascript",
        "application/x-javascript",
        "application/x-ndjson",
        "application/x-www-form-urlencoded",
    }
)
_BATCH_FIELDS = frozenset({"urls", "options", "concurrency", "session", "proxy"})
_CLIENT_GONE = 499  # nginx's code for "the client closed the connection before the answer".


class _Refusal(Exception):
    """An answer other than a page: bad input, no token, no such endpoint."""

    def __init__(self, status: int, message: str, *, kind=None, close=False, headers=()):
        super().__init__(message)
        self.status = status
        self.kind = kind or _KINDS.get(status, "Error")
        self.close = close  # Part of the request is unread: the connection cannot go on.
        self.headers = tuple(headers)


@dataclasses.dataclass
class _Request:
    method: str
    path: str
    version: str
    headers: dict
    keep_alive: bool
    body: bytes = b""
    answered: bool = False  # Bytes of an answer were written.
    query: str = ""


class _Named:
    __slots__ = ("busy", "proxy", "session", "used")

    def __init__(self, session: AsyncSession, proxy):
        self.session = session
        self.proxy = proxy  # As the request gave it, to notice a different one later.
        self.busy = 0
        self.used = time.monotonic()


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown"


def _plain(value):
    """JSON for what `json` does not know: bytes as base64, records as objects."""
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, (set, frozenset)):
        return list(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    return str(value)


def _dumps(value) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=_plain)
    return text.encode("utf-8", "replace")  # A page may hold a lone surrogate.


def _textual(response) -> bool:
    kind = response.content_type
    if kind.startswith("text/") or kind.endswith(("+json", "+xml")) or kind in _TEXT_TYPES:
        return True
    if kind:
        return False
    try:
        response.content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _answer(response, with_text: bool = True) -> dict:
    """What /fetch returns for a response, and what a /batch line holds."""
    answer = {
        "status": response.status_code,
        "reason": response.reason,
        "url": response.url,
        "title": response.title,
        "elapsed": response.elapsed,
        "attempts": response.attempts,
        "proxy": response.proxy,
        "transferred": response.transferred,
        "blocked": response.blocked,
        "complete": response.complete,
        "mode": response.mode,
        "headers": response.headers,
        "history": [{"url": hop.url, "status": hop.status_code} for hop in response.history],
        "result": response.result,
        "data": response.data,
        "captured": response.captured,
    }
    if with_text:
        if response.mode == "raw" and not _textual(response):
            answer["content_base64"] = base64.b64encode(response.content).decode("ascii")
        else:
            answer["text"] = response.text
    if with_text and response.visible_html is not None:
        answer["visible_html"] = response.visible_html
    if response.screenshot is not None:
        answer["screenshot"] = base64.b64encode(response.screenshot).decode("ascii")
    if response.pdf is not None:
        answer["pdf"] = base64.b64encode(response.pdf).decode("ascii")
    return answer


_MARKDOWN_OPTIONS = (
    "main",
    "max_chars",
    "chunks",
    "query",
    "references",
    "include",
    "exclude",
    "visible",
)


def _conversions(options: dict) -> dict:
    """Take the fields that ask for the page converted (markdown, links, meta, json_ld) out
    of `options`, checked: {field: its options}. Empty when none is asked for."""
    wanted: dict = {}
    asked = options.pop("markdown", False)
    if isinstance(asked, dict):
        unknown = asked.keys() - {*_MARKDOWN_OPTIONS, "pdf_pages", "pdf_bytes"}
        if unknown:
            raise _Refusal(
                400,
                f'Unknown "markdown" option(s): {", ".join(sorted(unknown))}; there are '
                + ", ".join(_MARKDOWN_OPTIONS),
            )
        for name in ("pdf_pages", "pdf_bytes"):
            value = asked.get(name, 1)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise _Refusal(400, f'"markdown": {name} must be a whole number, 1 or more')
        from .extract import markdown

        checked = {name: value for name, value in asked.items() if name in _MARKDOWN_OPTIONS}
        try:  # On an empty page: the options are checked as a page would check them.
            markdown("", "http://127.0.0.1/", **checked)
        except (TypeError, ValueError) as error:
            raise _Refusal(400, f'"markdown": {error}', kind=type(error).__name__) from None
        wanted["markdown"] = asked
    elif not isinstance(asked, bool):
        raise _Refusal(400, '"markdown" must be true, false or an object of options')
    elif asked:
        wanted["markdown"] = {}
    for name in ("links", "meta", "json_ld"):
        if _flag(options.pop(name, False), name):
            wanted[name] = True
    return wanted


def _converted(response, wanted: dict) -> dict:
    """The fields `_conversions` asked for. Long for a big page: run it in a thread."""
    found: dict = {}
    if "markdown" in wanted:
        found["markdown"] = response.markdown(**wanted["markdown"])
    if "links" in wanted:
        found["links"] = response.links()
    if "meta" in wanted:
        found["meta"] = response.meta
    if "json_ld" in wanted:
        found["json_ld"] = response.json_ld()
    return found


def _status_of(error: BaseException) -> int:
    if isinstance(error, RequestTimeout):
        return 504
    if isinstance(error, NavigationError):  # ProxyError is one.
        return 502
    if isinstance(error, (TypeError, ValueError, JavaScriptError)):
        return 400  # What the request asked for cannot be done; the browser is fine.
    return 500


def _outcome_of(error: BaseException) -> str:
    if isinstance(error, RequestTimeout):
        return "timeout"
    if isinstance(error, ProxyError):
        return "proxy_error"
    if isinstance(error, NavigationError):
        return "navigation_error"
    if isinstance(error, JavaScriptError):
        return "script_error"
    if isinstance(error, (TypeError, ValueError)):
        return "bad_request"
    return "error"


def _proxies_in(value) -> list[Proxy]:
    """The proxies named by a proxy option, to keep their passwords out of messages."""
    if isinstance(value, ProxyPool):
        return [state.proxy for state in value._states]
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, str):
        value = [value]
    found = []
    for item in value if isinstance(value, (list, tuple)) else ():
        with contextlib.suppress(TypeError, ValueError, AttributeError):
            found.append(Proxy.lenient(item))
    return found


def _endpoint(path: str) -> str:
    """The metrics label of a path: a few fixed names, whatever clients send."""
    if path in {"/fetch", "/batch", "/health", "/metrics"}:
        return path[1:]
    if path == "/v2/batch/scrape" or path.startswith("/v2/batch/scrape/"):
        return "batch_scrape"
    if path in {"/v2/scrape", "/v2/map", "/v2/crawl"} or path.startswith("/v2/crawl/"):
        return path.split("/")[2]  # Firecrawl's: scrape, map, crawl.
    return "sessions" if path.startswith("/sessions/") else "other"


def _parse(head: bytes) -> _Request:
    lines = head[:-4].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not _TOKEN.fullmatch(parts[0]) or not parts[1]:
        raise _Refusal(400, "Malformed request line", close=True)
    method, target, version = parts
    if version not in {"HTTP/1.1", "HTTP/1.0"}:
        raise _Refusal(505, "Only HTTP/1.1 and HTTP/1.0 are spoken here", close=True)
    if len(lines) - 1 > MAX_HEADERS:
        raise _Refusal(431, f"More than {MAX_HEADERS} headers", close=True)
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or not _TOKEN.fullmatch(name):
            raise _Refusal(400, "Malformed header line", close=True)
        name, value = name.lower(), value.strip(" \t")
        if name not in headers:
            headers[name] = value
        elif name in _SINGLE:
            raise _Refusal(400, f"The {name} header is repeated", close=True)
        else:
            headers[name] += ", " + value
    tokens = {item.strip().lower() for item in headers.get("connection", "").split(",")}
    keep_alive = "close" not in tokens if version == "HTTP/1.1" else "keep-alive" in tokens
    parts = urlsplit(target)
    return _Request(method, parts.path or "/", version, headers, keep_alive, query=parts.query)


async def _chunks(reader: asyncio.StreamReader) -> bytes:
    body = bytearray()
    while True:
        line = await reader.readuntil(b"\r\n")
        size = line[:-2].split(b";", 1)[0].strip()
        if not _CHUNK.fullmatch(size):
            raise _Refusal(400, "Malformed chunked body", close=True)
        length = int(size, 16)
        if not length:
            break
        if len(body) + length > MAX_BODY:
            raise _Refusal(413, "The body is larger than 1 MB", close=True)
        body += await reader.readexactly(length)
        if await reader.readexactly(2) != b"\r\n":
            raise _Refusal(400, "Malformed chunked body", close=True)
    for _ in range(MAX_HEADERS + 1):  # Trailer fields, which nothing here needs.
        if await reader.readuntil(b"\r\n") == b"\r\n":
            return bytes(body)
    raise _Refusal(431, f"More than {MAX_HEADERS} trailer fields", close=True)


async def _send(writer, request, status: int, body: bytes, kind: str, headers=()) -> int:
    keep_alive = request is not None and request.keep_alive
    lines = [f"HTTP/1.1 {status} {_phrase(status)}", f"Content-Type: {kind}"]
    lines.append(f"Content-Length: {len(body)}")
    lines += [f"{name}: {value}" for name, value in headers]
    if not keep_alive:
        lines.append("Connection: close")
    elif request.version == "HTTP/1.0":
        lines.append("Connection: keep-alive")  # HTTP/1.0 closes unless this is said.
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    if request is not None:
        request.answered = True
        if request.method == "HEAD":
            body = b""
    writer.write(head + body)
    async with compat.timeout(WRITE_TIMEOUT):
        await writer.drain()
    return status


async def _linger(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Before closing on unread input, let the client read the answer: closing a socket that
    still has input to read sends a reset, and the client may lose the answer with it."""
    with contextlib.suppress(ConnectionError, OSError, RuntimeError, TimeoutError):
        if writer.can_write_eof():
            writer.write_eof()
        async with compat.timeout(LINGER_TIMEOUT):
            while await reader.read(65536):
                pass


async def _hangup(reader: asyncio.StreamReader) -> None:
    """Returns once the client has closed its side: nobody waits for the answer any more."""
    while not reader.at_eof():
        await asyncio.sleep(_HANGUP_POLL)


def _from_a_program(request: _Request) -> None:
    """Refuse what a web page sends. Browsers name the page in Origin on every POST and
    DELETE, also through DNS rebinding and for plain-text bodies that need no CORS
    preflight; programs (curl, requests, the SDKs) send no Origin at all."""
    if "origin" in request.headers:
        raise _Refusal(
            403,
            "Requests from a web page are refused: call this API from a program or your backend",
        )


def _object(body: bytes) -> dict:
    try:
        value = json.loads(body) if body.strip() else None
    except ValueError as error:  # Also bytes that are not UTF-8.
        raise _Refusal(400, f"The body is not valid JSON: {error}") from None
    if not isinstance(value, dict):
        raise _Refusal(400, "The body must be a JSON object")
    return value


def _method(value) -> str:
    if not isinstance(value, str) or not value.isalpha():
        raise _Refusal(400, '"method" must be an HTTP method such as "GET" or "POST"')
    return value.upper()


def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise _Refusal(400, f'"{name}" must be true or false')
    return value


def _name(value) -> str | None:
    if value is not None and (not isinstance(value, str) or not value or len(value) > 200):
        raise _Refusal(400, '"session" must be a name of 1 to 200 characters')
    return value


def _proxy_field(value):
    listed = isinstance(value, list) and all(isinstance(item, str) for item in value)
    if value is not None and not isinstance(value, str) and not listed:
        raise _Refusal(400, '"proxy" must be a proxy address or a list of them')
    return value


def _loopback(host) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except (TypeError, ValueError):
        return False


def _announce(ready, host: str, port: int) -> None:
    if ready is None:
        return
    if hasattr(ready, "set_result"):  # An asyncio or a concurrent.futures Future.
        if not ready.done():
            ready.set_result((host, port))
    elif callable(ready):
        ready(host, port)
    else:
        ready.set()  # An asyncio or a threading Event.


class _Server:
    def __init__(self, *, token, proxy, session_idle, max_sessions, options):
        if token is not None and (not isinstance(token, str) or not token):
            raise ValueError("token must be a non-empty string")
        if session_idle <= 0 or max_sessions < 0:
            raise ValueError("session_idle must be positive and max_sessions not negative")
        self._token = token.encode("utf-8") if token else None
        # A plain list becomes one pool, so that every session learns from the others.
        self._proxy = ProxyPool(proxy) if isinstance(proxy, (list, tuple)) else proxy
        if options.get("rate_limit") is not None:
            # One budget for the server: a session per call would otherwise each get its own.
            options = options | {"rate_limit": RateLimit.of(options["rate_limit"])}
        self._options = options
        self._idle = float(session_idle)
        self._max_sessions = int(max_sessions)
        AsyncSession(proxy=self._proxy, **options)  # Rejects bad options now, not per request.
        # Never makes a request. While it is open the browser outlives the sessions of single
        # calls; otherwise every call would start a new Chromium.
        self._keeper = AsyncSession(**options)
        self._named: OrderedDict[str, _Named] = OrderedDict()
        self._clients: set[asyncio.Task] = set()
        self._pending: set[asyncio.Task] = set()
        self._routes = {
            "/fetch": (("POST",), self._fetch),
            "/batch": (("POST",), self._batch),
            "/health": (("GET", "HEAD"), self._health),
            "/metrics": (("GET", "HEAD"), self._metrics),
            "/v2/scrape": (("POST",), self._firecrawl),
            "/v2/map": (("POST",), self._firecrawl),
            "/v2/crawl": (("POST",), self._firecrawl),
            "/v2/batch/scrape": (("POST",), self._firecrawl),
        }
        self._jobs = None  # Firecrawl's crawls and batch scrapes, made with the first call.
        self._cache = None  # Firecrawl's scrapes for maxAge, made with the first that asks.
        self.connections = 0
        self.in_flight = 0
        self._closing = False

    @property
    def named_sessions(self) -> int:
        return len(self._named)

    async def run(self, host, port: int, ready, warm: bool) -> None:
        listener = await asyncio.start_server(self._client, host, port, limit=MAX_HEAD)
        sweeper = None
        try:
            self._keeper._attach()
            if warm:
                await self._keeper.warm()
            bound = listener.sockets[0].getsockname()
            if self._token is None and not _loopback(host):
                log.warning(
                    "Serving on %s without a token: anyone who can reach this address can "
                    "load pages through this machine and its proxies. Pass a token.",
                    host or "every interface",
                )
            log.info("leanpage %s serves on %s port %d", __version__, bound[0], bound[1])
            server_counters.attach(self)
            sweeper = asyncio.ensure_future(self._sweep())
            _announce(ready, bound[0], bound[1])
            await asyncio.Event().wait()  # Until cancelled.
        finally:
            cleanup = asyncio.ensure_future(self._shutdown(listener, sweeper))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await asyncio.shield(cleanup)  # Finish closing the sessions, then stop.
                raise

    async def _shutdown(self, listener, sweeper) -> None:
        self._closing = True
        listener.close()
        server_counters.detach(self)
        if sweeper is not None:
            sweeper.cancel()
        clients = tuple(self._clients)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, *filter(None, [sweeper]), return_exceptions=True)
        named = tuple(self._named.values())
        self._named.clear()
        for entry in named:
            self._later(entry.session.close())
        while self._pending:
            await asyncio.gather(*tuple(self._pending), return_exceptions=True)
        if self._jobs is not None:
            await self._jobs.close()
        await self._keeper.close()
        with contextlib.suppress(Exception):
            async with compat.timeout(2):
                await listener.wait_closed()

    def _later(self, awaitable) -> None:
        """Run a session's close in the background; shutdown waits for all of them."""
        task = asyncio.ensure_future(awaitable)
        self._pending.add(task)
        task.add_done_callback(self._settled)

    def _settled(self, task: asyncio.Task) -> None:
        self._pending.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("A session did not close cleanly: %r", task.exception())

    async def _sweep(self) -> None:
        pause = min(30.0, max(0.05, self._idle / 4))
        while True:
            await asyncio.sleep(pause)
            self._expire()
            if self._jobs is not None:
                self._jobs.expire()  # Firecrawl's finished jobs, and their files.

    def _expire(self) -> None:
        now = time.monotonic()
        for name, entry in tuple(self._named.items()):
            if not entry.busy and now - entry.used >= self._idle:
                del self._named[name]
                self._later(entry.session.close())

    def _hide(self, text: str, proxy=None) -> str:
        return hide_passwords(text, _proxies_in(self._proxy) + _proxies_in(proxy))

    def _new(self, proxy, **extra) -> AsyncSession:
        """A session with the server's options, and `extra` ones (Firecrawl's mobile and
        location); headers add to the server's."""
        options = self._options
        if extra:
            if extra.get("headers") and options.get("headers"):
                extra = extra | {"headers": {**options["headers"], **extra["headers"]}}
            options = options | extra
        try:
            if proxy is None:
                chosen = self._proxy
            elif isinstance(proxy, list):
                chosen = ProxyPool(proxy)
            else:
                chosen = proxy
            return AsyncSession(proxy=chosen, **options)
        except (TypeError, ValueError) as error:
            raise _Refusal(400, self._hide(str(error), proxy), kind=type(error).__name__) from None

    def _entry(self, name: str, proxy) -> _Named:
        entry = self._named.get(name)
        if entry is not None:
            if proxy is not None and proxy != entry.proxy:
                raise _Refusal(
                    409,
                    f'The session {name!r} exists with another proxy; leave out "proxy" '
                    "or close the session first",
                )
            return entry
        if len(self._named) >= self._max_sessions:
            self._expire()  # Those past their time go now rather than at the next sweep.
        if len(self._named) >= self._max_sessions:
            raise _Refusal(
                503,
                f"{self._max_sessions} named sessions are open; close one with "
                "DELETE /sessions/<name> or wait until one expires",
            )
        entry = self._named[name] = _Named(self._new(proxy), proxy)
        return entry

    @contextlib.asynccontextmanager
    async def _session(self, name: str | None, proxy, extra=None):
        """The named session, or a new one (with `extra` options) that is closed afterwards."""
        if name is None:
            session = self._new(proxy, **(extra or {}))
            try:
                yield session
            finally:
                self._later(session.close())  # The answer need not wait for it.
            return
        entry = self._entry(name, proxy)
        entry.busy += 1
        try:
            yield entry.session
        finally:
            entry.busy -= 1
            entry.used = time.monotonic()

    def _error(self, error: BaseException, proxy) -> dict:
        message = self._hide(" ".join(str(error).split()), proxy)
        if _status_of(error) == 500:
            log.error("A page load failed: %s: %s", type(error).__name__, message)
        return {"type": type(error).__name__, "message": message}

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:  # Accepted just before the listener closed.
            writer.close()
            return
        task = asyncio.current_task()
        self._clients.add(task)
        self.connections += 1
        try:
            while await self._exchange(reader, writer):
                pass
        except (ConnectionError, OSError, TimeoutError, asyncio.IncompleteReadError):
            pass  # The client went away or stopped reading: there is no one to answer.
        except Exception:
            log.exception("The HTTP API failed on a connection")
        finally:
            self.connections -= 1
            self._clients.discard(task)
            writer.close()

    async def _exchange(self, reader, writer) -> bool:
        """Read one request and answer it. False when the connection is to be closed."""
        try:
            async with compat.timeout(IDLE_TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, TimeoutError):
            return False  # Closed, or quiet for too long.
        except asyncio.LimitOverrunError:
            head = None
        started = time.perf_counter()
        request = None
        endpoint = "other"
        try:
            if head is None:
                raise _Refusal(431, "The request head is larger than 32 KiB", close=True)
            request = _parse(head)
            endpoint = _endpoint(request.path)
            try:
                request.body = await self._body(request, reader, writer)
            except (asyncio.IncompleteReadError, TimeoutError):
                return False
            except asyncio.LimitOverrunError:
                raise _Refusal(400, "Malformed chunked body", close=True) from None
            _from_a_program(request)
            self._authorize(request)
            handler = self._route(request)
            self.in_flight += 1
            try:
                if endpoint in {"fetch", "batch", "scrape", "map"}:
                    status = await self._watched(handler, request, reader, writer)
                else:
                    status = await handler(request, writer)
            finally:
                self.in_flight -= 1
        except _Refusal as refusal:
            status = await self._refuse(reader, writer, request, refusal)
        except (ConnectionError, OSError, TimeoutError):
            raise
        except Exception as error:
            if request is None or request.answered:
                raise
            log.exception("The HTTP API failed on %s %s", request.method, request.path)
            message = self._hide(f"{type(error).__name__}: {error}")
            failure = _Refusal(500, message, kind="InternalError")
            status = await self._refuse(reader, writer, request, failure)
        seconds = time.perf_counter() - started
        server_counters.request(endpoint, status, seconds)
        if request is not None:
            log.debug("%s %s: %d in %.3f s", request.method, request.path, status, seconds)
        return request is not None and request.keep_alive

    async def _body(self, request: _Request, reader, writer) -> bytes:
        headers = request.headers
        coding, length = headers.get("transfer-encoding"), headers.get("content-length")
        if coding is not None:
            if length is not None:
                raise _Refusal(400, "Content-Length and Transfer-Encoding together", close=True)
            if coding.lower() != "chunked":
                raise _Refusal(501, "Only the chunked transfer coding is understood", close=True)
            size = None
        elif length is not None:
            if not (length.isascii() and length.isdigit()):
                raise _Refusal(400, "Malformed Content-Length", close=True)
            size = int(length)
            if size > MAX_BODY:
                raise _Refusal(413, "The body is larger than 1 MB", close=True)
            if not size:
                return b""
        else:
            return b""
        if headers.get("expect", "").lower() == "100-continue" and request.version == "HTTP/1.1":
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")  # curl waits for it before a body.
        async with compat.timeout(BODY_TIMEOUT):
            return await (_chunks(reader) if size is None else reader.readexactly(size))

    def _authorize(self, request: _Request) -> None:
        if self._token is None:
            return
        kind, _, given = request.headers.get("authorization", "").partition(" ")
        presented = given.strip().encode("latin-1", "replace")
        if kind.lower() != "bearer" or not hmac.compare_digest(presented, self._token):
            raise _Refusal(
                401,
                "This server needs an Authorization: Bearer <token> header",
                headers=[("WWW-Authenticate", 'Bearer realm="leanpage"')],
            )

    def _route(self, request: _Request):
        if request.path.startswith("/sessions/") and len(request.path) > len("/sessions/"):
            allowed, handler = ("DELETE",), self._drop
        elif request.path in self._routes:
            allowed, handler = self._routes[request.path]
        elif request.path.startswith(("/v2/crawl/", "/v2/batch/scrape/")):
            allowed, handler = ("GET", "DELETE"), self._firecrawl
        else:
            raise _Refusal(
                404, "No such endpoint; there are /fetch, /batch, /health, /metrics and /v2/..."
            )
        if request.method not in allowed:
            raise _Refusal(
                405, f"Use {' or '.join(allowed)} here", headers=[("Allow", ", ".join(allowed))]
            )
        return handler

    async def _refuse(self, reader, writer, request, refusal: _Refusal) -> int:
        if request is not None and refusal.close:
            request.keep_alive = False
        body = _dumps({"error": {"type": refusal.kind, "message": str(refusal)}})
        status = await _send(writer, request, refusal.status, body, _JSON, refusal.headers)
        if refusal.close:
            await _linger(reader, writer)
        return status

    async def _watched(self, handler, request: _Request, reader, writer) -> int:
        """Run a page-loading handler; stop it when its client hangs up, freeing its tab."""
        work = asyncio.ensure_future(handler(request, writer))
        hangup = asyncio.ensure_future(_hangup(reader))
        try:
            await asyncio.wait((work, hangup), return_when=asyncio.FIRST_COMPLETED)
        finally:
            hangup.cancel()
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
        if work.cancelled():
            request.keep_alive = False
            return _CLIENT_GONE
        return work.result()

    async def _health(self, request: _Request, writer) -> int:
        return await _send(
            writer, request, 200, _dumps({"ok": True, "version": __version__}), _JSON
        )

    async def _metrics(self, request: _Request, writer) -> int:
        return await _send(writer, request, 200, metrics_text().encode("utf-8"), METRICS_TYPE)

    async def _drop(self, request: _Request, writer) -> int:
        name = unquote(request.path[len("/sessions/") :])
        entry = self._named.pop(name, None)
        if entry is None:
            raise _Refusal(404, f"There is no session named {name!r}")
        await entry.session.close()  # Requests still running in it end with an error.
        return await _send(writer, request, 200, _dumps({"closed": name}), _JSON)

    async def _fetch(self, request: _Request, writer) -> int:
        options = _object(request.body)
        url = options.pop("url", None)
        if not isinstance(url, str) or not url:
            raise _Refusal(400, '"url" must be a non-empty string')
        method = _method(options.pop("method", "GET"))
        with_text = _flag(options.pop("text", True), "text")
        name = _name(options.pop("session", None))
        proxy = _proxy_field(options.pop("proxy", None))
        wanted = _conversions(options)
        try:
            async with self._session(name, proxy) as session:
                response = await session.request(method, url, **options)
            # Markdown of a big page takes a while: in a thread, other tabs' traffic goes on.
            extra = await asyncio.to_thread(_converted, response, wanted) if wanted else {}
        except _Refusal:
            raise
        except Exception as error:
            server_counters.page(_outcome_of(error))
            body = _dumps({"error": self._error(error, proxy)})
            return await _send(writer, request, _status_of(error), body, _JSON)
        server_counters.page("ok")
        answer = _answer(response, with_text) | extra
        return await _send(writer, request, 200, _dumps(answer), _JSON)

    async def _batch(self, request: _Request, writer) -> int:
        fields = _object(request.body)
        unknown = fields.keys() - _BATCH_FIELDS
        if unknown:
            raise _Refusal(
                400,
                f"Unknown batch field(s): {', '.join(sorted(unknown))}; "
                'request options belong in "options"',
            )
        urls = fields.get("urls")
        if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
            raise _Refusal(400, '"urls" must be a list of addresses')
        options = fields.get("options") or {}
        if not isinstance(options, dict):
            raise _Refusal(400, '"options" must be a JSON object')
        options = dict(options)
        misplaced = options.keys() & {"url", "urls", "session", "proxy", "concurrency"}
        if misplaced:
            raise _Refusal(
                400, f"{', '.join(sorted(misplaced))}: not a request option, see the batch fields"
            )
        concurrency = fields.get("concurrency", 8)
        if isinstance(concurrency, bool) or not isinstance(concurrency, int):
            raise _Refusal(400, f'"concurrency" must be a number from 1 to {MAX_CONCURRENCY}')
        if not 1 <= concurrency <= MAX_CONCURRENCY:
            raise _Refusal(400, f'"concurrency" must be a number from 1 to {MAX_CONCURRENCY}')
        method = _method(options.pop("method", "GET"))
        with_text = _flag(options.pop("text", True), "text")
        wanted = _conversions(options)
        name = _name(fields.get("session"))
        proxy = _proxy_field(fields.get("proxy"))
        async with self._session(name, proxy) as session:
            try:  # One wrong option is one answer, not a line of errors per address.
                session._plan(method, "http://127.0.0.1/", options)
            except (TypeError, ValueError) as error:
                message = self._hide(str(error), proxy)
                raise _Refusal(400, message, kind=type(error).__name__) from None
            await self._stream(
                request,
                writer,
                session,
                urls,
                options,
                method=method,
                with_text=with_text,
                concurrency=concurrency,
                proxy=proxy,
                wanted=wanted,
            )
            return 200

    async def _firecrawl(self, request: _Request, writer) -> int:
        """Firecrawl's calls; its error shape for what goes wrong here. See leanpage.firecrawl."""
        from . import firecrawl

        if self._jobs is None:
            self._jobs = firecrawl.Jobs(self._hide)
            self._cache = firecrawl.Cache()  # Empty until a scrape gives a maxAge.
        base = "http://" + request.headers.get("host", "127.0.0.1")

        def new_session(**extra) -> AsyncSession:
            return self._new(None, **extra)

        try:
            if request.path == "/v2/scrape":
                body = _object(request.body)
                wanted = firecrawl.Scrape(body)
                async with self._session(None, None, wanted.session_options) as session:
                    answer = await firecrawl.scrape(session, body, wanted, self._cache)
            elif request.path == "/v2/map":
                async with self._session(None, None) as session:
                    answer = await firecrawl.map_site(session, _object(request.body))
            elif request.path == "/v2/crawl":
                answer = self._jobs.crawl(_object(request.body), new_session, base)
            elif request.path == "/v2/batch/scrape":
                body = _object(request.body)
                answer = self._jobs.batch(body, new_session, base, self._cache)
            else:
                kind = "crawl" if request.path.startswith("/v2/crawl/") else "batch/scrape"
                job, _, what = request.path[len(f"/v2/{kind}/") :].partition("/")
                job = unquote(job)
                if request.method == "DELETE" and not what:
                    answer = self._jobs.cancel(kind, job)
                elif request.method == "GET" and what == "errors":
                    answer = self._jobs.errors(kind, job)
                elif request.method == "GET" and not what:
                    answer = await self._jobs.status(kind, job, base, request.query)
                else:
                    raise firecrawl.Failure(404, "No such endpoint", "NOT_FOUND")
        except firecrawl.Failure as failure:
            failure.args = (self._hide(str(failure)),)
            answer, status = failure.body(), failure.status
            outcome = firecrawl.OUTCOMES.get(failure.code)  # None: no page was loaded.
            if status == 500:
                log.error("A page load failed: %s", failure)
        else:
            status, outcome = 200, "ok"
        if request.path in ("/v2/scrape", "/v2/map") and outcome:
            server_counters.page(outcome)
        body = answer if isinstance(answer, bytes) else _dumps(answer)  # A job's status is JSON.
        return await _send(writer, request, status, body, _JSON)

    async def _stream(
        self,
        request,
        writer,
        session,
        urls,
        options,
        *,
        method,
        with_text,
        concurrency,
        proxy,
        wanted,
    ) -> None:
        chunked = request.version == "HTTP/1.1"
        if not chunked:
            request.keep_alive = False  # Without chunks only the closed connection ends it.
        lines = ["HTTP/1.1 200 OK", f"Content-Type: {_LINES}"]
        if chunked:
            lines.append("Transfer-Encoding: chunked")
        if not request.keep_alive:
            lines.append("Connection: close")
        request.answered = True
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
        finished: asyncio.Queue = asyncio.Queue()
        todo = iter(enumerate(urls))

        async def load() -> None:
            for index, url in todo:  # One shared iterator: each worker takes the next address.
                try:
                    response = await session.request(method, url, **options)
                    extra = await asyncio.to_thread(_converted, response, wanted) if wanted else {}
                except Exception as error:
                    server_counters.page(_outcome_of(error))
                    line = {"index": index, "url": url, "error": self._error(error, proxy)}
                else:
                    server_counters.page("ok")
                    line = {"index": index, **_answer(response, with_text), **extra}
                finished.put_nowait(line)

        workers = [asyncio.ensure_future(load()) for _ in range(min(len(urls), concurrency))]
        try:
            for _ in urls:
                line = _dumps(await finished.get()) + b"\n"
                writer.write(b"%x\r\n%s\r\n" % (len(line), line) if chunked else line)
                async with compat.timeout(WRITE_TIMEOUT):
                    await writer.drain()
            if chunked:
                writer.write(b"0\r\n\r\n")
            async with compat.timeout(WRITE_TIMEOUT):
                await writer.drain()
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


async def serve(
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    token: str | None = None,
    proxy=None,
    session_idle: float = 600.0,
    max_sessions: int = 100,
    ready=None,
    warm: bool = False,
    max_pages: int | None = None,
    **session_options,
) -> None:
    """Answer the HTTP API on `host`:`port` until cancelled; then close every session.

    host             address to listen on. Default 127.0.0.1: only this machine. Anything
                     else without a token logs a warning.
    port             0 picks a free port; `ready` learns which.
    token            when given, every request needs `Authorization: Bearer <token>`.
    proxy            for every session that does not name its own: one proxy, a list of
                     them (one `ProxyPool` that all sessions share) or a `ProxyPool`.
    session_idle     seconds after which a named session nobody used is closed.
    max_sessions     named sessions open at the same time; more are refused with 503.
    ready            called as ready(host, port) once requests are accepted. An asyncio or
                     concurrent.futures Future gets (host, port) as its result instead, and
                     an Event is set.
    warm             start Chromium before accepting requests instead of with the first one.
    max_pages        tabs loading at once, as `leanpage.configure(max_pages=...)`.
    session_options  given to every `AsyncSession`: mode, timeout, retry, headers, ...
                     Invalid ones raise here, before the port is opened. A rate_limit is
                     one budget that all sessions share.
    """
    if max_pages is not None:
        configure(max_pages=max_pages)
    server = _Server(
        token=token,
        proxy=proxy,
        session_idle=session_idle,
        max_sessions=max_sessions,
        options=session_options,
    )
    await server.run(host, port, ready, warm)


async def _until_stopped(coroutine) -> None:
    """Await `coroutine`; the first SIGINT or SIGTERM cancels it, which is a clean stop."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    stopping = False

    def stop(number, frame) -> None:
        nonlocal stopping
        if stopping:
            raise KeyboardInterrupt  # Asked twice: do not wait for the clean-up.
        stopping = True
        loop.call_soon_threadsafe(task.cancel)

    replaced = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            number = getattr(signal, name, None)
            if number is not None:
                with contextlib.suppress(OSError, ValueError):
                    replaced[number] = signal.signal(number, stop)
    try:
        await coroutine
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        for number, handler in replaced.items():
            if handler is not None:
                signal.signal(number, handler)


def run(
    host: str = "127.0.0.1",
    port: int = 8000,
    *,
    token: str | None = None,
    proxy=None,
    session_idle: float = 600.0,
    max_sessions: int = 100,
    ready=None,
    warm: bool = False,
    max_pages: int | None = None,
    **session_options,
) -> None:
    """`serve` in the calling thread until Ctrl+C or SIGTERM. It returns once every session
    is closed and Chromium has stopped; a second Ctrl+C stops without waiting for that."""
    coroutine = serve(
        host,
        port,
        token=token,
        proxy=proxy,
        session_idle=session_idle,
        max_sessions=max_sessions,
        ready=ready,
        warm=warm,
        max_pages=max_pages,
        **session_options,
    )
    with compat.Runner() as runner:
        runner.run(_until_stopped(coroutine))
