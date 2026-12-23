"""mode="http": the request the session's Chrome would send, sent without Chrome.

A raw request still goes through a browser tab: a few milliseconds, and one of the tab
slots. Here curl_cffi makes the same request, with current Chrome's TLS and HTTP/2
handshakes and with the headers this very Chrome sends: in its order, its spelling and with
its values. The cookies are those of the session's browser context, chosen the way Chrome
chooses them; cookies the server sets go back into that context, so the browser and this
client share one jar.

The headers are not written down here: leanpage asks its own Chrome. A small server on
127.0.0.1 records what Chrome sends when an address is typed in and when a link and a form
are clicked, once per browser. A script's fetch() is learnt per shape (its header names,
method and body), because Chrome orders a script's headers by a hash of their names. A new
Chrome version brings its new headers along by itself.
"""

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import time
import warnings
from urllib.parse import urljoin, urlsplit

from . import compat
from .engine import spawn
from .errors import (
    BrowserClosedError,
    LeanpageError,
    NavigationError,
    ProxyError,
    RequestTimeout,
)
from .response import Response, decode

log = logging.getLogger(__name__)

NEEDED = (0, 17)  # curl_cffi with Chrome 150+ profiles: their TLS matches current Chrome's.
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_MAX_HOPS = 20  # Chrome's limit.
_CLIENTS_KEPT = 64  # Per session, one for each proxy, as its browser contexts are.
# The client hints a site can ask for with Accept-CH, beyond the three Chrome always sends.
_HINTS = (
    "Sec-CH-UA-Arch",
    "Sec-CH-UA-Bitness",
    "Sec-CH-UA-Form-Factors",
    "Sec-CH-UA-Full-Version",
    "Sec-CH-UA-Full-Version-List",
    "Sec-CH-UA-Model",
    "Sec-CH-UA-Platform-Version",
    "Sec-CH-UA-WoW64",
    "Sec-CH-Prefers-Color-Scheme",
    "Sec-CH-Prefers-Reduced-Motion",
    "Sec-CH-Prefers-Reduced-Transparency",
    "Sec-CH-DPR",
    "Sec-CH-Viewport-Width",
    "Sec-CH-Viewport-Height",
    "Sec-CH-Device-Memory",
    "DPR",
    "Viewport-Width",
    "Device-Memory",
    "Downlink",
    "ECT",
    "RTT",
)
_HINT_NAMES = frozenset(name.lower() for name in _HINTS)
# Content types a script may send cross-origin without a CORS preflight.
_SIMPLE_TYPES = frozenset(
    {"application/x-www-form-urlencoded", "multipart/form-data", "text/plain"}
)
# Headers a script cannot set; given for a fetch_from request, they go as they are.
_FORBIDDEN = frozenset(
    {
        "accept-charset", "accept-encoding", "access-control-request-headers",
        "access-control-request-method", "connection", "content-length", "cookie", "date",
        "dnt", "expect", "host", "keep-alive", "origin", "referer", "set-cookie", "te",
        "trailer", "transfer-encoding", "upgrade", "user-agent", "via",
    }
)  # fmt: skip


def _curl():
    try:
        import curl_cffi
        from curl_cffi import requests as curl_requests
    except ImportError as exc:
        raise ImportError('mode="http" needs curl_cffi: pip install "leanpage[http]"') from exc
    version = tuple(int(part) for part in re.findall(r"\d+", curl_cffi.__version__)[:2])
    if version < NEEDED:
        raise ImportError(
            f'mode="http" needs curl_cffi 0.17 or newer for a current Chrome handshake; '
            f'this is {curl_cffi.__version__}: pip install -U "leanpage[http]"'
        )
    # The header order is set per request, over the profile's: that is the point. And on
    # Windows curl_cffi runs its own selector thread for the Proactor loop, as it says.
    warnings.filterwarnings("ignore", message="Extra fingerprints were altered after")
    warnings.filterwarnings("ignore", message=r"\s*Proactor event loop does not implement")
    return curl_requests


def impersonation(major: int) -> str:
    """The newest curl_cffi Chrome profile not newer than this Chrome."""
    found = sorted(
        int(match.group(1))
        for member in _curl().BrowserType
        if (match := re.fullmatch(r"chrome(\d+)", member.value))
    )
    if not found:
        raise ImportError("curl_cffi offers no Chrome profile")
    fitting = [version for version in found if version <= major] or found
    return f"chrome{fitting[-1]}"


