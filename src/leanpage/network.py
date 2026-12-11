"""A live page's own traffic: requests changed on their way (`route`), responses waited
for (`expect_response`), and everything it sends and gets written as HAR.

None of it costs anything until it is used: a page without routes has no request stopped
for them, and the network events behind waiting and HAR are listened to only meanwhile.
"""

import asyncio
import base64
import contextlib
import datetime
import inspect
import json
import re
from collections.abc import Callable
from pathlib import Path

from . import __version__ as _version
from . import cdp as protocol
from . import compat
from .engine import spawn
from .errors import BrowserClosedError, LeanpageError, ProtocolError

# An uncompressed body of at most this size is read in one message rather than in parts.
# A compressed one never is: its size once decoded is not told, and could pass the limit.
_ONE_MESSAGE = 8 * 1024 * 1024
# Headers of a response that are not sent to Chromium again with it: its cookies are in the
# browser already, and the body is handed over decoded.
NOT_REPLAYED = frozenset({"set-cookie", "content-encoding", "content-length", "transfer-encoding"})

_REASONS = {
    "failed": "Failed",
    "aborted": "Aborted",
    "timedout": "TimedOut",
    "accessdenied": "AccessDenied",
    "connectionclosed": "ConnectionClosed",
    "connectionreset": "ConnectionReset",
    "connectionrefused": "ConnectionRefused",
    "connectionaborted": "ConnectionAborted",
    "connectionfailed": "ConnectionFailed",
    "namenotresolved": "NameNotResolved",
    "internetdisconnected": "InternetDisconnected",
    "addressunreachable": "AddressUnreachable",
    "blockedbyclient": "BlockedByClient",
    "blockedbyresponse": "BlockedByResponse",
}


def url_matcher(pattern) -> Callable[[str], bool]:
    """A test for addresses: `*` and `?` wildcards over the whole address, a compiled
    regular expression, or a function that takes the address."""
    if callable(pattern):
        return pattern
    if isinstance(pattern, re.Pattern):
        return lambda url: bool(pattern.search(url))
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("a pattern is a string with * and ?, a re.Pattern or a function")
    regex = re.compile(
        "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$", re.DOTALL
    )
    return lambda url: bool(regex.match(url))


def fetch_pattern(pattern) -> str:
    """What Chromium is asked to stop: the pattern itself, or every address for the
    patterns it cannot read (expressions and functions), which are then tested here."""
    return pattern if isinstance(pattern, str) else "*"


def body_fields(body: str, encoded: bool, content_type: str) -> dict:
    """A response body as `capture` records it: `json`, `text` or `base64`."""
    if encoded:
        raw = base64.b64decode(body)
        try:
            body = raw.decode("utf-8")
        except UnicodeDecodeError:
            return {"base64": base64.b64encode(raw).decode("ascii")}
    if "json" in content_type or body[:1] in ("{", "["):
        with contextlib.suppress(ValueError):
            return {"json": json.loads(body)}
    return {"text": body}


class _Done:
    """What route methods return: awaitable in an async handler, ignorable in a plain one."""

    def __await__(self):
        return
        yield


class Request:
    """A request as the page is about to send it."""

    __slots__ = ("url", "method", "headers", "post_data", "resource_type", "frame_id")

    def __init__(self, event: dict):
        request = event["request"]
        self.url: str = request["url"]
        self.method: str = request.get("method", "GET")
        self.headers: dict[str, str] = dict(request.get("headers", {}))
        self.post_data: str | None = request.get("postData")
        self.resource_type: str = event.get("resourceType", "Other")
        self.frame_id: str = event.get("frameId", "")

    def __repr__(self) -> str:
        return f"<Request {self.method} {self.url}>"


