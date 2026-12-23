"""`AsyncSession` and `Session`: page loads shaped like an HTTP client call.

    async with AsyncSession(proxy="http://user:password@host:8080", timeout=30) as session:
        response = await session.get("https://example.com")
        response.status_code, response.text

    with Session(proxy="http://user:password@host:8080", timeout=30) as session:
        response = session.get("https://example.com")

One hidden Chromium serves every session of the process. A session is an isolated browser
context with its own cookies, cache and proxy. A request takes a tab for one page load;
the tab is then emptied and kept briefly for the session's next request. Chromium starts
with the first request and is stopped, and its temporary profile removed, when the last
session closes.
"""

import asyncio
import contextlib
import functools
import inspect
import itertools
import json as json_module
import logging
import os
import queue
import threading
import time
from collections import Counter, OrderedDict
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urldefrag, urlencode, urlsplit

from . import compat
from .auto import needs_rendering
from .blocking import CONSENT, FAST_RESOURCES, TRACKERS, consent_cookies
from .blocks import MARKS, Seen, detect
from .engine import Engine, create, engine_for_running_loop, spawn
from .engine import options as engine_options
from .errors import (
    BrowserClosedError,
    LeanpageError,
    NavigationError,
    ProxyError,
    RequestTimeout,
    TrafficLimitExceeded,
)
from .extract import compile_spec, extract_html, typed
from .fingerprint import Fingerprint
from .httpmode import HttpClients, Store
from .integrations.otel import traced
from .keep import DevCache, keep_evidence, load_local, load_state, save_state
from .mobile import PHONE_SCALE, PHONE_SIZE, as_phone, geolocation_of
from .persona import LOCALES, Persona, geo_services, place_from, place_of
from .persona import apply as apply_persona
from .picture import pdf as pdf_params
from .picture import shot
from .proxy import Proxy
from .proxypool import ProxyPool
from .relay import PROXY_TIMEOUT, Relay, RelayError, Resolver
from .relay import key as relay_key
from .relay import needed as relay_needed
from .response import Response, decode
from .retry import RateLimit, Retry, is_transient
from .staticcache import StaticCache
from .staticcache import shared as shared_cache
from .syncpage import refuse_on_loop
from .tab import _MATCHES, BLOCKABLE, EARLY, LIFECYCLE, SCREEN, Plan, Tab, fold

if TYPE_CHECKING:
    from typing_extensions import Unpack

    from .options import ManyOptions, RequestOptions, SessionOptions

log = logging.getLogger("leanpage")

MODES = ("fast", "full", "raw", "status", "auto", "http")
# What a cookie needs to be set again exactly as it was (Storage.setCookies' fields).
_CARRIED_FIELDS = (
    "name",
    "value",
    "domain",
    "path",
    "expires",
    "httpOnly",
    "secure",
    "sameSite",
    "priority",
    "sourceScheme",
    "sourcePort",
    "partitionKey",
)
_AUTO_HOSTS = 4096  # Site sections whose need for rendering a session remembers.
# Where each proxy sends from, for the "auto" settings: shared by every session of the
# process, and asked with this timeout for all the services together.
_PLACES: dict = {}  # (proxy, services) -> (when it expires, place); the oldest first
_PLACES_KEPT = 4096
_PLACES_GUARD = threading.Lock()  # Sessions on other loops (Session's thread) share it.
_PLACE_TIMEOUT = 5.0
# Seconds a place found is used (LEANPAGE_PLACE_TTL, 0: asked every time). A gateway that
# moves to another exit address under one URL, as rotating ones do every few minutes, gets
# the new place within this; a checker that opens many sessions per proxy still asks once.
_PLACE_TTL = 300.0
_NO_PLACE_TTL = 60.0  # A lookup that found nothing: asked again sooner.
# Lookups under way, by (loop, key): the sessions of a loop that ask at once share one.
_LOOKUPS: dict = {}
_FULL_RESOURCES = frozenset({"Image", "Media", "Font"})
# Contexts kept per session when it rotates through a large proxy pool. Each holds the
# cookies of one proxy; beyond this the least recently used idle one is dropped.
_MAX_CONTEXTS = 64
# Addresses remembered per session, as hashes (about 50 bytes each), to know what may be in
# its cache. Beyond this every page request is treated as a revisit: still correct, it
# merely adds one header. A collision has the same harmless effect.
_SEEN_LIMIT = 10_000
# Answers that say "not you": they count against the proxy that received them.
_REFUSED = frozenset({403, 407, 429})
_SESSION_OPTIONS = frozenset(
    {
        "proxy",
        "proxies",
        "headers",
        "timeout",
        "proxy_timeout",
        "verify",
        "mode",
        "wait_until",
        "block_resources",
        "block_urls",
        "fresh",
        "retry",
        "retries",
        "privacy",
        "fingerprint",
        "seed",
        "timezone",
        "locale",
        "state",
        "debug_dir",
        "dev_cache",
        "dev_cache_ttl",
        "max_bytes",
        "detect_blocks",
        "static_cache",
        "dns",
        "base_url",
        "rate_limit",
        "viewport",
        "impersonate",
        "auto_first",
        "consent",
        "geo",
        "geolocation",
        "mobile",
    }
)
_RENDER_ONLY = (
    "wait_for",
    "stop_when",
    "evaluate",
    "screenshot",
    "pdf",
    "viewport",
    "capture",
    "humanize",
    "shadow_dom",
    "scroll",
    "collect",
    "wait_for_response",
    "init_script",
)
# What Storage.setCookies accepts of a cookie record, such as one from `get_cookies()`.
_COOKIE_FIELDS = frozenset(
    {
        "name",
        "value",
        "url",
        "domain",
        "path",
        "secure",
        "httpOnly",
        "sameSite",
        "expires",
        "priority",
        "sourceScheme",
        "sourcePort",
        "partitionKey",
    }
)


def _one_of(name: str, value, alias_name: str, alias):
    """An option given under its own name or under another client's name, not as both."""
    if value is not None and alias is not None and value != alias:
        raise TypeError(f"{name} and {alias_name} are the same option; give only one")
    return value if value is not None else alias


def _cookies(cookies) -> tuple[tuple[tuple[str, str], ...], tuple[dict, ...]]:
    """Split `cookies` into plain name/value pairs and complete cookie records."""
    if cookies is None:
        return (), ()
    if isinstance(cookies, Mapping):
        return tuple((str(name), str(value)) for name, value in cookies.items()), ()
    records = []
    for cookie in cookies:
        if not isinstance(cookie, Mapping) or "name" not in cookie or "value" not in cookie:
            raise TypeError(
                "cookies must be a mapping of names to values, or a list of cookie records "
                "with name, value, and domain or url"
            )
        if not (cookie.get("domain") or cookie.get("url")):
            raise ValueError(f"The cookie {cookie['name']!r} needs a domain or a url")
        record = {key: value for key, value in cookie.items() if key in _COOKIE_FIELDS}
        if record.get("expires", 0) <= 0:
            record.pop("expires", None)  # A session cookie.
        records.append(record)
    return (), tuple(records)


def _has_selectolax() -> bool:
    try:
        import selectolax  # noqa: F401
    except ImportError:
        return False
    return True


def _scripts(value, name: str) -> tuple[str, ...]:
    """One script or a list of them, as JavaScript source."""
    if value is None:
        return ()
    scripts = (value,) if isinstance(value, str) else tuple(value)
    if not all(isinstance(script, str) and script.strip() for script in scripts):
        raise ValueError(f"{name} takes JavaScript source, or a list of sources")
    return scripts


# What a page keeps in localStorage, for a state file; at most this much per origin.
_LOCAL = """(() => { try {
  return [location.origin, Object.entries(localStorage)];
} catch (error) { return null; } })()"""
_LOCAL_LIMIT = 512 * 1024
_LOCAL_ORIGINS = 200


def _restoring(local: dict) -> str:
    """A script that puts a state file's localStorage back, in a document of an origin
    that has none yet: what the site has written since is never overwritten."""
    saved = json_module.dumps(local, ensure_ascii=False).replace("</", "<\\/")
    return (
        "(() => { const saved = " + saved + "; const items = saved[location.origin];"
        " if (!items) return; try { if (localStorage.length) return;"
        " for (const [key, value] of items) localStorage.setItem(key, value); }"
        " catch (error) {} })();"
    )


def _frames(value):
    """frames=: True (every frame loads), False (none) or "same-site"."""
    if value is True or value is False or value == "same-site":
        return value
    raise ValueError('frames must be True, False or "same-site"')


def _has_curl() -> bool:
    """curl_cffi is there, new enough for mode="http"."""
    from .httpmode import _curl

    try:
        _curl()
    except ImportError:
        return False
    return True


def _auto_first(value, mobile: bool) -> str:
    """How mode="auto" reads a page first: "http" without a tab where curl_cffi is
    installed, else "raw" through a tab."""
    if value not in (None, "http", "raw"):
        raise ValueError('auto_first must be "http", "raw" or None')
    if value == "http":
        if mobile:
            raise ValueError('auto_first="http" sends what desktop Chrome sends: not with mobile')
        if not _has_curl():
            raise ImportError('auto_first="http" needs curl_cffi: pip install "leanpage[http]"')
        return "http"
    if value is None and not mobile and _has_curl():
        return "http"
    return "raw"


def _persona(privacy, fingerprint, seed, timezone, locale):
    """(Persona or None, screen size, Fingerprint or None) for a session's privacy options."""
    if privacy not in {False, True, "extended"}:
        raise ValueError('privacy must be False, True or "extended"')
    if fingerprint is not None and not isinstance(fingerprint, Fingerprint):
        raise TypeError("fingerprint must be a leanpage.Fingerprint")
    for name, value in (("timezone", timezone), ("locale", locale)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} must be a non-empty string")
    profile = fingerprint
    if profile is None and privacy:
        protection = "extended" if privacy == "extended" else "standard"
        profile = Fingerprint.generate(seed, protection=protection)
    if profile is None:
        persona = Persona(timezone=None if timezone == "auto" else timezone, locale=locale)
        return (persona or None), SCREEN, None
    persona = Persona(
        timezone=profile.timezone if timezone in (None, "auto") else timezone,
        locale=locale or profile.locale,
        cores=profile.hardware_concurrency,
        script=profile.init_script(),
    )
    return persona, (profile.width, profile.height), profile


def _retrieved(future: asyncio.Future) -> None:
    """Take a background future's error: it is raised to whoever awaits it, if anyone."""
    if not future.cancelled():
        future.exception()


def _place_ttl() -> float:
    try:
        return max(0.0, float(os.environ.get("LEANPAGE_PLACE_TTL", "") or _PLACE_TTL))
    except ValueError:
        return _PLACE_TTL


def _known_place(key) -> dict | None:
    with _PLACES_GUARD:
        held = _PLACES.get(key)
        if held is None:
            return None
        if held[0] <= time.monotonic():
            del _PLACES[key]
            return None
        return held[1]


def _keep_place(key, place: dict) -> None:
    ttl = _place_ttl() if place else min(_place_ttl(), _NO_PLACE_TTL)
    if ttl <= 0:
        return
    now = time.monotonic()
    with _PLACES_GUARD:
        _PLACES.pop(key, None)
        while _PLACES and (len(_PLACES) >= _PLACES_KEPT or next(iter(_PLACES.values()))[0] <= now):
            del _PLACES[next(iter(_PLACES))]
        _PLACES[key] = (now + ttl, place)


def _looked_up(where, lookup: asyncio.Future) -> None:
    if _LOOKUPS.get(where) is lookup:
        del _LOOKUPS[where]
    if not lookup.cancelled():
        lookup.exception()  # Every waiter has it; none may be left to read it.


def _connect_agent(plan: Plan, identity: dict | None) -> str | None:
    """The User-Agent the page's requests carry, for a CONNECT the relay sends: Chromium's
    own names the headless browser."""
    given = plan.headers.get("user-agent") if plan.headers else None
    if given:
        return given[1]
    if identity and plan.mobile:
        identity = as_phone(identity) or identity
    return (identity or {}).get("userAgent") or None


def _target_of(url: str) -> tuple[str, int] | None:
    parts = urlsplit(url)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return relay_key(parts.hostname or "", port)


def _proxy_failure(error, url: str) -> LeanpageError | None:
    """The ProxyError for a connection the relay could not make, named as Chromium names
    the same failure without the relay; None for a proxy that asks for a login other than
    Basic, which Chromium answers itself. No ProxyError when this machine is at its limits."""
    if not isinstance(error, RelayError):
        return ProxyError(f"net::ERR_PROXY_CONNECTION_FAILED for {url}: {error!r}")
    if error.local:
        return LeanpageError(f"This machine could open no connection for {url}: {error}")
    if not error.reached:
        return ProxyError(f"net::ERR_PROXY_CONNECTION_FAILED for {url}: {error}")
    if error.status == 407:
        if not error.login:
            return None
        return ProxyError(f"The proxy rejected the credentials (407) for {url}")
    if error.status:
        return ProxyError(f"net::ERR_TUNNEL_CONNECTION_FAILED for {url}: {error}")
    return ProxyError(f"net::ERR_SOCKS_CONNECTION_FAILED for {url}: {error}")


def _of_another(failure, url: str) -> bool:
    """Whether it was another site's connection that failed, by the site's fault maybe, which
    says nothing of `url`. A proxy that is dead or refuses the login fails them all."""
    if not isinstance(failure, RelayError) or failure.dead or failure.local or failure.login:
        return False
    return failure.target is not None and failure.target != _target_of(url)


def _one_less(counter: Counter, key) -> None:
    """One down; the key goes with the last, as a session may go through proxies without end."""
    counter[key] -= 1
    if not counter[key]:
        del counter[key]


def _relayable(proxy: Proxy | None) -> bool:
    """Whether leanpage's relay can go through this proxy: for a spare context, say."""
    return proxy is not None and proxy.scheme in ("http", "socks4", "socks4a", "socks5", "socks5h")


def _statuses(value) -> frozenset[int] | None:
    """expect_status, checked: a status code or several, as a set; None for any."""
    if value is None:
        return None
    codes = (value,) if isinstance(value, int) else tuple(value)
    if not codes or not all(
        isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599
        for code in codes
    ):
        raise ValueError("expect_status takes a status code such as 200, or several")
    return frozenset(codes)


def _estimated(mode: str, headers: dict, tab: Tab) -> int:
    """Bytes of a raw or status load: the headers as written and, in raw mode, the body's
    declared length, or the length of what was read."""
    size = 17 + sum(len(name) + len(value) + 4 for name, value in headers.items())
    if mode == "raw":
        declared = headers.get("content-length", "")
        size += int(declared) if declared.isdigit() else len(tab.body or b"")
    return size


