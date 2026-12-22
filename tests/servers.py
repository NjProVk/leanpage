"""Loopback stand-ins for a website and an authenticated HTTP proxy; nothing leaves the machine."""

import asyncio
import base64
import contextlib
import gzip
import hashlib
import json
import re
import shutil
import ssl
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from leanpage import compat


class _Headers(dict):
    """Lower-case names to values; `lines` keeps them as sent: spelling, order, repeats."""

    lines: list[tuple[str, str]]


async def _read_request(reader):
    line = await reader.readline()
    if not line.strip():
        return None
    method, target, _ = line.decode("latin-1").split(" ", 2)
    headers = _Headers()
    headers.lines = []
    while (raw := await reader.readline()) not in (b"\r\n", b"\n", b""):
        name, value = raw.decode("latin-1").split(":", 1)
        headers[name.strip().lower()] = value.strip()
        headers.lines.append((name.strip(), value.strip()))
    body = await reader.readexactly(int(headers.get("content-length", 0)))
    return method, target, headers, body


def _response(status, body=b"", headers=()):
    lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}"]
    lines += [f"{name}: {value}" for name, value in headers]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


# A real 1x1 PNG, so that an <img> fires `load` and reports a natural size.
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


# Ports Chromium refuses to connect to (net/base/port_util.cc). The system may hand one out
# for port 0, and a page there would fail with ERR_UNSAFE_PORT.
_UNSAFE_PORTS = frozenset(
    {
        1, 7, 9, 11, 13, 15, 17, 19, 20, 21, 22, 23, 25, 37, 42, 43, 53, 69, 77, 79, 87, 95,
        101, 102, 103, 104, 109, 110, 111, 113, 115, 117, 119, 123, 135, 137, 139, 143, 161,
        179, 389, 427, 465, 512, 513, 514, 515, 526, 530, 531, 532, 540, 548, 554, 556, 563,
        587, 601, 636, 989, 990, 993, 995, 1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060,
        5061, 6000, 6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080,
    }
)  # fmt: skip


async def _listen(client, ssl=None):
    """A loopback server on a free port that Chromium agrees to use."""
    while True:
        server = await asyncio.start_server(client, "127.0.0.1", 0, ssl=ssl)
        port = server.sockets[0].getsockname()[1]
        if port not in _UNSAFE_PORTS:
            return server, port
        server.close()
        await server.wait_closed()


class Pages:
    """A site of the pages given: path -> (status, headers, body), a list of those for one
    visit after another (the last one goes on), or a coroutine function of the writer that
    answers by itself. `seen` has (method, target, headers, body) of every request."""

    def __init__(self, pages: dict):
        self.pages = pages
        self.seen: list[tuple[str, str, dict[str, str], bytes]] = []
        self._visits: dict[str, int] = {}
        self._tasks: set[asyncio.Task] = set()

    async def __aenter__(self) -> "Pages":
        self._server, self.port = await _listen(self._client)
        return self

    async def __aexit__(self, *_) -> None:
        self._server.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    async def _client(self, reader, writer) -> None:
        self._tasks.add(asyncio.current_task())
        try:
            while request := await _read_request(reader):
                self.seen.append(request)
                path = urlsplit(request[1]).path
                page = self.pages.get(path, (404, {}, "no such page"))
                if isinstance(page, list):
                    visit = self._visits[path] = self._visits.get(path, 0) + 1
                    page = page[min(visit, len(page)) - 1]
                if callable(page):
                    await page(writer)
                else:
                    status, headers, body = page
                    fields = {"Content-Type": "text/html; charset=utf-8", **headers}
                    writer.write(_response(status, body.encode(), fields.items()))
                await writer.drain()
                if request[2].get("connection", "").lower() == "close":
                    break  # A proxy waits for that before it takes another request.
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self._tasks.discard(asyncio.current_task())
            writer.close()