# Asking Chrome what it sends.

_NAVIGATE_PAGE = b'<!doctype html><html><body><a id="next" href="/navigate-from">next</a>'
_FORM_PAGE = (
    b'<!doctype html><html><body><form method="POST" action="/navigate-post">'
    b'<input name="a" value="1"><button id="send">send</button></form>'
)


class _Probe:
    """A session on leanpage's own Chrome and a server on 127.0.0.1 that notes what that
    Chrome sends it. localhost, the same server, is another site for cross-origin requests."""

    def __init__(self, engine, hints):
        self.engine = engine
        self.hints = ", ".join(hints)  # Asked for by the first page.
        self.seen: dict = {}

    async def __aenter__(self) -> "_Probe":
        from .session import AsyncSession

        self.server = await asyncio.start_server(self._connection, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.other = f"http://localhost:{port}"
        self.session = AsyncSession(cookies={"leanpage_probe": "1"}, timeout=20)
        self.session._engine = self.engine
        self.session._pinned = True  # Headers are the same in a browser without images.
        self.engine.sessions.add(self.session)
        return self

    async def __aexit__(self, *_) -> None:
        try:
            await self.session.close()
        finally:
            self.server.close()

    def last(self, method: str, path: str) -> list | None:
        found = self.seen.get((method, path))
        return found[-1] if found else None

    async def _connection(self, reader, writer) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line.strip():
                    return
                method, target, _ = line.decode("latin-1").split(" ", 2)
                headers: list[tuple[str, str]] = []
                length = 0
                while (raw := await reader.readline()) not in (b"\r\n", b"\n", b""):
                    name, _, value = raw.decode("latin-1").partition(":")
                    headers.append((name.strip(), value.strip()))
                    if name.strip().lower() == "content-length":
                        length = int(value.strip() or 0)
                if length:
                    await reader.readexactly(length)
                path = target.split("?", 1)[0]
                self.seen.setdefault((method, path), []).append(headers)
                writer.write(self._answer(method, path, dict((k.lower(), v) for k, v in headers)))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            writer.close()

    def _answer(self, method: str, path: str, headers: dict) -> bytes:
        body, kind, extra = b"ok", "text/plain", ""
        if path == "/navigate":
            body, kind = _NAVIGATE_PAGE, "text/html"
            extra = f"Accept-CH: {self.hints}\r\n" if self.hints else ""
        elif path == "/navigate-from":
            body, kind = _FORM_PAGE, "text/html"
        origin = headers.get("origin")
        if origin:  # Let every cross-origin request through, preflight included.
            extra += f"Access-Control-Allow-Origin: {origin}\r\n"
            if method == "OPTIONS":
                wanted = headers.get("access-control-request-headers", "")
                extra += (
                    f"Access-Control-Allow-Methods: "
                    f"{headers.get('access-control-request-method', 'GET')}\r\n"
                    + (f"Access-Control-Allow-Headers: {wanted}\r\n" if wanted else "")
                )
        return (
            f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\n{extra}Content-Length: {len(body)}\r\n\r\n"
        ).encode() + body


async def templates(engine) -> dict:
    """What this Chrome sends for an address typed in, a link and a form, with every client
    hint asked for: [(name as written, value)] in order, per kind."""
    if engine.http_templates is None:
        async with engine.http_learning:
            if engine.http_templates is None:
                engine.http_templates = await _learn_navigations(engine)
    return engine.http_templates


async def _learn_navigations(engine) -> dict:
    async with _Probe(engine, _HINTS) as probe:
        async with await probe.session.open(probe.base + "/navigate") as page:
            await page.goto(probe.base + "/navigate")  # Typed in again: with the hints now.
            await page.click("#next", wait_navigation=True)
            await page.click("#send", wait_navigation=True)
    learnt = {
        "navigate": probe.last("GET", "/navigate"),
        "navigate-from": probe.last("GET", "/navigate-from"),
        "navigate-post": probe.last("POST", "/navigate-post"),
    }
    missing = [kind for kind, headers in learnt.items() if headers is None]
    if missing:
        raise LeanpageError(f"Could not learn what Chrome sends for: {', '.join(missing)}")
    return learnt


async def script_templates(engine, shape: tuple) -> tuple[list, list | None]:
    """What this Chrome sends for a fetch() of this shape: the request, and the CORS
    preflight before it (None when Chrome sends none)."""
    found = engine.http_scripts.get(shape)
    if found is None:
        async with engine.http_learning:
            found = engine.http_scripts.get(shape)
            if found is None:
                found = engine.http_scripts[shape] = await _learn_script(engine, shape)
    return found


async def _learn_script(engine, shape: tuple) -> tuple[list, list | None]:
    cross, method, hints, names, body = shape
    headers = {}
    if body is not None:
        headers["Content-Type"] = (
            "application/x-www-form-urlencoded" if body == "simple" else "application/json"
        )
    headers.update((name, "1") for name in names)
    options: dict = {"method": method, "headers": headers}
    if body is not None:
        options["body"] = "a=1"
    async with _Probe(engine, [name for name in _HINTS if name.lower() in hints]) as probe:
        target = (probe.other if cross else probe.base) + "/script"
        async with await probe.session.open(probe.base + "/navigate") as page:
            await page.evaluate(
                f"fetch({json.dumps(target)}, {json.dumps(options)}).then(() => 1, () => 0)"
            )
    request = probe.last(method, "/script")
    if request is None:
        raise LeanpageError(f"Could not learn what Chrome sends for fetch() with {headers}")
    return request, probe.last("OPTIONS", "/script")


# Sites, origins and the referrer.


def _host_is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "gov", "edu", "ac", "or", "ne", "go"})