def _site(url: str) -> str:
    """scheme://host[:port]/ of an address: where a plain name/value cookie is set."""
    parts = urlsplit(url)
    host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}/"


def _positive(name: str, value) -> float:
    value = float(value)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _seconds(timeout) -> float:
    """The seconds of an attempt: requests' (connect, read) is one budget of both."""
    if isinstance(timeout, (tuple, list)):
        if len(timeout) != 2 or min(timeout) <= 0:
            raise ValueError("timeout takes seconds, or (connect, read), both positive")
        timeout = sum(timeout)
    return _positive("timeout", timeout)


def _proxy_seconds(proxy_timeout, timeout) -> float | None:
    """How long a proxy may say nothing: `proxy_timeout`, or the first of requests'
    (connect, read); None when neither is given."""
    connect = timeout[0] if isinstance(timeout, (tuple, list)) else None
    given = _one_of("proxy_timeout", proxy_timeout, "timeout=(connect, read)", connect)
    return None if given is None else _positive("proxy_timeout", given)


def _mode(value: str) -> str:
    if value not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}")
    return value


def _wait_until(value: str | None) -> str | None:
    if value is not None and value not in LIFECYCLE:
        raise ValueError(f"wait_until must be one of {sorted(LIFECYCLE)}")
    return value


def _blocked(kinds) -> frozenset | None:
    if kinds is None:
        return None
    chosen = frozenset(kinds)
    if not chosen <= BLOCKABLE:
        raise ValueError(f"block_resources must contain only {sorted(BLOCKABLE)}")
    return chosen


def _urls(patterns) -> tuple[str, ...] | None:
    if patterns is None:
        return None
    if isinstance(patterns, str):
        patterns = (patterns,)
    return tuple(str(pattern) for pattern in patterns)


def _viewport(size) -> tuple[int, int] | None:
    if size is None:
        return None
    width, height = (int(side) for side in size)
    if width < 1 or height < 1:
        raise ValueError("viewport must be (width, height) in positive pixels")
    return width, height


def _proxies(proxy, proxies) -> tuple[Proxy | None, ProxyPool | None]:
    source = proxy if proxy is not None else proxies
    if isinstance(source, dict):  # The requests/curl_cffi form.
        source = source.get("https") or source.get("http") or source.get("all")
    if source is None or source == "":
        return None, None
    if isinstance(source, ProxyPool):
        if not len(source):
            raise ValueError("The proxy pool is empty")  # Never a silent direct connection.
        return None, source
    if isinstance(source, str):
        return Proxy.lenient(source), None
    pool = ProxyPool(source)
    if not len(pool):
        raise ValueError("The proxy list is empty")
    return None, pool


