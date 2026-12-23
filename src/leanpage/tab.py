"""A browser tab that serves one page load at a time, and is then reused for the next."""

import asyncio
import base64
import contextlib
import functools
import json
import os
import random
import re
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from . import compat, human
from .engine import create, spawn
from .errors import (
    BrowserClosedError,
    JavaScriptError,
    LeanpageError,
    NavigationError,
    ProtocolError,
    ProxyError,
)
from .mobile import PHONE_SCALE, PHONE_SIZE, as_phone
from .network import NOT_REPLAYED, HarRecorder, as_sent, asks_for_login, paused_body, vanished
from .persona import Persona
from .persona import apply as apply_persona
from .picture import capture, print_pdf
from .proxy import Proxy
from .staticcache import KINDS as CACHED
from .staticcache import LARGEST_KEPT, keepable
from .visible import SCRIPT as VISIBLE
from .waits import SETTLE, settled

LIFECYCLE = {
    "commit": None,
    "domcontentloaded": "DOMContentLoaded",
    "load": "load",
    "networkidle": "networkIdle",
    "settled": "DOMContentLoaded",  # And then a quiet DOM: see waits.SETTLED.
}
BLOCKABLE = frozenset({"Image", "Media", "Font", "Stylesheet", "Script", "Other"})
_REDIRECTS = {301, 302, 303, 307, 308}
# Modes that stop at the response: nothing is rendered, the tab keeps its empty page.
EARLY = frozenset({"status", "raw"})
# Where Chrome writes each header of a navigation it builds before the network stack adds
# Host and Connection in front and Sec-Fetch-*, Referer, Accept-Encoding, Accept-Language
# and Cookie after. Headers of the caller's own come after these.
_NATIVE = {
    name: index
    for index, name in enumerate(
        (
            "cache-control",
            "device-memory",
            "sec-ch-device-memory",
            "dpr",
            "sec-ch-dpr",
            "viewport-width",
            "sec-ch-viewport-width",
            "sec-ch-viewport-height",
            "rtt",
            "downlink",
            "ect",
            "sec-ch-ua",
            "sec-ch-ua-mobile",
            "sec-ch-ua-full-version",
            "sec-ch-ua-arch",
            "sec-ch-ua-platform",
            "sec-ch-ua-platform-version",
            "sec-ch-ua-model",
            "sec-ch-ua-bitness",
            "sec-ch-ua-wow64",
            "sec-ch-ua-full-version-list",
            "sec-ch-ua-form-factors",
            "sec-ch-prefers-color-scheme",
            "sec-ch-prefers-reduced-motion",
            "sec-ch-prefers-reduced-transparency",
            "upgrade-insecure-requests",
            "content-type",
            "user-agent",
            "origin",
            "accept",
        )
    )
}
_LAST = len(_NATIVE)
CAPTURE_LIMIT = 20 * 1024 * 1024  # A recorded response larger than this keeps no body.
# Bodies `capture` leaves unread: streams that never end, whose body would never come, and
# binary kinds whose size is not told. A body comes in one message, and one past the
# connection's limit would close it.
_ENDLESS = ("text/event-stream", "multipart/x-mixed-replace")
_BULKY = ("video/", "audio/", "application/octet-stream", "application/zip", "application/pdf")
SCREEN = (1920, 1080)  # What a session's pages report as the screen, whatever the browser.
_PROXY_FAILURES = ("ERR_PROXY", "ERR_TUNNEL", "ERR_SOCKS", "ERR_NO_SUPPORTED_PROXIES")
# A response arrived, but there is no document to show: 204, a download, an empty error page.
_BODYLESS = {"net::ERR_ABORTED", "net::ERR_HTTP_RESPONSE_CODE_FAILURE"}

# Chromium wraps JSON and plain text in <pre>, and XML in a viewer that keeps the source.
_SNAPSHOT = """(() => {
  // With shadow_dom: open shadow roots in their hosts' place, slots filled as rendered.
  const flat = d => {
    const roots = [];
    const find = root => {
      for (const element of root.querySelectorAll('*'))
        if (element.shadowRoot) { roots.push(element.shadowRoot); find(element.shadowRoot); }
    };
    find(d);
    if (!roots.length || !d.documentElement.getHTML) return d.documentElement.outerHTML;
    const markup = d.documentElement.getHTML({shadowRoots: roots});
    const copy = new DOMParser().parseFromString('<html>' + markup + '</html>', 'text/html');
    for (const attribute of d.documentElement.attributes)
      copy.documentElement.setAttribute(attribute.name, attribute.value);
    const open = root => {
      for (const template of root.querySelectorAll('template[shadowrootmode]')) {
        const host = template.parentNode;
        if (!host) continue;
        open(template.content);
        const light = [...host.childNodes].filter(node => node !== template);
        for (const slot of template.content.querySelectorAll('slot')) {
          const name = slot.getAttribute('name');
          const taken = light.filter(node => name
            ? node.nodeType === 1 && node.getAttribute('slot') === name
            : !(node.nodeType === 1 && node.hasAttribute('slot')));
          slot.replaceWith(...(taken.length ? taken : slot.childNodes));
        }
        host.replaceChildren(...template.content.childNodes);
      }
    };
    open(copy);
    return copy.documentElement.outerHTML;
  };
  const d = document, type = d.contentType || '';
  const read = () => {
    const xml = d.getElementById('webkit-xml-viewer-source-xml');
    if (xml) return xml.innerHTML;
    if (!/html|xml/.test(type))
      return (d.querySelector('pre') || d.body || d.documentElement || {}).textContent || '';
    return (d.doctype ? new XMLSerializer().serializeToString(d.doctype) + '\\n' : '')
      + (d.documentElement ? (SHADOW ? flat(d) : d.documentElement.outerHTML) : '');
  };
  const entry = performance.getEntriesByType('navigation')[0];
  // What came over the network, as the page counts it: the document and every file. A file
  // of another site that does not allow timing (Timing-Allow-Origin) counts 0.
  let bytes = entry ? entry.transferSize : 0;
  for (const file of performance.getEntriesByType('resource')) bytes += file.transferSize;
  const page = {url: location.href, protocol: (entry && entry.nextHopProtocol) || '', bytes};
  const marks = MARKS;
  if (!marks) page.text = read();
  else {
    // Without the HTML: the title, and which of the block marks the start of it holds.
    page.text = '';
    page.title = d.title;
    if (marks.length) {
      const text = read(), start = text.slice(0, 200000).toLowerCase();
      page.found = marks.filter(mark => start.includes(mark));
      page.heading = (start.match(/<title[^>]*>([\\s\\S]*?)<\\/title/i) || [])[1] || '';
      page.size = text.length;
    }
  }
  return page;
})()"""


# Resolves true once SELECTOR matches, false after a second without it; a selector that is
# not CSS rejects with its SyntaxError. A match counts once the document has come to MOMENT
# (_MOMENTS), or stopped loading before it (`halted`): one that has replaced the first may
# still be on its way, its list still empty.
_APPEARS = """new Promise((resolve, reject) => {
  let observer = null, timer = 0;
  const finish = value => {
    if (observer) observer.disconnect();
    clearTimeout(timer);
    resolve(value);
  };
  const come = () => {
    if (!MOMENT || document.readyState === 'complete') return true;
    const entry = performance.getEntriesByType('navigation')[0];
    return !entry || entry[MOMENT] > 0;
  };
  const check = () => {
    try {
      if (!document.querySelector(SELECTOR)) return;
      if (come()) finish(true);
      else setTimeout(check, 20);
    } catch (error) {
      if (observer) observer.disconnect();
      clearTimeout(timer);
      reject(error);
    }
  };
  observer = new MutationObserver(check);
  observer.observe(document, {childList: true, subtree: true, attributes: true});
  timer = setTimeout(() => finish(false), 1000);
  check();
})"""


_MOMENTS = {
    "commit": "",
    "domcontentloaded": "domContentLoadedEventStart",
    "settled": "domContentLoadedEventStart",
    "load": "loadEventStart",
    "networkidle": "loadEventStart",
}