class Route:
    """One request stopped on its way, for a handler to decide about: answer it here
    (`fulfill`), refuse it (`abort`), or send it on, changed or not (`continue_`). A
    handler that decides nothing lets it go as it was."""

    def __init__(self, request: Request):
        self.request = request
        self._decision: tuple[str, dict] | None = None

    def _decide(self, method: str, params: dict) -> _Done:
        if self._decision is not None:
            raise LeanpageError(f"{self.request.url}: this route is decided already")
        self._decision = (method, params)
        return _Done()

    def fulfill(
        self,
        *,
        status: int = 200,
        headers: dict | None = None,
        body: str | bytes | None = None,
        json: object = None,
        content_type: str | None = None,
    ) -> _Done:
        """Answer the request here; the network never sees it. `json` is sent as JSON."""
        if json is not None:
            body = _json_dumps(json)
            content_type = content_type or "application/json"
        data = body.encode("utf-8") if isinstance(body, str) else (body or b"")
        sent = dict(headers or {})
        if content_type and not any(name.lower() == "content-type" for name in sent):
            sent["Content-Type"] = content_type
        return self._decide(
            "Fetch.fulfillRequest",
            {
                "responseCode": int(status),
                "responseHeaders": [{"name": k, "value": str(v)} for k, v in sent.items()],
                "body": base64.b64encode(data).decode("ascii"),
            },
        )

    def abort(self, reason: str = "failed") -> _Done:
        """Refuse the request, as the network would fail it: "failed", "aborted",
        "timedout", "accessdenied", "connectionrefused", "blockedbyclient" and so on."""
        name = _REASONS.get(reason.lower().replace("_", "").replace("-", ""))
        if name is None:
            raise ValueError(f"Unknown reason {reason!r}: one of {', '.join(_REASONS)}")
        return self._decide("Fetch.failRequest", {"errorReason": name})

    def continue_(
        self,
        *,
        url: str | None = None,
        method: str | None = None,
        headers: dict | None = None,
        post_data: str | bytes | None = None,
    ) -> _Done:
        """Send the request on, with what is given changed: `headers` replace them all."""
        params: dict = {}
        if url is not None:
            params["url"] = url
        if method is not None:
            params["method"] = method
        if headers is not None:
            params["headers"] = [{"name": k, "value": str(v)} for k, v in headers.items()]
        if post_data is not None:
            data = post_data.encode("utf-8") if isinstance(post_data, str) else post_data
            params["postData"] = base64.b64encode(data).decode("ascii")
        return self._decide("Fetch.continueRequest", params)

    def command(self) -> tuple[str, dict]:
        """The protocol command that carries out the decision."""
        return self._decision or ("Fetch.continueRequest", {})


def vanished(error: Exception) -> bool:
    """Chromium dropped a paused request before it was answered, as it does when a
    navigation supersedes that request. There is nothing left to decide, and nothing went
    wrong."""
    return isinstance(error, ProtocolError) and "InterceptionId" in str(error)


async def run_handler(handler, route: Route) -> None:
    answer = handler(route)
    if inspect.isawaitable(answer):
        await answer


def asks_for_login(event: dict) -> bool:
    """A response stopped in Fetch whose site asks for a login: 401 with WWW-Authenticate.

    Chrome answers such a request itself and, having nobody to ask, ends the page with
    ERR_INVALID_AUTH_CREDENTIALS (a frame that asks waits for ever). Fetch would hand the
    request over only if the document had stopped before it was sent as well: one more
    stop for every page. And once Chrome has asked in a tab, it ends a later page that
    asks even when the login is refused from here. Given back as Chrome's own (`as_sent`),
    the response is shown as the site sent it."""
    return event.get("responseStatusCode") == 401 and any(
        header["name"].lower() == "www-authenticate" for header in event.get("responseHeaders", ())
    )