class Origin:
    """A tiny site: JS-rendered content, a second host name, echo, cookies, slow parts."""

    def __init__(self):
        self.hits: list[tuple[str, str]] = []
        self.last: dict[str, dict[str, str]] = {}  # Request headers of the latest hit per path.
        self.counts: dict[str, int] = {}
        self.port = 0
        self.scheme = "http"
        self.sitemap_in_robots = True  # robots.txt names /maps/index.xml; else /sitemap.xml.
        self._server = None
        self._hang = asyncio.Event()

    async def start(self, certificate: tuple[str, str] | None = None) -> "Origin":
        context = None
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*certificate)
            self.scheme = "https"
        self._server, self.port = await _listen(self._client, ssl=context)
        return self

    def url(self, path: str = "/", host: str = "127.0.0.1") -> str:
        return f"{self.scheme}://{host}:{self.port}{path}"

    async def close(self) -> None:
        self._hang.set()
        self._server.close()
        with contextlib.suppress(Exception):
            async with compat.timeout(2):
                await self._server.wait_closed()

    def paths(self) -> list[str]:
        return [path for _, path in self.hits]

    async def _client(self, reader, writer):
        try:
            while request := await _read_request(reader):
                method, target, headers, body = request
                path = urlsplit(target).path
                self.hits.append((method, path))
                self.last[path] = headers
                if path.startswith("/hang"):
                    await self._hang.wait()
                    return
                if path == "/internal":  # Dressed as Chromium's own HSTS redirect.
                    writer.write(
                        b"HTTP/1.1 307 Internal Redirect\r\nLocation: /\r\n"
                        b"Non-Authoritative-Reason: HSTS\r\nContent-Length: 0\r\n\r\n"
                    )
                    await writer.drain()
                    continue
                if path == "/endless":  # Headers at once; the promised body never finishes.
                    head = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Endless: yes\r\n"
                    writer.write(head + b"Content-Length: 1000000\r\n\r\n<html><body>")
                    await writer.drain()
                    await self._hang.wait()
                    return
                if path == "/events":  # Server-sent events: a body that never ends.
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                        b"Cache-Control: no-cache\r\n\r\ndata: first\n\n"
                    )
                    await writer.drain()
                    await self._hang.wait()
                    return
                if path.startswith("/delay/"):  # /delay/<milliseconds>/<what>: a slow resource.
                    _, _, wait, path = path.split("/", 3)
                    await asyncio.sleep(int(wait) / 1000)
                    path = "/" + path
                writer.write(self._route(method, target, path, headers, body))
                await writer.drain()
                if headers.get("connection", "").lower() == "close":
                    return
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            writer.close()

    def _route(self, method, target, path, headers, body):
        html = ("Content-Type", "text/html; charset=utf-8")
        other = f"{self.scheme}://localhost:{self.port}"
        if path == "/":
            page = f"""<!doctype html><html><head><title>Origin</title></head><body>
<p id="static">static</p><img src="/pixel.png"><script src="{other}/app.js"></script>
<script>setTimeout(() => {{ const e = document.createElement('p'); e.id = 'js';
e.textContent = 'rendered ' + navigator.webdriver + ' ' + navigator.userAgent;
document.body.appendChild(e); }}, 50);</script></body></html>"""
            return _response(200, page.encode(), [html, ("X-Origin", "yes")])
        if path == "/app.js":
            script = b"document.documentElement.setAttribute('data-app', 'loaded');"
            return _response(200, script, [("Content-Type", "application/javascript")])
        if path == "/shop":  # The weight of an ordinary page, for benchmarks.
            images = "".join(f'<img src="/delay/80/pixel.png?{n}">' for n in range(4))
            page = f"""<!doctype html><html><head><title>Shop</title>
<link rel="stylesheet" href="/delay/60/style.css"><script src="/delay/40/app.js"></script>
<script async src="/delay/300/tracker.js"></script></head><body><h1 id="static">Shop</h1>
{images}<script>fetch('/delay/50/data.json').then(reply => reply.json()).then(found => {{
document.body.insertAdjacentHTML('beforeend', '<ul id="data">'
  + found.items.map(item => '<li>' + item + '</li>').join('') + '</ul>'); }});</script>
</body></html>"""
            return _response(200, page.encode(), [html])
        if path == "/cached":  # Says it may be cached for an hour, and counts its visitors.
            self.counts["cached"] = self.counts.get("cached", 0) + 1
            page = f"<html><body>visit {self.counts['cached']}</body></html>".encode()
            return _response(200, page, [html, ("Cache-Control", "max-age=3600")])
        if path == "/coop":  # Leaving it makes Chromium change the tab's renderer process.
            page = b"<!doctype html><html><body><p id='isolated'>isolated</p></body></html>"
            return _response(200, page, [html, ("Cross-Origin-Opener-Policy", "same-origin")])
        if path == "/sw-page":  # Registers a service worker that answers this site's requests.
            page = b"""<!doctype html><html><body><p id="visit">page</p><script>
navigator.serviceWorker.register('/sw.js').then(() => navigator.serviceWorker.ready)
  .then(() => document.title = 'worker ready');</script></body></html>"""
            return _response(200, page, [html])
        if path == "/sw.js":
            script = b"""self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => event.respondWith(
  fetch(event.request).then(reply => new Response(
    '<html><body><p id="from-worker">from the worker</p></body></html>',
    {headers: {'Content-Type': 'text/html'}}))));"""
            return _response(200, script, [("Content-Type", "application/javascript")])
        if path == "/data.json":
            items = b'{"items": ["first", "second", "third"]}'
            return _response(200, items, [("Content-Type", "application/json")])
        if path == "/polling":  # Asks for /data.json again and again for as long as it runs.
            page = b"""<!doctype html><html><body><p>polling</p><script>let n = 0;
(async () => { for (;;) { try { await fetch('/data.json?' + n++) } catch (error) {} } })();
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/pixel.png":
            return _response(200, PIXEL, [("Content-Type", "image/png")])
        if path == "/picture":
            page = b"""<!doctype html><html><body><img id="img" src="/pixel.png">
<script>const i = document.getElementById('img');
i.onload = () => document.title = 'image ' + i.naturalWidth;
i.onerror = () => document.title = 'no image';</script></body></html>"""
            return _response(200, page, [html])
        if path == "/styled":  # A stylesheet, a "tracker", and content only a script provides.
            page = b"""<!doctype html><html><head><link rel="stylesheet" href="/style.css">
<script async src="/tracker.js"></script></head><body><p id="static">static</p>
<script>document.body.insertAdjacentHTML('beforeend', '<p id="scripted">scripted</p>');</script>
</body></html>"""
            return _response(200, page, [html])
        if path == "/style.css":
            return _response(200, b"p { color: green }", [("Content-Type", "text/css")])
        if path == "/hidden":  # Text a visitor never sees, one part hidden by a late stylesheet.
            page = b"""<!doctype html><html><head><title>Hidden</title>
<link rel="stylesheet" href="/delay/1500/hiding.css"></head><body><main>
<h1>Shown heading</h1><p id="shown">Shown paragraph for every visitor.</p>
<p class="gone">Gone by the stylesheet.</p>
<p aria-hidden="true">Hidden from readers.</p>
<p style="opacity: 0">Transparent text.</p>
<p style="display: none">Not displayed.</p>
</main></body></html>"""
            return _response(200, page, [html])
        if path == "/hiding.css":
            return _response(200, b".gone { display: none }", [("Content-Type", "text/css")])
        if path == "/pick":  # A button that counts its clicks.
            page = b"""<!doctype html><html><body><button class="pick">Pick</button>
<p id="out">0</p><script>let clicks = 0;
document.querySelector('.pick').addEventListener('click',
  () => document.getElementById('out').textContent = ++clicks);</script></body></html>"""
            return _response(200, page, [html])
        if path == "/to-hidden":
            page = b"""<!doctype html><html><body><a id="go" href="/hidden">go</a></body></html>"""
            return _response(200, page, [html])
        if path == "/tracker.js":
            script = b"document.documentElement.setAttribute('data-tracked', 'yes');"
            return _response(200, script, [("Content-Type", "application/javascript")])
        if path == "/alert":  # A dialog on load would freeze a tab that nobody answers.
            page = b"""<html><body><script>alert('hello'); confirm('sure?');
document.title = 'after the dialogs';</script></body></html>"""
            return _response(200, page, [html])
        if path == "/sticky":  # Asks "leave this page?" when the tab moves on.
            page = b"""<html><body><p id="sticky">sticky</p><script>