# scroll="end" stops after this many screens however long the page is; on most pages the
# request's timeout comes first, and the page is read a second before it.
_MOST_SCREENS = 250
# At the bottom, scroll="end" waits this long for more before it takes the page as complete.
_BOTTOM_PATIENCE = 2.0
# A page that stopped itself as it was parsed has this long (seconds) to go on to another: one
# that tries an app's link first does, a moment later, should the app not be there.
_ONWARD = 1.2
_MATCHES = "selector => [...document.querySelectorAll(selector)].map(e => e.outerHTML)"

# The page before a request's, in the tab it goes straight on in (`refresh`), stays put: what
# it does as its requests are cut off, such as going to /error, would pass for the request's
# own navigation. This cancels every navigation a page starts, and none of ours.
_STAY = """try {
  navigation.addEventListener('navigate', event => event.preventDefault());
} catch (error) {}"""
# What the next page of a reused tab could read of the one before it. The tab's navigations
# keep its browsing context group, so window.name would last across sites.
_FORGET = "try { sessionStorage.clear() } catch (error) {} window.name = ''"
# That page runs until the next one replaces it. Its timeouts and intervals (numbered
# together, from 1) are cleared, so that it asks for less meanwhile.
_QUIET = "try { for (let id = setTimeout(() => {}); id > 0; id--) clearTimeout(id) } catch (e) {}"
_DEFAULT_PORTS = {"http": 80, "https": 443}
# What a new tab has before `prepare` sends anything: a setting at this value needs no call.
_INITIAL = {"insecure": False, "bare": False, "network": False, "blocked": ()}


class _Over(Exception):
    """The wait for the page is over: the request's answer is one that shows no page."""