class AsyncSession:
    """An isolated browser identity: its own cookies, cache and proxy.

    proxy            one proxy, a list of them, or a `ProxyPool` to rotate through.
                     "http://user:password@host:port", "host:port:user:password",
                     "socks5://user:password@host:port", "socks4a://host:port".
                     Chromium cannot log in to a SOCKS proxy or speak SOCKS4a: leanpage
                     then runs a small relay on 127.0.0.1 that does it.
                     `proxies={"https": ...}` also works. None means a direct connection.
    headers          sent with the page request itself, not with its subresources.
    timeout          seconds for one attempt. Waiting for a free tab is not counted.
                     (connect, read), as in requests, is one budget of both, and its first
                     number is `proxy_timeout`.
    proxy_timeout    seconds the proxy may take to be connected to, to log in and to answer
                     CONNECT, all together, before the request ends with `ProxyError`; a
                     page behind a proxy that answered keeps the whole `timeout`. leanpage's
                     relay keeps this limit, and with it HTTP and SOCKS proxies without a
                     login go through the relay too, where it is on (Linux, or
                     `leanpage.configure(proxy_relay=True)`). It does nothing for https://
                     proxies; in http mode it is curl's limit for a connection, the site's
                     TLS included. Default: 15 through the relay, else only `timeout`.
    verify           False accepts invalid TLS certificates.
    mode             how much of a browser each request uses ("auto": raw when the page
                     the server sends is complete, fast when a script must build it):
                     "fast"    the page's scripts run; it is read as soon as the HTML is parsed
                               and those scripts ran, without stylesheets, images, fonts, media
                               and trackers. Default.
                     "full"    the page is loaded completely; read at `load`.
                     "raw"     nothing is rendered: the bytes the server sent, fetched by the
                               browser's network stack with this session's cookies and proxy.
                     "status"  stops as soon as the status and headers arrived; the body is
                               never downloaded. For checking addresses.
                     "http"    the request this session's Chrome would send, sent without a
                               tab by curl_cffi: Chrome's TLS and HTTP/2 handshakes, its
                               headers in its order, the session's cookies both ways. Needs
                               `pip install "leanpage[http]"`. Per request, `fetch_from=` a
                               page address sends it as that page's script would, by fetch().
    wait_until       "load", "domcontentloaded", "networkidle", "commit" or "settled": the
                     DOM is parsed and then no element or text changed for half a second.
                     Default: "domcontentloaded" in fast mode, except for a request that takes
                     a screenshot or a PDF; "load" in full mode.
    block_resources  resource types that are never downloaded. Default: images, media and
                     fonts; in fast mode also stylesheets.
    block_urls       URL patterns (`*` and `?` wildcards) that are never requested.
                     Default: none; in fast mode `leanpage.TRACKERS`.
    fresh            True (default): an address this session has loaded before is asked for
                     again, like a page being refreshed, instead of being answered from the
                     browser's cache. Scripts and stylesheets still come from the cache.
                     False leaves it to the cache whenever the server allowed caching.
    cookies          sent from the first request on: {"name": "value"} for every site the
                     session visits, or cookie records with a domain, such as the list
                     another session's `get_cookies()` returned.
    allow_redirects  False: a redirect is returned as it is instead of being followed.
                     Default True. Also accepted as `follow_redirects` (httpx).
    retry            a number of extra attempts, or a `Retry` with your own rules.
                     Default: none. Also accepted as `retries`.
    rate_limit       page loads per second and host, or a `RateLimit` shared by sessions.
    viewport         (width, height) of the page in CSS pixels.
    base_url         prefix for addresses without a scheme: base_url="https://api.example.com/v1"
                     makes get("items") load https://api.example.com/v1/items.
    privacy          True: pages report a consistent generated profile: a WebGL graphics card
                     instead of the server's software renderer, a memory size, a CPU count, a
                     timezone and a language. "extended" also adds Canvas, Audio and WebGL
                     readback noise. `seed` makes the profile reproducible.
    fingerprint      your own `Fingerprint` profile instead of a generated one.
    timezone         the timezone pages report, such as "Europe/Berlin". "auto": the
                     timezone of the address the proxy sends from, looked up once per proxy
                     through that proxy (by default at ipinfo.io, then get.geojs.io, then
                     ip-api.com; LEANPAGE_GEO_URL names your own service first).
    locale           the language pages report and ask for, such as "de-DE".
    geo              "auto": timezone, language and location of where each proxy sends
                     from. A function of the proxy (a `Proxy`, None for a direct
                     connection) instead: the place without asking a service, a dict with
                     "timezone", "country" and "latitude"/"longitude", or None to ask the
                     services as "auto" does. For a local database of addresses, for proxies
                     that send from their own address (see docs/sessions.md).
    state            a JSON file for cookies: read when the session starts, written when it
                     closes. A login survives restarts of your program.
    debug_dir        a folder for evidence: for every failed load, unfinished page and
                     status of 400 or more, a subfolder with info.json, the HTML and a
                     screenshot. Environment: LEANPAGE_DEBUG_DIR.
    dev_cache        a folder that keeps every GET response, so a site is asked only once
                     while you write a parser; `dev_cache_ttl` seconds limits how old a
                     kept answer may be. For development, not for production.
    detect_blocks    experimental, off by default. True: each answer is checked for a bot
                     protection's or rate limit's page (Cloudflare, Akamai, DataDome, a
                     captcha, ...; see `leanpage.blocks`). `response.blocked` names it; such
                     an answer is retried like a failed one (`Retry.blocks`), and a pool's
                     proxy rests for that site only.
    dns              DNS servers to look names up with instead of the system's: "1.1.1.1",
                     ["1.1.1.1", "8.8.8.8:53"], or DNS over HTTPS, "https://.../dns-query".
                     For direct connections and SOCKS proxies, through the relay; an HTTP
                     proxy looks names up itself.
    static_cache     True, or a `StaticCache` shared by several sessions: scripts, styles,
                     fonts and images that their servers mark as never changing are kept in
                     memory and served to later page loads without a request. Kept per
                     proxy and per site of the page. Off by default.
    max_bytes        a traffic budget: once the session's responses have brought this many
                     bytes (see `Response.transferred`), it refuses to start more requests
                     with `TrafficLimitExceeded`. `stats()` shows what was spent.
    visible          True: every request reads only what a visitor sees as well (see the
                     request option `visible`).
    html             False: rendered pages come back without their HTML (see the request
                     option `html`).
    expect_status    the status codes worth rendering, for every request (see the request
                     option `expect_status`).
    impersonate      accepted for curl_cffi compatibility and ignored: this is a real Chromium.
    """

    def __init__(
        self,
        *,
        proxy=None,
        proxies=None,
        headers=None,
        timeout=30.0,
        proxy_timeout: float | None = None,
        verify: bool = True,
        mode: str = "fast",
        wait_until: str | None = None,
        block_resources=None,
        block_urls=None,
        fresh: bool = True,
        cookies=None,
        allow_redirects: bool | None = None,
        retry=None,
        rate_limit=None,
        viewport=None,
        base_url: str | None = None,
        impersonate=None,
        follow_redirects: bool | None = None,
        retries=None,
        privacy: bool | str = False,
        fingerprint: Fingerprint | None = None,
        seed: int | str | None = None,
        timezone: str | None = None,
        locale: str | None = None,
        state=None,
        debug_dir=None,
        dev_cache=None,
        dev_cache_ttl: float | None = None,
        max_bytes: int | None = None,
        detect_blocks=False,
        static_cache=None,
        dns=None,
        humanize: bool = False,
        shadow_dom: bool = False,
        visible: bool = False,
        html: bool = True,
        expect_status=None,
        mobile: bool = False,
        geolocation=None,
        auto_first: str | None = None,
        frames=True,
        block_consent: bool = False,
        init_script=None,
        geo=None,
        consent=None,
    ):
        self._mode = _mode(mode)
        # A person's input on open() pages, and a look around each page get() renders.
        self._humanize = bool(humanize)
        # With `seed`, each page and tab moves the mouse the same way on every run.
        self._seed = seed
        self._shadow_dom = bool(shadow_dom)  # Pages read with their open shadow roots.
        self._visible = bool(visible)  # Pages read as a visitor sees them, as well.
        self._html = bool(html)  # False: rendered pages come back without their HTML.
        self._expect_status = _statuses(expect_status)  # Others are read raw, at once.
        self._mobile = bool(mobile)  # Chrome on an Android phone instead of a desktop.
        self._auto_first = _auto_first(auto_first, self._mobile)
        if geo not in (None, "auto") and not callable(geo):
            raise ValueError(
                'geo takes "auto", or a function of a proxy that gives its place: '
                "timezone, language and location of the proxy"
            )
        self._geo = geo if callable(geo) else None  # Asked first: a local database.
        # What is taken from where each proxy sends from, asked once per proxy.
        wanted = geo is not None
        self._auto_place = {
            "timezone": timezone == "auto" or (wanted and timezone is None),
            "locale": locale == "auto" or (wanted and locale is None),
            "geolocation": geolocation == "auto" or (wanted and geolocation is None),
        }
        if self._auto_place["timezone"]:
            timezone = "auto"
        if locale == "auto":
            locale = None
        self._geolocation = None if geolocation == "auto" else geolocation_of(geolocation)
        self._seeds = itertools.count()
        self._wait_until = _wait_until(wait_until)
        self._blocked = _blocked(block_resources)
        self._block_urls = _urls(block_urls)
        self._frames = _frames(frames)
        self._block_consent = bool(block_consent)
        if consent not in (None, "reject"):
            raise ValueError('consent takes "reject": Google and YouTube are told no up front')
        self._consent = consent
        self._fresh = bool(fresh)
        # Hashes of addresses that may be in the browser's cache, oldest first.
        self._seen: dict[int, None] = {}
        self._proxy, self._pool = _proxies(proxy, proxies)
        self._headers = fold(headers)
        self._timeout = _seconds(timeout)
        self._proxy_timeout = _proxy_seconds(proxy_timeout, timeout)
        self._verify = verify
        self._retry = Retry.of(_one_of("retry", retry, "retries", retries))
        follow = _one_of("allow_redirects", allow_redirects, "follow_redirects", follow_redirects)
        self._follow = True if follow is None else bool(follow)
        self._cookie_pairs, self._cookie_records = _cookies(cookies)
        # (context, site) given the plain cookies; dropped with the context.
        self._seeded: set[tuple[str, str]] = set()
        # Cookies saved by `_snapshot` before the browser is restarted on purpose, per proxy;
        # the context made for that proxy in the new browser starts with them.
        self._carried: dict = {}
        if base_url is not None and urlsplit(base_url).scheme not in {"http", "https"}:
            raise ValueError("base_url must be an http(s) address")
        self._base_url = base_url
        self._rate = RateLimit.of(rate_limit)
        self._viewport = _viewport(viewport)
        self._persona, self._screen, self._profile = _persona(
            privacy, fingerprint, seed, timezone, locale
        )
        self._state = Path(state) if state else None
        # localStorage per origin, read from rendered pages while there is a state file.
        self._local: dict[str, list] = {}
        restore = ()
        if self._state is not None:
            _pairs, saved = _cookies(load_state(self._state))
            self._cookie_records = tuple(self._cookie_records) + tuple(saved)
            self._local = load_local(self._state)
            if self._local:
                restore = (_restoring(self._local),)
        self._init_scripts = restore + _scripts(init_script, "init_script")
        self._debug_dir = debug_dir or os.environ.get("LEANPAGE_DEBUG_DIR") or None
        self._dev_cache = DevCache(dev_cache, dev_cache_ttl) if dev_cache else None
        if max_bytes is not None and (
            isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0
        ):
            raise ValueError("max_bytes must be a whole number of bytes, 0 or more")
        self._max_bytes = max_bytes
        if detect_blocks is not None and not isinstance(detect_blocks, bool):
            if not callable(detect_blocks):
                raise ValueError("detect_blocks takes True, False or a function of a response")
        # True, or a function of a response that names a block (or returns None).
        self._detect_blocks = detect_blocks if callable(detect_blocks) else bool(detect_blocks)
        self._retired_seen = 0  # The last identity a sticky pool replaced that is dropped.
        if static_cache is True:
            static_cache = shared_cache()
        elif static_cache is False:
            static_cache = None
        if static_cache is not None and not isinstance(static_cache, StaticCache):
            raise TypeError("static_cache takes True or a StaticCache")
        self._static = static_cache
        self._resolver = Resolver(dns) if dns else None
        # Relays on 127.0.0.1 for what Chromium cannot do with a proxy itself, per proxy.
        self._relays: dict[Proxy | None, Relay] = {}
        self._relaying = asyncio.Lock()  # Starting one.
        # Tunnels opened ahead for a new context's first page, by context, until that page
        # is under way: (host and port, the tunnel). A refusal found there ends the request
        # before Chromium tries.
        self._aheads: dict[str, tuple[tuple[str, int], asyncio.Future]] = {}
        # Responses and the bytes they brought: in all, per mode and per proxy.
        self._traffic: dict = {"requests": 0, "received": 0, "modes": Counter(), "proxies": {}}
        self._auto_zone = any(self._auto_place.values())  # Something is asked per proxy.
        # mode="auto": (host, first path segment) -> whether its pages needed rendering.
        self._rendered_hosts: dict[tuple[str, str], bool] = {}
        self._engine: Engine | None = None
        self._contexts: OrderedDict[Proxy | None, str] = OrderedDict()
        # A new context's setup (downloads, cookies, permissions), until it is done.
        self._ready: dict[str, asyncio.Future] = {}
        self._busy: Counter = Counter()  # Requests and pages at work in each proxy's context.
        self._going: Counter = Counter()  # Attempts and lookups through each proxy.
        # The `proxy_timeout` of each attempt under way, by its proxy and its page's site.
        self._asked: dict[tuple, list[float | None]] = {}
        self._bound = 0
        self._lock = asyncio.Lock()
        self._tabs: set[Tab] = set()
        self._http = HttpClients()  # mode="http": curl_cffi clients, made when first used.
        self._pages: set = set()  # Pages from open(), each holding a tab slot until closed.
        self._ready_made: set[str] = set()  # Contexts from the engine's spares, behind the relay.
        self._used: set[str] = set()  # Contexts a tab has navigated in (see Tab.fresh).
        self._moving = asyncio.Lock()  # Leaving a browser without images (_leave_imageless).
        self._active = 0  # Requests under way, each on the engine it began with.
        self._leaving: asyncio.Task | None = None  # Releasing the browser it moved from.
        self._pinned = False  # leanpage's own probe (httpmode.py): it stays in its browser.
        self._idle = asyncio.Event()
        self._idle.set()
        self._closed = False
        self._closing: asyncio.Task | None = None

    def _next_seed(self) -> str | None:
        """The seed of the next page's or tab's mouse and keys, from the session's `seed`."""
        return None if self._seed is None else f"{self._seed}:{next(self._seeds)}"

    def _check_open(self) -> None:
        """End a request whose session was closed while it waited: for its turn, a pause
        before another attempt, the proxy's place, its context. close() has passed, so
        nobody would let go of what it makes from then on."""
        if self._closed:
            raise BrowserClosedError("Session was closed during the request")

    def _attach(self, imageless: bool = False) -> Engine:
        """The session's engine; the first call chooses it, `imageless` its kind."""
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        if self._engine is None:
            self._engine = engine_for_running_loop(imageless and engine_options().imageless)
            self._engine.sessions.add(self)
        elif self._engine.loop is not asyncio.get_running_loop():
            raise RuntimeError("Use an AsyncSession from one event loop only")
        return self._engine

    def _relayed(self, proxy: Proxy | None, since: float, error, url: str):
        """The error Chromium would give without the relay, for a failure through it: a
        name the session's DNS servers do not know, a direct connection that failed, or
        what the proxy refused."""
        relay = self._relays.get(proxy)
        if relay is None:
            return None
        if "SOCKS" in str(error).upper():
            names = [name for name, when in relay.unresolved.items() if when >= since]
            if names:
                return NavigationError(
                    f"net::ERR_NAME_NOT_RESOLVED for {url}: the DNS servers given do not "
                    f"know {names[-1]}"
                )
            if proxy is None:
                return NavigationError(f"net::ERR_CONNECTION_FAILED for {url}")
        if proxy is None:
            return None
        # This site's own failure; else the last one, should it hold for every site.
        for failure in (relay.failures.get(_target_of(url)), relay.failure):
            if failure is not None and failure[0] >= since and not _of_another(failure[1], url):
                return _proxy_failure(failure[1], url)
        return None

    def _refused_ahead(
        self, engine: Engine, cdp, proxy: Proxy | None, context: str | None, url: str, ahead
    ) -> None:
        """Raise the proxy's refusal of the tunnel opened `ahead` for this context's first
        page, if it has come and holds for this page: Chromium never tries what the proxy
        has just refused. The context, None before there is one, goes, unless another request
        works in it."""
        if ahead is None or not ahead.done() or ahead.cancelled():
            return
        failure = ahead.exception()
        if failure is None or _of_another(failure, url):
            return
        error = _proxy_failure(failure, url)
        if error is None:  # Another kind of login, which Chromium gives when asked.
            return
        self._aheads.pop(context, None)
        relay = self._relays.get(proxy)
        if relay is not None:
            relay.discard(ahead)  # A retry asks the proxy again.
        if context and self._busy[proxy] <= 1 and self._contexts.get(proxy) == context:
            self._drop(engine, cdp, proxy)
        raise error

    async def _place_known(
        self, placing, engine: Engine, cdp, proxy: Proxy | None, context, url: str, ahead
    ) -> Plan:
        """The plan with the place of `proxy`, which is asked through the proxy too: should
        its refusal of the tunnel opened `ahead` come first, that ends the request (see
        _refused_ahead)."""
        while not placing.done():
            first = {placing} if ahead is None or ahead.done() else {placing, ahead}
            await asyncio.wait(first, return_when=asyncio.FIRST_COMPLETED)
            self._refused_ahead(engine, cdp, proxy, context, url, ahead)
        return placing.result()

    async def _early_tunnel(self, engine: Engine, plan: Plan, proxy: Proxy | None):
        """For a proxy whose context is still to be made, what opens the tunnel to the page's
        site through its relay before the request has a tab; None where the relay does not
        carry the proxy, or spare contexts stand ready instead."""
        if (
            proxy is None
            or proxy in self._contexts
            or not engine.options.proxy_relay
            or engine.options.spare_contexts
        ):
            return None
        try:
            await self._server_for(proxy)  # Makes the relay of a proxy that goes through one.
        except LeanpageError:
            return None  # Raised again where the context is made.
        if self._relays.get(proxy) is None:
            return None
        return lambda: self._ahead(engine, proxy, plan)

    def _ahead(self, engine: Engine, proxy: Proxy | None, plan: Plan | None):
        """The tunnel to `plan`'s site through the relay of `proxy`, opened now for a new
        context's first page, as `_aheads` has it; None where there is none to open."""
        relay = self._relays.get(proxy)
        if proxy is None or plan is None or relay is None or relay.upstream is None:
            return None
        if not engine.options.proxy_relay:
            return None
        parts = urlsplit(plan.url)
        try:
            host, port = parts.hostname, parts.port or 443
        except ValueError:
            return None
        if parts.scheme != "https" or not host:
            return None  # An http:// address may turn into https:// on the way.
        known = engine._identity
        if known is not None and known.done() and not known.cancelled() and not known.exception():
            relay.agent = _connect_agent(plan, known.result())
            return relay_key(host, port), relay.ahead(host, port)

        async def opened():  # The browser is still starting: its User-Agent first.
            identity = await engine.identity()
            if self._relays.get(proxy) is not relay:  # Closed meanwhile, and nobody waits.
                raise asyncio.CancelledError
            relay.agent = _connect_agent(plan, identity)
            return await relay.ahead(host, port)

        task = asyncio.ensure_future(opened())
        task.add_done_callback(_retrieved)
        return relay_key(host, port), task

    async def _relay(self, proxy: Proxy | None) -> Relay:
        # One request at a time: two of a new session come here at once, and with a relay
        # each, the first one's would be forgotten, to listen for as long as the process runs.
        async with self._relaying:
            relay = self._relays.get(proxy)
            if relay is None:
                limit = functools.partial(self._limit_for, proxy) if proxy else None
                relay = Relay(proxy, self._resolver, limit)
                try:
                    await relay.start()
                    self._check_open()
                except BaseException:
                    await relay.close()
                    raise
                self._relays[proxy] = relay
            return relay

    async def _server_for(self, proxy: Proxy | None) -> str | None:
        """The proxy Chromium is given: the real one, or the relay that does for it what
        Chromium cannot (a SOCKS login, SOCKS4a, the caller's DNS, a `proxy_timeout`) or does
        a round trip later (an HTTP proxy's login, which Chromium sends only once asked)."""
        if relay_needed(proxy, self._resolver):
            if self._attach().options.browser_url:
                raise LeanpageError(
                    "A SOCKS login, SOCKS4a and dns= go through leanpage's relay on this "
                    "machine, which a browser elsewhere (browser_url) cannot reach"
                )
            return (await self._relay(proxy)).address
        options = self._attach().options
        if options.proxy_relay and _relayable(proxy) and not options.browser_url:
            http = proxy.scheme == "http"
            if self._proxy_timeout or (http and proxy.username is not None):
                relay = await self._relay(proxy)
                return relay.http_address if http else relay.address
        return proxy.server if proxy else None

    async def _curl_route(self, proxy: Proxy | None) -> str | None:
        """The proxy curl is given in http mode. curl logs in to SOCKS proxies itself;
        with the caller's DNS, it goes through the relay, which looks names up."""
        if self._resolver is not None and (proxy is None or proxy.scheme.startswith("socks")):
            return (await self._relay(proxy)).address.replace("socks5://", "socks5h://", 1)
        return proxy.curl if proxy else None

    async def _context(
        self, engine: Engine, cdp, proxy: Proxy | None, spare=False, plan: Plan | None = None
    ) -> str:
        """The browser context of `proxy`; a new one is taken from the engine's spares when
        `spare` allows (a rendered page: a status or raw read is cheaper without a window).
        The tunnel to `plan`'s site opens while a new one is made."""
        self._check_open()
        if self._bound != engine.generation:
            for gone, context in self._contexts.items():  # Dead with the Chromium they were in.
                self._forget(context)
                if not self._going[gone]:
                    self._close_relay(gone)
            self._contexts.clear()
            self._bound = engine.generation
        if proxy in self._contexts:
            self._contexts.move_to_end(proxy)
            return self._contexts[proxy]
        with self._through(proxy):  # A relay started for it goes again should it fail.
            return await self._new_context(engine, cdp, proxy, spare, plan)

    async def _new_context(
        self, engine: Engine, cdp, proxy: Proxy | None, spare: bool, plan: Plan | None
    ) -> str:
        async with self._lock:
            if proxy in self._contexts:
                return self._contexts[proxy]
            self._check_open()
            # Independent of each other: sent together, as a busy browser answers each one
            # only after its queue, and one after another they would wait in it in turn.
            setup = []
            ready_made = None
            if spare and _relayable(proxy) and proxy not in self._relays and engine.cdp is cdp:
                ready_made = engine.take_spare()
            if ready_made is not None:  # With its tab: the relay is told where to go.
                relay, context, tab = ready_made
                relay.upstream, relay.resolver = proxy, self._resolver
                relay.limit = functools.partial(self._limit_for, proxy)
                self._relays[proxy] = relay
                ahead = self._ahead(engine, proxy, plan)
                if ahead is not None:
                    self._aheads[context] = ahead
                self._ready_made.add(context)
                tab.owner, tab.proxy, tab.key, tab.relayed = self, proxy, (id(self), proxy), True
                engine.adopt(tab)
            else:
                params: dict = {"disposeOnDetach": True, "proxyServer": "direct://"}
                server = await self._server_for(proxy)
                if server:
                    params |= {"proxyServer": server, "proxyBypassList": "<-loopback>"}
                ahead = self._ahead(engine, proxy, plan)
                created = await create(
                    cdp,
                    "Target.createBrowserContext",
                    params,
                    lambda result: (
                        "Target.disposeBrowserContext",
                        {"browserContextId": result["browserContextId"]},
                    ),
                )
                context = created["browserContextId"]
                if ahead is not None:
                    self._aheads[context] = ahead
                setup.append(
                    cdp.send(
                        "Browser.setDownloadBehavior",
                        {"behavior": "deny", "browserContextId": context},
                    )
                )
            cookies = list(self._cookie_records)
            if self._consent:  # Google's consent page never comes: the answer is there.
                cookies += consent_cookies(self._consent, time.time())
            cookies += self._carried.pop(proxy, None) or []
            if cookies:
                setup.append(
                    cdp.send(
                        "Storage.setCookies", {"cookies": cookies, "browserContextId": context}
                    )
                )
            if self._geolocation is not None or self._auto_place["geolocation"]:  # A yes.
                setup.append(
                    cdp.send(
                        "Browser.grantPermissions",
                        {"permissions": ["geolocation"], "browserContextId": context},
                    )
                )
            # Under way while the first tab opens; awaited before that tab navigates.
            ready = asyncio.ensure_future(asyncio.gather(*setup))
            ready.add_done_callback(_retrieved)
            self._ready[context] = ready
            if self._closed:  # Meanwhile: close() did not see this one.
                self._dispose(engine, cdp, context)
                self._close_relay(proxy)
                self._check_open()
            self._contexts[proxy] = context
            for old in tuple(self._contexts):
                if len(self._contexts) <= _MAX_CONTEXTS:
                    break
                if old != proxy and not self._busy[old]:
                    self._drop(engine, cdp, old)
            return context

    async def _context_ready(self, engine: Engine, cdp, proxy: Proxy | None, context: str) -> None:
        """Wait for a new context's setup; one that failed goes, its error raised here."""
        ready = self._ready.get(context)
        if ready is None:
            return
        await asyncio.wait({ready})
        if ready.cancelled():  # The context has gone (_forget_setup), and its session closed.
            raise BrowserClosedError("Session was closed during the request")
        self._ready.pop(context, None)
        error = ready.exception()
        if error is not None:
            if self._contexts.get(proxy) == context:
                self._drop(engine, cdp, proxy)
            raise error

    async def _setup_done(self, context: str) -> None:
        """Before a context's cookies are read: its setup, which sets some, is over."""
        ready = self._ready.get(context)
        if ready is not None:
            await asyncio.wait({ready})

    def _forget_setup(self, context: str) -> None:
        """A context goes, maybe before its setup is done: Chromium does not answer all that
        was asked for it then, and the wait would last until the command's timeout."""
        ready = self._ready.pop(context, None)
        if ready is not None:
            ready.cancel()

    def _forget_retired(self, engine: Engine) -> None:
        """Drop the browser contexts, cookies with them, of identities a sticky pool has
        replaced; one still at work goes when it is the oldest unused."""
        if self._pool._template is None:
            return
        self._retired_seen, gone = self._pool.retired_since(self._retired_seen)
        cdp = engine.cdp
        for proxy in gone:
            if proxy in self._contexts and not self._busy[proxy] and cdp is not None:
                self._drop(engine, cdp, proxy)

    def _drop(self, engine: Engine, cdp, proxy: Proxy | None) -> None:
        """The session is through with this proxy's context: it goes, its relay as well. A
        request that comes back to the proxy gets new ones."""
        self._dispose(engine, cdp, self._contexts.pop(proxy))
        self._close_relay(proxy)

    def _close_relay(self, proxy: Proxy | None) -> None:
        relay = self._relays.pop(proxy, None)
        if relay is not None:
            spawn(relay.close())

    @contextlib.contextmanager
    def _through(self, proxy: Proxy | None, plan: Plan | None = None):
        """An attempt or a lookup goes through `proxy`: its relay stays for as long, context
        or not. With the last of them goes a relay that has none: none was made in the end,
        or the browser it was in has been replaced. The `proxy_timeout` of an attempt at
        `plan` holds as long, for the connections to its site (_limit_for)."""
        self._going[proxy] += 1
        site = (proxy, _target_of(plan.url)) if plan is not None else None
        if site is not None:
            self._asked.setdefault(site, []).append(plan.proxy_timeout)
        try:
            yield
        finally:
            if site is not None:
                self._asked[site].remove(plan.proxy_timeout)
                if not self._asked[site]:
                    del self._asked[site]
            _one_less(self._going, proxy)
            if proxy not in self._contexts and not self._going[proxy]:
                self._close_relay(proxy)

    def _limit_for(self, proxy: Proxy, where: tuple[str, int] | None) -> float:
        """Seconds `proxy` may say nothing for a connection to `where`, (host, port): the
        longest that the requests to that site ask for, as Chromium does not say whose a
        connection is; the session's for other hosts."""
        asked = self._asked.get((proxy, where)) or [self._proxy_timeout]
        return max(PROXY_TIMEOUT if limit is None else limit for limit in asked)

    def _forget(self, context: str) -> None:
        """A context of this session's goes, or has gone: so does what was noted of it."""
        self._forget_setup(context)
        self._aheads.pop(context, None)
        self._seeded = {seeded for seeded in self._seeded if seeded[0] != context}
        self._used.discard(context)
        self._ready_made.discard(context)
        self._http.forget(context)

    def _dispose(self, engine: Engine, cdp, context: str) -> None:
        self._forget(context)
        engine.forget((context,))
        if engine.chromium is not None and engine.chromium.workers is not None:
            engine.chromium.workers.remove_context(context)
        if not cdp._closed:
            spawn(
                cdp.send("Target.disposeBrowserContext", {"browserContextId": context}, timeout=5)
            )

    def _address(self, url: str) -> str:
        if self._base_url and not urlsplit(url).scheme:
            url = self._base_url.rstrip("/") + "/" + url.lstrip("/")
        if urlsplit(url).scheme not in {"http", "https"}:
            raise ValueError("The URL must be http(s)")
        return url

    def _plan(self, method: str, url: str, options: dict) -> Plan:
        options = dict(options)
        options.pop("impersonate", None)
        params = options.pop("params", None)
        headers = options.pop("headers", None)
        data = options.pop("data", None)
        json = options.pop("json", None)
        timeout = options.pop("timeout", None)
        proxy_timeout = options.pop("proxy_timeout", None)
        mode = _mode(options.pop("mode", None) or self._mode)
        wait_until = _wait_until(options.pop("wait_until", None)) or self._wait_until
        wait_for = options.pop("wait_for", None)
        stop_when = options.pop("stop_when", None)
        verify = options.pop("verify", None)
        blocked = _blocked(options.pop("block_resources", None))
        block_urls = _urls(options.pop("block_urls", None))
        frames = _frames(options.pop("frames", self._frames))
        block_consent = bool(options.pop("block_consent", self._block_consent))
        fresh = options.pop("fresh", None)
        follow = _one_of(
            "allow_redirects",
            options.pop("allow_redirects", None),
            "follow_redirects",
            options.pop("follow_redirects", None),
        )
        follow_redirects = self._follow if follow is None else bool(follow)
        cookie_pairs, cookie_records = _cookies(options.pop("cookies", None))
        viewport = options.pop("viewport", None)
        evaluate = options.pop("evaluate", None)
        capture = _urls(options.pop("capture", None)) or ()
        awaited = _urls(options.pop("wait_for_response", None)) or ()
        har = options.pop("har", None)
        if awaited:  # What is waited for is recorded as `capture` records it.
            capture = tuple(dict.fromkeys((*capture, *awaited)))
        extract = options.pop("extract", None)
        fetch_from = options.pop("fetch_from", None)
        if extract is not None:
            compile_spec(extract)  # A wrong spec fails here, before anything is sent.
        screenshot = shot(options.pop("screenshot", False))
        pdf = pdf_params(options.pop("pdf", False))
        humanize = options.pop("humanize", None)
        shadow_dom = options.pop("shadow_dom", None)
        visible = options.pop("visible", None)
        visible = bool(self._visible if visible is None else visible)
        html = options.pop("html", None)
        html = bool(self._html if html is None else html)
        expect_status = options.pop("expect_status", None)
        expect_status = self._expect_status if expect_status is None else _statuses(expect_status)
        scroll = options.pop("scroll", None)
        collect = options.pop("collect", None)
        document = options.pop("_document", None)  # From mode="auto": see _auto.
        save_to = options.pop("_save_to", None)  # From download(): the body goes there.
        init_script = _scripts(options.pop("init_script", None), "init_script")
        if (
            scroll is not None
            and scroll != "end"
            and (isinstance(scroll, bool) or not isinstance(scroll, int) or scroll < 1)
        ):
            raise ValueError('scroll takes "end" or a number of screens, 1 or more')
        if options:
            raise TypeError(f"Unknown request option(s): {', '.join(sorted(options))}")

        url = self._address(url)
        if params:
            url += ("&" if "?" in url else "?") + urlencode(params, doseq=True)
        if mode in EARLY or mode == "http":
            asked = {
                "wait_for": wait_for,
                "stop_when": stop_when,
                "evaluate": evaluate,
                "screenshot": screenshot,
                "pdf": pdf,
                "viewport": viewport,
                "capture": capture,
                "humanize": humanize,
                "shadow_dom": shadow_dom,
                "scroll": scroll,
                "collect": collect,
                "wait_for_response": awaited,
                "init_script": init_script,
            }
            unusable = [name for name in _RENDER_ONLY if asked[name]]
            if mode == "status" and extract is not None and not unusable:
                raise ValueError("extract needs the page's HTML; status mode downloads none")
            if unusable:
                verb = "needs" if len(unusable) == 1 else "need"
                raise ValueError(
                    f"{', '.join(unusable)} {verb} a rendered page; {mode} mode does not render"
                )
        sent = self._headers | fold(headers)
        body = None
        if json is not None:
            # As a page's script writes it with JSON.stringify: compact, UTF-8.
            body = json_module.dumps(json, separators=(",", ":"), ensure_ascii=False).encode()
            sent.setdefault("content-type", ("Content-Type", "application/json"))
        elif data is not None:
            if isinstance(data, (bytes, bytearray)):
                body = bytes(data)
            elif isinstance(data, str):
                body = data.encode("utf-8")
            else:
                body = urlencode(data, doseq=True).encode("ascii")
            form = ("Content-Type", "application/x-www-form-urlencoded")
            sent.setdefault("content-type", form)
        if body is not None and method == "GET":
            raise ValueError("A GET request cannot carry a body; use post()")
        referer = sent.pop("referer", None)
        if (
            (self._fresh if fresh is None else fresh)
            and method == "GET"
            and mode != "http"  # No browser cache to get round.
            and "cache-control" not in sent
            and hash(urldefrag(url)[0]) in self._seen
        ):
            # What a browser sends when a page is refreshed: ask the server, do not trust
            # the cached copy. A first visit is left exactly as Chromium makes it.
            sent["cache-control"] = ("Cache-Control", "max-age=0")

        # What the request says wins, then the session, then what the mode implies.
        fast = mode == "fast"
        picture = bool(screenshot or pdf)
        if blocked is None:
            blocked = self._blocked
        if blocked is None:
            if picture:
                blocked = frozenset()  # A picture of a page without its images helps nobody.
            else:
                blocked = FAST_RESOURCES if fast else _FULL_RESOURCES
                if visible or scroll:
                    # What a page hides, and how far it reaches down, its stylesheets say:
                    # without them a list can fit the window and never load more.
                    blocked = blocked - {"Stylesheet"}
        if block_urls is None:
            block_urls = self._block_urls
        if block_urls is None:
            block_urls = TRACKERS if fast else ()
        if block_consent:
            block_urls = tuple(dict.fromkeys((*block_urls, *CONSENT)))
        page_size = self._viewport if viewport is None else _viewport(viewport)
        if mode in EARLY or mode == "http":
            page_size = None  # Nothing is laid out, so there is nothing to size.
        if mode == "http" and har:
            raise ValueError('har records what a browser tab sends; mode="http" uses none')
        if har is not None and not isinstance(har, (str, os.PathLike)):
            raise ValueError("har is the path of the file to write")
        if mode == "http" and self._mobile:
            raise ValueError(
                'mobile=True is for browser modes: mode="http" sends what desktop Chrome sends'
            )
        if fetch_from is not None:
            if mode != "http":
                raise ValueError('fetch_from is for mode="http"')
            if urlsplit(fetch_from).scheme not in ("http", "https"):
                raise ValueError("fetch_from must be the http(s) address of a page")
        seconds = self._timeout if timeout is None else _seconds(timeout)
        proxy_timeout = _proxy_seconds(proxy_timeout, timeout)
        return Plan(
            method=method,
            url=url,
            headers=sent,
            body=body,
            referer=referer[1] if referer else None,
            verify=self._verify if verify is None else bool(verify),
            timeout=seconds,
            proxy_timeout=self._proxy_timeout if proxy_timeout is None else proxy_timeout,
            mode=mode,
            follow_redirects=follow_redirects,
            cookies=tuple(
                {"name": name, "value": value, "url": _site(url)} for name, value in cookie_pairs
            )
            + cookie_records,
            # Content is ready at DOMContentLoaded; a picture of the page needs it loaded.
            wait_until=wait_until or ("domcontentloaded" if fast and not picture else "load"),
            wait_for=wait_for,
            blocked=blocked,
            block_urls=block_urls,
            frames=frames,
            save_to=save_to,
            init_scripts=self._init_scripts + init_script,
            viewport=page_size,
            evaluate=evaluate,
            screenshot=screenshot,
            pdf=pdf,
            screen=self._screen,
            persona=self._persona,
            capture=capture,
            extract=extract,
            fetch_from=fetch_from,
            stop_when=stop_when,
            static_cache=self._static,
            # Raw, status and http modes have no page to move over: there it does nothing.
            shadow_dom=bool(self._shadow_dom if shadow_dom is None else shadow_dom),
            visible=visible,
            html=html,
            marks=MARKS if self._detect_blocks and not html else (),
            expect_status=expect_status,
            cut_rate_limited=bool(self._detect_blocks),
            scroll=scroll,
            collect=collect,
            mobile=self._mobile,
            geolocation=self._geolocation,
            document=document if mode == "fast" else None,
            wait_for_response=awaited,
            har=har,
            humanize=mode not in EARLY
            and mode != "http"
            and bool(self._humanize if humanize is None else humanize),
        )

    @traced  # A span per request when opentelemetry-api is installed.
    async def request(
        self,
        method: str,
        url: str,
        *,
        retry=None,
        retries=None,
        **options: "Unpack[RequestOptions]",
    ) -> Response:
        """Load `url` and return what came back.

        params, headers, data, json   as in any HTTP client; `data`/`json` need `post`.
        cookies          {"name": "value"} set for this address before it is loaded; they stay
                         in the session afterwards, as a browser keeps them.
        allow_redirects  False: a redirect is returned as it is (status 3xx, `location` header)
                         instead of being followed. Also accepted as `follow_redirects`.
        retry            extra attempts for this request; also accepted as `retries`.
        mode, timeout, proxy_timeout, wait_until, verify, block_resources, block_urls,
        fresh, viewport, retry        override the session's setting for this request.
                    A request's `proxy_timeout` is for the connections to its page's site.
        wait_for    a CSS selector that must appear after `wait_until` was reached.
        stop_when   a CSS selector: the page is read as soon as it matches, even before
                    `wait_until`, and the rest of its loading is stopped: scripts, images and
                    requests still on their way. Without a match the page is read as usual.
        evaluate    JavaScript run in the loaded page; its value becomes `response.result`.
                    A promise is awaited. A script that throws raises `JavaScriptError`.
        visible     True: only what a visitor sees, for text a language model reads. Fast
                    and full mode load the page's stylesheets and fill
                    `response.visible_html`, the HTML without what its styles hide; then
                    `markdown()` reads that. In raw and http mode `markdown()` leaves out
                    what the HTML itself hides. `Session(visible=True)` for every request.
        html        False: in fast and full mode the page's HTML is not read back, for a
                    check that needs only its status, url, headers, title, `extract`,
                    `evaluate` and `detect_blocks`: those are read inside the page. A large
                    page (a search result is about 1 MB) is then neither serialized into a
                    message nor decoded here. `response.text` is empty, and the parsing
                    helpers find nothing. Other modes bring the body as they always do.
                    `Session(html=False)` for every request.
        expect_status  200, or several: an answer with another status is read at its
                    response, as raw mode reads it, and neither rendered nor waited for;
                    so a `wait_for` that only the real page satisfies does not wait out the
                    timeout on an error page. `Session(expect_status=...)` for every request.
        capture     URL patterns (`*` wildcards) of the page's own requests whose responses
                    to keep: `response.captured` lists them with url, method, status,
                    headers and the body as `json` (when it parses) or `text`. Use it to
                    read the data a page fetches from its API instead of parsing its HTML.
        screenshot  True for the visible part, "full" for the whole page: `response.screenshot`.
        pdf         True: `response.pdf`. Headless only.

        Screenshots and PDFs load images and fonts unless `block_resources` says otherwise.
        Those last six need a rendered page and are rejected in raw, status and http mode.

        Raises `ProxyError` when the proxy fails or does not answer within `proxy_timeout`,
        and `RequestTimeout` when no document arrives in time. When it has arrived but
        the page did not finish (`wait_until`, `wait_for`), what is rendered so far is
        returned with `response.complete == False`.
        """
        cache = self._dev_cache
        if cache is None or method.upper() != "GET":
            return await self._fetch(method, url, retry=retry, retries=retries, **options)
        key = cache.key("GET", self._address(url), options)
        kept = await asyncio.to_thread(cache.load, key)
        if kept is not None:
            log.debug("GET %s answered from the development cache", url)
            return kept
        response = await self._fetch(method, url, retry=retry, retries=retries, **options)
        await asyncio.to_thread(cache.store, key, response)
        return response

    async def _fetch(
        self, method: str, url: str, *, retry=None, retries=None, **options
    ) -> Response:
        if (options.get("mode") or self._mode) == "auto":
            return await self._auto(method, url, retry=retry, retries=retries, **options)
        plan = self._plan(method.upper(), url, options)
        engine = await self._engine_for(plan)
        self._active += 1  # On this engine until it ends: a move waits for it.
        self._idle.clear()
        try:
            return await self._attempts(engine, plan, retry, retries)
        finally:
            self._active -= 1
            if not self._active:
                self._idle.set()

    async def _attempts(self, engine: Engine, plan: Plan, retry, retries) -> Response:
        chosen = _one_of("retry", retry, "retries", retries)
        policy = self._retry if chosen is None else Retry.of(chosen)
        repeatable = plan.method in policy.methods
        host = urlsplit(plan.url).hostname or ""
        tried: list[Proxy] = []
        attempt = 0
        revived = False
        while True:
            attempt += 1
            self._check_open()  # After a pause, the session may be gone.
            if self._max_bytes is not None and self._traffic["received"] >= self._max_bytes:
                raise TrafficLimitExceeded(
                    f"The session has received {self._traffic['received']} bytes, its "
                    f"max_bytes is {self._max_bytes}: {plan.url} is not requested"
                )
            proxy = self._pool._pick(tried, site=host) if self._pool else self._proxy
            if self._rate:
                await self._rate.wait(host)
            began = time.monotonic()
            generation = engine.generation
            try:
                with self._through(proxy, plan):
                    response = await self._attempt(engine, plan, proxy)
            except BrowserClosedError:
                # Chromium itself died (crash, OOM kill). The next connect() starts a new
                # one; a GET is safe to repeat there, anything else is the caller's call.
                # Another request may have started it already, while this one still waited
                # for its proxy's place, say.
                died = not engine.alive or engine.generation != generation
                if self._closed or not died or plan.method != "GET" or revived:
                    raise
                revived = True
                attempt -= 1
                log.warning("Chromium exited; repeating GET %s on a new one", plan.url)
                continue
            except (NavigationError, RequestTimeout) as error:
                relayed = self._relayed(proxy, began, error, plan.url)
                if relayed is not None:
                    error = relayed
                    if "ERR_NAME_NOT_RESOLVED" in str(error):
                        raise error from None  # Another attempt or proxy would not help.
                if proxy and self._pool and is_transient(error):
                    self._pool._report(proxy, False, error=error)
                if attempt > policy.total or not repeatable or not policy.covers_error(error):
                    if attempt > 1:
                        compat.add_note(error, f"leanpage: gave up after {attempt} attempts")
                    if relayed is not None:
                        raise relayed from None
                    raise
                log.info("Attempt %d for %s failed: %s", attempt, plan.url, error)
                tried.append(proxy)
                await asyncio.sleep(policy.pause(attempt))
                continue
            if self._detect_blocks:
                text = "" if response.mode == "status" else response.text
                response.blocked = detect(
                    response.status_code, response.headers, text, response.url, response._seen
                )
                if response.blocked is None and callable(self._detect_blocks):
                    found = self._detect_blocks(response)
                    if inspect.isawaitable(found):
                        found = await found
                    if found:
                        response.blocked = found if isinstance(found, str) else "custom"
            self._count(proxy, response)
            if proxy and self._pool:
                accepted = response.status_code not in _REFUSED and not response.blocked
                self._pool._report(
                    proxy,
                    accepted,
                    response.elapsed,
                    status=response.status_code,
                    received=response.transferred,
                    site=host,
                    blocked=response.blocked,
                )
                self._forget_retired(engine)
            if response.mode in ("fast", "full"):
                # The client hints this page asked Chrome for, for later mode="http" requests.
                # Raw and status loads end before the page is in place: Chrome keeps none.
                self._http.note(proxy, response.url, response.headers)
            response.attempts = attempt
            response.proxy = proxy.label if proxy else None
            response._visible = plan.visible
            again = response.status_code in policy.statuses or (
                response.blocked is not None and policy.blocks
            )
            if not again or attempt > policy.total or not repeatable:
                return response
            if response.blocked:
                log.info("Attempt %d for %s: %s answered", attempt, plan.url, response.blocked)
            else:
                log.info("Attempt %d for %s answered %d", attempt, plan.url, response.status_code)
            tried.append(proxy)
            await asyncio.sleep(policy.pause(attempt, response.headers.get("retry-after")))

    async def _attempt(self, engine: Engine, plan: Plan, proxy: Proxy | None) -> Response:
        """`plan` loaded once, as its mode asks, with the place of `proxy` where it is needed."""
        if plan.mode == "http":  # Its Accept-Language, with locale="auto".
            located = await self._located(engine, plan, proxy)
            return await self._load_http(engine, located, proxy)
        if not (self._auto_zone and self._looks_up_alone()):
            located = await self._located(engine, plan, proxy)
            return await self._load(engine, located, proxy)
        # Where the proxy is, asked while the context and the tab are made: only the tab's
        # settings need the answer.
        placing = asyncio.ensure_future(self._located(engine, plan, proxy))
        placing.add_done_callback(_retrieved)
        engine.placing += 1
        try:
            return await self._load(engine, plan, proxy, placing)
        finally:
            placing.cancel()  # Not waited for any more. The lookup goes on: others may.
            engine.placing -= 1

    async def _load(
        self, engine: Engine, plan: Plan, proxy: Proxy | None, placing=None
    ) -> Response:
        """Load `plan` in a tab. `placing`, when given, is the plan with the proxy's place,
        still being looked up: awaited before the tab is set up, its wait not counted."""
        clock = time.perf_counter
        placed = 0.0  # Waited for the proxy's place before taking a tab.
        free = engine.slots._value
        # The tunnel to the page's site opens before the tab, for a context still to be
        # made: beside the lookup when a tab is free, else a moment before this one's turn.
        early = await self._early_tunnel(engine, plan, proxy)
        if placing is not None and (
            free <= engine.waiting + engine.placing - 1 or engine.http_templates is None
        ):
            # Not more free tabs than requests about to want one (queued, or looking their
            # place up as this one does): a tab taken now would wait for the answer while
            # others wait for a tab. Nor before this browser's headers are known: learning
            # them takes a tab. The place first, then the tab, as without the lookup.
            opened = None
            if early is not None and engine.slots._value > engine.waiting:
                opened, early = early(), None
            elif early is not None and plan.proxy_timeout is not None:
                opened = early()  # No tab for it yet, but a silent proxy ends the wait.
            ahead = opened[1] if opened else None
            mark = clock()
            plan = await self._place_known(
                placing, engine, engine.cdp, proxy, None, plan.url, ahead
            )
            placing = None
            placed = clock() - mark
        mark = clock()
        await engine.take_slot((id(self), proxy), near=early)
        # Where the time went, in seconds: see Response.timings.
        timings: dict = {"queued": clock() - mark, "place": placed}
        tab: Tab | None = None
        reusable = False
        held = None  # The context whose cookies this tab may change.
        self._busy[proxy] += 1
        try:
            self._check_open()
            cdp = await engine.connect()
            mark = clock()
            context = await self._context(
                engine, cdp, proxy, spare=plan.mode not in EARLY, plan=plan
            )
            timings["context"] = clock() - mark
            self._http.hold(context)
            held = context
            where, ahead = self._aheads.get(context, (None, None))
            self._refused_ahead(engine, cdp, proxy, context, plan.url, ahead)
            cookies = self._cookies_for(plan, context)
            if cookies:
                await cdp.send(
                    "Storage.setCookies", {"cookies": cookies, "browserContextId": context}
                )
            started = time.perf_counter()
            complete = True
            collected = None  # With collect=: what it matched.
            try:
                async with compat.timeout(plan.timeout) as budget:
                    mark = clock()
                    # Status and raw requests stop at the response: nothing is drawn, and
                    # a new tab for them needs no window.
                    drawn = plan.mode not in EARLY
                    make = lambda: self._tab(cdp, context, proxy, hidden=not drawn)  # noqa: E731
                    tab = await engine.checkout(context, make, drawn)
                    # A tab that still holds its last page goes straight on from there.
                    while tab.dirty and not await tab.refresh(plan.url):
                        engine.discard(tab)  # That page does not answer: another tab.
                        tab = None
                        tab = await engine.checkout(context, make, drawn)
                    self._check_open()
                    self._tabs.add(tab)
                    timings["reused_tab"] = tab.loads > 0
                    # Nothing has loaded in this context yet. Exact byte counts, which need
                    # the Network domain, are kept for a session with a budget, and for one
                    # with a static cache: the page's own count includes what came from it.
                    tab.fresh = (
                        context not in self._used
                        and self._max_bytes is None
                        and self._static is None
                    )
                    self._used.add(context)
                    # Reading the browser's own User-Agent is part of its start, which no
                    # timeout counts. It runs while the first tab opens; waiting for the
                    # rest of it does not use up this request's budget. Nor does the place
                    # lookup, however long it takes: it has a timeout of its own.
                    loop_clock = asyncio.get_running_loop().time
                    left = budget.when() - loop_clock()
                    budget.reschedule(None)
                    identity = await engine.identity()
                    relay = self._relays.get(proxy)
                    if relay is not None:
                        relay.agent = _connect_agent(plan, identity)
                    inside = 0.0  # The place, waited for here: no request time, not the tab's.
                    if placing is not None:
                        inside = clock()
                        plan = await self._place_known(
                            placing, engine, cdp, proxy, context, plan.url, ahead
                        )
                        inside = clock() - inside
                        timings["place"] += inside
                    budget.reschedule(loop_clock() + left)
                    await tab.prepare(plan, identity)
                    if self._profile is not None and not tab.workers_dressed:
                        await self._dress_workers(engine, tab.session, tab.target, plan.persona)
                        tab.workers_dressed = True
                    await self._context_ready(engine, cdp, proxy, context)
                    timings["tab"], mark = clock() - mark - inside, clock()
                    if ahead is not None and not ahead.done() and where == _target_of(plan.url):
                        # Chromium would wait for this tunnel as well, and show a page of its
                        # own, in a renderer started for it, should the proxy refuse it.
                        await asyncio.wait({ahead})
                    self._refused_ahead(engine, cdp, proxy, context, plan.url, ahead)
                    self._check_open()
                    await tab.navigate()
                    timings["navigate"], mark = clock() - mark, clock()
                    await tab.wait()
                    complete = not tab.broken
                    if tab.early:
                        await tab.stop()  # What was asked for is there: the rest can go.
                    timings["wait"], mark = clock() - mark, clock()
                    if plan.humanize and not tab.bodyless:
                        # A look around before reading, within this request's time; a
                        # second is kept for reading the page.
                        await tab.browse(budget.when() - 1.0)
                    if (plan.scroll or plan.collect) and not tab.bodyless:
                        if plan.scroll:
                            collected = await tab.scroll_through(budget.when() - 1.0)
                        else:
                            collected = await tab._value(_MATCHES, plan.collect) or []
                    if plan.humanize or plan.scroll or plan.collect:
                        timings["looking"], mark = clock() - mark, clock()
            except TimeoutError:
                if tab is None or not tab.committed:
                    if tab is None or "reused_tab" not in timings:
                        missing = "the browser had not given it a tab"
                    elif "tab" not in timings:
                        missing = "its tab was not ready yet"
                    elif not tab.sent:
                        missing = "the proxy had not opened a tunnel to the site"
                    else:
                        missing = tab.awaited()
                    message = f"No document from {plan.url} within {plan.timeout:g} s: {missing}"
                    raise RequestTimeout(message) from None
                complete = False
                await tab.stop()
            if tab.status == 407 and proxy:
                said = "wants a login" if proxy.username is None else "rejected the credentials"
                raise ProxyError(f"The proxy {said} (407) for {plan.url}")
            elapsed = time.perf_counter() - started
            status, headers = tab.status, tab.response_headers
            final = tab.final_url or plan.url
            reason = tab.reason
            cut = plan.mode in EARLY or tab.unexpected  # Ended at its response.
            if cut:
                body = tab.body or b""
                text = decode(body, headers.get("content-type", "")) if body else ""
                response = Response(
                    final, status, headers, text, elapsed, mode=plan.mode, body=body, reason=reason
                )
                if plan.extract is not None:
                    response.data = extract_html(text, plan.extract, final)
            elif tab.bodyless:  # No document: a 204, a download, a redirect not followed.
                response = Response(
                    final, status, headers, "", elapsed, complete, mode=plan.mode, reason=reason
                )
            else:
                if not complete:
                    await tab.unstick()  # A script that never ends would hold every read.
                try:
                    result = await tab.evaluate() if plan.evaluate is not None else None
                    final, text = await tab.snapshot()
                    self._http.spoke(final, tab.protocol)  # For later mode="http" requests.
                    elapsed = time.perf_counter() - started
                    response = Response(
                        final,
                        status,
                        headers,
                        text,
                        elapsed,
                        complete,
                        mode=plan.mode,
                        reason=reason,
                    )
                    response.result = result
                    if tab.glimpse is not None:  # Read without its HTML: what it saw itself.
                        response._title = tab.glimpse.get("title") or None
                        if "found" in tab.glimpse:
                            response._seen = Seen(
                                tab.glimpse["found"],
                                tab.glimpse.get("heading") or "",
                                tab.glimpse.get("size") or 0,
                            )
                    if plan.visible:
                        response.visible_html = await tab.visible()
                    if collected is not None:
                        response.collected = collected
                    if plan.extract is not None:
                        found = await tab.evaluate(compile_spec(plan.extract))
                        response.data = typed(plan.extract, found)
                    if plan.capture:
                        response.captured = await tab.captures_read()
                    if self._state is not None:  # Its localStorage, for the state file.
                        self._remember(await tab._value(_LOCAL))
                    if plan.screenshot:
                        response.screenshot = await tab.screenshot()
                    if plan.pdf:
                        response.pdf = await tab.pdf()
                except TimeoutError as error:  # Read waits of their own: as a timeout.
                    message = f"{final} did not answer while being read"
                    raise RequestTimeout(message) from error
            response.history = [
                Response(address, code, said, "", 0.0, mode=plan.mode, body=b"", reason=phrase)
                for address, code, phrase, said in tab.hops
            ]
            timings["read"] = max(clock() - mark, 0.0) if "wait" in timings else 0.0
            response.timings = timings
            response.transferred = tab.transferred
            if tab.bodyless and not tab.counting:  # No page to count its own bytes.
                response.transferred = _estimated("raw", headers, tab)
            if cut:  # Uncounted.
                read = plan.mode if plan.mode in EARLY else "raw"
                response.transferred = max(tab.transferred, _estimated(read, headers, tab))
            if tab.har is not None:
                tab.har.answer(response.url, tab.status, tab.reason, tab.response_headers)
                await tab.har.save(plan.har, title=response.title or "", url=response.url)
            if plan.method == "GET":
                for address in (urldefrag(plan.url)[0], urldefrag(response.url)[0]):
                    self._seen[hash(address)] = None
                while len(self._seen) > _SEEN_LIMIT:  # The oldest go first.
                    del self._seen[next(iter(self._seen))]
            # A page that was still loading is in an unknown state: that tab is not kept.
            reusable = complete
            if self._debug_dir and (not complete or response.status_code >= 400):
                await keep_evidence(self._debug_dir, plan.url, plan.mode, tab, None, response)
            return response
        except (LeanpageError, TimeoutError) as error:
            # Whatever the tab reported while dying, the cause is what ended it.
            cause = tab.failure if tab is not None and tab.failure is not None else error
            if self._closed and not isinstance(cause, BrowserClosedError):
                cause = BrowserClosedError("Session was closed during the request")
            if self._debug_dir:
                await keep_evidence(self._debug_dir, plan.url, plan.mode, tab, cause)
            if cause is not error:
                raise cause from error
            raise
        finally:
            _one_less(self._busy, proxy)
            if held is not None:
                self._http.release(held)
                self._aheads.pop(held, None)
            if tab is None:
                engine.slots.release()
            else:
                self._tabs.discard(tab)
                engine.give_back(tab, reusable)

    @staticmethod
    def _imageless(plan: Plan | None) -> bool | None:
        """True for a request that never needs images or web fonts: fast mode, both blocked,
        nothing that looks at the page as a visitor sees it. False for one that needs an
        ordinary browser (and for a live page, plan None); None where nothing is rendered."""
        if plan is None:
            return False
        if plan.mode not in ("fast", "full"):
            return None
        return (
            plan.mode == "fast"
            and {"Image", "Font"} <= plan.blocked
            and not (plan.screenshot or plan.pdf or plan.visible or plan.scroll or plan.collect)
        )

    async def _engine_for(self, plan: Plan | None) -> Engine:
        """The engine for this request. A session's first request chooses its kind; a
        session in a browser without images moves once to an ordinary one when a request
        needs them."""
        wanted = self._imageless(plan)
        async with self._moving:  # A move under way ends first.
            engine = self._engine
            if engine is None:
                return self._attach(bool(wanted))
            if engine.imageless and wanted is False and not self._pinned:
                return await self._leave_imageless(engine)
            return self._attach()

    async def _leave_imageless(self, engine: Engine) -> Engine:
        """Move to an ordinary browser: the session's requests there end first, cookies are
        carried over as when a browser is replaced, and the contexts there are disposed."""
        await self._idle.wait()
        await self._snapshot()
        cdp = engine.cdp
        if cdp is not None and not cdp._closed and self._bound == engine.generation:
            for context in tuple(self._contexts.values()):
                self._dispose(engine, cdp, context)
        self._contexts.clear()
        relays, self._relays = tuple(self._relays.values()), {}
        await asyncio.gather(*(relay.close() for relay in relays), return_exceptions=True)
        self._engine = None
        # In the background: a request cancelled now must not leave the engine behind;
        # close() waits for it.
        self._leaving = spawn(engine.release(self))
        return self._attach(False)

    def _looks_up_alone(self) -> bool:
        """Whether a lookup of the proxy's place needs no tab: curl_cffi asks for it. One
        through a tab would wait for a tab slot that the waiting request holds."""
        return _has_curl() and not self._mobile

    def _tab(self, cdp, context: str, proxy: Proxy | None, hidden: bool) -> Tab:
        tab = Tab(cdp, context, proxy, self, hidden=hidden)
        tab.relayed = context in self._ready_made
        return tab

    async def _located(self, engine: Engine, plan: Plan, proxy: Proxy | None) -> Plan:
        """`plan` with the timezone, language and location of where `proxy` sends from,
        those asked for as "auto"."""
        if not self._auto_zone:
            return plan
        persona, geolocation = await self._placed(engine, proxy, plan.persona)
        return replace(plan, persona=persona, geolocation=geolocation or plan.geolocation)

    async def _placed(self, engine: Engine, proxy: Proxy | None, persona):
        """(persona, geolocation or None) as "auto" asks them for `proxy`."""
        place = await self._place_for(engine, proxy)
        changes = {}
        if self._auto_place["timezone"] and place.get("timezone"):
            changes["timezone"] = place["timezone"]
        if self._auto_place["locale"] and LOCALES.get(place.get("country", "")):
            changes["locale"] = LOCALES[place["country"]]
        if changes:
            persona = replace(persona or Persona(), **changes)
        geolocation = place.get("coords") if self._auto_place["geolocation"] else None
        return persona, geolocation

    async def _zone_for(self, engine: Engine, proxy: Proxy | None) -> str | None:
        return (await self._place_for(engine, proxy)).get("timezone")

    async def _place_for(self, engine: Engine, proxy: Proxy | None) -> dict:
        """Where `proxy` sends from, for timezone, locale and geo "auto". Known to the whole
        process for a while once asked (_PLACE_TTL): a proxy checker opens a session for
        every proxy. Sessions that ask about the same proxy at once share one lookup, which
        goes on when one of them is cancelled."""
        key = (proxy, geo_services(), self._geo)
        while True:
            place = _known_place(key)
            if place is not None:
                return place
            where = (asyncio.get_running_loop(), key)
            lookup = _LOOKUPS.get(where)
            if lookup is None:
                lookup = asyncio.ensure_future(self._shared_lookup(engine, proxy, key))
                _LOOKUPS[where] = lookup
                lookup.add_done_callback(functools.partial(_looked_up, where))
            try:
                place, trusted = await asyncio.shield(lookup)
            except asyncio.CancelledError:
                if lookup.cancelled() and not compat.cancelling(asyncio.current_task()):
                    continue  # The lookup was stopped, not this request: ask again.
                raise
            if trusted or self._closed:
                return place
            # The session that asked closed meanwhile, its clients with it: ask again.

    async def _shared_lookup(self, engine: Engine, proxy: Proxy | None, key) -> tuple[dict, bool]:
        """The place, and whether it is kept: not when this session closed while asking."""
        with self._through(proxy):
            place = await self._look_up_place(engine, proxy)
        if self._closed:
            return place, False
        _keep_place(key, place)
        return place, True

    async def _place_given(self, proxy: Proxy | None) -> dict:
        """The place the `geo` function gives for `proxy`: called in a thread unless it is
        a coroutine function; {} when it gives none, fails or takes longer than a service
        may, and the services are asked."""
        label = proxy.label if proxy else "the direct connection"
        try:
            async with compat.timeout(_PLACE_TIMEOUT):
                if inspect.iscoroutinefunction(self._geo):
                    answer = await self._geo(proxy)
                else:
                    answer = await asyncio.to_thread(self._geo, proxy)
                    if inspect.isawaitable(answer):
                        answer = await answer
        except Exception as error:
            log.warning("The geo function failed for %s (%r): the services are asked", label, error)
            return {}
        return place_of(answer)

    async def _look_up_place(self, engine: Engine, proxy: Proxy | None) -> dict:
        """Ask the geolocation services through the proxy: without a tab where curl_cffi is
        installed, all at once, the first answer that names a timezone winning. A service
        of your own (LEANPAGE_GEO_URL) is asked first, alone. When every service failed
        because of the proxy itself, that error is raised now: the page would fail too.
        A function given as `geo` is asked before all of them."""
        if self._geo is not None:
            place = await self._place_given(proxy)
            if place.get("timezone"):
                return place
        mode = "http" if _has_curl() and not self._mobile else "raw"

        async def ask(service: str) -> dict:
            plan = self._plan("GET", service, {"mode": mode, "timeout": _PLACE_TIMEOUT})
            # curl has one limit for a connection, with the site's TLS in it: not here, where
            # the tunnel to the page says whether the proxy is silent.
            plan = replace(plan, persona=None, proxy_timeout=None)
            if mode == "http":  # No browser context: the session's cookies stay out of it.
                answer = await self._load_http(engine, plan, proxy, jar=False)
            else:
                answer = await self._load(engine, plan, proxy)
            place = place_from(answer.text) if answer.ok else {}
            if not place.get("timezone"):
                raise LookupError(f"{service} answered {answer.status_code} without a place")
            return place

        services = geo_services()
        own = os.environ.get("LEANPAGE_GEO_URL", "").strip()
        rounds = [[services[0]], list(services[1:])] if own else [list(services)]
        failures: list[BaseException] = []
        for chosen in rounds:
            tasks = [asyncio.ensure_future(ask(service)) for service in chosen]
            try:
                for finished in asyncio.as_completed(tasks):
                    try:
                        return await finished
                    except (LeanpageError, TimeoutError, LookupError) as exc:
                        log.info("No location: %s", exc)
                        failures.append(exc)
            finally:
                for task in tasks:  # The slower ones are not waited for: they end by themselves.
                    if not task.done():
                        task.cancel()
                        task.add_done_callback(_retrieved)
        if failures and all(isinstance(exc, ProxyError) for exc in failures):
            raise failures[0]
        label = proxy.label if proxy else "the direct connection"
        log.warning("No location found for %s; pages keep the browser's own", label)
        return {}

    async def _auto(self, method: str, url: str, **options) -> Response:
        """mode="auto": read first without rendering, in http mode where curl_cffi is
        installed (no tab), else raw; rendered when that page is not what a browser shows.

        A request that needs a rendered page anyway (wait_for, evaluate, screenshot...),
        a method other than GET (it must not be sent twice), and a section of a site
        that needed rendering before go straight to fast mode.
        """
        options.pop("mode", None)
        # Pages under one path prefix are usually built the same way (/product/1, /product/2),
        # while a site can have plain pages in one section and a script-built app in another.
        parts = urlsplit(self._address(url))
        section = (parts.hostname or "", parts.path.lstrip("/").split("/", 1)[0])
        render_only = any(options.get(name) for name in _RENDER_ONLY)
        if options.get("extract") is not None and not _has_selectolax():
            render_only = True  # Without selectolax a spec can only run in the page.
        if method.upper() != "GET" or render_only or self._rendered_hosts.get(section):
            return await self._fetch(method, url, mode="fast", **options)
        first = "raw" if options.get("har") else self._auto_first  # A HAR is a tab's.
        raw = await self._fetch(method, url, mode=first, **options)
        asked = options.get("expect_status")
        expected = self._expect_status if asked is None else _statuses(asked)
        unwanted = expected is not None and raw.status_code not in expected
        if unwanted or (self._detect_blocks and raw.status_code == 429):
            return raw  # Not the answer asked for: rendering it would only take time.
        rendered = needs_rendering(raw.status_code, raw.content_type, raw.text)
        if len(self._rendered_hosts) >= _AUTO_HOSTS:
            self._rendered_hosts.pop(next(iter(self._rendered_hosts)))
        self._rendered_hosts[section] = rendered
        if not rendered:
            return raw
        if raw.history or raw.is_redirect:
            return await self._fetch(method, url, mode="fast", **options)
        # Chromium gets the document the raw read brought instead of asking the site again:
        # one download, paid for once through a proxy, and one visit as the site sees it.
        document = (raw.status_code, raw.reason, dict(raw.headers), raw.content)
        page = await self._fetch(method, url, mode="fast", _document=document, **options)
        page.transferred += raw.transferred
        return page

    async def stream(
        self,
        urls,
        *,
        concurrency: int | None = None,
        method: str = "GET",
        return_exceptions: bool = True,
        **options: "Unpack[RequestOptions]",
    ):
        """Load many addresses at once and yield `(url, response)` as each one finishes.

            async for url, response in session.stream(urls, concurrency=16):
                ...

        `urls` can be any iterable, also a generator: addresses are taken as workers free
        up, so a long list costs no memory up front. A failed load yields its exception
        instead of a response; with `return_exceptions=False` it is raised and the rest is
        cancelled. Request options apply to every load; an item `(url, {options})` adds
        options of its own, such as a POST body or an extract spec. `concurrency` defaults
        to the browser's `max_pages`; more only queues.
        """
        async for _index, url, outcome in self._many(
            urls, concurrency, method, return_exceptions, options
        ):
            yield url, outcome

    async def crawl(
        self,
        start: str,
        *,
        max_pages: int | None = 1000,
        max_depth: int | None = None,
        scope: str = "host",
        allow=None,
        deny=None,
        robots: bool | str = False,
        concurrency: int | None = None,
        sitemaps: bool = False,
        checkpoint=None,
        follow=None,
        rules=None,
        ignore_params=None,
        since=None,
        files=False,
        **options: "Unpack[RequestOptions]",
    ):
        """Follow a site's links from `start`; yield `(url, response)` as pages finish.

            async for url, response in session.crawl("https://example.com/", max_pages=500):
                if not isinstance(response, Exception):
                    print(url, response.title)

        Every address is loaded once, `concurrency` at a time (default: the browser's
        `max_pages`), with the session's cookies, proxy and these request options. A failed
        load yields its exception; links are taken from pages that loaded with a status
        below 400. Leaving the loop early cancels the loads still running.

        max_pages    stop after this many pages (1000); None: no limit
        max_depth    how many links away from `start` to go; None: no limit
        scope        "host": only `start`'s host (default); "domain": its subdomains too;
                     "all": anywhere
        allow, deny  which addresses to follow: glob patterns ("*/blog/*"), compiled
                     regular expressions or functions of the address; files such as images,
                     archives and PDFs are never followed
        robots       False (default): robots.txt is not read; True: its rules for "*" are
                     kept, Crawl-delay too, and links of a page marked nofollow are not
                     followed; a name: its rules for that user agent
        sitemaps     True: also start from every page the site's sitemaps list
        checkpoint   a file that keeps the queue: a crawl that was stopped goes on from
                     where it stopped when it is started again with the same file
        follow       links only from inside these elements: simple selectors such as
                     ".pagination a, .product-list a" (tag, .class, #id, [attr], nested)
        rules        request options per address: {"*/product/*": {"extract": spec},
                     "*/category/*": {"mode": "http"}}; the first pattern that matches wins
        ignore_params  query parameters that do not make another page: True for the
                     tracking ones (utm_*, gclid, fbclid, ...), or patterns ("sessionid",
                     "*" for all); they are left out of the addresses loaded
        since        with sitemaps=True: only the sitemap pages changed since then (a
                     datetime, a date or "2026-12-01"), by their <lastmod>
        files        True, or extensions such as ["pdf"]: follow links to those files too
        """
        from .crawl import crawl

        async for item in crawl(
            self,
            start,
            max_pages=max_pages,
            max_depth=max_depth,
            scope=scope,
            allow=allow,
            deny=deny,
            robots=robots,
            concurrency=concurrency,
            sitemaps=sitemaps,
            checkpoint=checkpoint,
            follow=follow,
            rules=rules,
            ignore_params=ignore_params,
            since=since,
            files=files,
            options=options,
        ):
            yield item

    async def site_urls(
        self,
        start: str,
        *,
        limit: int | None = 10_000,
        scope: str = "host",
        allow=None,
        deny=None,
        links: bool = True,
        timeout: float | None = None,
        since=None,
    ) -> list[str]:
        """A site's addresses without rendering anything: those its sitemaps list (found
        through robots.txt or at /sitemap.xml; indexes and gzip files included), then the
        start page and its links that the sitemaps lack (`links=False`: not those). Within
        `scope`, `allow` and `deny`, as for `crawl()`; at most `limit` (None: all). `since`
        (a datetime, a date or "2026-12-01") keeps only the sitemap pages changed since."""
        from .sitemaps import site_urls

        options = {} if timeout is None else {"timeout": timeout}
        return await site_urls(
            self, start, limit=limit, scope=scope, allow=allow, deny=deny, links=links,
            options=options, since=since,
        )  # fmt: skip

    async def map(
        self,
        urls,
        *,
        concurrency: int | None = None,
        method: str = "GET",
        return_exceptions: bool = True,
        **options: "Unpack[RequestOptions]",
    ) -> list:
        """Load many addresses at once; responses (or exceptions) in the order of `urls`."""
        results: dict[int, object] = {}
        async for index, _url, outcome in self._many(
            urls, concurrency, method, return_exceptions, options
        ):
            results[index] = outcome
        return [results[index] for index in range(len(results))]

    async def _many(self, urls, concurrency, method, return_exceptions, options):
        if concurrency is None:
            concurrency = self._attach().max_pages
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        source = enumerate(urls)
        # Bounded: a worker with a page the reader has not taken yet waits before it loads
        # the next one, so a slow reader does not pile up pages in memory.
        done: asyncio.Queue = asyncio.Queue(maxsize=concurrency)

        async def worker() -> None:
            # One shared iterator: each worker takes the next address when it is free.
            for index, url in source:
                own = options
                if isinstance(url, tuple):  # (url, {options}): options of this one's own.
                    url, extra = url
                    own = {**options, **extra}
                try:
                    outcome = await self.request(method, url, **own)
                except Exception as exc:
                    outcome = exc
                await done.put((index, url, outcome))

        workers = [asyncio.ensure_future(worker()) for _ in range(concurrency)]
        closer = asyncio.ensure_future(asyncio.gather(*workers, return_exceptions=True))
        taking: asyncio.Future | None = None
        try:
            while True:
                taking = asyncio.ensure_future(done.get())
                await asyncio.wait({taking, closer}, return_when=asyncio.FIRST_COMPLETED)
                last = not taking.done()
                if last:  # Every worker is through: what is queued is all there is.
                    taking.cancel()
                    items = [done.get_nowait() for _ in range(done.qsize())]
                else:
                    items = [taking.result()]
                for item in items:
                    if isinstance(item[2], Exception) and not return_exceptions:
                        raise item[2]
                    yield item
                if last:
                    break
        finally:
            if taking is not None:
                taking.cancel()
            for task in workers:
                task.cancel()
            await asyncio.gather(closer, return_exceptions=True)

    def _count(self, proxy: Proxy | None, response: Response) -> None:
        traffic = self._traffic
        traffic["requests"] += 1
        traffic["received"] += response.transferred
        traffic["modes"][response.mode] += response.transferred
        label = proxy.label if proxy else "direct"
        used = traffic["proxies"].setdefault(label, {"requests": 0, "received": 0})
        used["requests"] += 1
        used["received"] += response.transferred

    def stats(self) -> dict:
        """What this session has spent: responses and the bytes they brought, in all, per
        mode and per proxy ("direct" without one), and what is left of `max_bytes`.

            {"requests": 12, "received": 1834221, "max_bytes": None, "left": None,
             "modes": {"fast": 1790034, "http": 44187},
             "proxies": {"user@10.0.0.1:8080": {"requests": 12, "received": 1834221}}}

        Every attempt that got an answer counts, retries included. Bytes are those received
        from the network, as `Response.transferred` counts them.
        """
        traffic = self._traffic
        left = None
        if self._max_bytes is not None:
            left = max(0, self._max_bytes - traffic["received"])
        return {
            "requests": traffic["requests"],
            "received": traffic["received"],
            "max_bytes": self._max_bytes,
            "left": left,
            "modes": dict(traffic["modes"]),
            "proxies": {label: dict(used) for label, used in traffic["proxies"].items()},
            "static_cache": self._static.stats() if self._static is not None else None,
        }

    async def _load_http(
        self, engine: Engine, plan: Plan, proxy: Proxy | None, jar: bool = True
    ) -> Response:
        """mode="http": the request Chrome would send, without a tab; see httpmode.py.
        `jar=False`: without the session's cookies, and without a browser context."""
        self._check_open()
        cdp = await engine.connect()
        context = None
        if jar:  # Its context, from here on not another request's to drop.
            self._busy[proxy] += 1
        try:
            if jar:
                context = await self._context(engine, cdp, proxy)
                await self._context_ready(engine, cdp, proxy, context)  # Its cookies go too.
                cookies = self._cookies_for(plan, context)
                if cookies:
                    await cdp.send(
                        "Storage.setCookies", {"cookies": cookies, "browserContextId": context}
                    )
                    self._http.forget(context)
            route = await self._curl_route(proxy)
            self._check_open()
            store = Store(cdp, context, functools.partial(self._moved, engine, proxy))
            response = await self._http.send(store, engine, plan, proxy, route)
            self._check_open()  # curl ends what it has under way as if it had been answered.
        except (LeanpageError, TimeoutError) as error:
            cause = error
            if self._closed and not isinstance(error, BrowserClosedError):
                cause = BrowserClosedError("Session was closed during the request")
            if self._debug_dir:
                await keep_evidence(self._debug_dir, plan.url, plan.mode, None, cause)
            if cause is not error:
                raise cause from error
            raise
        finally:
            if jar:
                _one_less(self._busy, proxy)
        if plan.extract is not None:
            response.data = extract_html(response.text, plan.extract, response.url)
        if self._debug_dir and response.status_code >= 400:
            await keep_evidence(self._debug_dir, plan.url, plan.mode, None, None, response)
        return response

    async def _moved(self, engine: Engine, proxy: Proxy | None, gone) -> tuple | None:
        """The browser that came after `gone`, and this session's context for `proxy` there;
        None when the session has closed. For a request without a tab: see httpmode.Store."""
        if self._closed:
            return None
        cdp = await engine.connect()
        if cdp is gone:
            return None
        context = await self._context(engine, cdp, proxy)
        await self._context_ready(engine, cdp, proxy, context)
        return cdp, context

    def _cookies_for(self, plan: Plan, context: str) -> list[dict]:
        """Cookies to set before this navigation: the session's plain ones the first time a
        site is visited in this context, then the request's own, which win."""
        site = _site(plan.url)
        cookies = []
        if self._cookie_pairs and (context, site) not in self._seeded:
            self._seeded.add((context, site))
            cookies = [
                {"name": name, "value": value, "url": site} for name, value in self._cookie_pairs
            ]
        return cookies + list(plan.cookies)

    async def open(
        self,
        url: str | None = None,
        *,
        block_resources=("Image", "Media", "Font"),
        humanize: bool | None = None,
        **goto,
    ):
        """A live page in this session's browser, to click, type, fill and read.

        It has this session's cookies, proxy (with a pool: the next one), User-Agent and
        headers, and it shares the browser with every other session. Until it is closed it
        takes one of the browser's `max_pages` slots. Use it as a context manager, or call
        `close()`. With `url`, it is loaded first; `wait_until` and `timeout` apply to that.
        `block_resources` are never downloaded (images, media and fonts by default; pass
        `()` for everything, as for faithful screenshots). `humanize` gives its input a
        person's paths and timing; by default the session's setting.

        The page has `goto`, `click`, `type`, `press`, `fill`, `select`, `check`, `upload`,
        `hover`, `text`, `texts`, `attribute`, `title`, `evaluate`, `frame` and more: see
        docs/pages.md.
        """
        from .page import AsyncPage

        blocked = tuple(block_resources)
        if not set(blocked) <= {"Image", "Media", "Font", "Stylesheet", "Script", "Other"}:
            raise ValueError("block_resources: Image, Media, Font, Stylesheet, Script, Other")
        if url is not None:
            url = self._address(url)
        engine = await self._engine_for(None)
        proxy = self._pool._pick() if self._pool else self._proxy
        persona = self._persona
        placed = None  # geolocation="auto": the proxy's coordinates.
        if self._auto_zone:
            persona, placed = await self._placed(engine, proxy, persona)
        if url is not None and self._rate:
            await self._rate.wait(urlsplit(url).hostname or "")
        await engine.take_slot((id(self), proxy))
        self._busy[proxy] += 1
        released = False
        held: list[str] = []  # The context whose cookies the page may change.

        def release(page=None) -> None:
            nonlocal released
            if not released:
                released = True
                self._pages.discard(page)
                _one_less(self._busy, proxy)
                for context in held:
                    self._http.release(context)
                engine.slots.release()

        page = None
        try:
            self._check_open()
            cdp = await engine.connect()
            context = await self._context(engine, cdp, proxy)
            await self._context_ready(engine, cdp, proxy, context)
            self._http.hold(context)
            held.append(context)
            identity = await engine.identity()
            if engine.tabs >= engine.max_pages:
                engine._evict()  # A parked tab makes room, as for a request.
            created = await create(
                cdp,
                "Target.createTarget",
                {"url": "about:blank", "browserContextId": context},
                lambda result: ("Target.closeTarget", {"targetId": result["targetId"]}),
            )
            target = created["targetId"]
            try:
                attached = await cdp.send(
                    "Target.attachToTarget", {"targetId": target, "flatten": True}
                )
                page = AsyncPage(
                    cdp,
                    target,
                    attached["sessionId"],
                    timeout=self._timeout,
                    on_close=release,
                    block_resources=blocked,
                    proxy=proxy,
                    humanize=self._humanize if humanize is None else humanize,
                    seed=self._next_seed(),
                )
                await asyncio.gather(
                    page._initialize(None), self._dress(page, identity, persona, placed)
                )
                for script in self._init_scripts:
                    await page.add_init_script(script)
            except BaseException:
                spawn(cdp.send("Target.closeTarget", {"targetId": target}, timeout=5))
                page = None
                raise

            async def adopt(opened: str) -> AsyncPage:
                """A window the page opened, as a page of this session. It loads its first
                document before it is dressed: that one goes as Chrome's own."""
                joined = await cdp.send(
                    "Target.attachToTarget", {"targetId": opened, "flatten": True}
                )
                popup = AsyncPage(
                    cdp,
                    opened,
                    joined["sessionId"],
                    timeout=self._timeout,
                    on_close=self._pages.discard,
                    block_resources=blocked,
                    proxy=proxy,
                    humanize=page.humanize,
                    seed=self._next_seed(),
                )
                await popup._initialize(None)
                await self._dress(popup, identity, persona, placed)
                for script in self._init_scripts:
                    await popup.add_init_script(script)
                popup._adopt = adopt
                if self._state is not None:
                    popup._before_close = self._remember_page
                self._pages.add(popup)
                return popup

            page._adopt = adopt
            if self._state is not None:
                page._before_close = self._remember_page
            self._check_open()
            self._pages.add(page)
            if url is not None:
                site = _site(url)
                if self._cookie_pairs and (context, site) not in self._seeded:
                    self._seeded.add((context, site))
                    cookies = [
                        {"name": name, "value": value, "url": site}
                        for name, value in self._cookie_pairs
                    ]
                    await cdp.send(
                        "Storage.setCookies", {"cookies": cookies, "browserContextId": context}
                    )
                goto.setdefault("timeout", self._timeout)
                await page.goto(url, **goto)
            return page
        except BaseException:
            if page is not None:
                with contextlib.suppress(Exception):
                    await page.close()
            release(page)
            raise

    async def download(self, url: str, path, **options: "Unpack[RequestOptions]") -> Response:
        """Save the body of `url` to the file `path` as it arrives, in parts: memory stays
        small however large the file. It goes as the session, with its cookies and proxy,
        through Chrome's network stack (raw mode). The file appears only once it is
        complete; an answer of 400 or above is not saved, and its body is the response's
        text. Returns the response, its body empty."""
        target = Path(path).expanduser().absolute()
        if target.is_dir():
            raise IsADirectoryError(target)
        if not target.parent.is_dir():
            raise FileNotFoundError(f"No folder {target.parent} to save into")
        options = {**options, "mode": "raw", "_save_to": target}
        return await self.request("GET", url, **options)

    async def _dress_workers(self, engine, session: str, target: str, persona) -> None:
        """The workers a page starts, and frames of other sites in processes of their own,
        get the profile the page has: a script could otherwise compare what they say."""
        workers = engine.chromium.workers if engine.chromium else None
        if workers is None:
            return
        profile = self._profile
        if persona is not None and (persona.timezone or persona.locale):
            profile = replace(
                profile,
                timezone=persona.timezone or profile.timezone,
                locale=persona.locale or profile.locale,
            )
        identity = await engine.identity() or {}
        if self._mobile:
            identity = as_phone(identity) or identity
        await workers.register(session, target, profile, identity)

    def _tab_closed(self, tab) -> None:
        """A tab of this session is gone: so is what was set up for its workers."""
        engine = self._engine
        if tab.workers_dressed and engine and engine.chromium and engine.chromium.workers:
            engine.chromium.workers.remove_page(tab.session)

    async def _dress(
        self, page, identity: dict | None, persona: Persona | None, placed=None
    ) -> None:
        """Give a page what this session's requests get: User-Agent, headers, screen."""
        override = dict((as_phone(identity) if self._mobile else identity) or {})
        agent = self._headers.get("user-agent")
        if agent:
            override["userAgent"] = agent[1]
        language = self._headers.get("accept-language")
        if override and (language or (persona and persona.languages)):
            override["acceptLanguage"] = language[1] if language else persona.languages
        # Independent of each other: sent together, and answered together once the tab's
        # renderer runs.
        calls = []
        if persona:
            calls.append(apply_persona(page.send, persona, None))
        if self._profile is not None:
            calls.append(
                self._dress_workers(self._attach(), page.session_id, page.target_id, persona)
            )
        if override:
            calls.append(page.send("Emulation.setUserAgentOverride", override))
        extra = {name: value for key, (name, value) in self._headers.items() if key != "user-agent"}
        if extra:
            calls.append(page.send("Network.setExtraHTTPHeaders", {"headers": extra}))
        width, height = self._viewport or (PHONE_SIZE if self._mobile else (0, 0))
        screen = PHONE_SIZE if self._mobile else self._screen
        scale = PHONE_SCALE if self._mobile else 1 if self._viewport else 0
        calls.append(
            page.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": width,
                    "height": height,
                    "deviceScaleFactor": scale,
                    "mobile": self._mobile,
                    "screenWidth": screen[0],
                    "screenHeight": screen[1],
                },
            )
        )
        if self._mobile:
            calls.append(
                page.send(
                    "Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5}
                )
            )
        if self._geolocation is not None or placed is not None:
            latitude, longitude = placed or self._geolocation
            calls.append(
                page.send(
                    "Emulation.setGeolocationOverride",
                    {"latitude": latitude, "longitude": longitude, "accuracy": 20},
                )
            )
        await asyncio.gather(*calls)

    async def get(self, url: str, **options: "Unpack[RequestOptions]") -> Response:
        return await self.request("GET", url, **options)

    async def post(self, url: str, **options: "Unpack[RequestOptions]") -> Response:
        return await self.request("POST", url, **options)

    @property
    def closed(self) -> bool:
        """True once `close()` was called."""
        return self._closed

    async def start(self) -> None:
        """Start Chromium and this session's context now; the same as `warm()`.

        Not needed: the first request starts them. Useful when the process is managed by
        hand, without `with`: `start()` once, requests, then `close()`.
        """
        await self.warm()

    async def warm(self) -> None:
        """Start Chromium and this session's context now instead of with the first request.

        Call it while your service starts, and the first request is as fast as the rest.
        With a proxy pool the context of the first proxy in turn is prepared.
        """
        try:
            default = self._plan("GET", "http://127.0.0.1/", {})
        except (ValueError, LeanpageError):
            default = None
        engine = self._attach(bool(self._imageless(default)))
        cdp = await engine.connect()
        proxy = self._pool._pick() if self._pool else self._proxy
        context = await self._context(engine, cdp, proxy)
        await self._context_ready(engine, cdp, proxy, context)
        await engine.identity()

    async def _snapshot(self) -> None:
        """Keep this session's cookies through a deliberate browser restart.

        The engine calls it before it replaces Chromium (see `recycle_after`): the cookies
        of every context are read now and set again in the context the new browser makes.
        """
        engine = self._engine
        if not (engine and engine.alive and self._bound == engine.generation):
            return
        for proxy, context in tuple(self._contexts.items()):
            await self._setup_done(context)
            with contextlib.suppress(LeanpageError, TimeoutError):
                result = await engine.cdp.send(
                    "Storage.getCookies", {"browserContextId": context}, timeout=5
                )
                self._carried.pop(proxy, None)
                self._carried[proxy] = [
                    {key: cookie[key] for key in _CARRIED_FIELDS if cookie.get(key) is not None}
                    for cookie in result["cookies"]
                ]
        while len(self._carried) > _MAX_CONTEXTS:  # As their contexts would have gone.
            del self._carried[next(iter(self._carried))]

    async def save_state(self, path=None) -> None:
        """Write this session's cookies to `path` (default: the session's `state` file)."""
        target = Path(path) if path else self._state
        if target is None:
            raise ValueError("No path: pass one, or create the session with state=...")
        cookies = await self.get_cookies()
        for page in tuple(self._pages):  # Open pages: their localStorage as it is now.
            with contextlib.suppress(LeanpageError, TimeoutError):
                self._remember(await page.evaluate(_LOCAL, timeout=5))
        await asyncio.to_thread(save_state, target, cookies, self._local)

    async def _remember_page(self, page) -> None:
        self._remember(await page.evaluate(_LOCAL, timeout=5))

    def _remember(self, found) -> None:
        """Keep what _LOCAL read, for the state file."""
        if not found or not isinstance(found, list) or len(found) != 2:
            return
        origin, entries = found
        if not isinstance(origin, str) or not origin.startswith(("http://", "https://")):
            return
        self._local.pop(origin, None)
        if entries and sum(len(key) + len(value) for key, value in entries) <= _LOCAL_LIMIT:
            self._local[origin] = entries
        while len(self._local) > _LOCAL_ORIGINS:
            del self._local[next(iter(self._local))]

    async def get_cookies(self) -> list[dict]:
        """This session's cookies as Chromium reports them (name, value, domain, path, ...).

        With a proxy pool every proxy has its own cookie jar; all of them are returned.
        """
        engine = self._engine
        # Cookies kept through a browser replacement and not yet back in a new context.
        cookies: list[dict] = [cookie for kept in self._carried.values() for cookie in kept]
        if not (engine and engine.alive and self._bound == engine.generation):
            return cookies
        for context in tuple(self._contexts.values()):
            await self._setup_done(context)
            result = await engine.cdp.send("Storage.getCookies", {"browserContextId": context})
            cookies.extend(result["cookies"])
        return cookies

    async def close(self) -> None:
        """Drop this session's tabs, cookies and cache. The last close stops Chromium."""
        if self._closing is None:
            self._closed = True
            self._closing = asyncio.ensure_future(self._close())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await asyncio.shield(self._closing)  # Finish cleaning up, then honour the cancel.
            raise

    async def _close(self) -> None:
        for tab in tuple(self._tabs):
            tab.abort(BrowserClosedError("Session was closed during the request"))
        await self._http.close()
        if self._resolver is not None:
            self._resolver.close()
        if self._state is not None and self._pages:  # Read while the pages are there.
            for page in tuple(self._pages):
                with contextlib.suppress(LeanpageError, TimeoutError):
                    self._remember(await page.evaluate(_LOCAL, timeout=5))
        await asyncio.gather(*(page.close() for page in tuple(self._pages)), return_exceptions=True)
        if self._state is not None and self._contexts:
            try:
                await self.save_state()
            except (LeanpageError, TimeoutError, OSError) as exc:
                log.warning("Could not save the session state to %s: %r", self._state, exc)
        if self._leaving is not None:  # The browser it moved from goes first.
            await asyncio.gather(self._leaving, return_exceptions=True)
        engine = self._engine
        if engine is None:
            return
        contexts = tuple(self._contexts.values())
        workers = engine.chromium.workers if engine.chromium is not None else None
        for context in contexts:
            self._forget_setup(context)
            if workers is not None:
                workers.remove_context(context)
        self._contexts.clear()
        self._seeded.clear()
        try:
            if contexts and engine.alive and self._bound == engine.generation:
                engine.forget(contexts)
                await asyncio.gather(
                    *(
                        engine.cdp.send(
                            "Target.disposeBrowserContext",
                            {"browserContextId": context},
                            timeout=5,
                        )
                        for context in contexts
                    ),
                    return_exceptions=True,
                )
        finally:
            relays, self._relays = tuple(self._relays.values()), {}
            await asyncio.gather(*(relay.close() for relay in relays), return_exceptions=True)
            await engine.release(self)

    async def __aenter__(self) -> "AsyncSession":
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        return self

    async def __aexit__(self, *_) -> None:
        await self.close()


