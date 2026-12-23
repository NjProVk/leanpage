"""The shared Chromium behind every session: started on demand, restarted after a crash,
replaced when it has served enough pages or grown too large."""

import asyncio
import atexit
import contextlib
import logging
import os
import sys
from collections import Counter, deque
from dataclasses import dataclass, field, replace

from . import compat
from .chromium import Chromium
from .errors import BrowserClosedError, LeanpageError, ProtocolError
from .limits import TAB_MB

log = logging.getLogger("leanpage")

# What a server does not need: less background work, fewer processes, no traffic of
# Chromium's own through the session proxies.
_old_notice = False  # The outdated-browser warning is given once per process.

# Chrome lists three brands in one of six orders, chosen by its major version.
_BRAND_ORDERS = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))


def as_chrome(brands: list[dict]) -> list[dict]:
    """Chrome's brand list for a build that names only Chromium (Chrome for Testing does).

    Chrome reports a made-up brand, "Chromium" and "Google Chrome", in the order Chrome
    itself would use for that version. Other lists, such as Edge's, stay as they are.
    """
    names = [brand.get("brand") for brand in brands]
    if len(brands) != 2 or "Chromium" not in names or "Google Chrome" in names:
        return brands
    chromium = brands[names.index("Chromium")]
    made_up = brands[1 - names.index("Chromium")]
    try:
        major = int(chromium["version"].split(".")[0])
    except (KeyError, ValueError):
        return brands
    chrome = {"brand": "Google Chrome", "version": chromium["version"]}
    order = _BRAND_ORDERS[major % 6]
    listed: list[dict] = [{}, {}, {}]
    listed[order[0]], listed[order[1]], listed[order[2]] = made_up, chromium, chrome
    return listed


LEAN_ARGS = (
    "--no-startup-window",  # No idle tab, and so no renderer, while nothing is loading.
    # Headless reports an 800x600 screen by default, smaller than our 1366x768 window.
    "--screen-info={1920x1080}",
    "--disable-extensions",
    # Built-in extensions run one process per browser context: 40 sessions, 40 processes.
    "--disable-component-extensions-with-background-pages",
    "--disable-breakpad",
    "--disable-hang-monitor",
    "--disable-client-side-phishing-detection",
    "--disable-domain-reliability",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--disable-search-engine-choice-screen",
    "--disable-site-isolation-trials",
    "--no-pings",
    "--no-service-autorun",
    # A server has no camera, microphone or speakers, and a page can count them. These
    # stand-ins report what a desktop does before it is allowed to use them: one of each,
    # nameless. Asking for them is refused, as when a person says no.
    "--use-fake-device-for-media-stream",
    "--disable-features="
    + ",".join(
        (
            # Otherwise every proxied context keeps a connection to the default search engine
            # (google.com) open through the customer's proxy: PreconnectToSearch opens it,
            # and SearchEnginePreconnect2 (on by default since ~2025) keeps it alive with
            # retries and a ping every 27 s. Newer versions also ask www.google.com, for
            # each context, whether it may use AI Mode (/async/folae).
            "PreconnectToSearch",
            "SearchEnginePreconnect2",
            "AimEnabled",
            "AimServerRequestOnStartupEnabled",
            # Sessions are incognito contexts, where Chromium's "balanced" HTTPS-First mode
            # is on: an http:// site that has no https at all then fails with
            # ERR_BLOCKED_BY_CLIENT instead of loading. Sites that demand https (HSTS, or an
            # HTTPS record in their DNS) still get https.
            "HttpsFirstBalancedMode",
            "HttpsUpgrades",
            "IsolateOrigins",  # One renderer per tab instead of one per embedded site.
            "site-per-process",
            "PreloadTopChromeWebUI",  # Renderers for browser UI nobody will ever look at.
            # Both make Chromium start a new renderer process for every navigation in a tab
            # and keep the previous page in memory. A reused tab wants neither.
            "BackForwardCache",
            "ProactivelySwapBrowsingInstance",
            "WebUIOmniboxPopup",
            "Translate",
            "MediaRouter",
            "OptimizationHints",
            "AutofillServerCommunication",
            "CertificateTransparencyComponentUpdater",
            "InterestFeedContentSuggestions",
        )
    ),
)


def _env_flag(name: str) -> bool | None:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return None
    return value not in {"0", "false", "no", "off"}


def _default_proxy_relay() -> bool:
    """On where the relay can tell whose a connection is (Linux): elsewhere any program on
    the machine could use the proxy's login through it."""
    flag = _env_flag("LEANPAGE_PROXY_RELAY")
    return sys.platform.startswith("linux") if flag is None else flag


def _default_ttl() -> float:
    try:
        return max(0.0, float(os.environ["LEANPAGE_TAB_TTL"]))
    except (KeyError, ValueError):
        return 3.0


def _env_count(name: str) -> int | None:
    asked = os.environ.get(name, "").strip()
    return int(asked) if asked.isdigit() and int(asked) > 0 else None


def _env_amount(name: str) -> float | None:
    try:
        value = float(os.environ[name])
    except (KeyError, ValueError):
        return None
    return value if value > 0 else None


def _default_pages() -> int:
    from .limits import default_pages  # A container's CPU quota and memory limit count.

    return _env_count("LEANPAGE_MAX_PAGES") or default_pages()


# LEANPAGE_EXPERIMENTAL_SPREAD=1 (or configure(experimental_spread=True)): browsers="auto",
# this linger and imageless become the defaults, for a proxy checker's session per proxy.
_SPREAD_LINGER = 5.0


def _experimental_spread() -> bool:
    return bool(_env_flag("LEANPAGE_EXPERIMENTAL_SPREAD"))


def _default_linger() -> float:
    try:
        return max(0.0, float(os.environ["LEANPAGE_LINGER"]))
    except (KeyError, ValueError):
        return _SPREAD_LINGER if _experimental_spread() else 0.0