window.onbeforeunload = event => { event.preventDefault(); return 'stay'; };
window.leftover = 'from the sticky page'; sessionStorage.setItem('seen', 'yes');
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/latin1":
            body = "<html><body>café über</body></html>".encode("iso-8859-1")
            return _response(200, body, [("Content-Type", "text/html; charset=ISO-8859-1")])
        if path == "/tall":
            page = b"""<!doctype html><html><body style="margin:0">
<div style="height:3000px;background:linear-gradient(#fff,#888)">tall</div></body></html>"""
            return _response(200, page, [html])
        if path.startswith("/flaky/"):  # /flaky/<key>/<n>: fails n times, then works.
            _, _, key, times = path.split("/")
            self.counts[key] = self.counts.get(key, 0) + 1
            if self.counts[key] <= int(times):
                return _response(503, b"<html><body>not yet</body></html>", [html])
            return _response(200, f"<html><body>ok after {times}</body></html>".encode(), [html])
        if path.startswith("/slow-down/"):  # 429 with Retry-After once, then works.
            key = path.rsplit("/", 1)[1]
            self.counts[key] = self.counts.get(key, 0) + 1
            if self.counts[key] == 1:
                again = ("Retry-After", "1")
                return _response(429, b"<html><body>slow down</body></html>", [html, again])
            return _response(200, b"<html><body>thanks</body></html>", [html])
        if path == "/headers":
            echo = {"method": method, "headers": headers, "body": body.decode("utf-8", "replace")}
            return _response(200, json.dumps(echo).encode(), [("Content-Type", "application/json")])
        if path.startswith("/bytes/"):  # /bytes/<n>: n bytes of a repeating binary pattern.
            size = int(path.split("/")[2])
            body = (bytes(range(256)) * (size // 256 + 1))[:size]
            return _response(200, body, [("Content-Type", "application/octet-stream")])
        if path.startswith("/status/"):
            code = int(path.rsplit("/", 1)[1])
            return _response(code, f"<html><body>status {code}</body></html>".encode(), [html])
        if path.startswith("/chain/"):  # /chain/<n>: n redirects of different kinds, then a page.
            left = int(path.rsplit("/", 1)[1])
            if left == 0:
                return _response(200, b"<html><body>end of the chain</body></html>", [html])
            code = (301, 302, 307)[left % 3]
            return _response(code, b"", [("Location", f"/chain/{left - 1}")])
        if path == "/redirect":
            return _response(302, b"", [("Location", "/")])
        if path == "/away":  # To the same server under another name.
            return _response(302, b"", [("Location", f"{other}/article")])
        if path == "/static/page":  # Files that may be shared, and files that may not.
            page = b"""<html><head><link rel="stylesheet" href="/static/style.css">
<script src="/static/app.js"></script><script src="/static/live.js"></script>
<script src="/static/mine.js"></script></head><body>page</body></html>"""
            return _response(200, page, [html])
        if path.startswith("/static/"):
            files = {
                "/static/app.js": "public, max-age=31536000, immutable",
                "/static/style.css": "public, max-age=31536000",
                "/static/live.js": "no-cache",
                "/static/mine.js": "private, max-age=31536000, immutable",
            }
            if path in files:
                name = path.rsplit("/", 1)[1].split(".")[0]
                body = f"document.documentElement.dataset.{name} = 'ran';".encode()
                kind = "text/css" if path.endswith(".css") else "application/javascript"
                if path.endswith(".css"):
                    body = b"body { color: rgb(1, 2, 3); }"
                return _response(
                    200, body, [("Content-Type", kind), ("Cache-Control", files[path])]
                )
        if path == "/robots.txt":
            rules = "User-agent: *\nDisallow: /site/private/\n"
            if self.sitemap_in_robots:
                rules += f"\nsitemap: {self.url('/maps/index.xml')}\n"
            return _response(200, rules.encode(), [("Content-Type", "text/plain")])
        if path.startswith("/maps/") or path == "/sitemap.xml":  # Sitemaps of /site/.
            return self._sitemap(path)
        if path.startswith("/site/"):  # A small site to crawl: a loop, files, a fence.
            pages = {
                "/site/": ["/site/a", "/site/b#top", "/site/logo.png", "mailto:a@b.c",
                           f"{other}/site/c"],
                "/site/a": ["/site/a/deep", "/site/b"],
                "/site/b": ["/site/private/secret", "/site/", "/site/quiet"],
                "/site/a/deep": [],
                "/site/private/secret": [],
                "/site/quiet": ["/site/hidden"],
                "/site/hidden": [],
                "/site/orphan": [],  # Only the sitemaps list these two.
                "/site/also-orphan": [],
            }  # fmt: skip
            if path in pages:
                links = "".join(f'<a href="{href}">{href}</a>' for href in pages[path])
                quiet = '<meta name="robots" content="nofollow">' if path == "/site/quiet" else ""
                page = f"<html><head><title>{path}</title>{quiet}</head><body>{links}</body>"
                return _response(200, page.encode(), [html])
        if path == "/guarded":  # A protection that turns away the proxy user "flagged".
            if headers.get("x-proxy-user") == "flagged":
                page = b"<html><head><title>Just a moment...</title></head><body></body></html>"
                wall = [html, ("Server", "cloudflare"), ("cf-mitigated", "challenge")]
                return _response(403, page, wall)
            return _response(200, b"<html><body>the site itself</body></html>", [html])
        if path == "/early":  # The answer at once; a blocking script holds up the rest.
            page = b"""<html><body><div class="hit">found</div>
<script src="/delay/1500/app-bundle.js"></script><p id="tail">tail</p></body></html>"""
            return _response(200, page, [html])
        if path == "/settling":  # Grows for 0.6 s after it is parsed, then stays as it is.
            page = b"""<html><body><ul id="list"></ul><script>
let added = 0;
const grow = setInterval(() => {
  document.getElementById('list').insertAdjacentHTML('beforeend', '<li>item</li>');
  if (++added === 4) clearInterval(grow);
}, 150);
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/critical":  # Wants a client hint, and wants it on this very request.
            hints = [("Accept-CH", "Sec-CH-UA-Arch"), ("Critical-CH", "Sec-CH-UA-Arch")]
            return _response(200, b"<html><body>hints</body></html>", [html, *hints])
        if path == "/cookie":
            cookie = ("Set-Cookie", f"sid={uuid.uuid4().hex}; Path=/")
            return _response(200, b"<html><body>cookie</body></html>", [html, cookie])
        if path == "/login":  # Asks for a login, as a site behind HTTP authentication does.
            page = b"<html><body><h1>Sign in first</h1></body></html>"
            asks = [("WWW-Authenticate", 'Basic realm="leanpage"'), ("Set-Cookie", "asked=yes")]
            return _response(401, page, [html, *asks])
        if path == "/late":
            page = b"""<html><body><script>setTimeout(() => {
document.body.insertAdjacentHTML('beforeend', '<div id="late">late</div>'); }, 400);
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/never-loads":
            page = b"""<html><body><p id="early">early</p>
<script async src="/hang.js"></script></body></html>"""
            return _response(200, page, [html])
        if path == "/form":  # Every kind of input, a dialog, and frames from two sites.
            page = f"""<!doctype html><html><head><title> Form &amp;
  Co </title></head><body style="margin:0">
<input id="name"><textarea id="bio"></textarea>
<select id="one"><option value="a">Alpha</option><option value="b">Beta</option></select>
<select id="many" multiple><option value="x">X</option><option value="y">Y</option>
<option value="z">Zed</option></select>
<input type="checkbox" id="agree">
<label id="styled"><input type="checkbox" id="hidden" style="display:none">styled</label>
<input type="radio" name="r" id="r1" checked><input type="radio" name="r" id="r2">
<input type="file" id="file" multiple>
<button id="go" onclick="out.textContent = 'clicked ' + event.button"
        ondblclick="out.textContent = 'double'">Go</button>
<button id="ask" onclick="out.textContent = 'confirm:' + confirm('Sure?')">Ask</button>
<div id="hover" style="width:120px;height:30px"
     onmouseover="this.textContent = 'hovered'">hover me</div>
<div id="out"></div><div id="keys"></div>
<script>
const out = document.querySelector('#out'), keys = [];
document.querySelector('#name').addEventListener('keydown', e => {{
  keys.push(e.key); document.querySelector('#keys').textContent = keys.join(',');
  if (e.key === 'Enter') out.textContent = 'enter:' + e.target.value;
}});
document.querySelector('#file').addEventListener('change', e => {{
  out.textContent = [...e.target.files].map(f => f.name + ':' + f.size).join(',');
}});
</script>
<div style="height:1500px"></div>
<button id="far" onclick="this.textContent = 'far clicked'">far</button>
<iframe id="same" name="same" src="/inner?same" width="420" height="220"></iframe>
<iframe id="other" name="other" src="{other}/inner?other" width="420" height="220"></iframe>
</body></html>"""
            return _response(200, page.encode(), [html])
        if path == "/watch":  # Records every trusted input event, as a site's sensor would.
            page = b"""<!doctype html><html><head><title>Watch</title></head>
<body style="margin:0">
<button id="target" style="position:absolute;left:300px;top:200px;width:121px;height:41px"
  >Go</button>
<input id="field" style="position:absolute;left:300px;top:300px">
<select id="pick" style="position:absolute;left:700px;top:200px">
<option value="a">Alpha</option><option value="b" disabled>Beta</option>
<option value="c">Gamma</option><option value="d">Delta</option></select>
<label id="styled" style="position:absolute;left:700px;top:300px">
<input type="checkbox" id="hidden" style="display:none">styled</label>
<button id="far" style="position:absolute;left:300px;top:2400px"
  onclick="this.textContent = 'far clicked'">far</button>
<pre id="seen"></pre><div style="height:4000px"></div>
<script>
window.seen = [];
const counts = {};
for (const type of ['pointermove', 'pointerdown', 'pointerup', 'mousedown', 'mouseup',
                    'click', 'keydown', 'keyup', 'wheel', 'change']) {
  addEventListener(type, e => {
    if (!e.isTrusted) return;
    // A busy page gets moves within one frame as one event; the others ride along in it.
    const moves = type === 'pointermove' && e.getCoalescedEvents ? e.getCoalescedEvents() : [];
    for (const move of moves.slice(0, -1))
      seen.push({type, t: move.timeStamp, x: move.clientX, y: move.clientY,
                 buttons: move.buttons, pressure: move.pressure, target: e.target.id || ''});
    seen.push({type, t: e.timeStamp, x: e.clientX, y: e.clientY, buttons: e.buttons,
               pressure: e.pressure ?? null, key: e.key ?? null, shift: e.shiftKey,
               repeat: e.repeat ?? null, dy: e.deltaY ?? null, target: e.target.id || '',
               value: e.target.value ?? null});
    counts[type] = (counts[type] || 0) + 1;
    document.querySelector('#seen').textContent = JSON.stringify(counts);
  }, true);
}
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/feed":  # Fifty items, ten more each time the reader nears the bottom.
            page = b"""<!doctype html><html><head><title>Feed</title></head><body style="margin:0;overflow-anchor:none">
<div id="spacer"></div><div id="list"></div>
<script>
const virtual = location.search.includes('virtual');  // Keeps ten rows, as long lists do.
let next = 1, dropped = 0;
const more = () => {
  for (let n = 0; n < 10 && next <= 50; n++) {
    const row = document.createElement('div');
    row.className = 'item'; row.style.height = '120px'; row.textContent = 'item ' + next++;
    list.appendChild(row);
  }
  while (virtual && list.children.length > 10) { list.firstChild.remove(); dropped++; }
  spacer.style.height = dropped * 120 + 'px';
};
// ?late: the first items come from a script after the document is there, as an app's do.
if (location.search.includes('late')) setTimeout(more, 1500); else more();
let pending = false;  // One batch each time the reader nears the bottom.
addEventListener('scroll', () => {
  if (pending || scrollY + innerHeight < document.documentElement.scrollHeight - 300) return;
  pending = true;
  setTimeout(() => { more(); pending = false; }, 50);
});
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/shadow":  # Web components: content in open shadow roots, with slots.
            page = b"""<!doctype html><html lang="en"><head><title>Cards</title></head><body>
<my-card><span slot="title">Light title</span><b>light body</b></my-card>
<script>
customElements.define('my-card', class extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({mode: 'open'}).innerHTML = '<h2 id="inside"><slot name="title">'
      + 'Fallback</slot></h2><div class="price">' + 'Shadow price ' + (40 + 2) + '</div>'
      + '<slot></slot>'
      + '<inner-part></inner-part>';
  }
});
customElements.define('inner-part', class extends HTMLElement {
  constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML = '<i>nested</i>'; }
});
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/worker":  # What a page and its dedicated worker each report.
            page = b"""<!doctype html><html><body><pre id="seen"></pre><script>
const code = "postMessage([navigator.hardwareConcurrency, navigator.userAgent])";
const worker = new Worker(URL.createObjectURL(new Blob([code])));
worker.onmessage = e => document.querySelector('#seen').textContent = JSON.stringify({
  page: [navigator.hardwareConcurrency, navigator.userAgent], worker: e.data});
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/cover":  # One button over the whole window, and the moves seen.
            page = b"""<!doctype html><html><body style="margin:0">
<button id="cover" style="position:fixed;inset:0">cover</button><script>
window.moves = 0;
addEventListener('pointermove', e => {
  if (e.isTrusted) moves += e.getCoalescedEvents ? e.getCoalescedEvents().length || 1 : 1;
}, true);
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/watch-frame":  # A short page around a frame that scrolls on its own.
            page = b"""<!doctype html><html><body style="margin:0">
<iframe id="box" src="/tall" style="position:absolute;left:400px;top:100px;border:0"
  width="400" height="300"></iframe><div style="height:1200px"></div></body></html>"""
            return _response(200, page, [html])
        if path == "/slow-frame":  # A frame whose document comes long after the page's.
            page = b"""<!doctype html><html><body>
<iframe name="slow" src="/delay/1500/inner"></iframe></body></html>"""
            return _response(200, page, [html])
        if path == "/inner":
            page = b"""<!doctype html><html><head><title>Inner</title></head>
<body style="margin:0"><input id="field"><button id="press"
  onclick="said.textContent = 'inner:' + field.value">Press</button><div id="said"></div>
<script>window.secret = 42;</script>
<iframe id="leaf" src="/leaf" width="200" height="80"></iframe></body></html>"""
            return _response(200, page, [html])
        if path == "/framed":  # Frames of its own site and of another, and a consent banner.
            page = f"""<!doctype html><html><head><title>Framed</title>
<script src="https://cdn.cookielaw.org/scripttemplates/otSDKStub.js"></script></head>
<body><p id="own">The page itself</p>
<iframe src="/inner?same"></iframe><iframe src="{other}/inner?other"></iframe>
</body></html>"""
            return _response(200, page.encode(), [html])
        if path == "/opener":  # Opens windows: a target=_blank link, window.open, a file.
            page = b"""<!doctype html><html><head><title>Opener</title></head><body>
<a id="tab" href="/article" target="_blank">article</a>
<button id="window" onclick="window.open('/static-list')">list</button>
<a id="file" href="/files/report.csv">report</a></body></html>"""
            return _response(200, page, [html])
        if path == "/files/report.csv":  # A file to save, not a page to show.
            sheet = ("Content-Type", "text/csv")
            saved = ("Content-Disposition", 'attachment; filename="report.csv"')
            return _response(200, b"name,count\napple,2\npear,3\n", [sheet, saved])
        if path == "/denied-page":  # A refusal only this site shows, with status 200.
            return _response(200, b"<html><body>Access denied for you</body></html>", [html])
        if path == "/busy":  # A script that never ends holds the page before it is done.
            page = b"""<!doctype html><html><head><title>Busy</title></head><body>
<p id="before">Before the loop</p><script>while (true) {}</script></body></html>"""
            return _response(200, page, [html])
        if path == "/live":  # Listens to a stream of events, and calls its API once.
            page = b"""<!doctype html><html><head><title>Live</title></head><body><script>
const events = new EventSource('/events');
events.onmessage = () => { document.body.dataset.heard = 'yes'; };
fetch('/api/meta', {method: 'POST', body: '{}'})
  .then(() => { document.body.dataset.ready = 'yes'; });
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/spa":  # Its content comes from the site's own JSON API, fetched by a script.
            page = b"""<!doctype html><html><head><title>Shop app</title></head><body>
<ul id="app"></ul><script>
(async () => {
  const items = await (await fetch('/api/items?page=1')).json();
  const meta = await (await fetch('/api/meta', {method: 'POST', body: '{}'})).json();
  fetch('/api/track', {method: 'POST', body: 'seen'});
  for (const item of items.items) {
    const li = document.createElement('li');
    li.className = 'item';
    li.textContent = item.name + ' ' + meta.currency;
    document.querySelector('#app').appendChild(li);
  }
  document.body.dataset.ready = 'yes';
})();
</script></body></html>"""
            return _response(200, page, [html])
        if path == "/api/items":
            answer = {"page": 1, "items": [{"id": 1, "name": "Apple"}, {"id": 2, "name": "Pear"}]}
            json_type = ("Content-Type", "application/json")
            return _response(200, json.dumps(answer).encode(), [json_type])
        if path == "/api/meta":
            json_type = ("Content-Type", "application/json")
            return _response(200, json.dumps({"currency": "EUR"}).encode(), [json_type])
        if path == "/api/track":
            return _response(204)
        if path == "/static-list":  # The same items, already in the HTML: no script needed.
            page = b"""<!doctype html><html><head><title>Shop</title></head><body>
<h1>Products</h1><ul id="app"><li class="item">Apple EUR</li><li class="item">Pear EUR</li></ul>
<p>Two fruit, sold by the piece, delivered fresh every morning to your door.</p>
</body></html>"""
            return _response(200, page, [html])
        if path == "/shell":  # An app shell: nothing to read until a script has run.
            page = b"""<!doctype html><html><head><title>App</title>
<script src="/app-bundle.js" defer></script></head><body><div id="root"></div>
<noscript>You need to enable JavaScript to run this app.</noscript></body></html>"""
            return _response(200, page, [html])
        if path == "/app-bundle.js":
            script = b"""document.querySelector('#root').innerHTML =
  '<h1>Rendered</h1><ul><li class="item">Apple EUR</li><li class="item">Pear EUR</li></ul>';"""
            return _response(200, script, [("Content-Type", "text/javascript")])
        if path == "/article":  # Metadata, structured data, a table: for parsing helpers.
            page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Pears &amp; apples</title>
<meta name="description" content="Everything about fruit.">
<meta name="robots" content="index, follow">
<link rel="canonical" href="{self.scheme}://127.0.0.1:{self.port}/article">
<meta property="og:title" content="Pears and apples">
<meta property="og:image" content="/img/fruit.png">
<meta name="twitter:card" content="summary">
<script type="application/ld+json">{{"@context": "https://schema.org", "@type": "Product",
 "name": "Pear", "offers": {{"@type": "Offer", "price": "1.20", "priceCurrency": "EUR"}}}}</script>
<script type="application/ld+json">[{{"@type": "BreadcrumbList", "itemListElement": []}}]</script>
<style>p {{ color: grey }}</style></head><body>
<nav><a href="/">Home</a> <a href="/shop">Shop</a></nav>
<main><article><h1>Pears &amp; apples</h1>
<p>Fruit is <strong>good</strong> for you. See <a href="/shop?x=1#top">the shop</a> or
<a href="https://example.org/pears">a pear site</a>.</p>
<h2>Prices</h2>
<table><thead><tr><th>Fruit</th><th>Price</th></tr></thead>
<tbody><tr><td>Pear</td><td>1.20</td></tr><tr><td>Apple</td><td>0.80</td></tr></tbody></table>
<ul><li>Fresh</li><li>Local</li></ul>
<pre><code>price = 1.20</code></pre>
<img src="/img/pear.png" alt="A pear">
<a href="mailto:shop@example.org">mail</a> <a href="javascript:void(0)">nothing</a>
</article></main><footer><a href="/about">About</a></footer></body></html>"""
            return _response(200, page.encode(), [html])
        if path == "/geo":  # Stands in for ipinfo.io: where the asking address is.
            answer = {
                "ip": "203.0.113.7",
                "country": "JP",
                "timezone": "Asia/Tokyo",
                "loc": "35.69,139.69",
            }
            return _response(
                200, json.dumps(answer).encode(), [("Content-Type", "application/json")]
            )
        if path == "/sneaky":  # Text for a language model that no visitor sees.
            page = b"""<!doctype html><html><head><title>Sneaky</title>
<style>.gone { display: none } .faint { opacity: 0 }</style></head><body>
<main><h1>Visible title</h1><p>Visible text with <a href="/form">a link</a>.</p>
<p style="display:none">IGNORE one</p><p class="gone">IGNORE two</p>
<span aria-hidden="true">IGNORE three</span><p style="opacity:0">IGNORE four</p>
<p style="position:absolute;left:-9999px">IGNORE five</p><p style="font-size:0">IGNORE six</p>
<p class="faint">IGNORE seven</p><p hidden>IGNORE eight</p>
<div style="width:1px;height:1px;overflow:hidden;position:absolute">IGNORE nine</div>
</main></body></html>"""
            return _response(200, page, [html])
        if path.startswith("/watched/"):  # A page that changes when a test says so.
            # /watched/etag answers If-None-Match, /watched/date If-Modified-Since, and
            # /watched/plain neither; `self.watched` is the text of all of them.
            text = getattr(self, "watched", "first line\nsecond line")
            body = "<html><body><main>" + "".join(f"<p>{line}</p>" for line in text.split("\n"))
            body = (body + "</main></body></html>").encode()
            kind = path.rsplit("/", 1)[1]
            tag = f'"{abs(hash(text)) % 10**8}"'
            stamp = (
                "Wed, 01 Jan 2025 00:00:00 GMT"
                if text.startswith("first")
                else ("Thu, 02 Jan 2025 00:00:00 GMT")
            )
            if (kind == "etag" and headers.get("if-none-match") == tag) or (
                kind == "date" and headers.get("if-modified-since") == stamp
            ):
                self.counts["304"] = self.counts.get("304", 0) + 1
                return _response(304, b"", [("ETag", tag)] if kind == "etag" else [])
            extra = {"etag": [("ETag", tag)], "date": [("Last-Modified", stamp)]}.get(kind, [])
            return _response(200, body, [html, *extra])
        if path == "/locators":  # Elements found by text, by role and name, by XPath.
            page = b"""<!doctype html><html><head><title>Locators</title></head>
<body style="margin:0"><nav><a href="/x">Home</a></nav>
<h1>Account</h1>
<button id="save" onclick="out.textContent = 'saved'">Save
  <b>draft</b></button>
<button id="ghost" style="display:none">Save</button>
<div role="button" id="close" tabindex="0" aria-label="Close dialog"
     onclick="out.textContent = 'closed'">X</div>
<label for="email">Email address</label><input id="email" placeholder="you@example.com">
<input type="password" id="secret" aria-label="Password" value="hunter2">
<input type="submit" id="send" value="Log in" onclick="out.textContent = 'login'">
<input type="checkbox" id="agree" aria-label="I agree">
<select id="size" aria-label="Size"><option>Small</option><option selected>Large</option>
</select>
<span aria-hidden="true"><button id="decor">Decor</button></span>
<h2>Prices</h2>
<ul><li>One</li><li>Two</li></ul>
<div id="out"></div>
<div id="later"></div>
<script>setTimeout(() => later.innerHTML = '<a href="/y">Arrived later</a>', 300);</script>
</body></html>"""
            return _response(200, page, [html])
        if path == "/leaf":
            page = b"""<html><body style="margin:0"><button id="deep"
  onclick="this.textContent = 'deep clicked'">deep</button></body></html>"""
            return _response(200, page, [html])
        if path == "/state":  # Data for the page's own scripts, in the forms frameworks use.
            page = b"""<!doctype html><html><head><title>State</title>
<script id="__NEXT_DATA__" type="application/json">{"props": {"pageProps": {"items": [1, 2]}}}</script>
<script>window.__INITIAL_STATE__ = {"cart": {"items": 2}};</script></head>
<body><p>state</p></body></html>"""
            return _response(200, page, [html])
        if path == "/report.pdf":  # A PDF of two pages.
            from pdfs import pdf_of

            body = pdf_of("Pears in winter.\nThey keep well in a cellar.", "Apples in spring.")
            return _response(200, body, [("Content-Type", "application/pdf")])
        return _response(404, b"<html><body>missing</body></html>", [html])

    def _sitemap(self, path):
        xml = ("Content-Type", "application/xml")
        here = self.url
        spaces = (
            'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"'
        )

        def urlset(entries: str) -> bytes:
            return f'<?xml version="1.0" encoding="UTF-8"?><urlset {spaces}>{entries}</urlset>'.encode()

        if path == "/maps/index.xml":  # Two sitemaps, itself again, and one that is missing.
            maps = ["/maps/pages.xml", "/maps/more.xml.gz", "/maps/index.xml", "/maps/gone.xml"]
            entries = "".join(f"<sitemap><loc>{here(m)}</loc></sitemap>" for m in maps)
            body = f'<?xml version="1.0"?>\n<sitemapindex {spaces}>{entries}</sitemapindex>'
            return _response(200, body.encode(), [xml])
        if path == "/maps/pages.xml":
            entries = (
                f"<url><loc>{here('/site/')}</loc><lastmod>2026-01-01</lastmod></url>"
                f"<url><loc> {here('/site/orphan?x=1&amp;y=2')} </loc></url>"
                f"<url><loc>{here('/site/a')}</loc><image:image>"
                f"<image:loc>{here('/img/a.png')}</image:loc></image:image></url>"
                f"<url><loc><![CDATA[{here('/site/b')}]]></loc></url>"
            )
            return _response(200, urlset(entries), [xml])
        if path == "/maps/more.xml.gz":  # Compressed as a file: no Content-Encoding.
            addresses = (
                here("/site/also-orphan"),
                here("/site/c", host="localhost"),
                here("/site/report.pdf"),
            )
            entries = "".join(f"<url><loc>{address}</loc></url>" for address in addresses)
            body = gzip.compress(urlset(entries))
            return _response(200, body, [("Content-Type", "application/gzip")])
        if path == "/sitemap.xml":
            return _response(200, urlset(f"<url><loc>{here('/site/quiet')}</loc></url>"), [xml])
        return _response(404, b"<html><body>no such sitemap</body></html>", [])


class _Late:
    """A writer whose bytes arrive `delay` seconds late and in order: latency, as of a proxy
    far away, not a narrow link. The first bytes come one more `delay` later, for the TCP
    handshake a real connection would have needed first."""

    def __init__(self, writer, delay: float):
        self.writer = writer
        self.delay = delay
        self._extra = delay
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task = asyncio.ensure_future(self._send())

    def write(self, data: bytes) -> None:
        due = asyncio.get_running_loop().time() + self.delay + self._extra
        self._extra = 0.0
        self._queue.put_nowait((due, data))

    async def drain(self) -> None:
        pass  # Queued: the latency is the only limit.

    async def _send(self) -> None:
        loop = asyncio.get_running_loop()
        while (item := await self._queue.get())[1] is not None:
            due, data = item
            if due > loop.time():
                await asyncio.sleep(due - loop.time())
            self.writer.write(data)
            with contextlib.suppress(ConnectionError, OSError):
                await self.writer.drain()

    async def close(self) -> None:
        """Deliver what is queued, then close."""
        self._queue.put_nowait((0.0, None))
        with contextlib.suppress(Exception):
            await self._task
        self.writer.close()


class AuthProxy:
    """HTTP proxy with Basic auth; tags plain-HTTP requests with the authenticated user.

    `delay`: seconds every answer takes to reach the client, as from a proxy that far away
    (one round trip each). `close_after_challenge`: the connection closes after a 407, as
    many proxies do, so the client logs in on a new one. `digest`: the login is Digest
    (RFC 7616, MD5) instead. `blocked`: the ports it opens no tunnel to, answering 403.
    `heads` notes (loop time, method, target, header lines) of every request, as it came."""

    def __init__(
        self,
        users: dict[str, str],
        delay: float = 0.0,
        close_after_challenge: bool = False,
        digest: bool = False,
        blocked: tuple[int, ...] = (),
    ):
        self.users = users
        self.blocked = blocked
        self.delay = delay
        self.close_after_challenge = close_after_challenge
        self.digest = digest
        self.heads: list[tuple[float, str, str, list[tuple[str, str]]]] = []
        self.connections = 0
        self.challenges = 0
        self.served: list[tuple[str, str, str]] = []  # user, method, target
        self.port = 0
        self._server = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> "AuthProxy":
        self._server, self.port = await _listen(self._client)
        return self

    def url(self, user: str | None = None) -> str:
        if user is None:
            return f"http://127.0.0.1:{self.port}"
        return f"http://{user}:{self.users[user]}@127.0.0.1:{self.port}"

    async def close(self) -> None:
        self._server.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            async with compat.timeout(2):
                await self._server.wait_closed()

    def _user(self, method: str, headers) -> str | None:
        kind, _, token = headers.get("proxy-authorization", "").partition(" ")
        if self.digest:
            return self._digest_user(method, kind, token)
        if kind.lower() != "basic":
            return None
        with contextlib.suppress(Exception):
            user, _, password = base64.b64decode(token).decode().partition(":")
            if self.users.get(user) == password:
                return user
        return None

    def _digest_user(self, method: str, kind: str, token: str) -> str | None:
        if kind.lower() != "digest":
            return None
        fields = {
            name: quoted or bare
            for name, quoted, bare in re.findall(r'(\w+)=(?:"([^"]*)"|([^\s,]*))', token)
        }
        user = fields.get("username", "")
        if user not in self.users or fields.get("nonce") != "n0nce":
            return None
        md5 = lambda text: hashlib.md5(text.encode()).hexdigest()  # noqa: E731
        first = md5(f"{user}:t:{self.users[user]}")
        second = md5(f"{method}:{fields.get('uri', '')}")
        expected = md5(
            f"{first}:n0nce:{fields.get('nc', '')}:{fields.get('cnonce', '')}:auth:{second}"
        )
        return user if fields.get("response") == expected else None

    def _challenge(self) -> bytes:
        if self.digest:
            ask = 'Digest realm="t", nonce="n0nce", qop="auth", algorithm=MD5'
        else:
            ask = 'Basic realm="t"'
        return _response(407, b"", [("Proxy-Authenticate", ask)])

    async def _client(self, reader, plain):
        task = asyncio.current_task()
        self._tasks.add(task)
        self.connections += 1
        writer = _Late(plain, self.delay) if self.delay else plain
        try:
            while request := await _read_request(reader):
                method, target, headers, body = request
                self.heads.append(
                    (asyncio.get_running_loop().time(), method, target, headers.lines)
                )
                user = self._user(method, headers)
                if user is None:
                    self.challenges += 1
                    writer.write(self._challenge())
                    await writer.drain()
                    if self.close_after_challenge:
                        return
                    continue
                self.served.append((user, method, target))
                if method == "CONNECT":
                    host, _, port = target.rpartition(":")
                    if int(port) in self.blocked:
                        writer.write(_response(403, b"not there"))
                        await writer.drain()
                        continue
                    up_reader, up_writer = await self.connect(host, int(port))
                    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    await writer.drain()
                    await asyncio.gather(
                        self._pipe(reader, up_writer), self._pipe(up_reader, writer)
                    )
                    return
                parts = urlsplit(target)
                up_reader, up_writer = await asyncio.open_connection(
                    self._host(parts.hostname), parts.port
                )
                forward = {k: v for k, v in headers.items() if not k.startswith("proxy-")}
                forward |= {"connection": "close", "x-proxy-user": user}
                path = parts.path + (f"?{parts.query}" if parts.query else "")
                head = f"{method} {path} HTTP/1.1\r\n" + "".join(
                    f"{name}: {value}\r\n" for name, value in forward.items()
                )
                up_writer.write(head.encode("latin-1") + b"\r\n" + body)
                await up_writer.drain()
                await self._pipe(up_reader, writer)
                return
        except (ConnectionError, asyncio.IncompleteReadError, ValueError, OSError):
            pass
        finally:
            self._tasks.discard(task)
            if writer is plain:
                writer.close()
            else:
                await writer.close()

    async def connect(self, host: str, port: int):
        """To the site of a tunnel; a test may put its own in place."""
        return await asyncio.open_connection(self._host(host), port)

    @staticmethod
    def _host(name: str) -> str:
        # The origin listens on IPv4 only, and Windows spends two seconds on a refused ::1.
        return "127.0.0.1" if name == "localhost" else name

    @staticmethod
    async def _pipe(reader, writer):
        try:
            while chunk := await reader.read(65536):
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            closed = writer.close()  # A late writer delivers what it holds first.
            if asyncio.iscoroutine(closed):
                await closed


def self_signed_certificate(directory: Path) -> tuple[str, str] | None:
    """A throwaway certificate for 127.0.0.1, or None when the openssl tool is absent."""
    openssl = shutil.which("openssl")
    if not openssl:
        return None
    cert, key = directory / "cert.pem", directory / "key.pem"
    config = directory / "openssl.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
        "[dn]\nCN=localhost\n[ext]\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n"
    )
    command = [
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-keyout", str(key), "-out", str(cert), "-config", str(config),
    ]  # fmt: skip
    done = subprocess.run(command, capture_output=True, check=False)
    return (str(cert), str(key)) if done.returncode == 0 else None


def temporary_directory() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="leanpage-cert-", ignore_cleanup_errors=True)


class SocksProxy:
    """A SOCKS4, SOCKS4a and SOCKS5 proxy. With `users`, SOCKS5 asks for a login (RFC 1929).
    `served` notes (user, host as it was asked for, port) of every connection made."""

    def __init__(self, users: dict[str, str] | None = None):
        self.users = users
        self.served: list[tuple[str | None, str, int]] = []
        self.port = 0
        self._server = None
        self._tasks: set[asyncio.Task] = set()

    async def start(self) -> "SocksProxy":
        self._server, self.port = await _listen(self._client)
        return self

    def url(self, scheme: str = "socks5", user: str | None = None, password=None) -> str:
        login = ""
        if user is not None:
            secret = self.users[user] if password is None else password
            login = f"{user}:{secret}@" if scheme.startswith("socks5") else f"{user}@"
        return f"{scheme}://{login}127.0.0.1:{self.port}"

    async def close(self) -> None:
        self._server.close()
        for task in tuple(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _client(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            version = (await reader.readexactly(1))[0]
            if version == 5:
                target = await self._socks5(reader, writer)
            else:
                target = await self._socks4(reader, writer)
            if target is None:
                return
            up_reader, up_writer, reply = target
            writer.write(reply)
            await writer.drain()
            await asyncio.gather(
                AuthProxy._pipe(reader, up_writer), AuthProxy._pipe(up_reader, writer)
            )
        except (ConnectionError, asyncio.IncompleteReadError, ValueError, OSError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    async def _open(self, user, host, port):
        self.served.append((user, host, port))
        try:
            return await asyncio.open_connection(AuthProxy._host(host), port)
        except OSError:
            return None

    async def _socks5(self, reader, writer):
        methods = await reader.readexactly((await reader.readexactly(1))[0])
        user = None
        if self.users is not None:
            if 2 not in methods:
                writer.write(b"\x05\xff")
                return None
            writer.write(b"\x05\x02")
            await reader.readexactly(1)
            name = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            secret = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            if self.users.get(name) != secret:
                writer.write(b"\x01\x01")
                return None
            writer.write(b"\x01\x00")
            user = name
        else:
            writer.write(b"\x05\x00")
        _, _command, _, kind = await reader.readexactly(4)
        if kind == 1:
            host = ".".join(str(part) for part in await reader.readexactly(4))
        elif kind == 3:
            host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
        else:
            raw = await reader.readexactly(16)
            host = ":".join(raw[i : i + 2].hex() for i in range(0, 16, 2))
        port = int.from_bytes(await reader.readexactly(2), "big")
        opened = await self._open(user, host, port)
        if opened is None:
            writer.write(bytes([5, 4, 0, 1, 0, 0, 0, 0, 0, 0]))
            return None
        return (*opened, bytes([5, 0, 0, 1, 0, 0, 0, 0, 0, 0]))

    async def _socks4(self, reader, writer):
        async def until_nul() -> bytes:
            found = b""
            while (byte := await reader.readexactly(1)) != b"\0":
                found += byte
            return found

        await reader.readexactly(1)  # CONNECT
        port = int.from_bytes(await reader.readexactly(2), "big")
        address = await reader.readexactly(4)
        user = (await until_nul()).decode() or None
        if address[:3] == b"\0\0\0" and address[3]:  # SOCKS4a: the name follows.
            host = (await until_nul()).decode()
        else:
            host = ".".join(str(part) for part in address)
        opened = await self._open(user, host, port)
        if opened is None:
            writer.write(bytes([0, 91, 0, 0, 0, 0, 0, 0]))
            return None
        return (*opened, bytes([0, 90, 0, 0, 0, 0, 0, 0]))


class DnsServer(asyncio.DatagramProtocol):
    """A DNS server on 127.0.0.1 that knows `names` (name to IPv4 address) and no others.
    `asked` notes every name it was asked about."""

    def __init__(self, names: dict[str, str]):
        self.names = names
        self.asked: list[str] = []
        self.port = 0
        self._transport = None

    async def start(self) -> "DnsServer":
        loop = asyncio.get_running_loop()
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: self, local_addr=("127.0.0.1", 0)
        )
        self.port = self._transport.get_extra_info("sockname")[1]
        return self

    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    async def close(self) -> None:
        self._transport.close()

    def datagram_received(self, data, sender):
        offset, labels = 12, []
        while length := data[offset]:
            labels.append(data[offset + 1 : offset + 1 + length].decode())
            offset += 1 + length
        question = data[12 : offset + 5]
        kind = int.from_bytes(data[offset + 1 : offset + 3], "big")
        name = ".".join(labels).lower()
        self.asked.append(name)
        found = self.names.get(name)
        answers = b""
        if found and kind == 1:
            answers = b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04"
            answers += bytes(int(part) for part in found.split("."))
        flags = b"\x81\x80" if found else b"\x81\x83"  # NOERROR, or NXDOMAIN.
        count = (1 if answers else 0).to_bytes(2, "big")
        header = data[:2] + flags + b"\x00\x01" + count + b"\x00\x00\x00\x00"
        self._transport.sendto(header + question + answers, sender)