async def as_sent(send, event: dict, headers: dict) -> None:
    """Answer a response stopped in Fetch with itself. `send(method, params, timeout=...)`
    sends a command in the page's session; `headers` are the response's, by lower-case
    name."""
    body = await paused_body(send, event["requestId"], headers)
    answer = {
        "requestId": event["requestId"],
        "responseCode": event["responseStatusCode"],
        "responseHeaders": [
            header
            for header in event.get("responseHeaders", ())
            if header["name"].lower() not in NOT_REPLAYED
        ],
        "body": base64.b64encode(body).decode("ascii"),
    }
    if event.get("responseStatusText"):
        answer["responsePhrase"] = event["responseStatusText"]
    await send("Fetch.fulfillRequest", answer)


async def paused_body(send, request_id: str, headers: dict) -> bytes:
    """The body of a response stopped in Fetch. One that says it is small and is not
    compressed comes in one message; any other is read in parts: in one message, as
    getResponseBody hands it over, a large one would pass the connection's limit and close
    it. `send` is as for `as_sent`."""
    length = headers.get("content-length", "")
    plain = headers.get("content-encoding", "identity").strip().lower() in ("", "identity")
    # Base64 and JSON escapes make the message larger than the body: well within limits.
    small = min(_ONE_MESSAGE, protocol.MAX_MESSAGE // 8)
    if plain and length.isdigit() and int(length) <= small:
        reply = await send("Fetch.getResponseBody", {"requestId": request_id})
        data = reply.get("body", "")
        return base64.b64decode(data) if reply.get("base64Encoded") else data.encode("utf-8")
    reply = await send("Fetch.takeResponseBodyAsStream", {"requestId": request_id})
    handle, parts = reply["stream"], []
    try:
        while True:
            chunk = await send("IO.read", {"handle": handle, "size": protocol.MAX_MESSAGE // 4})
            data = chunk.get("data", "")
            encoded = chunk.get("base64Encoded")
            parts.append(base64.b64decode(data) if encoded else data.encode("utf-8"))
            if chunk.get("eof"):
                return b"".join(parts)
    finally:
        # Not waited for: nothing after it depends on the stream being closed.
        spawn(send("IO.close", {"handle": handle}, timeout=2))


def _json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class _Watch:
    """Network events of one page session while something listens: requests by id."""

    def __init__(self, cdp, session: str):
        self.cdp = cdp
        self.session = session
        self.requests: dict[str, dict] = {}
        self._removers: list = []

    def listen(self, handlers: dict) -> None:
        for method, callback in handlers.items():
            self._removers.append(self.cdp.on(method, callback, self.session))

    def close(self) -> None:
        for remove in self._removers:
            remove()
        self._removers.clear()

    async def raw(self, request_id: str) -> dict:
        """The body as Chromium gives it: `body` and `base64Encoded`, or `error`."""
        try:
            return await self.cdp.send(
                "Network.getResponseBody", {"requestId": request_id}, self.session, timeout=10
            )
        except (LeanpageError, TimeoutError) as error:
            return {"error": str(error)}  # A redirect, a 204, a body the page let go.

    async def body(self, request_id: str, content_type: str) -> dict:
        reply = await self.raw(request_id)
        if "error" in reply:
            return reply
        return body_fields(reply.get("body", ""), bool(reply.get("base64Encoded")), content_type)


class ResponseWaiter:
    """Waits for the next response whose address matches; see `AsyncPage.expect_response`."""

    def __init__(self, page, pattern, timeout: float):
        page._check()
        self._match = url_matcher(pattern)
        self._timeout = timeout
        self._page = page
        self._watch = _Watch(page._cdp, page.session_id)
        self._result: asyncio.Future = asyncio.get_running_loop().create_future()
        self._claimed = False  # The first matching response that finishes is the one.
        self._pending: dict[str, dict] = {}
        # A closed page or a lost browser ends the wait at once: page.close() calls set().
        page._wait_events.add(self)
        self._reader = getattr(page._cdp, "_reader", None)
        if self._reader is not None:
            self._reader.add_done_callback(self._lost)
        self._watch.listen(
            {
                "Network.requestWillBeSent": self._sent,
                "Network.responseReceived": self._received,
                "Network.loadingFinished": self._finished,
                "Network.loadingFailed": self._failed,
            }
        )

    def _sent(self, event: dict) -> None:
        if self._match(event["request"]["url"]):
            self._watch.requests[event["requestId"]] = event["request"]

    def _received(self, event: dict) -> None:
        response = event["response"]
        if self._claimed or not self._match(response["url"]):
            return
        request = self._watch.requests.get(event["requestId"], {})
        record = {
            "url": response["url"],
            "method": request.get("method", "GET"),
            "status": response["status"],
            "type": (event.get("type") or "Other").lower(),
            "headers": {name.lower(): value for name, value in response["headers"].items()},
        }
        if request.get("postData") is not None:
            record["request_body"] = request["postData"]
        self._pending[event["requestId"]] = record

    def _finished(self, event: dict) -> None:
        record = self._pending.pop(event["requestId"], None)
        if record is not None and not self._claimed:
            self._claimed = True
            asyncio.ensure_future(self._complete(event["requestId"], record))

    def _failed(self, event: dict) -> None:
        record = self._pending.pop(event["requestId"], None)
        if record is not None and not self._claimed:
            self._claimed = True
            record["error"] = event.get("errorText", "failed")
            self._result.set_result(record)

    async def _complete(self, request_id: str, record: dict) -> None:
        record |= await self._watch.body(request_id, record["headers"].get("content-type", ""))
        if not self._result.done():
            self._result.set_result(record)

    def set(self) -> None:
        """The page is closed."""
        self._end(BrowserClosedError("Page is closed"))

    def _lost(self, _reader=None) -> None:
        self._end(BrowserClosedError("Chromium connection is closed"))

    def _end(self, error: Exception) -> None:
        if not self._result.done():
            self._result.set_exception(error)

    async def wait(self) -> dict:
        try:
            async with compat.timeout(self._timeout):
                return await asyncio.shield(self._result)
        finally:
            self.cancel()

    def cancel(self) -> None:
        self._watch.close()
        self._page._wait_events.discard(self)
        if self._reader is not None:
            self._reader.remove_done_callback(self._lost)
        if self._result.done() and not self._result.cancelled():
            self._result.exception()  # Seen: no warning about an exception nobody read.


class _Expectation:
    """`async with page.expect_response(...) as response:` ... `await response.value`."""

    def __init__(self, make):
        self._make = make
        self._waiter: ResponseWaiter | None = None
        self._task: asyncio.Task | None = None

    async def __aenter__(self) -> "_Expectation":
        self._waiter = self._make()
        prepare = getattr(self._waiter, "prepare", None)
        if prepare is not None:  # Ready before the action that sets it off.
            await prepare()
        self._task = asyncio.ensure_future(self._waiter.wait())
        # A value nobody awaits must not log its timeout as an unread task error.
        self._task.add_done_callback(lambda task: task.cancelled() or task.exception())
        return self

    async def __aexit__(self, kind, error, traceback) -> None:
        if error is not None and self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @property
    def value(self):
        """Await it for the response record: url, method, status, type, headers, and the
        body as `json`, `text` or `base64`."""
        if self._task is None:
            raise LeanpageError("expect_response() is used as `async with`")
        return self._task


class HarRecorder:
    """Writes what a page sends and gets as HAR 1.2. Bodies only with `content=True`:
    they are kept in memory until the file is written."""

    def __init__(self, cdp, session: str, *, content: bool = False, keep=None):
        self._watch = _Watch(cdp, session)
        self._content = content
        self._keep = keep  # Given a request as it is sent: whether it is recorded.
        self._entries: dict[str, dict] = {}
        self._order: list[str] = []
        self._bodies: list[asyncio.Task] = []
        self.started = datetime.datetime.now(datetime.timezone.utc)
        self._watch.listen(
            {
                "Network.requestWillBeSent": self._sent,
                "Network.responseReceived": self._received,
                "Network.loadingFinished": self._finished,
                "Network.loadingFailed": self._failed,
            }
        )

    def _sent(self, event: dict) -> None:
        key = event["requestId"]
        if self._keep is not None and key not in self._entries and not self._keep(event):
            return
        redirect = event.get("redirectResponse")
        if redirect is None and key in self._entries:
            return  # Chromium tells some requests twice; DevTools keeps the first too.
        if redirect is not None and key in self._entries:
            # The same id goes on after a redirect: what came before is an entry of its own.
            earlier = self._entries.pop(key)
            self._respond(earlier, redirect, event.get("timestamp"))
            moved = f"{key}#{len(self._order)}"
            self._entries[moved] = earlier
            self._order[self._order.index(key)] = moved
        request = event["request"]
        entry = {
            "_start": event.get("timestamp", 0.0),
            "_type": event.get("type", "Other"),
            "startedDateTime": _iso(event.get("wallTime")),
            "time": 0,
            "request": {
                "method": request.get("method", "GET"),
                "url": request["url"],
                "httpVersion": "",
                "headers": _pairs(request.get("headers", {})),
                "queryString": _query(request["url"]),
                "cookies": [],
                "headersSize": -1,
                "bodySize": len(request.get("postData") or ""),
            },
            "response": _no_response(),
            "cache": {},
            "timings": {"send": 0, "wait": 0, "receive": 0},
        }
        if request.get("postData") is not None:
            entry["request"]["postData"] = {
                "mimeType": _header(request.get("headers", {}), "content-type"),
                "text": request["postData"],
            }
        self._entries[key] = entry
        self._order.append(key)

    def _respond(self, entry: dict, response: dict, timestamp) -> None:
        protocol = response.get("protocol", "")
        entry["request"]["httpVersion"] = protocol
        entry["response"] = {
            "status": response.get("status", 0),
            "statusText": response.get("statusText", ""),
            "httpVersion": protocol,
            "headers": _pairs(response.get("headers", {})),
            "cookies": [],
            "content": {"size": -1, "mimeType": response.get("mimeType", "")},
            "redirectURL": _header(response.get("headers", {}), "location"),
            "headersSize": -1,
            "bodySize": -1,
        }
        if response.get("remoteIPAddress"):
            entry["serverIPAddress"] = response["remoteIPAddress"]
        timing = response.get("timing")
        if timing:
            send_end, headers_end = timing.get("sendEnd", 0), timing.get("receiveHeadersEnd", 0)
            entry["timings"] = {
                "blocked": -1,
                "dns": _span(timing, "dnsStart", "dnsEnd"),
                "connect": _span(timing, "connectStart", "connectEnd"),
                "ssl": _span(timing, "sslStart", "sslEnd"),
                "send": max(send_end - timing.get("sendStart", 0), 0),
                "wait": max(headers_end - send_end, 0),
                "receive": 0,
            }
        if timestamp is not None:
            entry["time"] = max((timestamp - entry["_start"]) * 1000, 0)

    def _received(self, event: dict) -> None:
        entry = self._entries.get(event["requestId"])
        if entry is not None:
            self._respond(entry, event["response"], event.get("timestamp"))
            entry["_received"] = event.get("timestamp")

    def _finished(self, event: dict) -> None:
        key = event["requestId"]
        entry = self._entries.get(key)
        if entry is None:
            return
        size = event.get("encodedDataLength", -1)
        entry["response"]["bodySize"] = size
        entry["_transferSize"] = size
        ended = event.get("timestamp", entry["_start"])
        entry["time"] = max((ended - entry["_start"]) * 1000, 0)
        if entry.get("_received") is not None:
            entry["timings"]["receive"] = max((ended - entry["_received"]) * 1000, 0)
        if self._content:
            self._bodies.append(asyncio.ensure_future(self._body(key, entry)))

    def _failed(self, event: dict) -> None:
        entry = self._entries.get(event["requestId"])
        if entry is not None and not entry.get("_answered"):
            entry["response"]["_error"] = event.get("errorText", "failed")

    def answer(self, url: str, status: int, reason: str, headers: dict) -> None:
        """The document's answer, where the network has none to tell: when the request
        was ended at its response, as in the raw and status modes."""
        for key in reversed(self._order):
            entry = self._entries[key]
            if entry["_type"] == "Document" and entry["request"]["url"] == url:
                if not entry["response"]["status"]:
                    self._respond(
                        entry, {"status": status, "statusText": reason, "headers": headers}, None
                    )
                    entry["_answered"] = True
                return

    async def _body(self, key: str, entry: dict) -> None:
        reply = await self._watch.raw(key)
        if "error" in reply:
            return
        content = entry["response"]["content"]
        body = reply.get("body", "")
        if reply.get("base64Encoded"):
            raw = base64.b64decode(body)
            try:
                content |= {"text": raw.decode("utf-8"), "size": len(raw)}
            except UnicodeDecodeError:
                content |= {"text": body, "encoding": "base64", "size": len(raw)}
        else:  # As it came: a JSON body is not parsed and written again.
            content |= {"text": body, "size": len(body.encode("utf-8"))}

    async def save(self, path, *, title: str = "", url: str = "") -> dict:
        """Stop listening and write the file; returns the HAR document."""
        self._watch.close()
        if self._bodies:
            await asyncio.gather(*self._bodies, return_exceptions=True)
        entries = []
        for key in self._order:
            entry = {name: value for name, value in self._entries[key].items() if name[0] != "_"}
            entry["pageref"] = "page_1"
            entry["_resourceType"] = self._entries[key]["_type"].lower()
            if "_transferSize" in self._entries[key]:
                entry["_transferSize"] = self._entries[key]["_transferSize"]
            entries.append(entry)
        document = {
            "log": {
                "version": "1.2",
                "creator": {"name": "leanpage", "version": _version},
                "pages": [
                    {
                        "startedDateTime": _iso(self.started.timestamp()),
                        "id": "page_1",
                        "title": title or url,
                        "pageTimings": {},
                    }
                ],
                "entries": entries,
            }
        }
        # Off the loop: with bodies, the file can take long to encode.
        await asyncio.to_thread(_write_json, Path(path), document)
        return document

    def close(self) -> None:
        self._watch.close()
        for task in self._bodies:
            task.cancel()


def _write_json(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document, ensure_ascii=False, indent=1), encoding="utf-8")


def _iso(seconds) -> str:
    moment = (
        datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        if seconds
        else datetime.datetime.now(datetime.timezone.utc)
    )
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pairs(headers: dict) -> list[dict]:
    pairs = []
    for name, value in headers.items():
        for line in str(value).split("\n"):  # Chromium joins repeated headers with newlines.
            pairs.append({"name": name, "value": line})
    return pairs


def _header(headers: dict, wanted: str) -> str:
    for name, value in headers.items():
        if name.lower() == wanted:
            return str(value)
    return ""


def _query(url: str) -> list[dict]:
    from urllib.parse import parse_qsl, urlsplit

    return [
        {"name": name, "value": value}
        for name, value in parse_qsl(urlsplit(url).query, keep_blank_values=True)
    ]


def _span(timing: dict, start: str, end: str) -> float:
    begin, finish = timing.get(start, -1), timing.get(end, -1)
    return finish - begin if begin >= 0 and finish >= 0 else -1


def _no_response() -> dict:
    return {
        "status": 0,
        "statusText": "",
        "httpVersion": "",
        "headers": [],
        "cookies": [],
        "content": {"size": -1, "mimeType": ""},
        "redirectURL": "",
        "headersSize": -1,
        "bodySize": -1,
    }