class _Worker:
    """The one background event loop behind every blocking Session of the process.

    One loop means one engine, so blocking sessions share a Chromium exactly like async ones.
    The thread lives while a Session is open. It is a daemon: a Session nobody closed must
    not keep the interpreter from exiting, and the exit hook then stops Chromium itself.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._users = 0
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._stopping: threading.Thread | None = None  # The last loop, still closing.

    def acquire(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                if self._stopping is not None:
                    # The last loop finishes closing first: two at once would be two
                    # engines, and a second Chromium beside one still being stopped.
                    self._stopping.join(timeout=_LAST_LOOP_WAIT)
                    self._stopping = None
                ready = threading.Event()

                def serve() -> None:
                    with compat.Runner() as runner:  # Cancels leftovers and joins helpers.
                        self._loop = runner.get_loop()
                        self._stop = asyncio.Event()
                        ready.set()
                        runner.run(self._stop.wait())

                self._users = 0
                self._thread = threading.Thread(target=serve, name="leanpage-sessions", daemon=True)
                self._thread.start()
                ready.wait()
            self._users += 1
            return self._loop

    def release(self) -> None:
        with self._lock:
            self._users -= 1
            if self._users > 0 or self._thread is None:
                return
            thread, self._thread = self._thread, None
            self._stopping = thread
            with contextlib.suppress(RuntimeError):  # The loop is already gone.
                self._loop.call_soon_threadsafe(self._stop.set)
        # Outside the lock: a Session opened meanwhile waits in acquire(), not here.
        thread.join(timeout=10)


_LAST_LOOP_WAIT = 120.0  # Seconds a new loop waits for the last one to close.
_worker = _Worker()


class Session:
    """Blocking twin of `AsyncSession`: the same options, methods and `Response`.

        with Session(proxy="http://user:password@host:8080", timeout=30) as session:
            response = session.get("https://example.com")

    Every Session of the process shares one Chromium, driven by one background thread.
    Sessions may be used from many threads at once; `max_pages` still bounds open tabs.
    """

    def __init__(self, **options: "Unpack[SessionOptions]"):
        self._async = AsyncSession(**options)  # Rejects bad options before any thread starts.
        self._lock = threading.Lock()
        self._closed = False
        self._loop = _worker.acquire()

    def _call(self, coroutine):
        if self._closed:
            coroutine.close()
            raise BrowserClosedError("Session is closed; create a new one")
        refuse_on_loop(self._loop, coroutine)
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()  # Ctrl+C in the waiting thread must also end the page load.
            raise

    def request(self, method: str, url: str, **options: "Unpack[RequestOptions]") -> Response:
        """See `AsyncSession.request` for the options."""
        return self._call(self._async.request(method, url, **options))

    def open(self, url: str | None = None, **options):
        """A live page to click, type, fill and read; see `AsyncSession.open`."""
        from .syncpage import Page

        return Page(self, self._call(self._async.open(url, **options)))

    def get(self, url: str, **options: "Unpack[RequestOptions]") -> Response:
        return self._call(self._async.request("GET", url, **options))

    def download(self, url: str, path, **options: "Unpack[RequestOptions]") -> Response:
        """See `AsyncSession.download`."""
        return self._call(self._async.download(url, path, **options))

    def map(self, urls, **options: "Unpack[ManyOptions]") -> list:
        """Load many addresses at once; see `AsyncSession.map`."""
        return self._call(self._async.map(urls, **options))

    def stream(self, urls, **options: "Unpack[ManyOptions]"):
        """Yield `(url, response)` as loads finish; see `AsyncSession.stream`.

        Leaving the loop early cancels the loads still running.
        """
        return self._pumped(lambda: self._async.stream(urls, **options))

    def crawl(self, start: str, **options):
        """Follow a site's links; yield `(url, response)`; see `AsyncSession.crawl`.

        Leaving the loop early cancels the loads still running.
        """
        return self._pumped(lambda: self._async.crawl(start, **options))

    def site_urls(self, start: str, **options) -> list[str]:
        """A site's addresses from its sitemaps and links; see `AsyncSession.site_urls`."""
        return self._call(self._async.site_urls(start, **options))

    def _pumped(self, items):
        """The items of the async generator `items()` makes, yielded on this thread."""
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        # One item at a time: the loads wait while this thread has not taken the last one.
        # Taking it wakes the loop, which does not ask again and again meanwhile.
        arrived: queue.Queue = queue.Queue()
        taken = asyncio.Event()
        finished = object()

        async def hand(item) -> None:
            arrived.put_nowait(item)
            await taken.wait()
            taken.clear()

        async def pump() -> None:
            try:
                async for item in items():
                    await hand(item)
            except asyncio.CancelledError:
                raise  # The reader went away: nobody waits for the rest.
            except BaseException as exc:  # Handed to the caller's thread to raise there.
                arrived.put_nowait(_Raised(exc))
                return
            arrived.put_nowait(finished)

        future = asyncio.run_coroutine_threadsafe(pump(), self._loop)
        try:
            while (item := arrived.get()) is not finished:
                if isinstance(item, _Raised):
                    raise item.error
                with contextlib.suppress(RuntimeError):  # A loop that is gone needs none.
                    self._loop.call_soon_threadsafe(taken.set)
                yield item
        finally:
            future.cancel()

    def post(self, url: str, **options: "Unpack[RequestOptions]") -> Response:
        return self._call(self._async.request("POST", url, **options))

    @property
    def closed(self) -> bool:
        """True once `close()` was called."""
        return self._closed

    def start(self) -> None:
        """Start Chromium now; the same as `warm()`. See `AsyncSession.start`."""
        self.warm()

    def warm(self) -> None:
        """Start Chromium now instead of with the first request."""
        self._call(self._async.warm())

    def get_cookies(self) -> list[dict]:
        return self._call(self._async.get_cookies())

    def stats(self) -> dict:
        """What this session has spent: see `AsyncSession.stats`."""
        return self._async.stats()

    def save_state(self, path=None) -> None:
        """Write the cookies to `path` (default: the session's `state` file)."""
        self._call(self._async.save_state(path))

    def close(self) -> None:
        """Drop this session's tabs, cookies and cache. The last close stops Chromium."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            asyncio.run_coroutine_threadsafe(self._async.close(), self._loop).result()
        finally:
            _worker.release()

    def __enter__(self) -> "Session":
        if self._closed:
            raise BrowserClosedError("Session is closed; create a new one")
        return self

    def __exit__(self, *_) -> None:
        self.close()


class _Raised:
    def __init__(self, error: BaseException):
        self.error = error


def _one_shot(method: str, url: str, options: dict) -> Response:
    chosen = {name: options.pop(name) for name in tuple(options) if name in _SESSION_OPTIONS}
    with Session(**chosen) as session:
        return session.request(method, url, **options)


def get(url: str, **options) -> Response:
    """One blocking page load: starts Chromium, loads, stops it. Takes session and request
    options alike. For more than a few pages, keep a `Session` open instead."""
    return _one_shot("GET", url, options)


def post(url: str, **options) -> Response:
    """One blocking POST navigation; see `get`."""
    return _one_shot("POST", url, options)