def _auto_browsers() -> int:
    """browsers="auto": at most this many. Each browser process does its own work on one
    core; half the cores this process may use, up to four, leaves the rest to renderers."""
    from .limits import cgroup_limits, host_cpus

    cpus = host_cpus()
    quota, _memory = cgroup_limits()
    if quota is not None:
        cpus = min(cpus, int(quota))
    return max(1, min(4, cpus // 2))


def _default_imageless() -> bool:
    chosen = _env_flag("LEANPAGE_IMAGELESS")
    return _experimental_spread() if chosen is None else chosen


def _spread_by_default() -> bool:
    chosen = os.environ.get("LEANPAGE_BROWSERS", "").strip()
    return chosen == "auto" or (not chosen and _experimental_spread())


def _env_browsers() -> int:
    if _spread_by_default():
        return _auto_browsers()
    return _env_count("LEANPAGE_BROWSERS") or 1


def _default_recycle_wait() -> float:
    try:
        return max(0.0, float(os.environ["LEANPAGE_RECYCLE_WAIT"]))
    except (KeyError, ValueError):
        return 60.0


@dataclass(frozen=True)
class Options:
    max_pages: int = field(default_factory=_default_pages)
    executable: str | None = None  # LEANPAGE_EXECUTABLE is read where the browser is found.
    headless: bool = True
    temp_dir: str | None = field(default_factory=lambda: os.environ.get("LEANPAGE_TEMP_DIR"))
    sandbox: bool | None = field(default_factory=lambda: _env_flag("LEANPAGE_SANDBOX"))
    args: tuple[str, ...] = ()
    tab_ttl: float = field(default_factory=_default_ttl)
    browsers: int = field(default_factory=_env_browsers)
    recycle_after: int | None = field(default_factory=lambda: _env_count("LEANPAGE_RECYCLE_AFTER"))
    max_memory_mb: float | None = field(
        default_factory=lambda: _env_amount("LEANPAGE_MAX_MEMORY_MB")
    )
    recycle_wait: float = field(default_factory=_default_recycle_wait)
    browser_url: str | None = field(
        default_factory=lambda: os.environ.get("LEANPAGE_BROWSER_URL") or None
    )
    # max_pages="auto": the limit follows the memory left, from max_pages to twice as many.
    adaptive: bool = field(
        default_factory=lambda: os.environ.get("LEANPAGE_MAX_PAGES", "").strip() == "auto"
    )
    # browsers="auto": another browser starts, up to `browsers`, while each one's process is
    # busy for most of a core and the machine has CPU left.
    spread: bool = field(default_factory=_spread_by_default)
    # Seconds a browser stays after its last session closed, for the next session to use.
    linger: float = field(default_factory=_default_linger)
    # Contexts with a tab, made ahead through leanpage's relay, for sessions with a proxy.
    spare_contexts: int = field(default_factory=lambda: _env_count("LEANPAGE_SPARE_CONTEXTS") or 0)
    # Fast-mode sessions get a browser that never requests images or web fonts (see
    # IMAGELESS_ARGS); a session that needs them later moves to an ordinary one.
    imageless: bool = field(default_factory=lambda: _default_imageless())
    # HTTP proxies with a login go through leanpage's relay, which logs in at once, and the
    # relay opens the tunnel to a new context's first page ahead.
    proxy_relay: bool = field(default_factory=_default_proxy_relay)


_options: Options | None = None


def options() -> Options:
    global _options
    if _options is None:
        _options = Options()
    return _options


def configure(**changes) -> None:
    """Process-wide engine settings. They apply to the next Chromium start.

    max_pages   tabs loading at the same time in one browser, across its sessions; more
                requests queue. Default: the CPU count, between 2 and 8; in a container
                its CPU quota counts, and a memory limit allows one tab per 250 MB
                above 300 MB.
                "auto": that number to start with, then fewer while memory runs short
                and more, up to twice as many, while requests wait and memory allows.
                Environment: LEANPAGE_MAX_PAGES.
    executable  path to Chrome/Chromium/Edge. Default: found automatically.
                Environment: LEANPAGE_EXECUTABLE.
    headless    False shows a window; needs a display.
    temp_dir    parent directory for the temporary profile. Default: the system one.
                Environment: LEANPAGE_TEMP_DIR.
    sandbox     None keeps Chromium's sandbox except as root on Linux, where it cannot
                start. False always adds --no-sandbox. Environment: LEANPAGE_SANDBOX=0.
    args        extra Chromium command-line switches.
    tab_ttl     seconds an emptied tab waits for the next request of its session before it
                is closed. Reusing a tab avoids starting a renderer process, which is most of
                a page load's overhead; a waiting tab holds about 55 MB. 0 closes tabs at
                once: every request then gets a new one. Default 3.
                Environment: LEANPAGE_TAB_TTL.
    browsers    Chromium processes per event loop, each with its own max_pages. A session
                uses the one with the fewest sessions, for its whole life; each starts when
                a session first needs it. Default 1. Environment: LEANPAGE_BROWSERS.
                "auto": one, and another (up to half the cores, at most 4) while every
                browser process is busy for most of a core and the machine has CPU left.
                A browser does its own work on one core: with a session per page, as a
                proxy checker opens, that core is what limits a single browser.
    imageless   True: a session whose first request is in fast mode, blocking images and
                web fonts, gets a browser where pages never request them (no pause, no round
                trip each). Such an image stays incomplete, with no load or error event. A
                session that needs them later (full mode, screenshot, pdf, visible, scroll,
                open()) moves once to an ordinary browser, its cookies carried over, as when
                a browser is replaced: a second browser for such a session. Default False.
                Environment: LEANPAGE_IMAGELESS=1.
    linger      seconds a browser stays after its last session closed: a session opened
                meanwhile uses it instead of starting another. Default 0: it stops at once.
                Environment: LEANPAGE_LINGER.
    experimental_spread   True: browsers="auto", linger=5 and imageless unless given. For
                a session per proxy, as a proxy checker opens; experimental, off by default.
                Environment: LEANPAGE_EXPERIMENTAL_SPREAD=1.
    spare_contexts  browser contexts kept ready, each with a tab, for sessions with a proxy
                (http, socks4, socks5): a new session takes one instead of waiting for a
                context, a window and a renderer to start. Each is used by one session only,
                then disposed. Its traffic goes through leanpage's relay on this machine.
                Default 0. Environment: LEANPAGE_SPARE_CONTEXTS.
    proxy_relay True: an HTTP proxy with a login goes through leanpage's relay on this
                machine, which sends the login with the first request (Chromium sends it
                only once the proxy asks: a round trip more for every new context, two when
                the proxy closes the connection as it asks), and the relay opens the tunnel
                to a new context's first https:// page while the context and its tab are
                made. A proxy that cannot be reached or refuses the login then ends the
                request before the page loads. A session with proxy_timeout goes through
                it with HTTP and SOCKS proxies without a login too. False: Chromium logs in
                to HTTP proxies itself, and the relay (still used for a SOCKS login, SOCKS4a
                and dns=) opens nothing ahead. Default True on Linux, where it turns away other
                users' connections; False elsewhere. Environment: LEANPAGE_PROXY_RELAY.
    recycle_after   page loads after which a browser is replaced by a new one, at a moment
                when none of its tabs is in use. Cookies are carried over. Default None: never.
                Environment: LEANPAGE_RECYCLE_AFTER.
    max_memory_mb   replace a browser whose processes use more than this many MB together,
                measured at most every 10 s when a page load ends (Linux and Windows).
                Default None: never. Environment: LEANPAGE_MAX_MEMORY_MB.
    recycle_wait    seconds a replacement waits for busy tabs, new requests held meanwhile,
                before it is put off and requests flow again. Default 60.
                Environment: LEANPAGE_RECYCLE_WAIT.
    browser_url a browser that runs elsewhere, used instead of starting one: its DevTools
                address, ws://... or http://host:9222. leanpage opens its own contexts there
                and leaves the browser running. Environment: LEANPAGE_BROWSER_URL.
    """
    global _options
    if "experimental_spread" in changes:  # Not kept: it sets the two that are.
        on = changes.pop("experimental_spread")
        changes.setdefault("browsers", "auto" if on else 1)
        changes.setdefault("linger", _SPREAD_LINGER if on else 0.0)
        changes.setdefault("imageless", on)
    unknown = changes.keys() - Options.__dataclass_fields__.keys()
    if unknown:
        raise TypeError(f"Unknown engine option(s): {', '.join(sorted(unknown))}")
    if "args" in changes:
        changes["args"] = tuple(changes["args"])
    if changes.get("max_pages") == "auto":
        from .limits import default_pages

        changes |= {"max_pages": default_pages(), "adaptive": True}
    elif "max_pages" in changes:
        changes["adaptive"] = False
    if changes.get("browsers") == "auto":
        changes |= {"browsers": _auto_browsers(), "spread": True}
    elif "browsers" in changes:
        changes["spread"] = False
    updated = replace(options(), **changes)
    if updated.max_pages < 1 or updated.tab_ttl < 0:
        raise ValueError("max_pages must be positive and tab_ttl not negative")
    if updated.browsers < 1:
        raise ValueError("browsers must be positive")
    if updated.linger < 0 or updated.spare_contexts < 0:
        raise ValueError("linger and spare_contexts must not be negative")
    if min(updated.recycle_after or 0, updated.max_memory_mb or 0, updated.recycle_wait) < 0:
        raise ValueError("recycle_after, max_memory_mb and recycle_wait must not be negative")
    # 0 means off, as it does in the environment.
    _options = replace(
        updated,
        recycle_after=updated.recycle_after or None,
        max_memory_mb=updated.max_memory_mb or None,
    )


_background: set[asyncio.Task] = set()


def spawn(awaitable) -> asyncio.Task:
    """Best-effort cleanup that must not be lost when its caller is cancelled."""
    task = asyncio.ensure_future(awaitable)
    _background.add(task)
    task.add_done_callback(_finished)
    return task


def _finished(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled():
        task.exception()  # Retrieved: a failed cleanup of something already gone is fine.


def settled() -> bool:
    """True when no background cleanup is still running. For tests and orderly shutdowns."""
    return not _background


# A reply to create() is waited for this long (seconds), if only to undo what it brings.
_LATEST_REPLY = 600.0


async def create(cdp, method: str, params: dict, undo) -> dict:
    """Create a browser object. If we are cancelled before the reply, or it takes longer than
    a command may, undo it on arrival.

    Without this a cancelled request could leave a tab nobody knows the id of.
    """
    task = asyncio.ensure_future(cdp.send(method, params, timeout=_LATEST_REPLY))
    try:
        async with compat.timeout(cdp.timeout):
            return await asyncio.shield(task)
    except (asyncio.CancelledError, TimeoutError):

        def late(done: asyncio.Task) -> None:
            if not done.cancelled() and done.exception() is None and not cdp._closed:
                spawn(cdp.send(*undo(done.result()), timeout=5))

        task.add_done_callback(late)
        raise


# Memory is measured at most this often (seconds): reading every process's accounts costs a
# few milliseconds of a worker thread, and a browser grows over minutes, not seconds.
_MEASURE_EVERY = 10.0
_MEASURABLE = sys.platform == "win32" or sys.platform.startswith("linux")
# A replacement put off because tabs stayed busy is retried after a pause that doubles each
# time, so that a page kept open for hours does not hold up requests again and again.
_LONGEST_PAUSE = 3600.0

# A tab given back keeps its page this long (seconds): a request of its context that comes
# sooner navigates it straight on, without the trip through about:blank. One nobody came for
# is emptied then, in the background.
_EMPTY_AFTER = 0.1

# A browser for fast-mode sessions, which block images and web fonts anyway: the page never
# asks for them, where blocking costs a pause and a round trip each (about 1 ms of CPU).
# What a page sees differs: such an image stays incomplete, with no load or error event.
IMAGELESS_ARGS = ("--blink-settings=imagesEnabled=false", "--disable-remote-fonts")

_ADAPT_EVERY = 1.0  # Seconds between looks at the memory and CPU, with max_pages="auto".
# max_pages="auto" and the CPU: busy above _CPU_FULL for _CPU_HOT_LOOKS looks in a row, a tab
# is taken away, down to half the start; a tab is added only while the CPU is below _CPU_ROOM
# and the browser process, which does its work on one core, uses less than _BROWSER_FULL.
_CPU_FULL = 0.95
_CPU_HOT_LOOKS = 3
_CPU_ROOM = 0.85
_BROWSER_FULL = 0.85
_BROWSER_CALM_LOOKS = 5  # A busy browser holds new tabs back for this many looks after it.


class _Slots(asyncio.Semaphore):
    """The engine's tab slots. Sessions give them back directly; the engine hears of it."""

    def __init__(self, value: int, returned):
        super().__init__(value)
        self._returned = returned

    def release(self) -> None:
        super().release()
        self._returned()


class Engine:
    """One Chromium of an event loop, shared by the sessions attached to it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, imageless: bool = False):
        self.imageless = imageless  # Its pages never request images or web fonts.
        self.loop = loop
        self.options = options()
        self._capacity = self.options.max_pages
        self.slots = _Slots(self._capacity, self._returned)
        self.lock = asyncio.Lock()
        self.sessions: set = set()
        self.closing: set[asyncio.Task] = set()
        self.chromium: Chromium | None = None
        self.cdp = None
        self.generation = 0  # Counts Chromium starts; contexts of an older one are gone.
        self.released = False  # Its last session has closed: it starts no Chromium again.
        self.pages = 0  # Page loads started, for stats().
        self.waiting = 0  # Requests queued for a tab.
        self._joined = 0  # Requests that joined that queue, ever; and that left it:
        self._left = 0  # the difference is how far from its turn a request is.
        self._turns: deque = deque(maxlen=32)  # When the latest ones got their tab.
        self.placing = 0  # Requests looking their proxy's place up (see Session._load).
        # The same queue by session and proxy: whose tab is worth keeping, whose is not.
        self.wanted: Counter = Counter()
        self.tabs = 0  # Tabs that exist in this Chromium: loading and parked.
        # Emptied tabs waiting for the next request of their context, oldest first.
        self.parked: dict[str, list] = {}
        # Tabs being emptied right now, as futures: a request for the same context waits the
        # few milliseconds for one of them rather than paying for a new renderer process.
        self.emptying: dict[str, list[asyncio.Future]] = {}
        self._reaper: asyncio.TimerHandle | None = None
        self._identity: asyncio.Task | None = None
        # A blank tab that lets Chrome make tabs outside any window (see _create_hidden).
        self._anchor: str | None = None
        self._anchoring = asyncio.Lock()
        self._hidden: set = set()  # Tabs outside a window, made or being made.
        # mode="http": the headers this Chrome sends, learnt when first needed (httpmode.py).
        self.http_templates: dict | None = None
        self.http_scripts: dict = {}  # fetch() by its shape: (request, preflight or None)
        self.http_learning = asyncio.Lock()
        self.since_start = 0  # Page loads given to the current Chromium.
        self.recycles = 0  # Replacements done on purpose: recycle_after, max_memory_mb.
        # Tabs started, and requests served by a tab another request had emptied: the
        # second is what saves starting a renderer each time.
        self.tabs_created = 0
        self.tabs_reused = 0
        self.memory: int | None = None  # Bytes, as last measured; None before that.
        self._measured = float("-inf")
        self._measuring: asyncio.Task | None = None
        # Requests take slots while this is set. A replacement clears it: new requests wait
        # while the slots in use come back, and the old browser is stopped.
        self._open = asyncio.Event()
        self._open.set()
        self._replacing: asyncio.Task | None = None
        self._drained: asyncio.Event | None = None  # Set when the last busy slot came back.
        self._failures = 0  # Replacements put off in a row.
        self._next_try = 0.0
        self._shrinking: asyncio.Task | None = None  # max_pages="auto" taking a slot away.
        self._adapting: asyncio.Task | None = None
        self._lingering: asyncio.TimerHandle | None = None  # When an idle browser stops.
        self.spares: list[tuple] = []  # (relay, context, tab) made ahead: see take_spare().
        self._sparing = 0  # Spares being made.
        # max_pages="auto": the CPU in use (0 to 1) and the browser process's cores, as last
        # seen; the looks in a row the CPU was full; whether a busy browser was mentioned.
        self.cpu_busy: float | None = None
        self.browser_cpu: float | None = None
        self._hot = 0
        self._browser_hot = 0  # Looks left before a tab may be added after a busy browser.
        self._told_busy = False

    @property
    def alive(self) -> bool:
        return self.cdp is not None and not self.cdp._closed

    @property
    def max_pages(self) -> int:
        """Tabs at once now: max_pages, or what max_pages="auto" made of it."""
        return self._capacity

    def _grow(self) -> None:
        self._capacity += 1
        asyncio.Semaphore.release(self.slots)  # A slot more; not one given back.

    def _shrink(self) -> None:
        """One slot fewer, taken as soon as one is free: no load is cut short."""
        if self._shrinking is not None:
            return

        async def take() -> None:
            await asyncio.Semaphore.acquire(self.slots)
            self._capacity -= 1
            if self._drained is not None and not self.in_use:
                self._drained.set()  # It was the last busy one, which a replacement awaits.

        self._shrinking = asyncio.ensure_future(take())
        self._shrinking.add_done_callback(self._shrunk)

    def _shrunk(self, task: asyncio.Task) -> None:
        self._shrinking = None
        if not task.cancelled():
            task.exception()

    def _adjust(
        self,
        left: tuple[int, int] | None,
        busy: float | None = None,
        browser: float | None = None,
    ) -> None:
        """One look at the memory and the CPU, for max_pages="auto"."""
        if not (self.in_use or self.waiting):
            self._hot = 0
            return
        self._hot = self._hot + 1 if busy is not None and busy >= _CPU_FULL else 0
        tab = TAB_MB << 20
        if left is not None and left[0] < max(2 * tab, left[1] // 10):
            if self._capacity > 1:
                self._shrink()
            return
        if self._hot >= _CPU_HOT_LOOKS:
            self._hot = 0
            # The machine has no CPU to spare, whoever uses it: fewer pages at once each
            # finish sooner, and fewer of them run into their timeout.
            if self._capacity > max(2, self.options.max_pages // 2):
                self._shrink()
            return
        if browser is not None and browser >= _BROWSER_FULL:
            self._browser_hot = _BROWSER_CALM_LOOKS
            if self.waiting and not self._told_busy:
                self._told_busy = True
                log.info(
                    "The browser process is busy for most of a core: more tabs would wait "
                    "inside it. A second browser helps: leanpage.configure(browsers=2)."
                )
        elif self._browser_hot:
            self._browser_hot -= 1
        if self._browser_hot:
            return
        if (
            self.waiting
            and left is not None
            and left[0] > 4 * tab
            and (busy is None or busy < _CPU_ROOM)
            and self._capacity < 2 * self.options.max_pages
            and self._shrinking is None
        ):
            self._grow()

    async def _adapt(self) -> None:
        from .limits import CpuMeter, memory_left

        meter = None
        while True:
            await asyncio.sleep(_ADAPT_EVERY)
            if not self.alive:
                continue
            chromium = self.chromium
            pid = chromium.process.pid if chromium and chromium.process else None
            if meter is None or meter.pid != pid:
                meter = CpuMeter(pid)  # A new browser: its own counters, from now.
                continue
            left = await asyncio.to_thread(memory_left)
            self.cpu_busy, self.browser_cpu = await asyncio.to_thread(meter.look)
            if self.options.adaptive:
                self._adjust(left, self.cpu_busy, self.browser_cpu)

    @property
    def in_use(self) -> int:
        """Slots taken: loads in flight, tabs being emptied, pages from `session.open()`."""
        return self._capacity - self.slots._value

    async def connect(self):
        if self.alive:
            return self.cdp
        async with self.lock:
            if self.alive:
                return self.cdp
            if self.released:  # Nobody is left to stop the browser this would start.
                raise BrowserClosedError("Session was closed during the request")
            await self._stop()  # A crashed Chromium still owns a process tree and a profile.
            chosen = self.options
            if chosen.browser_url:
                from .remote import RemoteChromium

                chromium: Chromium = RemoteChromium(chosen.browser_url)
            else:
                chromium = Chromium(
                    executable=chosen.executable,
                    headless=chosen.headless,
                    privacy=True,  # Never let WebRTC go around a session proxy.
                    mask_automation=True,
                    temp_dir=chosen.temp_dir,
                    window_size=(1366, 768),
                    sandbox=chosen.sandbox,
                    args=(*LEAN_ARGS, *(IMAGELESS_ARGS if self.imageless else ()), *chosen.args),
                )
            self.chromium = chromium
            try:
                cdp = await chromium.start()
            except BaseException:
                self.chromium = None
                await chromium.close()
                raise
            # Read in the background: the first tab is created meanwhile, not afterwards.
            self._identity = (
                asyncio.ensure_future(self._identify(chromium))
                if chosen.headless or chosen.browser_url
                else None
            )
            self.cdp = cdp
            self.generation += 1
            # The requests that hold a slot now are the first ones this browser loads.
            self.since_start = self.in_use
            if (self.options.adaptive or self.options.spread) and self._adapting is None:
                self._adapting = asyncio.ensure_future(self._adapt())
            self._refill()
            return cdp

    def _refill(self) -> None:
        """Make spare contexts in the background, up to `spare_contexts`."""
        if self.options.browser_url:
            return  # Its browser could not reach the relay on this machine.
        while self.alive and len(self.spares) + self._sparing < self.options.spare_contexts:
            self._sparing += 1
            spawn(self._make_spare(self.cdp))

    async def _make_spare(self, cdp) -> None:
        from .relay import Relay
        from .tab import Tab

        relay, tab, context = Relay(None), None, None
        try:
            address = await relay.start()
            made = await create(
                cdp,
                "Target.createBrowserContext",
                {"disposeOnDetach": True, "proxyServer": address, "proxyBypassList": "<-loopback>"},
                lambda result: (
                    "Target.disposeBrowserContext",
                    {"browserContextId": result["browserContextId"]},
                ),
            )
            context = made["browserContextId"]
            tab = Tab(cdp, context, None)
            deny = {"behavior": "deny", "browserContextId": context}
            await asyncio.gather(cdp.send("Browser.setDownloadBehavior", deny), tab.create())
            # What every request's tab needs once: done now, its renderer started meanwhile.
            # Not the Network domain: its first request is in a fresh context (Tab.fresh).
            await asyncio.gather(
                tab._send("Page.enable"),
                tab._send("Page.setLifecycleEventsEnabled", {"enabled": True}),
            )
            tab._applied = {"page": True}
        except (LeanpageError, TimeoutError, OSError) as exc:
            log.debug("A spare context could not be made: %r", exc)
            if context is not None and not cdp._closed:  # Its tab goes with it.
                dispose = {"browserContextId": context}
                spawn(cdp.send("Target.disposeBrowserContext", dispose, timeout=5))
            await relay.close()
            return
        finally:
            self._sparing -= 1
        if cdp is not self.cdp or not self.alive:  # Its browser went meanwhile.
            tab.closed = True
            await relay.close()
            return
        self.spares.append((relay, context, tab))

    def take_spare(self) -> tuple | None:
        """A context made ahead, its relay not yet told where to go, and its tab; or None."""
        if not self.spares:
            return None
        spare = self.spares.pop(0)
        self._refill()
        return spare

    def adopt(self, tab) -> None:
        """A spare's tab joins the tabs of the session that took it, parked for it."""
        self.tabs += 1
        self._park(tab)

    @staticmethod
    async def _identify(chromium: Chromium) -> dict | None:
        """Headless Chromium names itself in the User-Agent; report the regular product."""
        try:
            identity = await chromium.native_user_agent()
        except BrowserClosedError:
            return None  # Stopped or crashed meanwhile; a new start reads it again.
        except (LeanpageError, TimeoutError, KeyError) as exc:
            log.warning("Keeping the headless User-Agent: %r", exc)
            return None
        global _old_notice
        from .install import outdated  # It imports urllib.request, slow to import.

        warning = outdated(identity.get("userAgent", ""))
        if warning and not _old_notice:
            _old_notice = True
            log.warning(warning)
        metadata = identity.get("userAgentMetadata", {})
        for key in ("brands", "fullVersionList"):
            brands = metadata.get(key)
            if not brands:
                continue
            for brand in brands:
                # Headless Chrome and Chrome for Testing name themselves; Chrome does not.
                if "Headless" in brand.get("brand", "") or "for Testing" in brand.get("brand", ""):
                    brand["brand"] = "Google Chrome"
            metadata[key] = as_chrome(brands)
        return identity

    async def identity(self) -> dict | None:
        """The User-Agent override every tab gets, once it is known."""
        task = self._identity
        if task is None:
            return None
        try:
            return await asyncio.shield(task)  # One request being cancelled must not cancel it.
        except asyncio.CancelledError:
            if task.cancelled() and not compat.cancelling(asyncio.current_task()):
                return None  # The browser is being stopped; the request finds that out next.
            raise

    async def _stop(self) -> None:
        # Gone for everyone else from here on: what ends meanwhile (a spare context made, a
        # tab closed) finds no browser to put anything into.
        chromium, self.chromium = self.chromium, None
        cdp, self.cdp = self.cdp, None
        if self._reaper:
            self._reaper.cancel()
            self._reaper = None
        if self._adapting is not None:
            self._adapting.cancel()
            self._adapting = None
        if self._lingering is not None:
            self._lingering.cancel()
            self._lingering = None
        for tabs in self.parked.values():
            for tab in tabs:
                tab.cancel_emptying()
                tab.closed = True  # Gone with its Chromium; nothing to send.
        self.parked.clear()
        for futures in self.emptying.values():
            for handoff in futures:
                if not handoff.done():
                    handoff.set_result(None)
        self.emptying.clear()
        self.tabs = 0
        spares, self.spares = self.spares, []
        for relay, _context, tab in spares:
            tab.closed = True
            await relay.close()
        self._hidden.clear()
        anchor, self._anchor = self._anchor, None
        if anchor is not None and cdp is not None and not cdp._closed:
            # A browser that runs elsewhere keeps its tabs when we go: this one is ours.
            with contextlib.suppress(LeanpageError, TimeoutError):
                await cdp.send("Target.closeTarget", {"targetId": anchor}, timeout=2)
        self.memory = None
        identity, self._identity = self._identity, None
        if identity is not None and not identity.done():
            identity.cancel()  # It talks to the browser that is about to go.
            await asyncio.gather(identity, return_exceptions=True)
        if chromium:
            try:
                await chromium.close()
            except Exception as exc:  # Its lock is released; the next start sweeps the rest.
                log.warning("Chromium cleanup was incomplete: %r", exc)

    async def take_slot(self, key, near=None, lead: float = 1.0) -> None:
        """Wait for a tab. `near`, if given, is called once this request is about `lead`
        seconds from its turn, judging by how fast tabs came free lately (at once when one
        is free): for what should be ready when the tab is, the tunnel to the page's site."""
        self.waiting += 1
        self.wanted[key] += 1
        joined, self._joined = self._joined, self._joined + 1
        watch = asyncio.ensure_future(self._nearing(joined, near, lead)) if near else None
        turnover = False  # This request waited for a tab that another one gave back.
        try:
            while True:
                self._consider()
                await self._open.wait()
                turnover = turnover or self.slots.locked()
                try:
                    await self.slots.acquire()
                except asyncio.CancelledError:
                    # A slot handed to us just now goes back without release(): if it was
                    # the last one a replacement waited for, nothing else would say so.
                    if self._drained is not None and not self.in_use:
                        self._drained.set()
                    raise
                if self._open.is_set():
                    break
                # A replacement began while this request queued: its turn comes after it.
                self.slots.release()
        finally:
            self.waiting -= 1
            self._left += 1
            self.wanted[key] -= 1
            if not self.wanted[key]:
                del self.wanted[key]
            if watch is not None:
                watch.cancel()
        if turnover:  # The pace at which tabs come free; a free one at once says nothing of it.
            self._turns.append(self.loop.time())
        self.pages += 1
        self.since_start += 1

    async def _nearing(self, joined: int, near, lead: float) -> None:
        while True:
            ahead = joined - self._left  # Requests before this one, still waiting.
            free = self.slots._value
            if ahead < free:
                break
            turns = self._turns
            if len(turns) > 1 and turns[-1] > turns[0]:
                pace = (turns[-1] - turns[0]) / (len(turns) - 1)  # Between two turns.
                # The next turn is due within a pace of the last one, and not before now.
                since = min(self.loop.time() - turns[-1], pace)
                wait = (ahead + 1 - free) * pace - since
                if wait <= lead:
                    break
                # At most half the time left: a pace that quickens is caught in time, and a
                # long queue wakes a few times each, not four times a second.
                await asyncio.sleep(min(wait - lead, max(0.25, (wait - lead) / 2)))
            else:
                await asyncio.sleep(0.25)  # No pace known yet: tabs have not come free twice.
        try:
            near()
        except Exception as error:  # What it starts is an optimisation, never a failure.
            log.debug("Work before a tab failed: %r", error)

    def _returned(self) -> None:
        """A slot came back: a load ended, a page closed, or a request let its turn pass."""
        if self._drained is not None:
            if not self.in_use:
                self._drained.set()
            return
        if self._replacing is not None or not self.alive:
            return
        now = self.loop.time()
        if _MEASURABLE and self._measuring is None and now >= self._measured + _MEASURE_EVERY:
            self._measured = now
            self._measuring = spawn(self._measure(self.chromium))
        self._consider()

    def _due(self) -> str | None:
        """Why the running browser should be replaced, if it should."""
        chosen = self.options
        if chosen.recycle_after and self.since_start >= chosen.recycle_after:
            return f"{self.since_start} pages"
        limit = chosen.max_memory_mb
        if limit and self.memory is not None and self.memory > limit * 1048576:
            return f"growing to {self.memory / 1048576:.0f} MB"
        return None

    def _consider(self) -> None:
        """Begin a replacement if one is due and now is a moment to try."""
        if self._replacing is not None or not self.alive:
            return
        reason = self._due()
        if reason is None or (self.in_use and self.loop.time() < self._next_try):
            return  # A try that found tabs busy for too long waits for a quiet moment.
        self._open.clear()  # Before any other request can take a slot.
        self._replacing = spawn(self._replace(reason))

    async def _measure(self, chromium: Chromium) -> None:
        try:
            used = await asyncio.to_thread(chromium.memory)
        except Exception as exc:  # A failed measurement must not fail a page load.
            log.debug("Could not measure Chromium's memory: %r", exc)
            used = None
        finally:
            self._measuring = None
        if chromium is self.chromium and self.alive:
            self.memory = used
            self._consider()

    async def _replace(self, reason: str) -> None:
        """Stop Chromium once no slot is in use; the next request starts a new one.

        A page a user has open is never closed under them: if slots stay busy for longer
        than `recycle_wait`, requests flow again and the replacement is tried later.
        """
        try:
            if self.in_use:
                patience = self.options.recycle_wait
                self._drained = drained = asyncio.Event()
                try:
                    async with compat.timeout(patience):
                        await drained.wait()
                except TimeoutError:
                    self._failures += 1
                    pause = max(patience, 1.0) * 2 ** min(self._failures - 1, 12)
                    self._next_try = self.loop.time() + min(pause, _LONGEST_PAUSE)
                    log.info(
                        "Replacing Chromium after %s is put off: %d tab(s) still busy after %g s",
                        reason,
                        self.in_use,
                        patience,
                    )
                    return
                finally:
                    self._drained = None
            self._failures = 0
            log.info("Replacing Chromium after %s", reason)
            # Each session reads its cookies now; its contexts in the new browser get them.
            kept = await asyncio.gather(
                *(session._snapshot() for session in tuple(self.sessions)),
                return_exceptions=True,
            )
            for outcome in kept:
                if isinstance(outcome, Exception):
                    log.warning("Cookies of a session were not carried over: %r", outcome)
            async with self.lock:
                await self._stop()
            self.recycles += 1
            self.since_start = 0
        finally:
            self._replacing = None
            self._open.set()

    def _gone(self, tab) -> None:
        if tab.cdp is self.cdp:  # A tab of an earlier Chromium was never counted here.
            self.tabs -= 1
        if tab in self._hidden:
            self._hidden.discard(tab)
            self._drop_anchor()

    def _drop_anchor(self) -> None:
        """The anchor goes with the last tab outside a window: until the next, it would only
        hold a renderer's memory."""
        if self._hidden or self._anchor is None or self.cdp is None or self.cdp._closed:
            return
        anchor, self._anchor = self._anchor, None
        spawn(self.cdp.send("Target.closeTarget", {"targetId": anchor}, timeout=5))

    async def checkout(self, context: str, make, drawn: bool = True):
        """A tab for this context: one that is parked for it, or a new one from `make()`.
        A request that renders (`drawn`) never gets a hidden tab."""
        waiting = self.parked.get(context)
        while waiting:
            # The most recently used: the others may age out.
            index = next(
                (i for i in range(len(waiting) - 1, -1, -1) if not (drawn and waiting[i].hidden)),
                None,
            )
            if index is None:
                break
            tab = waiting.pop(index)
            if not waiting:
                self.parked.pop(context, None)
            tab.cancel_emptying()  # Its page, if it still has one, is replaced by the next.
            if tab.reusable:
                self.tabs_reused += 1
                return tab
            self._gone(tab)
            spawn(tab.close())
        returning = self.emptying.get(context)
        if returning:
            handoff = returning.pop(0)
            if not returning:
                del self.emptying[context]
            try:
                tab = await asyncio.shield(handoff)
            except asyncio.CancelledError:
                handoff.add_done_callback(self._unclaimed)  # Nobody is waiting for it now.
                raise
            if tab is not None and tab.reusable and drawn and tab.hidden:
                self._park(tab)  # Of no use to this request; maybe to the next.
            elif tab is not None and tab.reusable:
                self.tabs_reused += 1
                return tab
        if self.tabs >= self._capacity:
            self._evict()  # Never more renderers than max_pages: a parked one makes room.
        tab = make()
        self.tabs += 1
        self.tabs_created += 1
        try:
            if tab.hidden:
                await self._create_hidden(tab)
            else:
                await tab.create()
        except BaseException:
            self._gone(tab)
            spawn(tab.close())
            raise
        return tab

    async def _create_hidden(self, tab) -> None:
        """A tab outside any window. Chrome makes one only while some window is open: when
        none is, a blank tab of the browser's own profile is opened, and kept while any tab
        outside a window is. A Chrome that makes none at all gets an ordinary tab."""
        self._hidden.add(tab)  # From now on: the anchor stays while this tab is made.
        with contextlib.suppress(ProtocolError):
            await tab.create()
            return
        if self._anchor is None and tab.cdp is self.cdp:
            async with self._anchoring:
                if self._anchor is None:
                    made = await create(
                        tab.cdp,
                        "Target.createTarget",
                        {"url": "about:blank", "background": True},
                        lambda result: ("Target.closeTarget", {"targetId": result["targetId"]}),
                    )
                    self._anchor = made["targetId"]
            with contextlib.suppress(ProtocolError):
                await tab.create()
                return
        tab.hidden = False
        self._hidden.discard(tab)
        self._drop_anchor()
        await tab.create()

    def _park(self, tab) -> None:
        tab.idle_since = self.loop.time()
        self.parked.setdefault(tab.context, []).append(tab)
        if tab.dirty:
            tab.emptying = self.loop.call_later(_EMPTY_AFTER, self._empty_parked, tab)
        due = tab.idle_since + self.options.tab_ttl
        if self._reaper is None or self._reaper.when() > due:
            if self._reaper is not None:
                self._reaper.cancel()
            self._reaper = self.loop.call_at(due, self._reap)

    def _empty_parked(self, tab) -> None:
        """Nobody came for this tab soon: its page goes, in the background, holding no slot.
        A request of its context meanwhile waits for it, as for one being emptied."""
        tab.emptying = None
        tabs = self.parked.get(tab.context)
        if not tabs or tab not in tabs:
            return
        tabs.remove(tab)
        if not tabs:
            del self.parked[tab.context]
        handoff = self.loop.create_future()
        self.emptying.setdefault(tab.context, []).append(handoff)
        task = asyncio.ensure_future(self._settle(tab, handoff))
        self.closing.add(task)
        task.add_done_callback(self._emptied)

    def discard(self, tab) -> None:
        """Close a tab a request took but cannot use; the request keeps its slot."""
        self._gone(tab)
        spawn(tab.close())

    def _unclaimed(self, handoff: asyncio.Future) -> None:
        tab = None if handoff.cancelled() else handoff.result()
        if tab is None:
            return
        if self._keeps(tab):
            self._park(tab)
        else:
            self._gone(tab)
            spawn(tab.close())

    def _evict(self) -> None:
        # A tab whose session has a request queued is the last one to give up.
        oldest = min(
            (tabs[0] for tabs in self.parked.values() if tabs),
            key=lambda tab: (tab.key in self.wanted, tab.idle_since),
            default=None,
        )
        if oldest is None:
            return
        tabs = self.parked[oldest.context]
        tabs.remove(oldest)
        if not tabs:
            del self.parked[oldest.context]
        self._gone(oldest)
        spawn(oldest.close())

    def give_back(self, tab, reusable: bool) -> None:
        """A request is over. A tab worth keeping is parked with its page, and its slot is
        free at once; any other is closed, and its slot is free once it is."""
        # When other sessions are queued and this one is not, its tab would be pushed out
        # by the next request anyway: closing it now saves emptying it first.
        crowded = self.waiting and tab.key not in self.wanted
        if reusable and not crowded and self._keeps(tab):
            # Parked before this function returns: the caller's very next request must
            # already find it.
            tab.rest()
            self._park(tab)
            self.slots.release()
            return
        task = asyncio.ensure_future(self._settle(tab, None))
        self.closing.add(task)
        task.add_done_callback(self._dismissed)

    def _keeps(self, tab) -> bool:
        return (
            self.options.tab_ttl > 0
            and tab.cdp is self.cdp
            and tab.reusable
            and not getattr(tab.owner, "_closed", False)
            and self._replacing is None  # Its browser is about to go: no use emptying it.
        )

    async def _settle(self, tab, handoff: asyncio.Future | None) -> None:
        if handoff is None:
            self._gone(tab)
            await tab.close()
            return
        kept = False
        try:
            # The session may have closed since the tab was given back. Its context is
            # then gone, and a command to the tab would wait for an answer that never comes.
            if self._keeps(tab):
                await tab.empty()
                kept = self._keeps(tab)
        except (LeanpageError, TimeoutError):
            pass
        finally:
            listed = self.emptying.get(tab.context, [])
            claimed = handoff not in listed  # A request took it and is waiting for the tab.
            if not claimed:
                listed.remove(handoff)
                if not listed:
                    self.emptying.pop(tab.context, None)
            if claimed and not handoff.done():
                handoff.set_result(tab if kept else None)
            elif kept:
                self._park(tab)
        if not kept:
            self._gone(tab)
            await tab.close()

    def _reap(self) -> None:
        """Close tabs nobody came back for."""
        self._reaper = None
        now = self.loop.time()
        ttl = self.options.tab_ttl
        soonest = None
        for context in tuple(self.parked):
            tabs = self.parked[context]
            while tabs and tabs[0].idle_since + ttl <= now:
                tab = tabs.pop(0)
                self._gone(tab)
                spawn(tab.close())
            if not tabs:
                del self.parked[context]
            elif soonest is None or tabs[0].idle_since < soonest:
                soonest = tabs[0].idle_since
        if soonest is not None:
            self._reaper = self.loop.call_later(max(0.05, soonest + ttl - now), self._reap)

    def forget(self, contexts) -> None:
        """A session is closing: its parked tabs go with its contexts, which the session
        disposes, and that closes them: no command of their own. Except a tab outside any
        window: disposing its context leaves it and its renderer process running."""
        for context in contexts:
            for tab in self.parked.pop(context, ()):
                self._gone(tab)
                # A tab outside any window outlives its context, renderer and all: closed.
                spawn(tab.close(target=tab.hidden))

    def _dismissed(self, task: asyncio.Task) -> None:
        self.closing.discard(task)
        self.slots.release()
        if not task.cancelled():
            task.exception()

    def _emptied(self, task: asyncio.Task) -> None:
        self.closing.discard(task)  # A parked tab held no slot while it was emptied.
        if not task.cancelled():
            task.exception()

    @property
    def busy(self) -> bool:
        """Its browser process used most of a core at the last look."""
        return self.browser_cpu is not None and self.browser_cpu >= _BROWSER_FULL

    async def release(self, session) -> None:
        self.sessions.discard(session)
        if self.sessions:
            return
        if self.options.linger > 0 and self.alive and self._replacing is None:
            # A proxy checker closes a session and opens the next a moment later: that
            # one finds this browser running instead of waiting for a new one.
            if self._lingering is not None:
                self._lingering.cancel()
            self._lingering = self.loop.call_later(self.options.linger, self._linger_over)
            return
        await self._release()

    def _linger_over(self) -> None:
        self._lingering = None
        if not self.sessions:
            spawn(self._release())

    async def _release(self) -> None:
        """Stop the browser of an engine nobody uses, and forget the engine."""
        replacing = self._replacing
        if replacing is not None:  # Nobody is left to use a new browser.
            replacing.cancel()
            await asyncio.gather(replacing, return_exceptions=True)
        async with self.lock:
            if self.sessions:
                return  # A new session arrived while we waited: keep its browser.
            if self.closing:
                await asyncio.gather(*tuple(self.closing), return_exceptions=True)
            await self._stop()
        engines = _engines.get(self.loop, [])
        if not self.sessions and self in engines:
            engines.remove(self)
            self.released = True
            if not engines:
                del _engines[self.loop]

    def abandon(self) -> None:
        """No event loop any more: kill the tree and remove the profile synchronously."""
        chromium, self.chromium, self.cdp = self.chromium, None, None
        if chromium:
            with contextlib.suppress(Exception):
                chromium.kill()

    def snapshot(self) -> dict:
        chromium = self.chromium
        return {
            "running": self.alive,
            "imageless": self.imageless,
            "pid": chromium.process.pid if self.alive and chromium.process else None,
            "profile": str(chromium.profile_path) if self.alive else None,
            "sessions": len(self.sessions),
            "open_tabs": self.in_use,
            "idle_tabs": sum(len(tabs) for tabs in self.parked.values()),
            "queued": self.waiting,
            "max_pages": self._capacity,
            "pages_loaded": self.pages,
            "pages_since_start": self.since_start,
            "chromium_starts": self.generation,
            "recycles": self.recycles,
            "tabs_created": self.tabs_created,
            "tabs_reused": self.tabs_reused,
            "memory_mb": None if self.memory is None else round(self.memory / 1048576),
            # max_pages="auto" only: the CPU in use, 0 to 1, and the browser process's cores.
            "cpu_busy": None if self.cpu_busy is None else round(self.cpu_busy, 2),
            "browser_cpu": None if self.browser_cpu is None else round(self.browser_cpu, 2),
        }


# The engines of each event loop: one per browser, at most `browsers` of them.
_engines: dict[asyncio.AbstractEventLoop, list[Engine]] = {}


def engine_for_running_loop(imageless: bool = False) -> Engine:
    """The engine a new session of this loop attaches to: of the kind asked for (see
    IMAGELESS_ARGS), the one with the fewest sessions, or a new one while that one is in use
    and the loop has fewer than `browsers` of that kind."""
    loop = asyncio.get_running_loop()
    for stale in [known for known in _engines if known.is_closed()]:
        for engine in _engines.pop(stale):
            engine.abandon()  # Sessions left open when their loop ended.
    engines = _engines.setdefault(loop, [])
    kind = [engine for engine in engines if engine.imageless == imageless]
    # An engine without sessions is one being released: taking it keeps its browser.
    chosen = min(kind, key=lambda engine: len(engine.sessions), default=None)
    chosen_options = options()
    if chosen is None or (
        chosen.sessions and len(kind) < chosen_options.browsers and _another(kind)
    ):
        chosen = Engine(loop, imageless)
        engines.append(chosen)
    return chosen


def _another(engines: list[Engine]) -> bool:
    """With browsers="auto", whether one more browser would help: the machine has CPU left,
    and every browser has requests waiting for a tab or a process busy for most of a core.
    Pages that wait on slow proxies fill the tabs first; quick ones, the browser's core."""
    if not options().spread:
        return True
    machine = [engine.cpu_busy for engine in engines if engine.cpu_busy is not None]
    if machine and max(machine) >= _CPU_FULL:
        return False
    return all(engine.busy or engine.waiting for engine in engines)


def stats() -> list[dict]:
    """What each Chromium is doing right now: one entry per browser of each event loop.

    Normally that is one entry per browser in use (see `configure(browsers=...)`), or none
    while no session has made a request. Keys: running, pid, profile, sessions, open_tabs
    (loading now, and pages from `session.open()`), idle_tabs (emptied, waiting for their
    session's next request), queued, max_pages, pages_loaded, pages_since_start (since this
    Chromium started), chromium_starts (above 1 + recycles means Chromium died and was
    replaced), recycles (replaced on purpose: recycle_after, max_memory_mb), tabs_created and
    tabs_reused (a request served by a tab an earlier one emptied), memory_mb (what
    its processes use, measured at most every 10 s when a page load ends; None before the
    first measurement and where it cannot be measured).
    """
    return [engine.snapshot() for engines in tuple(_engines.values()) for engine in tuple(engines)]


@atexit.register
def _shutdown() -> None:
    for engines in tuple(_engines.values()):
        for engine in tuple(engines):
            engine.abandon()
    _engines.clear()