def _registrable(host: str) -> str:
    """example.co.uk for www.example.co.uk: without a public suffix list, a close guess."""
    if _host_is_ip(host) or "." not in host:
        return host
    labels = host.split(".")
    if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def _site(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, _registrable((parts.hostname or "").lower())


_RELATIONS = ("same-origin", "same-site", "cross-site")


def _relation(page: str, url: str, before: str | None = None) -> str:
    """Sec-Fetch-Site of a request from `page` to `url`, after a chain whose worst was
    `before`."""
    if _origin(page) == _origin(url):
        now = "same-origin"
    else:
        now = "same-site" if _site(page) == _site(url) else "cross-site"
    return now if before is None else max(before, now, key=_RELATIONS.index)


def _referrer(page: str, url: str) -> str | None:
    """Referer under Chrome's default policy, strict-origin-when-cross-origin."""
    if urlsplit(page).scheme == "https" and urlsplit(url).scheme != "https":
        return None
    if _origin(page) == _origin(url):
        parts = urlsplit(page)
        address = f"{_origin(page)}{parts.path or '/'}"
        return address + (f"?{parts.query}" if parts.query else "")
    return _origin(page) + "/"


def _secure(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    local = host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")
    return parts.scheme == "https" or local


# Cookies: the browser context's jar is the one jar.


def _cookie_line(cookies: list[dict], url: str, allowed: str) -> str:
    """The Cookie header for `url`. `allowed` says which SameSite cookies may go: "all",
    "lax" (a cross-site navigation) or "none" (any other cross-site request)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path or "/"
    now = time.time()
    chosen = []
    for cookie in cookies:
        domain = (cookie.get("domain") or "").lower()
        if domain.startswith("."):
            if host != domain[1:] and not host.endswith(domain):
                continue
        elif host != domain:
            continue
        cookie_path = cookie.get("path") or "/"
        if not (path == cookie_path or path.startswith(cookie_path.rstrip("/") + "/")):
            continue
        if cookie.get("secure") and not _secure(url):
            continue
        expires = cookie.get("expires", -1)
        if not cookie.get("session", False) and expires and 0 < expires < now:
            continue
        same_site = cookie.get("sameSite") or "Lax"  # Chrome treats an unset one as Lax.
        if allowed == "none" and same_site != "None":
            continue
        if allowed == "lax" and same_site == "Strict":
            continue
        chosen.append(cookie)
    # The jar lists them as Chrome sends them: longer paths first, then oldest first.
    chosen.sort(key=lambda cookie: -len(cookie.get("path") or "/"))
    return "; ".join(f"{cookie['name']}={cookie['value']}" for cookie in chosen)


def _set_cookie(header: str, url: str) -> dict | None:
    """One Set-Cookie header as a cookie for Storage.setCookies; None for one Chrome would
    refuse."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    pieces = header.split(";")
    name, separator, value = pieces[0].partition("=")
    name, value = name.strip(), value.strip()
    if not separator or not (name or value):
        return None
    domain = path = expires = max_age = same_site = None
    secure = http_only = False
    for attribute in pieces[1:]:
        key, _, data = attribute.partition("=")
        key, data = key.strip().lower(), data.strip()
        if key == "domain" and data:
            domain = data.lstrip(".").lower()
        elif key == "path":
            path = data if data.startswith("/") else None
        elif key == "max-age":
            with contextlib.suppress(ValueError):
                max_age = int(data)
        elif key == "expires":
            from http.cookiejar import http2time  # It imports urllib.request.

            stamp = http2time(data)
            if stamp is not None:
                expires = float(stamp)
        elif key == "secure":
            secure = True
        elif key == "httponly":
            http_only = True
        elif key == "samesite":
            same_site = {"strict": "Strict", "lax": "Lax", "none": "None"}.get(data.lower())
    if secure and not _secure(url):
        return None
    if same_site == "None" and not secure:
        return None
    if name.startswith("__Secure-") and not secure:
        return None
    if name.startswith("__Host-") and (not secure or domain or path != "/"):
        return None
    cookie: dict = {"name": name, "value": value}
    cookie["path"] = path or (parts.path.rsplit("/", 1)[0] if parts.path.count("/") > 1 else "/")
    if domain and domain != host:
        if _host_is_ip(host) or not host.endswith("." + domain) or "." not in domain:
            return None  # Another site's cookie, or one for a whole suffix.
        cookie["domain"] = "." + domain
    elif domain and not _host_is_ip(host):
        cookie["domain"] = "." + domain
    else:
        cookie["url"] = f"{_origin(url)}{cookie['path']}"
    if max_age is not None:
        expires = time.time() + max_age  # Max-Age wins over Expires.
    if expires is not None:
        cookie["expires"] = expires
    if secure:
        cookie["secure"] = True
    if http_only:
        cookie["httpOnly"] = True
    if same_site:
        cookie["sameSite"] = same_site
    return cookie


# Headers.


def languages(header: str) -> str:
    """Accept-Language as Chrome writes a language list: "de-DE,de;q=0.9,en;q=0.8"."""
    names = [name.split(";")[0].strip() for name in header.split(",") if name.strip()]
    written, tenths = [], 10
    for name in names:
        written.append(name if tenths == 10 else f"{name};q=0.{tenths}")
        tenths = max(1, tenths - 1)
    return ",".join(written)


def build(
    template: list[tuple[str, str]],
    values: dict[str, str | None],
    added: list[tuple[str, str]],
    hints: frozenset[str],
    *,
    h1: bool,
    priority: str | None,
) -> tuple[list[tuple[str, str]], str]:
    """The template's headers with these values, and their order for curl.

    `values`: lower-case name to the value to send instead; None leaves the header out.
    `added`: the caller's own headers, each in the place of its name, or else at the end.
    `hints`: the client hints the site asked for; the template may hold more.
    `h1`: whether the site speaks HTTP/1.1 (http://, or an HTTPS site that answered so).
    """
    named = {name.lower(): (name, value) for name, value in added}
    headers: list[tuple[str, str]] = []
    order: list[str] = []
    for name, value in template:
        key = name.lower()
        if key in ("host", "content-length"):
            order.append(key)  # curl writes these, in this place.
            continue
        if key in _HINT_NAMES and key not in hints:
            continue
        if key in named:
            name, value = named.pop(key)
        elif key in values:
            value = values[key]
            if value is None:
                continue
        headers.append((name, value))
        order.append(key)
    extra = list(named.values())
    if values.get("cookie") and "cookie" not in order:  # Chrome adds cookies last.
        extra.append(("Cookie" if h1 else "cookie", values["cookie"]))
    headers.extend(extra)
    order.extend(name.lower() for name, _ in extra)
    if not h1:  # Over HTTP/2 Chrome sends each cookie as a field of its own.
        headers = [
            (name, part)
            for name, value in headers
            for part in (value.split("; ") if name.lower() == "cookie" else (value,))
        ]
    if priority and not h1:  # Sent by Chrome over HTTP/2 and HTTP/3, not over HTTP/1.1.
        headers.append(("priority", priority))
        order.append("priority")
    return headers, ",".join(dict.fromkeys(order))


# The client.


def _fold(answer) -> dict[str, str]:
    folded: dict[str, str] = {}
    for name, value in answer.headers.multi_items():
        key = name.lower()
        folded[key] = f"{folded[key]}, {value}" if key in folded else value
    return folded


def _names(header: str) -> set[str]:
    return {name.strip().lower() for name in header.split(",") if name.strip()}


_REMEMBERED = 10_000  # Sites, hints and preflights remembered, the oldest forgotten.


class Store:
    """The browser context whose cookies a request sends and adds to; `context` is None for
    a request without any. Such a request holds no tab, so its browser may be replaced, or
    die, while the site answers: `moved(cdp)` then gives the browser that came after `cdp` and
    the session's context there, or None."""

    def __init__(self, cdp, context: str | None, moved):
        self.cdp, self.context, self.moved = cdp, context, moved

    async def send(self, method: str, **params) -> dict:
        try:
            return await self.cdp.send(method, {**params, "browserContextId": self.context})
        except BrowserClosedError:
            now = await self.moved(self.cdp)
            if now is None:
                raise
            self.cdp, self.context = now
            return await self.cdp.send(method, {**params, "browserContextId": self.context})


class HttpClients:
    """A session's mode="http" state: a curl_cffi client per proxy, and what sites told it
    (which speak HTTP/1.1 only, which client hints they want, which preflights passed)."""

    def __init__(self):
        self._clients: dict = {}  # The latest used last; at most _CLIENTS_KEPT idle ones.
        self._working: dict[tuple, int] = {}  # Requests under way, per client.
        self._target: str | None = None
        # What sites told it, each with a bound, oldest forgotten first, for long crawls.
        self._h1: dict[str, None] = {}  # HTTPS origins that answered over HTTP/1.1.
        self._hints: dict = {}  # (proxy, origin): the client hints it asked for.
        self._preflights: dict = {}  # (proxy, origin, url, method, names): valid until.
        # A context's cookies as last read, while only these requests change them: the
        # whole jar, which grows with every site, is not read again for each request.
        self._jars: dict[str, list] = {}
        self._held: dict[str, int] = {}  # Contexts with a tab or a page at work: not kept.
        self._changes = 0  # Counts every change, for a jar read while one happened.
        self._closed = False

    def hold(self, context: str) -> None:
        """A tab or a page works in `context`: its cookies may change at any time."""
        self._held[context] = self._held.get(context, 0) + 1
        self.forget(context)

    def release(self, context: str) -> None:
        left = self._held.get(context, 0) - 1
        if left > 0:
            self._held[context] = left
        else:
            self._held.pop(context, None)
        self.forget(context)

    def forget(self, context: str | None = None) -> None:
        """The jar of `context` (of every context, without one) has changed."""
        self._changes += 1
        if context is None:
            self._jars.clear()
        else:
            self._jars.pop(context, None)

    async def _jar(self, store: "Store") -> list:
        if store.context is None:  # A request made without the session's cookies.
            return []
        jar = self._jars.get(store.context)
        if jar is None:
            changes = self._changes
            jar = (await store.send("Storage.getCookies"))["cookies"]
            if changes == self._changes and store.context not in self._held:
                self._jars[store.context] = jar
        return jar

    def _learnt(self, table: dict, key, value) -> None:
        table.pop(key, None)
        table[key] = value
        while len(table) > _REMEMBERED:
            del table[next(iter(table))]

    def _client(self, route: str | None, verify: bool):
        """A client per proxy address for curl, as `Proxy.curl` or a relay gives it."""
        if self._closed:  # Nobody would close a client made now.
            raise BrowserClosedError("Session was closed during the request")
        key = (route, verify)
        client = self._clients.pop(key, None)
        if client is None:
            curl_requests = _curl()
            address = route
            from curl_cffi import CurlOpt

            # Chromium in a session ignores the proxies the environment names (HTTPS_PROXY
            # and the like), and so does this client: libcurl would read them itself, and
            # NO_PROXY could send a request around the proxy the session was given.
            route = {CurlOpt.NOPROXY: ""} if address else {CurlOpt.PROXY: ""}
            client = curl_requests.AsyncSession(
                impersonate=self._target,
                default_headers=False,  # Ours only, in Chrome's order.
                discard_cookies=True,  # The browser context's jar is the only jar.
                verify=verify,
                proxy=address,
                allow_redirects=False,  # Followed here, each hop with its own cookies.
                trust_env=False,
                curl_options=route,
            )
        self._clients[key] = client
        for old in tuple(self._clients):  # A session may go through proxies without end.
            if len(self._clients) <= _CLIENTS_KEPT:
                break
            if old != key and old not in self._working:
                spawn(self._clients.pop(old).close())
        return client

    async def close(self) -> None:
        self._closed = True
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            with contextlib.suppress(Exception):
                await client.close()

    def spoke(self, url: str, protocol: str) -> None:
        """Keep which protocol Chrome spoke to a site: "h2", "h3" or "http/1.1"."""
        if url.startswith("https:") and protocol:
            if protocol.startswith("http/1"):
                self._learnt(self._h1, _origin(url), None)
            else:
                self._h1.pop(_origin(url), None)

    def note(self, proxy, url: str, headers: dict) -> None:
        """Keep the client hints a page asked for, as Chrome keeps them for its origin."""
        asked = headers.get("accept-ch")
        if asked is not None and _secure(url):
            self._learnt(self._hints, (proxy, _origin(url)), frozenset(_names(asked) & _HINT_NAMES))

    async def send(self, store: "Store", engine, plan, proxy, route=None) -> Response:
        """`store`: the browser context that keeps the session's cookies."""
        navigations = await templates(engine)
        if self._target is None:
            agent = dict((name.lower(), value) for name, value in navigations["navigate"])
            found = re.search(r"Chrome/(\d+)", agent.get("user-agent", ""))
            self._target = impersonation(int(found.group(1)) if found else 999)
        key = (route, plan.verify)
        client = self._client(*key)
        self._working[key] = self._working.get(key, 0) + 1
        times, limit = plan.timeout, plan.proxy_timeout
        # Through the relay, which keeps the proxy's time itself, curl needs no limit of its own.
        if limit and limit < times and proxy is not None and route == proxy.curl:
            times = (limit, times - limit)
        try:
            return await self._sent(client, navigations, store, engine, plan, proxy, times)
        finally:
            self._working[key] -= 1
            if not self._working[key]:
                del self._working[key]

    async def _sent(
        self, client, navigations, store: "Store", engine, plan, proxy, times
    ) -> Response:
        """`times`: the seconds curl has, or (those for the connection, those for the rest)."""
        own = {key: value for key, (_, value) in plan.headers.items()}
        values: dict[str, str | None] = {}
        language = own.pop("accept-language", None) or (
            plan.persona.languages if plan.persona else None
        )
        if language:
            values["accept-language"] = languages(language)
        if "user-agent" in own:
            values["user-agent"] = own.pop("user-agent")
        typed = plan.headers.get("content-type")  # (name as written, value)
        content_type = own.pop("content-type", None)
        own_cookie = own.pop("cookie", None)
        added = [
            (name, value)
            for key, (name, value) in plan.headers.items()
            if key in own and key not in ("host", "content-length", "connection")
        ]
        method, url, body = plan.method, plan.url, plan.body
        script = plan.fetch_from is not None or method not in ("GET", "POST")
        if script:
            page = plan.fetch_from or _origin(url) + "/"
        elif method == "POST":
            page = plan.referer or url  # A form on that page, or one posting to itself.
        else:
            page = plan.referer  # A link on that page; without one, an address typed in.
        relation = None
        history: list[Response] = []
        hinted = False
        received = 0  # This request's bytes: requests at the same time keep their own.
        started = time.perf_counter()
        try:
            async with compat.timeout(plan.timeout):
                for _ in range(_MAX_HOPS + 1):
                    if page:
                        relation = _relation(page, url, relation)
                    cross = bool(page) and _origin(page) != _origin(url)
                    preflight = None
                    if script:
                        hints = frozenset() if cross else self._hints.get(
                            (proxy, _origin(page)), frozenset()
                        )  # fmt: skip
                        kind = None
                        if body is not None:
                            simple = (content_type or "").split(";")[0].strip().lower()
                            kind = "simple" if simple in _SIMPLE_TYPES else "typed"
                        names = tuple(
                            name.lower() for name, _ in added
                            if name.lower() not in _FORBIDDEN and not name.lower().startswith(
                                ("sec-", "proxy-")
                            )
                        )  # fmt: skip
                        template, preflight = await script_templates(
                            engine, (cross, method, hints, names, kind)
                        )
                        allowed = "all" if _site(page) == _site(url) else "none"
                    else:
                        hints = self._hints.get((proxy, _origin(url)), frozenset())
                        if method == "POST":
                            template = navigations["navigate-post"]
                        else:
                            template = navigations["navigate-from" if page else "navigate"]
                        same = relation in (None, "same-origin", "same-site")
                        allowed = "all" if same else "lax" if method == "GET" else "none"
                    jar = await self._jar(store)
                    line = own_cookie or _cookie_line(jar, url, allowed)
                    values["cookie"] = line or None  # No cookies: no Cookie header at all.
                    values["content-type"] = None
                    sent = list(added)
                    if body is not None and typed:
                        sent.insert(0, typed)  # As the caller wrote it, like a script's.
                    if page:
                        values["referer"] = _referrer(page, url)
                        values["origin"] = _origin(page)
                        values["sec-fetch-site"] = relation
                    h1 = url.startswith("http:") or _origin(url) in self._h1
                    if preflight is not None:
                        received += await self._preflight(
                            client, preflight, values, url, proxy, times, h1
                        )
                    headers, order = build(
                        template,
                        values,
                        sent,
                        hints,
                        h1=h1,
                        priority="u=1, i" if script else "u=0, i",
                    )
                    answer = await self._request(client, method, url, headers, order, body, times)
                    received += _size(answer)
                    await self._keep_cookies(store, answer, url)
                    folded = _fold(answer)
                    if not script:
                        before = self._hints.get((proxy, _origin(url)), frozenset())
                        self.note(proxy, url, folded)
                        after = self._hints.get((proxy, _origin(url)), frozenset())
                        critical = _names(folded.get("critical-ch", "")) & _HINT_NAMES
                        if not hinted and critical & after - before:
                            hinted = True  # Chrome asks again, once, with those hints.
                            continue
                    status = answer.status_code
                    location = folded.get("location")
                    if status in _REDIRECTS and location and plan.follow_redirects:
                        reason = str(answer.reason or "")
                        history.append(
                            Response(url, status, folded, "", 0.0, mode="http", reason=reason)
                        )
                        url = urljoin(url, location)
                        if (status == 303 and method != "HEAD") or (
                            status in (301, 302) and method == "POST"
                        ):
                            method, body = "GET", None
                            script = script and method not in ("GET", "POST")
                        continue
                    break
                else:
                    raise NavigationError(f"net::ERR_TOO_MANY_REDIRECTS for {plan.url}")
        except TimeoutError:
            raise RequestTimeout(f"No answer from {plan.url} within {plan.timeout:g} s") from None
        except LeanpageError:
            raise
        except Exception as exc:
            raise _translated(exc, plan.url, proxy, times) from exc
        if status == 407 and proxy is not None:
            raise ProxyError(f"The proxy refused the credentials (407) for {plan.url}")
        content = answer.content
        response = Response(
            url,
            status,
            folded,
            decode(content, folded.get("content-type", "")),
            time.perf_counter() - started,
            mode="http",
            body=content,
            reason=str(answer.reason or ""),
        )
        response.history = history
        response.transferred = received
        return response

    async def _request(self, client, method, url, headers, order, body, timeout):
        from curl_cffi import CurlHttpVersion

        answer = await client.request(
            method,
            url,
            headers=headers,
            data=body,
            timeout=timeout,
            # Chrome speaks HTTP/1.1 to http:// sites; curl would offer an upgrade to h2c.
            http_version=CurlHttpVersion.V1_1 if url.startswith("http:") else None,
            extra_fp={"header_order": order},  # curl drops Connection over HTTP/2 itself.
        )
        if url.startswith("https:"):
            if answer.http_version in (1, 2):  # curl's numbers for HTTP/1.0 and 1.1.
                self._learnt(self._h1, _origin(url), None)
            else:
                self._h1.pop(_origin(url), None)
        return answer

    async def _preflight(self, client, template, values, url, proxy, times, h1) -> int:
        """The OPTIONS request Chrome sends first for a cross-origin request that needs one.
        Returns the bytes it brought: none when a passed one is still remembered."""
        learnt = {name.lower(): value for name, value in template}
        method = learnt.get("access-control-request-method", "")
        named = _names(learnt.get("access-control-request-headers", ""))
        origin = values["origin"]
        key = (proxy, origin, url, method, frozenset(named))
        if self._preflights.get(key, 0) > time.monotonic():
            return 0  # Chrome keeps a passed preflight for its Access-Control-Max-Age.
        sent = {name: values[name] for name in ("origin", "referer", "sec-fetch-site")}
        for name in ("user-agent", "accept-language"):
            if name in values:
                sent[name] = values[name]
        headers, order = build(template, sent, [], frozenset(), h1=h1, priority="u=1, i")
        answer = await self._request(client, "OPTIONS", url, headers, order, None, times)
        folded = _fold(answer)
        methods = _names(folded.get("access-control-allow-methods", ""))
        allowed = _names(folded.get("access-control-allow-headers", ""))
        refused = (
            not 200 <= answer.status_code < 300
            or folded.get("access-control-allow-origin", "") not in (origin, "*")
            or (method not in ("GET", "HEAD", "POST") and method.lower() not in methods | {"*"})
            or any(name not in allowed and "*" not in allowed for name in named)
        )
        if refused:
            raise NavigationError(
                f"net::ERR_FAILED: {url} refused the CORS preflight from {origin} "
                f"({answer.status_code}), so Chrome would not send the request"
            )
        with contextlib.suppress(ValueError):
            seconds = min(int(folded.get("access-control-max-age", "5")), 7200)
            now = time.monotonic()
            if len(self._preflights) >= _REMEMBERED:  # Passed ones that expired go first.
                self._preflights = {
                    k: until for k, until in self._preflights.items() if until > now
                }
            self._learnt(self._preflights, key, now + seconds)
        return _size(answer)

    async def _keep_cookies(self, store: "Store", answer, url: str) -> None:
        if store.context is None:
            return  # Made without the session's cookies: what it was given is not kept.
        cookies = [
            cookie
            for header in answer.headers.get_list("set-cookie")
            if (cookie := _set_cookie(header, url)) is not None
        ]
        if cookies:
            self.forget(store.context)
            await store.send("Storage.setCookies", cookies=cookies)
            self.forget(store.context)


def _size(answer) -> int:
    """The bytes an answer brought, compressed, as they came: its headers and body."""
    return answer.header_size + answer.download_size


def _translated(exc: Exception, url: str, proxy, times=None) -> Exception:
    """A curl error as the error a browser load would raise; never with a password."""
    from curl_cffi.requests import exceptions as curl_errors

    text = str(exc)
    if proxy is not None and proxy.password:
        text = text.replace(proxy.password, "***")
    code = getattr(exc, "code", None)
    code = int(code) if isinstance(code, int) else None
    if isinstance(times, tuple) and re.search(r"(Connection|Resolving) timed out", text):
        return ProxyError(
            f"The proxy {proxy.label} gave no connection to {url} within {times[0]:g} s"
        )
    if isinstance(exc, curl_errors.Timeout) or code == 28:
        return RequestTimeout(f"No answer from {url}: {text}")
    if proxy is not None and (
        isinstance(exc, curl_errors.ProxyError)
        or code in (5, 7, 97)
        or (code == 56 and ("CONNECT" in text or "proxy" in text.lower()))
    ):
        return ProxyError(f"The proxy {proxy.label} failed for {url}: {text}")
    if isinstance(exc, curl_errors.DNSError) or code == 6:
        return NavigationError(f"net::ERR_NAME_NOT_RESOLVED for {url}")
    if isinstance(exc, curl_errors.CertificateVerifyError) or code == 60:
        return NavigationError(f"net::ERR_CERT_AUTHORITY_INVALID for {url}: {text}")
    if isinstance(exc, curl_errors.SSLError) or code == 35:
        return NavigationError(f"net::ERR_SSL_PROTOCOL_ERROR for {url}: {text}")
    if code == 7:
        return NavigationError(f"net::ERR_CONNECTION_REFUSED for {url}: {text}")
    if code in (52, 56):
        return NavigationError(f"net::ERR_CONNECTION_RESET for {url}: {text}")
    return NavigationError(f"net::ERR_FAILED for {url}: {text}")