def _address(url: str) -> tuple:
    """A URL as Chrome compares two for being the same document, fragment aside."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    try:
        port = parts.port or _DEFAULT_PORTS.get(scheme)
    except ValueError:
        port = None
    return scheme, (parts.hostname or "").lower(), port, parts.path or "/", parts.query


def fold(*sources) -> dict[str, tuple[str, str]]:
    """Merge header mappings case-insensitively; later sources win."""
    merged: dict[str, tuple[str, str]] = {}
    for source in sources:
        for name, value in (source or {}).items():
            merged[name.lower()] = (name, str(value))
    return merged


def _site_of(url: str) -> tuple[str, str]:
    """Scheme and registrable domain: what makes two addresses the same site."""
    from .crawl import _domain

    parts = urlsplit(url)
    return parts.scheme, _domain(parts.hostname or "")


@functools.lru_cache(maxsize=64)
def _url_matcher(patterns: tuple[str, ...]):
    """One regular expression for a set of DevTools URL patterns (`*` and `?` wildcards)."""
    if not patterns:
        return None
    translated = (
        "".join(
            ".*" if char == "*" else "." if char == "?" else re.escape(char) for char in pattern
        )
        for pattern in patterns
    )
    return re.compile("(?:" + "|".join(translated) + ")", re.DOTALL)


@dataclass(frozen=True)
class Plan:
    """Everything one attempt needs. The same plan is reused when a request is retried."""

    method: str
    url: str
    headers: dict  # Folded: lower-case name -> (name as given, value).
    body: bytes | None
    referer: str | None
    verify: bool
    timeout: float
    mode: str  # "full", "fast", "raw" or "status"
    follow_redirects: bool
    cookies: tuple  # Records for Storage.setCookies, set before navigating.
    wait_until: str
    wait_for: str | None
    blocked: frozenset
    block_urls: tuple[str, ...]
    viewport: tuple[int, int] | None
    evaluate: str | None
    screenshot: dict | None  # What picture.shot makes of the option.
    pdf: dict | None  # Page.printToPDF's parameters.
    # What `screen.width`/`height` report. Headless says 800x600, smaller than the window,
    # and only newer Chromium versions take `--screen-info`; this works on all of them.
    screen: tuple[int, int] = SCREEN
    persona: Persona | None = None  # Timezone, language, CPU count, profile script.
    capture: tuple[str, ...] = ()  # URL patterns of the page's own requests to record.
    extract: Any = None  # An extraction spec (see extract.py), checked already.
    fetch_from: str | None = None  # mode="http": sent as a fetch() from this page.
    stop_when: str | None = None  # Read the page once this selector matches; stop the rest.
    static_cache: Any = None  # A StaticCache that serves and keeps scripts, styles, fonts.
    humanize: bool = False  # Look around the page with the mouse and wheel before reading.
    shadow_dom: bool = False  # Open shadow roots go into the HTML, in their hosts' place.
    scroll: Any = None  # "end" or a number of screens to scroll down before reading.
    collect: str | None = None  # Keep what this selector matches at every screen.
    mobile: bool = False  # Chrome on an Android phone: its size, touch and User-Agent.
    geolocation: tuple[float, float] | None = None  # Where the page is told it is.
    # mode="auto": the document the raw read brought, (status, reason, headers, body),
    # handed to Chromium instead of asking the site for it again.
    document: Any = None
    wait_for_response: tuple[str, ...] = ()  # Read once these have been answered.
    har: Any = None  # A path: everything the tab sends and gets, written as HAR.
    frames: Any = True  # False: no frame is loaded; "same-site": only those of the page's site.
    save_to: Any = None  # A Path: raw mode writes the body there instead of keeping it.
    init_scripts: tuple[str, ...] = ()  # Run in every document before the page's own.
    visible: bool = False  # Also read the HTML of what a visitor sees (visible.py).
    html: bool = True  # False: a rendered page is not serialized and sent back.
    marks: tuple[str, ...] = ()  # Without the HTML: block marks the page looks for itself.
    # A document answering with another status is read at its response, as raw mode reads
    # it: nothing rendered, nothing waited for. None: every status is rendered.
    expect_status: frozenset[int] | None = None
    # detect_blocks: a 429 is read the same way. It never turns into the page by itself.
    cut_rate_limited: bool = False
    # Seconds the proxy may say nothing (see relay.py). None: not asked for.
    proxy_timeout: float | None = None


class Tab:
    """One tab of one browser context.

    Starting a tab means starting a renderer process, which is most of what a page load
    costs here. So a tab is not closed after its request: it is emptied and kept for the next
    request of the same context. Settings that a request needs are applied as differences
    from what the tab already has.
    """

    # Whether Chromium blocks URL patterns itself (Network.setBlockedURLs).
    native_blocking = True

    def __init__(self, cdp, context: str, proxy: Proxy | None, owner=None, hidden=False):
        self.cdp = cdp
        self.context = context
        self.proxy = proxy
        # Outside any window, for requests that stop at the response. A window is most of
        # what a new tab costs the browser process; but a page outside one is never drawn:
        # it reports itself hidden, gets no animation frames, and its outer size is 0.
        self.hidden = hidden
        # Its context goes through leanpage's relay, which logs in to the proxy itself.
        self.relayed = False
        self.owner = owner  # The session; a tab is not kept for a session that has closed.
        self.key = (id(owner), proxy)  # Whose requests this tab can serve.
        self.target = ""
        self.session = ""
        self.frame = ""
        self.closed = False
        self.dirty = False  # Left about:blank; must be emptied before it is reused.
        self.leftover = False  # Still runs the page of an earlier request (see `current`).
        self.idle_since = 0.0
        self.emptying: asyncio.TimerHandle | None = None  # Parked with its page: when it goes.
        self.changed = asyncio.Event()
        self._applied: dict = {}  # Settings in force on this target.
        self._script: str | None = None  # The id of the persona's script on this target.
        self._init_ids: list[str] = []  # Of the plan's init_scripts on this target.
        self._removers: list = []
        self.loads = 0  # Requests this tab has served: more than one, it was reused.
        self.workers_dressed = False  # Its workers get the session's profile.
        self.har: HarRecorder | None = None  # Recording this request, with plan.har.
        # Its first request, in a context nothing has loaded in yet: no service worker can
        # answer, so the Network domain stays off (see `prepare`). The session sets it.
        self.fresh = False
        self._native = Tab.native_blocking  # Blocked addresses are dropped by Chromium.
        # Where the mouse is on this tab: it stays there from one request to the next.
        seed = owner._next_seed() if hasattr(owner, "_next_seed") else None
        self.input_state = human.InputState(random.Random(seed) if seed is not None else None)
        self._begin(None)

    def _begin(self, plan: Plan | None) -> None:
        """Forget the previous request."""
        self.plan = plan
        self.headers = dict(plan.headers) if plan else {}
        self.agent = self.headers.pop("user-agent", None)
        # CDP calls must outlast the request budget, not preempt it.
        self.timeout = (plan.timeout if plan else 30.0) + 5
        self.ours: str | None = None  # Loader of the navigation we started.
        self.commits: list[str] = []  # Top-level documents committed during this request.
        self.loader: str | None = None  # The document to wait for: ours, or one that replaced it.
        self.reached: dict[str | None, set[str]] = {}
        # The document that has stopped loading. One whose script goes elsewhere as it is
        # parsed is parsed no further, even when it then stays (a 204, a download, tg://),
        # nor after window.stop(), nor when the network breaks it off: it never comes to
        # DOMContentLoaded.
        self.halted: str | None = None
        self.broken = False  # The network broke it off: what is there is not all of it.
        self.status = 0
        self.reason = ""
        self.response_headers: dict[str, str] = {}
        self.final_url: str | None = None
        # Redirects followed on the way to the document: (url, status, reason, headers).
        self.hops: list[tuple[str, int, str, dict[str, str]]] = []
        self.sent = False  # Our navigation has been asked for.
        self.stopped = False  # We ended the navigation ourselves, at the response we wanted.
        self.unexpected = False  # Stopped there for its status (expect_status, a 429).
        self.over = False  # Stopped, and that response read: a page still there is no answer.
        # The answer and the redirects of a document the page shown goes on to: the request's
        # once it is shown too. A 204 or a download leaves the page where it was.
        self._next: tuple | None = None
        self._next_hops: list[tuple[str, int, str, dict[str, str]]] = []
        self.body: bytes | None = None
        self.first = True  # The request we were asked to send has not left yet.
        self.answered = False  # Its final, non-redirect response has arrived.
        self.lost: str | None = None  # Why the network failed it, as Fetch says it.
        self.protocol = ""  # What Chrome spoke to the site, once the page is read.
        self.early = False  # `stop_when` matched before the page was done.
        self.read_ahead: dict | None = None  # The page, read with `wait_for` (see `_present`).
        self.glimpse: dict | None = None  # What a page read without its HTML saw of itself.
        self.page_bytes = 0  # What the page counts it received, when Network events are off.
        self._bytes: dict[str, int] = {}  # Network bytes per request of this page load.
        self._served: set[str] = set()  # Requests answered from the static cache.
        self.committed = False
        self.bodyless = False
        self.failure: Exception | None = None
        self._challenged: set[str] = set()
        self.captured: list[dict] = []  # Responses to the page's own requests, as they came.
        self._capturing = 0  # Of those, how many are still being read.
        self._captured_all = asyncio.Event()
        self._captured_all.set()

    @property
    def reusable(self) -> bool:
        return not (self.closed or self.failure or self.cdp._closed)

    @property
    def current(self) -> bool:
        """Whether what the tab's page asks for is this request's. Not while a page before
        it, which the tab went straight on from (`refresh`), runs on: until this request's
        document is shown, nothing that page asks for is captured, kept, counted or recorded.
        The first document shown is this request's: the page before starts none (_STAY)."""
        return not self.leftover or bool(
            self.commits if self.ours is None else self.ours in self.commits
        )

    def _this_request(self, event: dict) -> bool:
        """A request of this request's: any once its document is shown, and before that the
        navigation itself, whose id is its document's."""
        return self.current or event["requestId"] == event.get("loaderId")

    def rest(self) -> None:
        """The request is over; its page stays until the tab is emptied or used again."""
        self._begin(None)

    def cancel_emptying(self) -> None:
        if self.emptying is not None:
            self.emptying.cancel()
            self.emptying = None

    async def _send(self, method: str, params: dict | None = None, timeout=None) -> dict:
        return await self.cdp.send(method, params, self.session, timeout=timeout or self.timeout)

    def abort(self, failure: Exception) -> None:
        if self.failure is None:
            self.failure = failure
        self.changed.set()

    def _alive(self) -> None:
        if self.failure:
            raise self.failure
        if self.cdp._closed:
            raise BrowserClosedError("Chromium exited during the request")

    def _wake(self, *_) -> None:
        self.changed.set()

    async def create(self) -> None:
        cdp = self.cdp
        params = {"url": "about:blank", "browserContextId": self.context}
        if self.hidden:
            params |= {"hidden": True, "background": True}
        created = await create(
            cdp,
            "Target.createTarget",
            params,
            lambda result: ("Target.closeTarget", {"targetId": result["targetId"]}),
        )
        self.target = self.frame = created["targetId"]  # A page's main frame shares its id.
        try:
            await self._attach(cdp)
        except BaseException:  # Another try makes a target of its own.
            for remove in self._removers:
                remove()
            self._removers.clear()
            if not cdp._closed:
                spawn(cdp.send("Target.closeTarget", {"targetId": self.target}, timeout=5))
            raise

    async def _attach(self, cdp) -> None:
        attached = await cdp.send(
            "Target.attachToTarget", {"targetId": self.target, "flatten": True}
        )
        self.session = session = attached["sessionId"]
        for method, callback in (
            ("Page.lifecycleEvent", self._lifecycle),
            ("Page.frameStartedLoading", self._started_loading),
            ("Page.frameStoppedLoading", self._stopped_loading),
            ("Page.frameNavigated", self._navigated),
            ("Network.dataReceived", self._received),
            ("Network.loadingFinished", self._received),
            ("Page.javascriptDialogOpening", self._dialog),
            ("Fetch.requestPaused", self._paused),
            ("Fetch.authRequired", self._auth_required),
            ("Inspector.targetCrashed", self._crashed),
        ):
            self._removers.append(cdp.on(method, callback, session))
        cdp._reader.add_done_callback(self._wake)
        self._removers.append(lambda: cdp._reader.remove_done_callback(self._wake))

    def _received(self, event: dict) -> None:
        """Count the network bytes of the page's requests: bodies as they come, and each
        request's total, headers included, once it has finished. Chromium sends these events
        anyway, as the Network domain is on (see below). responseReceived is left alone: it
        carries every header and the TLS details of each request, and only unfinished
        requests would lose their headers' few hundred bytes without it."""
        request = event.get("requestId", "")
        if request in self._served:
            return  # Answered from memory: nothing came over the network.
        if not self.current:
            return  # The page before: a document's own bytes come once it is shown.
        counted = self._bytes.get(request, 0)
        if "response" in event:  # responseReceived: the headers so far.
            self._bytes[request] = max(counted, event["response"].get("encodedDataLength", 0))
        elif "dataLength" in event:  # dataReceived: one more piece of a body.
            self._bytes[request] = counted + event.get("encodedDataLength", 0)
        else:  # loadingFinished: the request's total.
            self._bytes[request] = event.get("encodedDataLength", 0) or counted

    @property
    def counting(self) -> bool:
        """Network events count this request's bytes."""
        return bool(self._applied.get("network"))

    @property
    def transferred(self) -> int:
        if not self.counting:
            return int(self.page_bytes)  # No Network events: as the page counted it.
        return int(sum(self._bytes.values()))

    def _patterns(self) -> list[dict]:
        # The network stream (Network.enable) is never subscribed. Only document requests
        # stop here: at the response for status and headers, and at the request when there
        # is something to add or a proxy to authenticate. Chromium caches the credentials
        # per context, so scripts, XHR and later requests go straight through.
        plan = self.plan
        document = {"urlPattern": "*", "resourceType": "Document"}
        patterns = [document | {"requestStage": "Response"}]
        auth = self._answers_logins
        unframed = plan.frames is not True and plan.mode not in EARLY
        if auth or self.headers or plan.method != "GET" or plan.document is not None or unframed:
            patterns.append(document | {"requestStage": "Request"})
        if plan.mode not in EARLY:  # A stopped request never gets as far as subresources.
            patterns += [
                {"urlPattern": "*", "resourceType": kind, "requestStage": "Request"}
                for kind in sorted(plan.blocked)
            ]
            # Chromium blocks the others itself (Network.setBlockedURLs, see `prepare`); its
            # patterns know only *, so those with ? still stop here.
            patterns += [
                {"urlPattern": pattern, "requestStage": "Request"}
                for pattern in plan.block_urls
                if "?" in pattern or not self._native
            ]
            # Only the responses asked for stop on their way, and only for as long as it takes
            # to read their body: nothing else is buffered.
            patterns += [
                {"urlPattern": pattern, "requestStage": "Response"} for pattern in plan.capture
            ]
            if plan.static_cache is not None:  # Served at the request, kept at the response.
                patterns += [
                    {"urlPattern": "*", "resourceType": kind, "requestStage": stage}
                    for kind in sorted(CACHED - plan.blocked)
                    for stage in ("Request", "Response")
                ]
        return patterns

    @property
    def _answers_logins(self) -> bool:
        """Whether Chrome hands this tab its requests for a login: an HTTP proxy's, answered
        with the proxy's credentials. Behind leanpage's relay the relay logs in."""
        return self.proxy is not None and self.proxy.http_login and not self.relayed

    async def _without_service_workers(self) -> None:
        """Every navigation goes to the network, never to a site's service worker.

        A page served by a service worker bypasses the document interception: no status, no
        headers, sometimes a navigation that never ends, and content that is the site's
        offline copy rather than the server's answer. Chromium honours the bypass only
        while the Network domain is enabled; its events are left unsubscribed, and nothing
        is buffered for them. The two calls work in either order, so they go together.
        """
        await asyncio.gather(
            self._send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}),
            self._send("Network.setBypassServiceWorker", {"bypass": True}),
        )

    async def prepare(self, plan: Plan, identity: dict | None) -> None:
        """Make this tab ready for `plan`, sending only what differs from its current state."""
        self._begin(plan)
        self.loads += 1
        if self.har is not None:
            self.har.close()
        self.har = (
            HarRecorder(self.cdp, self.session, keep=self._this_request) if plan.har else None
        )
        self.changed.clear()
        auth = self._answers_logins
        override = dict(identity or {})
        if self.agent:
            override["userAgent"] = self.agent[1]
        persona = plan.persona or None
        if "accept-language" in self.headers and override:
            override["acceptLanguage"] = self.headers["accept-language"][1]
        elif persona and persona.languages and override:
            override["acceptLanguage"] = persona.languages
        if plan.mobile:
            override = as_phone(override) or override
        if not override and self._applied.get("agent"):
            override = {"userAgent": ""}  # Back to the browser's own.
        # Network events count the bytes, record HAR, and keep service workers out; a context
        # nothing has loaded in has no service worker, and the page counts its own bytes.
        network = not self.fresh or bool(plan.har)
        # Chromium drops blocked addresses itself only while the Network domain is on;
        # without it they stop in Fetch, which costs a pause only when the page asks for one.
        self._native = network and Tab.native_blocking
        native = (
            tuple(pattern for pattern in plan.block_urls if "?" not in pattern)
            if plan.mode not in EARLY and self._native
            else ()
        )
        wanted = {
            "page": True,
            "network": network,
            "fetch": {"patterns": self._patterns(), "handleAuthRequests": auth},
            "agent": override or None,
            "insecure": not plan.verify,
            # Raw and status lay nothing out: whatever the tab has can stay.
            "metrics": (
                self._applied.get("metrics")
                if plan.mode in EARLY
                else (plan.viewport, plan.screen, plan.mobile)
            ),
            "geolocation": plan.geolocation,
            "bare": bool(plan.screenshot or plan.pdf),
            "persona": persona,
            # Nothing runs in raw and status mode: whatever the tab has can stay.
            "scripts": self._applied.get("scripts", ())
            if plan.mode in EARLY
            else plan.init_scripts,
            # Dropped by Chromium before they are sent: no pause, no round trip each.
            "blocked": native,
        }
        calls = []
        for name, value in wanted.items():
            if self._applied.get(name, _INITIAL.get(name)) == value:
                continue
            if name == "page":
                calls.append(self._send("Page.enable"))
                calls.append(self._send("Page.setLifecycleEventsEnabled", {"enabled": True}))
            elif name == "network":
                calls.append(self._without_service_workers())
            elif name == "fetch":
                calls.append(self._send("Fetch.enable", value))
            elif name == "agent":
                calls.append(self._send("Emulation.setUserAgentOverride", value))
            elif name == "insecure":
                calls.append(self._send("Security.setIgnoreCertificateErrors", {"ignore": value}))
            elif name == "metrics" and value:
                before = self._applied.get("metrics")
                calls.append(self._metrics(*value, reset=bool(before and before[0])))
                if bool(value[2]) != bool(before and before[2]):
                    touch = {"enabled": bool(value[2]), "maxTouchPoints": 5}
                    calls.append(self._send("Emulation.setTouchEmulationEnabled", touch))
            elif name == "geolocation":
                if value:
                    place = {"latitude": value[0], "longitude": value[1], "accuracy": 20}
                    calls.append(self._send("Emulation.setGeolocationOverride", place))
                elif self._applied.get(name):
                    calls.append(self._send("Emulation.clearGeolocationOverride"))
            elif name == "bare":
                # Only for pictures: a scrollbar would narrow the layout and show in the image.
                calls.append(self._send("Emulation.setScrollbarsHidden", {"hidden": value}))
            elif name == "persona":
                calls.append(self._persona(value or Persona()))
            elif name == "scripts":
                calls.append(self._scripts(value or ()))
            elif name == "blocked" and Tab.native_blocking:
                calls.append(self._send("Network.setBlockedURLs", {"urls": list(value)}))
        if calls:
            self._applied = {}  # Unknown until every call has succeeded.
            try:
                await asyncio.gather(*calls)
            except ProtocolError as error:
                # The protocol calls Network.setBlockedURLs deprecated; a Chromium that has
                # dropped it gets every blocked address through Fetch, as before.
                if error.method != "Network.setBlockedURLs" or not Tab.native_blocking:
                    raise
                Tab.native_blocking = False
                await self.prepare(plan, identity)
                return
        self._applied = wanted

    async def _scripts(self, sources: tuple[str, ...]) -> None:
        old, self._init_ids = self._init_ids, []
        for identifier in old:
            with contextlib.suppress(ProtocolError):
                await self._send(
                    "Page.removeScriptToEvaluateOnNewDocument", {"identifier": identifier}
                )
        for source in sources:
            added = await self._send("Page.addScriptToEvaluateOnNewDocument", {"source": source})
            self._init_ids.append(added["identifier"])

    async def _persona(self, persona: Persona) -> None:
        self._script = await apply_persona(self._send, persona, self._script)

    async def _metrics(self, viewport, screen, mobile=False, *, reset: bool) -> None:
        if mobile:
            viewport = viewport or PHONE_SIZE
            screen = PHONE_SIZE
        if reset and not viewport:
            # A size of 0 x 0 does not undo an earlier one: the window's own size comes back
            # only with a reset.
            await self._send("Emulation.clearDeviceMetricsOverride")
        width, height = viewport or (0, 0)  # 0 x 0: the window keeps its own size.
        metrics = {"width": width, "height": height, "mobile": bool(mobile)}
        metrics |= {"deviceScaleFactor": PHONE_SCALE if mobile else 1 if viewport else 0}
        metrics |= {"screenWidth": screen[0], "screenHeight": screen[1]}
        await self._send("Emulation.setDeviceMetricsOverride", metrics)

    def _lifecycle(self, event: dict) -> None:
        if event.get("frameId") == self.frame:
            self.reached.setdefault(event.get("loaderId"), set()).add(event.get("name"))
            self.changed.set()

    def _started_loading(self, event: dict) -> None:
        if event.get("frameId") == self.frame and self.halted is not None:
            self.halted = None  # It goes on to another document, or tries to.
            self.changed.set()

    def _stopped_loading(self, event: dict) -> None:
        if event.get("frameId") == self.frame and self.commits:
            self.halted = self.commits[-1]
            self.changed.set()

    def _navigated(self, event: dict) -> None:
        frame = event["frame"]
        if "parentId" in frame:
            return
        self.frame = frame["id"]
        loader = frame.get("loaderId")
        self.commits.append(loader)
        if self._next is not None and self._next[0] in (None, loader):
            self._take(*self._next[1:])
            self.hops += self._next_hops
            self._next, self._next_hops = None, []
        # Our own document, or one that replaced it: a script redirect, a challenge reload.
        # A commit from before our navigation (the tab being emptied) is not ours to follow.
        if self.ours is not None and self.ours in self.commits:
            self.loader = loader
        self.changed.set()

    def _take(self, url: str, status: int, reason: str, headers: dict[str, str]) -> None:
        self.final_url, self.status, self.reason = url, status, reason
        self.response_headers = headers

    def _crashed(self, _event: dict) -> None:
        self.abort(LeanpageError("The page crashed (often: out of memory)"))

    async def _dialog(self, _event: dict) -> None:
        # alert(), confirm(), prompt() and "leave this page?" would freeze the tab forever.
        with contextlib.suppress(LeanpageError, TimeoutError):
            await self._send("Page.handleJavaScriptDialog", {"accept": True}, timeout=5)

    def _paused(self, event: dict):
        """A request or an answer stopped in Fetch. Whose it is, is told as it comes: it is let
        on a moment later, and the page that asked may have given way to the next one by then."""
        early = self.leftover and not self.sent  # The page before's: ours has not been asked for.
        return self._let_on(event, self.plan if self.current else None, early)

    async def _let_on(self, event: dict, whose: Plan | None, early: bool) -> None:
        params: dict = {"requestId": event["requestId"]}
        plan = self.plan
        if plan is None:  # Between requests: the old page is being dropped, and its wishes too.
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self._send(
                    "Fetch.failRequest", params | {"errorReason": "Aborted"}, timeout=5
                )
            return
        try:
            kind = event.get("resourceType")
            top = kind == "Document" and event.get("frameId") == self.frame
            if top and early:  # See _STAY.
                await self._send("Fetch.failRequest", params | {"errorReason": "Aborted"})
                return
            later = self.committed  # A page of this request's is there already.
            if "responseStatusCode" in event or "responseErrorReason" in event:
                status = event.get("responseStatusCode")
                if top and status:
                    headers: dict[str, str] = {}
                    for header in event.get("responseHeaders", ()):
                        name = header["name"].lower()
                        value = header["value"]
                        headers[name] = f"{headers[name]}, {value}" if name in headers else value
                    redirect = status in _REDIRECTS and "location" in headers
                    reason = event.get("responseStatusText") or ""
                    # Chromium's own redirect, such as http to https for a site that demands
                    # https (HSTS). The server never saw a request: not a redirect of its own.
                    internal = (
                        redirect
                        and reason == "Internal Redirect"
                        and "non-authoritative-reason" in headers
                    )
                    if internal:
                        pass
                    elif redirect and plan.follow_redirects:
                        hops = self._next_hops if later else self.hops
                        hops.append((event["request"]["url"], status, reason, headers))
                    elif redirect:
                        # The redirect itself is the answer; its target is never asked for.
                        # Chromium keeps no body for a redirect, so there is none to read.
                        await self._stop_at(event, status, reason, headers, read_body=False)
                        return
                    else:
                        if plan.mode in EARLY:
                            raw = plan.mode == "raw"
                            await self._stop_at(event, status, reason, headers, read_body=raw)
                            return
                        unwanted = plan.expect_status is not None and (
                            status not in plan.expect_status
                        )
                        if unwanted or (plan.cut_rate_limited and status == 429):
                            # Not the answer that was asked for: read as raw mode reads it,
                            # before anything is rendered or waited for.
                            self.unexpected = True
                            await self._stop_at(event, status, reason, headers, read_body=True)
                            return
                        answer = (event["request"]["url"], status, reason, headers)
                        if later:
                            self._next = (event.get("networkId"), *answer)
                        else:
                            self._take(*answer)
                        self.answered = True
                        self.changed.set()
                        # A tab that answers logins has refused the site's already.
                        if asks_for_login(event) and not self._answers_logins:
                            await as_sent(self._send, event, headers)
                            return
                elif not top and status and whose is not None and whose is plan:
                    if plan.capture:
                        await self._capture(event, status)
                    if plan.static_cache is not None and kind in CACHED:
                        await self._keep(event, status)
                elif top:
                    self.lost = event.get("responseErrorReason")
            elif top and not self.answered:
                if self.first and plan.document is not None:
                    if event["request"]["url"] == plan.url:
                        await self._replay(params, plan.document)
                        return
                if self.headers:
                    sent = fold(event["request"]["headers"]) | self.headers
                    if "cookie" not in self.headers:
                        sent.pop("cookie", None)  # Chrome adds the jar's itself, last, as ever.
                    # Chrome sends them in the order given, and CDP gives them sorted by name.
                    ordered = sorted(sent.items(), key=lambda item: _NATIVE.get(item[0], _LAST))
                    params["headers"] = [
                        {"name": name, "value": value} for _, (name, value) in ordered
                    ]
                if self.first and plan.method != "GET":
                    params["method"] = plan.method
                    if plan.body is not None:
                        params["postData"] = base64.b64encode(plan.body).decode("ascii")
                self.first = False
            elif not top and self._unwanted(kind, event["request"]["url"]):
                await self._send("Fetch.failRequest", params | {"errorReason": "BlockedByClient"})
                return
            elif (
                not top
                and plan.static_cache is not None
                and kind in CACHED
                and event["request"].get("method", "GET") == "GET"
            ):
                entry = plan.static_cache.get(self._cache_key(event))
                if entry is not None:
                    self._served.add(event.get("networkId", ""))
                    await self._send(
                        "Fetch.fulfillRequest",
                        params
                        | {
                            "responseCode": 200,
                            "responseHeaders": entry.headers,
                            "body": entry.body,
                        },
                    )
                    return
            await self._send("Fetch.continueRequest", params)
        except Exception as exc:
            if not self.closed and self.plan is plan and not vanished(exc):
                self.abort(exc)
                # Still paused, the request would hold the navigation until the timeout.
                # Ending it now lets the error surface at once.
                with contextlib.suppress(LeanpageError, TimeoutError):
                    ended = params | {"errorReason": "Failed"}
                    await self._send("Fetch.failRequest", ended, timeout=5)

    async def _replay(self, params: dict, document) -> None:
        """Answer the navigation with a document read before, as the server sent it."""
        status, reason, headers, body = document
        kept = [
            {"name": name, "value": value}
            for name, value in headers.items()
            if name.lower() not in NOT_REPLAYED
        ]
        self.first = False
        self.status, self.reason, self.response_headers = status, reason, dict(headers)
        self.final_url = self.plan.url
        self.answered = True
        self.changed.set()
        await self._send(
            "Fetch.fulfillRequest",
            params
            | {
                "responseCode": status,
                "responseHeaders": kept,
                "body": base64.b64encode(body).decode("ascii"),
            },
        )

    def _cache_key(self, event: dict) -> tuple:
        """Per proxy and per site of the page, as Chrome keys its cache by site."""
        page = urlsplit(self.final_url or self.plan.url).hostname or ""
        return (self.proxy.label if self.proxy else "direct", page, event["request"]["url"])

    async def _keep(self, event: dict, status: int) -> None:
        """Put a script, style, font or image in the static cache, if it may be shared."""
        headers: dict[str, str] = {}
        for header in event.get("responseHeaders", ()):
            name = header["name"].lower()
            headers[name] = (
                f"{headers[name]}, {header['value']}" if name in headers else header["value"]
            )
        seconds = keepable(status, headers)
        if seconds is None:
            return
        length = headers.get("content-length", "")
        if length.isdigit() and int(length) > LARGEST_KEPT:
            return  # Not kept anyway; and not read, which would cost one huge message.
        try:
            reply = await self._send("Fetch.getResponseBody", {"requestId": event["requestId"]})
        except (LeanpageError, TimeoutError):
            return  # Not kept; the page has its file all the same.
        if reply.get("base64Encoded"):  # Kept as it came: no decoding to encode it again.
            self.plan.static_cache.put_base64(
                self._cache_key(event), headers, reply.get("body", ""), seconds
            )
            return
        charset = headers.get("content-type", "").lower()
        if "charset=" in charset and "utf-8" not in charset:
            return  # Text Chrome decoded from another charset: not kept as sent.
        body = reply.get("body", "").encode("utf-8")
        self.plan.static_cache.put(self._cache_key(event), headers, body, seconds)

    async def _capture(self, event: dict, status: int) -> None:
        """Record a response to one of the page's own requests, if `capture` asked for it."""
        request = event["request"]
        matcher = _url_matcher(self.plan.capture)
        if not (matcher and matcher.fullmatch(request["url"])):
            return  # A frame's document, which only stops here for the document pattern.
        headers: dict[str, str] = {}
        for header in event.get("responseHeaders", ()):
            name = header["name"].lower()
            headers[name] = (
                f"{headers[name]}, {header['value']}" if name in headers else header["value"]
            )
        record: dict = {
            "url": request["url"],
            "method": request.get("method", "GET"),
            "status": status,
            "type": (event.get("resourceType") or "Other").lower(),
            "headers": headers,
        }
        if request.get("postData") is not None:
            record["request_body"] = request["postData"]
        self.captured.append(record)
        self._capturing += 1
        self._captured_all.clear()
        try:
            length = headers.get("content-length", "")
            kind = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if (
                status in (204, 304)
                or (length.isdigit() and int(length) > CAPTURE_LIMIT)
                or kind.startswith(_ENDLESS)
                or (not length.isdigit() and kind.startswith(_BULKY))
            ):
                record["skipped"] = status not in (204, 304)
                return
            reply = await self._send("Fetch.getResponseBody", {"requestId": event["requestId"]})
            body = reply.get("body", "")
            if reply.get("base64Encoded"):
                raw = base64.b64decode(body)
                try:
                    body = raw.decode("utf-8")
                except UnicodeDecodeError:
                    record["base64"] = reply["body"]
                    return
            if "json" in headers.get("content-type", "") or body[:1] in ("{", "["):
                try:
                    record["json"] = json.loads(body)
                    return
                except ValueError:
                    pass
            record["text"] = body
        except (LeanpageError, TimeoutError) as exc:
            # The page went on meanwhile and the request is gone, or its body never came:
            # the rest of the page is read all the same.
            record["error"] = str(exc) or "The body did not come in time"
        finally:
            self._capturing -= 1
            if not self._capturing:
                self._captured_all.set()
            self.changed.set()  # For wait_for_response.

    async def captures_read(self, patience: float = 2.0) -> list[dict]:
        """The recorded responses, once the bodies being read have arrived."""
        with contextlib.suppress(TimeoutError):
            async with compat.timeout(patience):
                await self._captured_all.wait()
        return list(self.captured)

    def _unwanted(self, kind: str | None, url: str) -> bool:
        plan = self.plan
        if kind in plan.blocked:
            return True
        if kind == "Document" and plan.frames is not True:  # A frame's document.
            if plan.frames is False:
                return True
            return _site_of(url) != _site_of(self.final_url or plan.url)
        matcher = _url_matcher(plan.block_urls)
        return bool(matcher and matcher.fullmatch(url))

    async def _save_body(self, request_id: str, target) -> None:
        """The body of a paused response written to `target` as it is read, a megabyte at
        a time; the file appears under its name only once it is whole."""
        reply = await self._send("Fetch.takeResponseBodyAsStream", {"requestId": request_id})
        handle = reply["stream"]
        part = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
        try:
            with open(part, "wb") as file:
                while True:
                    chunk = await self._send("IO.read", {"handle": handle, "size": 1 << 20})
                    data = chunk.get("data", "")
                    data = base64.b64decode(data) if chunk.get("base64Encoded") else data.encode()
                    await asyncio.to_thread(file.write, data)
                    if chunk.get("eof"):
                        break
            await asyncio.to_thread(os.replace, part, target)
        finally:
            with contextlib.suppress(OSError):
                part.unlink()
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self._send("IO.close", {"handle": handle}, timeout=2)

    async def _stop_at(
        self, event: dict, status: int, reason: str, headers: dict, *, read_body: bool
    ) -> None:
        """End the navigation at this response, before anything is rendered.

        Raw mode reads the body first. Status mode does not: the response is cut off right
        after its headers, so the body is not downloaded beyond what was already in flight.
        """
        request = {"requestId": event["requestId"]}
        self.stopped = True
        self.body = b""
        if read_body and self.plan.save_to is not None and status < 400:
            await self._save_body(event["requestId"], self.plan.save_to)
        elif read_body:
            self.body = await paused_body(self._send, event["requestId"], headers)
        self._take(event["request"]["url"], status, reason, headers)
        self.hops += self._next_hops
        self.answered = True
        await self._send("Fetch.failRequest", request | {"errorReason": "Aborted"})
        self.over = True
        self.changed.set()

    async def _auth_required(self, event: dict) -> None:
        request = event["requestId"]
        reply: dict = {"response": "CancelAuth"}
        # Proxy credentials never answer a website's own WWW-Authenticate challenge,
        # and a proxy that rejected them once is not offered them again.
        if (
            self.proxy
            and event.get("authChallenge", {}).get("source") == "Proxy"
            and request not in self._challenged
        ):
            self._challenged.add(request)
            reply = {
                "response": "ProvideCredentials",
                "username": self.proxy.username or "",
                "password": self.proxy.password or "",
            }
        plan = self.plan
        try:
            await self._send(
                "Fetch.continueWithAuth", {"requestId": request, "authChallengeResponse": reply}
            )
        except Exception as exc:
            if not self.closed and plan is not None and self.plan is plan and not vanished(exc):
                self.abort(exc)

    async def navigate(self) -> None:
        plan = self.plan
        # Not "typed", the default: for a typed address of another site Chrome starts a new
        # renderer process, and a reused tab would gain nothing. The request is the same.
        params = {"url": plan.url, "transitionType": "auto_toplevel"}
        if plan.referer:
            params["referrer"] = plan.referer
        # A stopped request never replaces the page: the tab keeps what it had.
        self.dirty = self.dirty or plan.mode not in EARLY
        self.sent = True
        result = await self._send("Page.navigate", params)
        self._alive()
        error = result.get("errorText")
        if error:
            if self.stopped:
                # The error is our own stop. It reads ERR_ABORTED, unless Chromium had more
                # planned for this navigation; then the tab is emptied afterwards to end that.
                self.dirty = self.dirty or error != "net::ERR_ABORTED"
                self.bodyless = self.committed = True
                return
            # A proxy that wants a login nobody gave: Chrome shows no page for that answer, and
            # its error, ERR_INVALID_AUTH_CREDENTIALS, does not say whose login is missing.
            refused = self.proxy is not None and self.status == 407
            if self.answered and (error in _BODYLESS or refused):
                self.bodyless = self.committed = True
                return
            kind = ProxyError if any(mark in error for mark in _PROXY_FAILURES) else NavigationError
            raise kind(f"{error} for {plan.url}")
        self.committed = True
        self.ours = result.get("loaderId")
        # Usually our commit is the latest. If a script already navigated on, follow that.
        self.loader = self.commits[-1] if self.ours in self.commits else self.ours

    def awaited(self) -> str:
        """What a navigation that has brought no document still waits for, for the error."""
        if self.stopped and not self.answered:
            return "the answer had come, but not all of its body"
        if self.answered:
            return f"the answer ({self.status}) had come, but no page yet"
        if self.lost:
            return f"the connection had failed ({self.lost}), but the browser had not ended it"
        if self.proxy is not None:
            return "no answer had come through the proxy"
        return "no answer had come from the site"

    async def wait(self) -> None:
        """Until the page is as the plan wants it; or, with `stop_when`, until that selector
        matches, if that comes first. Then `early` says the page was not done. A page that
        goes on to an answer that is not to be shown, a 429 say, is waited for no longer."""
        try:
            await self._wait()
        except _Over:
            self.bodyless = True

    def _waiting(self) -> None:
        """At every turn of a wait for the page: raises what has ended it."""
        self._alive()
        if self.over:
            raise _Over

    async def _wait(self) -> None:
        if self.bodyless:
            return
        if self.plan.stop_when is None:
            await self._done()
            return
        done = asyncio.ensure_future(self._done())
        found = asyncio.ensure_future(self._present(self.plan.stop_when, 0.025))
        try:
            await asyncio.wait({done, found}, return_when=asyncio.FIRST_COMPLETED)
            first = found if found.done() and not done.done() else done
            first.result()  # Raises what ended it: a closed browser, a bad selector.
            self.early = first is found
        finally:
            for task in (done, found):
                task.cancel()
            await asyncio.gather(done, found, return_exceptions=True)

    async def _done(self) -> None:
        name = LIFECYCLE[self.plan.wait_until]
        while name:
            self.changed.clear()
            self._waiting()
            if name in self.reached.get(self.loader, ()):
                break
            if self.halted == self.loader:
                self.broken = await self._broke_off()
                if self.broken:  # What came of it may still be on its way through the parser.
                    await self._settled(0.1)
                    break  # All there will be of it.
                if name != LIFECYCLE["networkidle"]:
                    # A selector is looked for in whatever comes next as well.
                    if self.plan.wait_for is not None or not await self._goes_on(name):
                        break
                    continue
            await self.changed.wait()
        if self.plan.wait_until == "settled":
            await self._settled()
        if self.plan.wait_for is not None:
            plan = self.plan
            # Nothing runs between this wait and the read: the page is read in the same call.
            read = not (
                plan.wait_for_response
                or plan.stop_when
                or plan.evaluate is not None
                or plan.humanize
                or plan.scroll
                or plan.collect
            )
            await self._present(plan.wait_for, 0.05, read, _MOMENTS[plan.wait_until])
        if self.plan.wait_for_response:
            await self._answered(self.plan.wait_for_response)

    async def _goes_on(self, name: str) -> bool:
        """Whether a page that has stopped before it came to `name` goes on within _ONWARD."""
        with contextlib.suppress(TimeoutError):
            async with compat.timeout(_ONWARD):
                while self.halted == self.loader and name not in self.reached.get(self.loader, ()):
                    self.changed.clear()
                    self._waiting()
                    await self.changed.wait()
                return True
        return False

    async def _answered(self, patterns: tuple[str, ...]) -> None:
        """Until each pattern has a recorded response, its body read."""
        tests = [_url_matcher((pattern,)) for pattern in patterns]
        while True:
            self.changed.clear()
            self._waiting()
            if self._captured_all.is_set() and all(
                any(test.fullmatch(record["url"]) for record in self.captured) for test in tests
            ):
                return
            await self.changed.wait()

    async def _ask(self, params: dict, timeout: float | None = None, check=None) -> dict:
        """Runtime.evaluate of a script that answers in its own time; what ends the tab's
        request meanwhile (the session closed, a crash) is raised at once: `check` raises it,
        by default _alive()."""
        check = check or self._alive
        answer = asyncio.ensure_future(self._send("Runtime.evaluate", params, timeout))
        try:
            while not answer.done():
                self.changed.clear()
                check()
                changed = asyncio.ensure_future(self.changed.wait())
                try:
                    await asyncio.wait({answer, changed}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    changed.cancel()
            return await answer
        finally:
            if not answer.done():
                answer.cancel()
                await asyncio.gather(answer, return_exceptions=True)

    async def _broke_off(self) -> bool:
        """Whether the network broke off the document shown: it has stopped loading, and says
        for ever that it is loading. One stopped by its own script says it is complete. One
        that came to DOMContentLoaded was all there: it says so once document.write() has
        begun it anew."""
        if self.halted is None or self.halted != self.loader:
            return False
        if LIFECYCLE["domcontentloaded"] in self.reached.get(self.loader, ()):
            return False
        return await self._value("document.readyState") == "loading"

    async def _present(
        self, selector: str, interval: float, read: bool = False, moment: str = ""
    ) -> None:
        """Until an element matches, in a document that has come to `moment` (_MOMENTS). The
        page watches its own DOM and answers the moment one appears, or after a second. With
        `read`, the answer is the page itself, read as `snapshot` reads it."""
        then = f".then(found => found ? {self._snapshot_script()} : false)" if read else ""
        params = {"awaitPromise": True, "returnByValue": True}
        broken = 0  # Seconds waited in vain in a document the network broke off.
        while True:
            self._waiting()
            come = moment if self.halted is None or self.halted != self.loader else ""
            appears = _APPEARS.replace("MOMENT", json.dumps(come))  # The caller's text last.
            params["expression"] = appears.replace("SELECTOR", json.dumps(selector)) + then
            try:
                reply = await self._ask(params, check=self._waiting)
            except ProtocolError:
                reply = {}  # The document is being replaced by a navigation: ask the next one.
            # A rejected promise (a selector that is not CSS) has its error as the value.
            value = None if reply.get("exceptionDetails") else reply.get("result", {}).get("value")
            if isinstance(value, dict) and "url" in value:
                self.read_ahead = value
                return
            if value is True:
                return
            if "SyntaxError" in str(reply.get("exceptionDetails", "")):
                raise ValueError(f"Invalid CSS selector: {selector!r}")
            if value is False and await self._broke_off():
                self.broken, broken = True, broken + 1
                if broken > 1:  # Its scripts have had their time; the rest will not come.
                    raise TimeoutError(f"{self.plan.url} was broken off without {selector!r}")
            if not reply:
                await asyncio.sleep(interval)

    async def _settled(self, quiet: float = SETTLE) -> None:
        params = {"expression": settled(quiet), "awaitPromise": True, "returnByValue": True}
        while True:
            self._waiting()
            try:
                reply = await self._ask(params, check=self._waiting)
            except ProtocolError:
                reply = {}  # Replaced by a navigation before it settled: watch the next one.
            if reply.get("result", {}).get("value") is True:
                return
            await asyncio.sleep(0.05)

    async def browse(self, until: float) -> None:
        """Look around the page with the mouse and the wheel, as a person does before
        reading it (humanize=True), until `until` on the event loop's clock at the latest.
        Nothing is clicked or typed. When that leads to another document, that one is
        read, once it is as the plan wants it."""
        commits = len(self.commits)
        with contextlib.suppress(ProtocolError):
            view = (await self._send("Page.getLayoutMetrics"))["cssVisualViewport"]
            size = (view["clientWidth"], view["clientHeight"])
            await human.visit(self._send, self.input_state, size, until)
        if len(self.commits) > commits and not self.early:
            with contextlib.suppress(_Over):
                await self._done()

    async def scroll_through(self, until: float) -> list[str]:
        """Scroll down screen by screen, as `plan.scroll` says, until `until` (event loop
        time) at the latest: "end" goes on until the page stops growing, a number is that
        many screens. Returns the HTML of what `plan.collect` matched on the way, once each,
        in order: lists that drop rows they have scrolled past still give them all."""
        plan, loop = self.plan, asyncio.get_running_loop()
        steps = _MOST_SCREENS if plan.scroll == "end" else int(plan.scroll)
        kept: dict[str, None] = {}
        for step in range(steps + 1):
            if plan.collect:
                kept.update(dict.fromkeys(await self._value(_MATCHES, plan.collect) or ()))
            if step == steps or loop.time() >= until:
                break
            height = (await self._value("innerHeight")) or 600
            if plan.humanize:
                if self.input_state.position is None:
                    width = (await self._value("innerWidth")) or 800
                    await human.jump(self._send, self.input_state, width // 2, height // 2)
                await human.turn_wheel(self._send, self.input_state, height * 0.9, until=until)
            else:
                await self._value(f"void scrollBy(0, {height * 0.9})")
            await asyncio.sleep(0.4)  # What comes on reaching the bottom asks for it now.
            where = await self._value(
                "[scrollY + innerHeight, document.documentElement.scrollHeight]"
            )
            if plan.scroll == "end" and where and where[0] >= where[1] - 2:
                patience = min(until, loop.time() + _BOTTOM_PATIENCE)
                if not await self._grows(where[1], patience):  # It is all there.
                    if plan.collect:
                        kept.update(dict.fromkeys(await self._value(_MATCHES, plan.collect) or ()))
                    break
        return list(kept)

    async def _grows(self, height: float, until: float) -> bool:
        """Whether the page grows past `height` before `until` (event loop time), kept at
        its bottom. More comes from an API that takes its time, or from a script that only
        now fills a page read at DOMContentLoaded. A page that loads more as its bottom comes
        into view asks for it on a scroll event: a nudge up and back gives it one, as a
        person's hand does at the end of a list."""
        loop = asyncio.get_running_loop()
        while loop.time() < until:
            # Two moves a frame apart: within one frame the page would see none at all.
            await self._value("void scrollBy(0, -40)")
            await asyncio.sleep(0.05)
            await self._value("void scrollBy(0, innerHeight)")
            await asyncio.sleep(0.25)
            now = await self._value("document.documentElement.scrollHeight")
            if now and now > height + 2:
                return True
        return False

    async def _value(self, expression: str, argument=None):
        """The JSON value of an expression in the page; with `argument`, of a function of it."""
        if argument is not None:
            expression = f"({expression})({json.dumps(argument)})"
        with contextlib.suppress(ProtocolError):
            reply = await self._send(
                "Runtime.evaluate", {"expression": expression, "returnByValue": True}
            )
            return reply.get("result", {}).get("value")
        return None  # The document is being replaced: the next screen asks again.

    async def stop(self) -> None:
        with contextlib.suppress(LeanpageError, TimeoutError):
            await self._send("Page.stopLoading", timeout=2)

    async def unstick(self, patience: float = 2.0) -> None:
        """After the time ran out: a page whose script never ends would make every read
        wait behind it. One that does not answer at once has that script stopped. Not
        sooner: stopping an idle page's scripts would stop the next one, which is ours."""
        try:
            await self._send("Runtime.evaluate", {"expression": "0"}, timeout=patience)
        except TimeoutError:
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self._send("Runtime.terminateExecution", timeout=2)
        except LeanpageError:
            pass

    async def evaluate(self, expression: str | None = None):
        """Run the caller's script in the page and return its JSON-serialisable value."""
        reply = await self._ask(
            {
                "expression": self.plan.evaluate if expression is None else expression,
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": False,
            },
            timeout=30,
        )
        self._alive()
        details = reply.get("exceptionDetails")
        if details:
            thrown = details.get("exception", {})
            raise JavaScriptError(thrown.get("description") or details.get("text", "error"))
        return reply.get("result", {}).get("value")

    def _snapshot_script(self) -> str:
        marks = "null" if self.plan.html else json.dumps(list(self.plan.marks))
        script = _SNAPSHOT.replace("SHADOW", "true" if self.plan.shadow_dom else "false")
        return script.replace("MARKS", marks)

    def _took(self, value: dict) -> tuple[str, str]:
        """(url, text) of what the snapshot script answered; what it saw of the page itself,
        when it brought no HTML, in `glimpse`."""
        self.protocol = value.get("protocol") or ""  # "h2", "http/1.1", "h3"
        self.page_bytes = value.get("bytes") or 0
        self.glimpse = None if self.plan.html else value
        return value["url"], value["text"]

    async def snapshot(self) -> tuple[str, str]:
        value, self.read_ahead = self.read_ahead, None
        if value is not None:  # Read already, the moment `wait_for` matched.
            return self._took(value)
        for attempt in range(3):
            self._alive()
            try:
                reply = await self._send(
                    "Runtime.evaluate",
                    {"expression": self._snapshot_script(), "returnByValue": True},
                    timeout=15,
                )
            except ProtocolError:
                reply = {}
            value = reply.get("result", {}).get("value")
            if isinstance(value, dict):
                return self._took(value)
            if attempt < 2:
                await asyncio.sleep(0.1)  # Mid-navigation; the next document is a moment away.
        raise NavigationError("The page was replaced while its content was being read")

    async def visible(self) -> str:
        """The page's HTML without what a visitor does not see, read in leanpage's own
        JavaScript world, where the page's scripts cannot change what it uses."""
        made = await self._send(
            "Page.createIsolatedWorld", {"frameId": self.frame, "worldName": "leanpage"}
        )
        reply = await self._send(
            "Runtime.evaluate",
            {
                "expression": VISIBLE,
                "contextId": made["executionContextId"],
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=15,
        )
        self._alive()
        details = reply.get("exceptionDetails")
        if details:
            thrown = details.get("exception", {})
            raise JavaScriptError(thrown.get("description") or details.get("text", "error"))
        return reply.get("result", {}).get("value") or ""

    async def _sent(self, method: str, params: dict | None, timeout: float) -> dict:
        return await self._send(method, params, timeout=timeout)

    async def screenshot(self) -> bytes:
        """The screenshot the plan asks for; the visible part as PNG when it asks none."""
        return await capture(self._sent, self.plan.screenshot if self.plan else None)

    async def pdf(self) -> bytes:
        return await print_pdf(self._sent, self.plan.pdf)

    async def refresh(self, url: str) -> bool:
        """Ready a tab that still holds its last page for a request to `url`, without the
        trip through about:blank: the page is held where it is, what the next page could read
        of it is cleared, its timers too, it stops loading, and the navigation replaces the
        rest. The same address again is a new load all the same; only one with a fragment
        would be a jump within the page, so that page is emptied first. False when the page
        does not answer: the tab is of no use."""
        script = f"{_STAY}; {_FORGET}; {_QUIET}; location.href"
        tell = {"expression": script, "returnByValue": True}
        outcomes = await asyncio.gather(
            self._send("Runtime.evaluate", tell, timeout=2),
            self._send("Page.stopLoading", timeout=2),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, ProtocolError):
                continue  # The document is being replaced: emptied below.
            if isinstance(outcome, (LeanpageError, TimeoutError)):
                return False
            if isinstance(outcome, BaseException):
                raise outcome
        told = outcomes[0]
        here = told.get("result", {}).get("value") if isinstance(told, dict) else None
        if isinstance(here, str) and not ("#" in url and _address(here) == _address(url)):
            self.leftover = True
            return True
        try:
            await self.empty()
        except (LeanpageError, TimeoutError):
            return False
        return True

    async def empty(self) -> None:
        """Drop the page it holds: its memory, timers and connections. Then it can wait."""
        self._begin(None)
        if self.dirty:
            # sessionStorage belongs to the tab and would be seen by the next page of the
            # same site; window.name by any next page. It has to be gone before the page
            # is, hence one call after the other.
            forget = {"expression": _FORGET}
            with contextlib.suppress(ProtocolError):
                await self._send("Runtime.evaluate", forget, timeout=2)
            reply = await self._send("Page.navigate", {"url": "about:blank"}, timeout=3)
            if reply.get("errorText"):
                raise NavigationError(reply["errorText"])
            # Chromium confirms the navigation before the empty page has loaded. A navigation
            # started in that gap can stall for good after a page with a heavy teardown, as
            # github.com has; so the tab counts as empty only once that page has loaded.
            loader = reply.get("loaderId")
            if loader:
                async with compat.timeout(2):
                    while "load" not in self.reached.get(loader, ()):
                        self.changed.clear()
                        if "load" in self.reached.get(loader, ()):
                            break
                        await self.changed.wait()
            self.dirty = self.leftover = False

    async def close(self, *, target: bool = True) -> None:
        """Forget the tab; `target=False` when its context is disposed anyway, which closes
        it with no command of its own."""
        self.closed = True
        self.cancel_emptying()
        for remove in self._removers:
            remove()
        self._removers.clear()
        if self.har is not None:
            self.har.close()
            self.har = None
        closed = getattr(self.owner, "_tab_closed", None)
        if closed is not None:
            closed(self)
        if target and self.target and not self.cdp._closed:
            with contextlib.suppress(LeanpageError, TimeoutError):
                await self.cdp.send("Target.closeTarget", {"targetId": self.target}, timeout=5)
