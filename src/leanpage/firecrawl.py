"""Firecrawl's v2 scrape, batch scrape, crawl and map calls, answered by `leanpage serve`.

    POST   /v2/scrape                    one page: markdown, html, rawHtml, links, images,
                                         screenshot; with actions on the page before
    POST   /v2/batch/scrape              many pages; answers a job id
    GET    /v2/batch/scrape/<id>         the job's status and its pages, about 10 MB at a time
    GET    /v2/batch/scrape/<id>/errors  the pages that failed to load
    DELETE /v2/batch/scrape/<id>         stop the job
    POST   /v2/crawl                     start following a site's links; answers a job id
    GET    /v2/crawl/<id>                the job's status and its pages, about 10 MB at a time
    GET    /v2/crawl/<id>/errors         the pages that failed to load
    DELETE /v2/crawl/<id>                stop the job
    POST   /v2/map                       a site's addresses: its page's links and its sitemap

Request and response bodies follow Firecrawl's API (docs.firecrawl.dev/api-reference), so
its SDKs work with leanpage's address as their API URL and the server's token as the key.
What needs Firecrawl's own services is refused: formats such as json and summary, webhooks,
prompts. The pages of a job wait in a temporary file, not in memory. See docs/serve.md.
"""

import asyncio
import base64
import contextlib
import datetime
import json
import re
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit, urlunsplit

from .errors import JavaScriptError, NavigationError, RequestTimeout
from .response import Response, is_html

FORMATS = ("markdown", "html", "rawHtml", "links", "images", "screenshot")
CRAWL_LIMIT = 1000  # Pages of a crawl that does not say.
MAX_CRAWL_LIMIT = 10_000
MAX_BATCH = 10_000  # Addresses of one batch scrape.
BATCH_CONCURRENCY = 8  # Pages of a batch loading at once, unless maxConcurrency says.
MAX_CRAWLS = 10  # Jobs, crawls and batch scrapes, running at the same time.
KEEP = 3600.0  # Seconds a finished job's pages are kept for its client to collect.
PAGE_BYTES = 10 * 1024 * 1024  # Pages of a job in one status answer, as Firecrawl pages them.
MAP_LIMIT = 5000
MAX_MAP_LIMIT = 100_000
MAX_ACTIONS = 50
CACHE_ENTRIES = 1000  # Scrape results kept for maxAge, at most this many...
CACHE_BYTES = 64 * 1024 * 1024  # ...and about this many bytes together.
MAX_AGE = 7 * 24 * 3600.0  # As Firecrawl, a week at most.
# The page-load outcomes of /metrics for the codes of failed loads.
OUTCOMES = {
    "SCRAPE_TIMEOUT": "timeout",
    "SCRAPE_FAILED": "navigation_error",
    "UNKNOWN_ERROR": "error",
}
ACTIONS = (
    "wait", "click", "write", "press", "scroll", "screenshot", "scrape", "executeJavascript",
    "pdf",
)  # fmt: skip
# Paper sizes of the pdf action, in inches, as Chrome's printToPDF takes them.
PAPER = {
    "A0": (33.1, 46.8), "A1": (23.4, 33.1), "A2": (16.54, 23.4), "A3": (11.7, 16.54),
    "A4": (8.27, 11.7), "A5": (5.83, 8.27), "A6": (4.13, 5.83), "Letter": (8.5, 11),
    "Legal": (8.5, 14), "Tabloid": (11, 17), "Ledger": (17, 11),
}  # fmt: skip
# location.country -> (the timezone pages report, the language without location.languages).
COUNTRIES = {
    "US": ("America/New_York", "en-US"), "GB": ("Europe/London", "en-GB"),
    "CA": ("America/Toronto", "en-CA"), "AU": ("Australia/Sydney", "en-AU"),
    "NZ": ("Pacific/Auckland", "en-NZ"), "IE": ("Europe/Dublin", "en-IE"),
    "DE": ("Europe/Berlin", "de-DE"), "AT": ("Europe/Vienna", "de-AT"),
    "CH": ("Europe/Zurich", "de-CH"), "FR": ("Europe/Paris", "fr-FR"),
    "BE": ("Europe/Brussels", "fr-BE"), "NL": ("Europe/Amsterdam", "nl-NL"),
    "LU": ("Europe/Luxembourg", "fr-LU"), "ES": ("Europe/Madrid", "es-ES"),
    "PT": ("Europe/Lisbon", "pt-PT"), "IT": ("Europe/Rome", "it-IT"),
    "PL": ("Europe/Warsaw", "pl-PL"), "CZ": ("Europe/Prague", "cs-CZ"),
    "SK": ("Europe/Bratislava", "sk-SK"), "HU": ("Europe/Budapest", "hu-HU"),
    "RO": ("Europe/Bucharest", "ro-RO"), "BG": ("Europe/Sofia", "bg-BG"),
    "GR": ("Europe/Athens", "el-GR"), "SE": ("Europe/Stockholm", "sv-SE"),
    "NO": ("Europe/Oslo", "nb-NO"), "DK": ("Europe/Copenhagen", "da-DK"),
    "FI": ("Europe/Helsinki", "fi-FI"), "EE": ("Europe/Tallinn", "et-EE"),
    "LV": ("Europe/Riga", "lv-LV"), "LT": ("Europe/Vilnius", "lt-LT"),
    "UA": ("Europe/Kyiv", "uk-UA"), "RU": ("Europe/Moscow", "ru-RU"),
    "TR": ("Europe/Istanbul", "tr-TR"), "IL": ("Asia/Jerusalem", "he-IL"),
    "AE": ("Asia/Dubai", "ar-AE"), "SA": ("Asia/Riyadh", "ar-SA"),
    "EG": ("Africa/Cairo", "ar-EG"), "ZA": ("Africa/Johannesburg", "en-ZA"),
    "NG": ("Africa/Lagos", "en-NG"), "KE": ("Africa/Nairobi", "en-KE"),
    "IN": ("Asia/Kolkata", "en-IN"), "PK": ("Asia/Karachi", "en-PK"),
    "BD": ("Asia/Dhaka", "bn-BD"), "CN": ("Asia/Shanghai", "zh-CN"),
    "HK": ("Asia/Hong_Kong", "zh-HK"), "TW": ("Asia/Taipei", "zh-TW"),
    "JP": ("Asia/Tokyo", "ja-JP"), "KR": ("Asia/Seoul", "ko-KR"),
    "SG": ("Asia/Singapore", "en-SG"), "MY": ("Asia/Kuala_Lumpur", "ms-MY"),
    "TH": ("Asia/Bangkok", "th-TH"), "VN": ("Asia/Ho_Chi_Minh", "vi-VN"),
    "ID": ("Asia/Jakarta", "id-ID"), "PH": ("Asia/Manila", "en-PH"),
    "BR": ("America/Sao_Paulo", "pt-BR"), "AR": ("America/Argentina/Buenos_Aires", "es-AR"),
    "MX": ("America/Mexico_City", "es-MX"), "CL": ("America/Santiago", "es-CL"),
    "CO": ("America/Bogota", "es-CO"), "PE": ("America/Lima", "es-PE"),
}  # fmt: skip
# What a scrape's result depends on: the key of its cache entry, with the address.
_KEYED = (
    "formats", "onlyMainContent", "includeTags", "excludeTags", "headers", "waitFor", "mobile",
    "location", "skipTlsVerification", "leanpage",
)  # fmt: skip
# leanpage's own options that a scrape with actions takes; the page is opened, not requested.
_PAGE_OPTIONS = ("wait_until", "wait_for", "block_resources")
_RAW_OPTIONS = ("headers", "timeout", "verify")  # Those of a scrape that raw mode takes too.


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
    if isinstance(error, Failure):
        return error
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


def _text(action: dict, name: str, where: str, required: bool = True) -> str | None:
    value = action.get(name)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value):
        raise Failure(400, f'{where}: "{name}" must be a string')
    return value


def _actions(value) -> list[dict]:
    """Firecrawl's actions, checked; each as given."""
    if not value:
        return []
    if not isinstance(value, list) or len(value) > MAX_ACTIONS:
        raise Failure(400, f'"actions" must be a list of at most {MAX_ACTIONS} actions')
    for index, action in enumerate(value):
        where = f"actions[{index}]"
        kind = action.get("type") if isinstance(action, dict) else None
        if kind not in ACTIONS:
            raise Failure(400, f'{where}: "type" is one of {", ".join(ACTIONS)}')
        if kind == "wait":
            wait, selector = action.get("milliseconds"), action.get("selector")
            if (wait is None) == (selector is None):
                raise Failure(400, f'{where}: a wait takes "milliseconds" or a "selector"')
            if wait is not None and not (_seconds(wait, f"{where}.milliseconds") or 0) > 0:
                raise Failure(400, f'{where}: "milliseconds" must be 1 or more')
            _text(action, "selector", where, required=selector is not None)
        elif kind == "click":
            _text(action, "selector", where)
            _flag(action, "all", False)
        elif kind == "write":
            _text(action, "text", where)
        elif kind == "press":
            _text(action, "key", where)
        elif kind == "scroll":
            if action.get("direction", "down") not in ("up", "down"):
                raise Failure(400, f'{where}: "direction" is "up" or "down"')
            _text(action, "selector", where, required=False)
        elif kind == "screenshot":
            _flag(action, "fullPage", False)
        elif kind == "executeJavascript":
            _text(action, "script", where)
        elif kind == "pdf":
            if action.get("format", "Letter") not in PAPER:
                raise Failure(400, f'{where}: "format" is one of {", ".join(PAPER)}')
            _flag(action, "landscape", False)
            scale = action.get("scale", 1)
            if isinstance(scale, bool) or not isinstance(scale, (int, float)):
                raise Failure(400, f'{where}: "scale" must be a number')
            if not 0.1 <= scale <= 2:
                raise Failure(400, f'{where}: "scale" must be from 0.1 to 2')
    return value


def _tags(body: dict, name: str) -> list[str] | None:
    """includeTags or excludeTags, checked as markdown() checks its selectors."""
    value = body.get(name)
    if not value:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Failure(400, f'"{name}" must be a list of selectors')
    from .extract import markdown

    option = "include" if name == "includeTags" else "exclude"
    try:
        markdown("", "http://127.0.0.1/", **{option: value})
    except ValueError as error:
        raise Failure(400, f'"{name}": {error}') from None
    return value


def _place(body: dict) -> dict:
    """Session options for `location`: the country's timezone, and its language unless
    `languages` names one. The address pages see stays the server's (or its proxy's)."""
    place = body.get("location")
    if place is None:
        return {}
    if not isinstance(place, dict):
        raise Failure(400, '"location" must be an object such as {"country": "DE"}')
    country = place.get("country", "US")
    if not isinstance(country, str) or not re.fullmatch(r"[A-Za-z]{2}", country):
        raise Failure(400, '"location.country" must be a two-letter country code, as "DE"')
    languages = place.get("languages") or []
    if not isinstance(languages, list) or not all(
        isinstance(item, str) and item.strip() for item in languages
    ):
        raise Failure(400, '"location.languages" must be a list of languages, as ["de-DE"]')
    zone, language = COUNTRIES.get(country.upper(), (None, None))
    found = {}
    if zone:
        found["timezone"] = zone
    if languages or language:
        found["locale"] = languages[0].strip() if languages else language
    return found


class Scrape:
    """What a scrape body (or a crawl's scrapeOptions) asks for, in leanpage's terms.

    `options` are request options; `session_options` are those of the session it needs
    (mobile, location, and with actions headers and TLS checks).
    """

    def __init__(self, body: dict, actions: bool = True):
        if not isinstance(body, dict):
            raise Failure(400, "The scrape options must be a JSON object")
        self.formats, self.full_page, self.quality = self._formats(body.get("formats"))
        self.main = _flag(body, "onlyMainContent", True)
        self.include = _tags(body, "includeTags")
        self.exclude = _tags(body, "excludeTags")
        self.actions = _actions(body.get("actions"))
        if self.actions and not actions:
            raise Failure(400, "actions are for scrape and batch scrape, not crawls", "UNSUPPORTED")
        options: dict = {}
        headers = body.get("headers")
        if headers is not None:
            valid = isinstance(headers, dict) and all(
                isinstance(key, str) and isinstance(value, str) for key, value in headers.items()
            )
            if not valid:
                raise Failure(400, '"headers" must be an object of strings')
            options["headers"] = headers
        self.timeout = _seconds(body.get("timeout"), "timeout") or None
        if self.timeout:
            options["timeout"] = self.timeout
        if _flag(body, "skipTlsVerification", False):
            options["verify"] = False
        self.wait = _seconds(body.get("waitFor"), "waitFor")
        own = body.get("leanpage") or {}
        if not isinstance(own, dict):
            raise Failure(400, '"leanpage" must be an object of request options')
        self.session_options = _place(body)
        if _flag(body, "mobile", False):
            self.session_options["mobile"] = True
        self.page_options: dict = {}
        if self.actions:
            unknown = own.keys() - set(_PAGE_OPTIONS)
            if unknown:
                raise Failure(
                    400,
                    f'With actions "leanpage" takes {", ".join(_PAGE_OPTIONS)}, '
                    f"not {', '.join(sorted(unknown))}",
                )
            # The page is opened in the session: what a request would send, the session does.
            self.session_options |= {
                name: options[name] for name in ("headers", "verify") if name in options
            }
            self.page_options = own
        else:
            if "screenshot" in self.formats:
                options["screenshot"] = self.shot()
            if _flag(body, "blockAds", True):  # Firecrawl's: ads and cookie banners left out.
                options["block_consent"] = True
            if self.wait:  # A pause after the page is ready, before it is read.
                pause = round(self.wait * 1000)
                options["evaluate"] = f"new Promise(done => setTimeout(done, {pause}))"
        self.options = options | own
        self.max_age = min(_seconds(body.get("maxAge"), "maxAge") or 0.0, MAX_AGE)
        self.store = _flag(body, "storeInCache", True)
        self.key = None
        if self.max_age and not self.actions:
            keyed = {name: body.get(name) for name in _KEYED}
            self.key = json.dumps(keyed, sort_keys=True, ensure_ascii=False, default=str)

    def shot(self, full_page: bool | None = None) -> dict:
        """The screenshot option: JPEG at the quality asked for, else PNG."""
        area = "full" if (self.full_page if full_page is None else full_page) else "viewport"
        if self.quality is None:
            return {"area": area}
        return {"area": area, "format": "jpeg", "quality": self.quality}

    @staticmethod
    def _formats(value) -> tuple[set[str], bool, int | None]:
        if value is None:
            return {"markdown"}, False, None
        if not isinstance(value, list):
            raise Failure(400, '"formats" must be a list')
        wanted, full_page, quality = set(), False, None
        for item in value:
            kind = item.get("type") if isinstance(item, dict) else item
            if isinstance(item, dict) and kind == "screenshot":
                full_page = full_page or bool(item.get("fullPage"))
                if item.get("quality") is not None:
                    quality = item["quality"]
                    if isinstance(quality, bool) or not isinstance(quality, int):
                        raise Failure(400, "a screenshot's quality is a whole number, 0 to 100")
                    quality = max(0, min(100, quality))
            if kind == "screenshot@fullPage":
                kind, full_page = "screenshot", True
            if kind not in FORMATS:
                raise Failure(
                    400,
                    f"leanpage does not make the format {kind!r}; it makes {', '.join(FORMATS)}",
                    "UNSUPPORTED_FORMAT",
                )
            wanted.add(kind)
        return wanted or {"markdown"}, full_page, quality

    def document(self, response, url: str) -> dict:
        """Firecrawl's document for a loaded page. Slow for a big page: call it in a thread."""
        found: dict = {}
        page = is_html(response.content_type)
        if "markdown" in self.formats:
            if page or response._pdf():
                found["markdown"] = response.markdown(
                    self.main, include=self.include, exclude=self.exclude
                )
            else:
                found["markdown"] = response.text
        if "html" in self.formats:
            found["html"] = response.text
        if "rawHtml" in self.formats:
            found["rawHtml"] = response.text
        if "links" in self.formats:
            found["links"] = response.links()
        if "images" in self.formats:
            from .extract import _image_urls

            found["images"] = _image_urls(response._html_text(), response.url)
        if "screenshot" in self.formats:
            shot = response.screenshot
            kind = "image/png" if self.quality is None else "image/jpeg"
            found["screenshot"] = _data_url(kind, shot) if shot else None
        found["metadata"] = metadata(response, url)
        return found


def _data_url(kind: str, data: bytes) -> str:
    return f"data:{kind};base64," + base64.b64encode(data).decode("ascii")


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


async def with_pdf_bytes(session, response, url: str, options: dict):
    """`response`, or for a PDF that a browser mode showed without keeping its bytes, the
    same address loaded again in raw mode, which keeps them."""
    if response._body is not None or not response._pdf():
        return response
    raw = {name: value for name, value in options.items() if name in _RAW_OPTIONS}
    return await session.get(url, **raw, mode="raw")


# --- Actions: a page worked before it is read ---------------------------------------------------

_CLICK_ALL = """(selector) => {
  const found = document.querySelectorAll(selector);
  for (const element of found) element.click();
  return found.length;
}"""
_SCROLL = """(selector, down) => {
  const element = selector ? document.querySelector(selector) : null;
  if (selector && !element) return false;
  const step = (element ? element.clientHeight : innerHeight) * (down ? 1 : -1);
  (element || window).scrollBy(0, step);
  return true;
}"""


async def _act(page, actions: list[dict], timeout: float | None) -> dict:
    """Run Firecrawl's actions on a live page; what they produced, as Firecrawl returns it."""
    found: dict = {"screenshots": [], "scrapes": [], "javascriptReturns": [], "pdfs": []}
    for index, action in enumerate(actions):
        kind = action["type"]
        try:
            await _one_action(page, action, timeout, found)
        except TimeoutError:
            target = action.get("selector")
            raise Failure(
                400,
                f"actions[{index}] ({kind}): {target!r} did not appear in time",
                "ACTION_FAILED",
            ) from None
        except (JavaScriptError, ValueError) as error:
            raise Failure(
                400, f"actions[{index}] ({kind}) failed: {error}", "ACTION_FAILED"
            ) from None
    return found


async def _one_action(page, action: dict, timeout: float | None, found: dict) -> None:
    kind = action["type"]
    selector = action.get("selector")
    if kind == "wait":
        if selector is not None:
            await page.wait_for(selector, timeout=timeout)
        else:
            await asyncio.sleep(action["milliseconds"] / 1000)
    elif kind == "click":
        if not action.get("all"):
            await page.click(selector, timeout=timeout)
        elif not await page.call(_CLICK_ALL, selector):
            raise ValueError(f"nothing matches {selector!r}")
    elif kind == "write":
        await page.type(None, action["text"])
    elif kind == "press":
        await page.press(None, action["key"])
    elif kind == "scroll":
        if not await page.call(_SCROLL, selector, action.get("direction", "down") == "down"):
            raise ValueError(f"nothing matches {selector!r}")
    elif kind == "screenshot":
        quality = action.get("quality")
        if isinstance(quality, int) and not isinstance(quality, bool):
            shot = await page.screenshot(
                full_page=bool(action.get("fullPage")),
                format="jpeg",
                quality=max(0, min(100, quality)),
            )
            found["screenshots"].append(_data_url("image/jpeg", shot))
        else:
            shot = await page.screenshot(full_page=bool(action.get("fullPage")))
            found["screenshots"].append(_data_url("image/png", shot))
    elif kind == "scrape":
        address = await page.evaluate("location.href")
        found["scrapes"].append({"url": address, "html": await page.content()})
    elif kind == "executeJavascript":
        reply = await page.send(
            "Runtime.evaluate",
            {
                "expression": action["script"],
                "awaitPromise": True,
                "returnByValue": True,
                "userGesture": True,
            },
        )
        if "exceptionDetails" in reply:
            details = reply["exceptionDetails"]
            message = details.get("exception", {}).get("description") or details.get("text")
            raise JavaScriptError(message or "the script threw")
        result = reply.get("result", {})
        found["javascriptReturns"].append(
            {"type": result.get("type"), "value": result.get("value")}
        )
    elif kind == "pdf":
        width, height = PAPER[action.get("format", "Letter")]
        reply = await page.send(
            "Page.printToPDF",
            {
                "landscape": bool(action.get("landscape")),
                "scale": action.get("scale", 1),
                "paperWidth": width,
                "paperHeight": height,
                "printBackground": True,
            },
            timeout=60,
        )
        found["pdfs"].append("data:application/pdf;base64," + reply["data"])


async def _with_actions(session, url: str, wanted: Scrape) -> dict:
    """Open the page, wait, run the actions, then read it as a scrape reads a page."""
    pictures = "screenshot" in wanted.formats or any(
        action["type"] in ("screenshot", "pdf") for action in wanted.actions
    )
    own = wanted.page_options
    goto = {"wait_until": own.get("wait_until", "load")}
    if wanted.timeout:
        goto["timeout"] = wanted.timeout
    blocked = own.get("block_resources", () if pictures else ("Image", "Media", "Font"))
    page = await session.open(url, block_resources=blocked, **goto)
    try:
        if own.get("wait_for"):
            await page.wait_for(own["wait_for"], timeout=wanted.timeout)
        if wanted.wait:
            await asyncio.sleep(wanted.wait)
        produced = await _act(page, wanted.actions, wanted.timeout)
        shown = await page.snapshot()
        response = Response(
            shown.url, shown.status_code, shown.headers, shown.text, shown.elapsed, mode="full"
        )
        if "screenshot" in wanted.formats:
            options = wanted.shot()
            response.screenshot = await page.screenshot(
                full_page=options["area"] == "full",
                format=options.get("format", "png"),
                quality=options.get("quality"),
            )
    finally:
        await page.close()
    document = await asyncio.to_thread(wanted.document, response, url)
    document["actions"] = produced
    return document


# --- Scrapes, and their cache for maxAge -----------------------------------------------------


def _weight(value) -> int:
    """About the bytes a document takes, for the cache's bound."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(len(key) + _weight(item) for key, item in value.items())
    if isinstance(value, list):
        return sum(_weight(item) for item in value)
    return 8


class Cache:
    """Scrape results kept for `maxAge`: at most `entries` of them and about `size` bytes,
    the least recently used going first, none older than a week. Only scrapes that give a
    maxAge use it."""

    def __init__(self, entries: int = CACHE_ENTRIES, size: int = CACHE_BYTES):
        self._items: OrderedDict[str, tuple[float, int, dict]] = OrderedDict()
        self._entries = entries
        self._size = size
        self._bytes = 0

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key: str, max_age: float) -> dict | None:
        item = self._items.get(key)
        if item is None:
            return None
        stored, _, document = item
        age = time.time() - stored
        if age > MAX_AGE:
            self._drop(key)
            return None
        if age > max_age:
            return None
        self._items.move_to_end(key)
        found = {**document["metadata"], "cacheState": "hit", "cachedAt": _when(stored)}
        return {**document, "metadata": found}

    def put(self, key: str, document: dict) -> None:
        size = _weight(document)
        if size > self._size // 4:
            return  # One page would push out a quarter of the others.
        if key in self._items:
            self._drop(key)
        self._items[key] = (time.time(), size, document)
        self._bytes += size
        while len(self._items) > self._entries or self._bytes > self._size:
            self._drop(next(iter(self._items)))

    def _drop(self, key: str) -> None:
        _, size, _ = self._items.pop(key)
        self._bytes -= size


async def _scraped(session, url: str, wanted: Scrape, cache: Cache | None = None) -> dict:
    """Firecrawl's document for `url`: from the cache when `maxAge` allows, else loaded."""
    key = f"{url}\n{wanted.key}" if cache is not None and wanted.key else None
    if key:
        found = cache.get(key, wanted.max_age)
        if found is not None:
            return found
    try:
        if wanted.actions:
            return await _with_actions(session, url, wanted)
        response = await session.get(url, **wanted.options)
        response = await with_pdf_bytes(session, response, url, wanted.options)
    except Exception as error:
        raise failure_of(error) from None
    # Markdown of a big page takes a while: off the event loop, other tabs' traffic goes on.
    document = await asyncio.to_thread(wanted.document, response, url)
    if key:
        document["metadata"]["cacheState"] = "miss"
        if wanted.store and 200 <= response.status_code < 300:
            cache.put(key, document)
    return document


async def scrape(session, body: dict, wanted: Scrape | None = None, cache=None) -> dict:
    """Answer a scrape. `session` must have `wanted.session_options`; `cache` keeps
    results for scrapes that give a maxAge."""
    url = _url(body)
    wanted = wanted or Scrape(body)
    return {"success": True, "data": await _scraped(session, url, wanted, cache)}


# --- Map ---------------------------------------------------------------------------------------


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
        found += [page.url, *await asyncio.to_thread(page.links)]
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


# --- Jobs: crawls and batch scrapes ------------------------------------------------------------


def _when(seconds: float) -> str:
    moment = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _temp_dir() -> str | None:
    from .engine import options

    return options().temp_dir


class _Job:
    """A crawl or a batch scrape. Its finished pages are JSON lines in a temporary file, not
    in memory; the file goes when the job is closed (and with the process, on Linux)."""

    def __init__(self, kind: str, url: str | None):
        self.kind = kind  # "crawl" or "batch/scrape", as in its address.
        self.id = str(uuid.uuid4())
        self.url = url
        self.status = "scraping"
        self.errors: list[dict] = []
        self.total = 0
        self.created = time.time()
        self.finished: float | None = None
        self.task: asyncio.Task | None = None
        self._lock = threading.Lock()  # Pages are written and read in threads.
        self._file = None
        self._starts: list[int] = []  # Where each page's line starts in the file.
        self._end = 0
        self._closed = False

    @property
    def completed(self) -> int:
        return len(self._starts)

    def add(self, document: dict) -> None:
        """Keep a page. Writes to a file: call it in a thread."""
        line = json.dumps(document, ensure_ascii=False, separators=(",", ":"), default=str)
        data = line.encode("utf-8", "replace") + b"\n"  # A page may hold a lone surrogate.
        with self._lock:
            if self._closed:
                return
            if self._file is None:
                self._file = tempfile.TemporaryFile(
                    prefix="leanpage-job-", suffix=".jsonl", dir=_temp_dir()
                )
            self._file.seek(self._end)
            self._file.write(data)
            self._starts.append(self._end)
            self._end += len(data)

    def keep(self, wanted: Scrape, response, url: str) -> None:
        """Make the page's document and keep it; in a thread, as both take a while."""
        self.add(wanted.document(response, url))

    def read(self, skip: int, limit: int | None) -> list[bytes]:
        """The pages from the `skip`th on, each as its JSON: at most `limit`, and no more
        than PAGE_BYTES unless the first alone is larger. Reads a file: call it in a thread."""
        with self._lock:
            starts, count = self._starts, len(self._starts)
            if self._file is None or skip >= count:
                return []
            stop = count if limit is None else min(count, skip + limit)
            last, size = skip, 0
            while last < stop:
                end = starts[last + 1] if last + 1 < count else self._end
                if last > skip and size + end - starts[last] > PAGE_BYTES:
                    break
                size += end - starts[last]
                last += 1
            self._file.seek(starts[skip])
            data = self._file.read(size)
        return data.splitlines()

    def close(self) -> None:
        """Remove the pages' file; pages added after this are dropped."""
        with self._lock:
            self._closed = True
            if self._file is not None:
                self._file.close()
                self._file = None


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


def _address(url) -> bool:
    try:
        parts = urlsplit(url.strip())
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except (AttributeError, ValueError):
        return False


def _page_query(query: str) -> tuple[int, int | None]:
    """`skip` and `limit` of a status request's query string."""
    found = parse_qs(query)
    try:
        skip = int(found.get("skip", ["0"])[0])
        limit = int(found["limit"][0]) if "limit" in found else None
    except ValueError:
        skip = -1
    if skip < 0 or (limit is not None and limit < 1):
        raise Failure(400, '"skip" must be 0 or more and "limit" 1 or more')
    return skip, limit


class Jobs:
    """Crawls and batch scrapes: each runs in its own session until done or cancelled.

    `hide` removes proxy passwords from messages.
    """

    def __init__(self, hide=lambda text: text):
        self._jobs: OrderedDict[str, _Job] = OrderedDict()
        self._hide = hide

    def expire(self) -> None:
        """Forget the jobs that ended more than KEEP seconds ago, and remove their files."""
        now = time.time()
        for key, job in tuple(self._jobs.items()):
            if job.finished is not None and now - job.finished > KEEP:
                del self._jobs[key]
                job.close()

    def _job(self, kind: str, job_id: str) -> _Job:
        self.expire()
        job = self._jobs.get(job_id)
        if job is None or job.kind != kind:
            name = "crawl" if kind == "crawl" else "batch scrape"
            raise Failure(404, f"There is no {name} {job_id!r}, or it has expired", "NOT_FOUND")
        return job

    def _room(self) -> None:
        self.expire()
        if sum(job.status == "scraping" for job in self._jobs.values()) >= MAX_CRAWLS:
            raise Failure(
                429,
                f"{MAX_CRAWLS} crawls and batch scrapes are running; wait for one",
                "TOO_MANY_CRAWLS",
            )

    def _failed(self, url: str | None, message: str) -> dict:
        return {
            "id": str(uuid.uuid4()),
            "timestamp": _when(time.time()),
            "url": url,
            "error": self._hide(message),
        }

    def crawl(self, body: dict, new_session, base: str) -> dict:
        """Begin a crawl in a session from `new_session(**session_options)`, closed when the
        crawl ends; answer Firecrawl's job. `base` is the address clients reach this server at."""
        for name in ("prompt", "webhook"):
            if body.get(name):
                raise Failure(400, f'leanpage does not support "{name}" in crawls', "UNSUPPORTED")
        url = _url(body)
        wanted = Scrape(body.get("scrapeOptions") or {}, actions=False)
        options = _crawl_options(body, url)
        self._room()
        session = new_session(**wanted.session_options)
        job = _Job("crawl", url)
        self._jobs[job.id] = job
        job.task = asyncio.ensure_future(self._crawl(job, session, wanted, options))
        return {"success": True, "id": job.id, "url": f"{base}/v2/crawl/{job.id}"}

    async def _crawl(self, job: _Job, session, wanted: Scrape, options: dict) -> None:
        try:
            async for address, outcome in session.crawl(job.url, **options, **wanted.options):
                job.total += 1
                if not isinstance(outcome, Exception):
                    try:
                        outcome = await with_pdf_bytes(session, outcome, address, wanted.options)
                    except Exception as error:
                        outcome = error
                if isinstance(outcome, Exception):
                    message = f"{type(outcome).__name__}: {outcome}"
                    job.errors.append(self._failed(address, message))
                else:
                    await asyncio.to_thread(job.keep, wanted, outcome, address)
            job.status = "completed"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as error:
            job.status = "failed"
            job.errors.append(self._failed(job.url, f"{type(error).__name__}: {error}"))
        finally:
            job.finished = time.time()
            await session.close()

    def batch(self, body: dict, new_session, base: str, cache: Cache | None = None) -> dict:
        """Begin a batch scrape: each address scraped as /v2/scrape would, up to
        `maxConcurrency` at once, in one session from `new_session(**session_options)`."""
        if body.get("webhook"):
            raise Failure(400, 'leanpage does not support "webhook"', "UNSUPPORTED")
        urls = body.get("urls")
        if not isinstance(urls, list) or not urls:
            raise Failure(400, '"urls" must be a non-empty list of addresses')
        if len(urls) > MAX_BATCH:
            raise Failure(400, f'"urls" holds more than {MAX_BATCH} addresses')
        ignore = _flag(body, "ignoreInvalidURLs", False)
        valid = [url.strip() for url in urls if _address(url)]
        invalid = [url for url in urls if not _address(url)]
        if invalid and not ignore:
            shown = ", ".join(map(repr, invalid[:5]))
            raise Failure(400, f"Not http(s) addresses: {shown}; ignoreInvalidURLs skips them")
        if not valid:
            raise Failure(400, '"urls" holds no http(s) address')
        wanted = Scrape(body)
        concurrency = _count(body.get("maxConcurrency"), "maxConcurrency", BATCH_CONCURRENCY, 64)
        self._room()
        session = new_session(**wanted.session_options)
        job = _Job("batch/scrape", None)
        job.total = len(valid)
        self._jobs[job.id] = job
        job.task = asyncio.ensure_future(
            self._batch(job, session, valid, wanted, min(concurrency, len(valid)), cache)
        )
        answer = {"success": True, "id": job.id, "url": f"{base}/v2/batch/scrape/{job.id}"}
        if ignore:
            answer["invalidURLs"] = [str(url) for url in invalid]
        return answer

    async def _batch(self, job, session, urls, wanted, concurrency, cache) -> None:
        todo = iter(urls)

        async def work() -> None:
            for url in todo:  # One shared iterator: each worker takes the next address.
                try:
                    document = await _scraped(session, url, wanted, cache)
                except Failure as failure:
                    job.errors.append(self._failed(url, str(failure)))
                else:
                    await asyncio.to_thread(job.add, document)

        try:
            await asyncio.gather(*(work() for _ in range(concurrency)))
            job.status = "completed"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as error:
            job.status = "failed"
            job.errors.append(self._failed(None, f"{type(error).__name__}: {error}"))
        finally:
            job.finished = time.time()
            await session.close()

    async def status(self, kind: str, job_id: str, base: str, query: str = "") -> bytes:
        """The job's status, as Firecrawl's JSON: its pages from `skip` on (in the query),
        about 10 MB of them, and `next`, the address of the rest, while there is more."""
        job = self._job(kind, job_id)
        skip, limit = _page_query(query)
        pages = await asyncio.to_thread(job.read, skip, limit)
        done = job.completed
        following = None
        if job.status == "scraping" or skip + len(pages) < done:
            following = f"{base}/v2/{kind}/{job.id}?skip={skip + len(pages)}"
            if limit is not None:
                following += f"&limit={limit}"
        head = {
            "success": True,
            "status": job.status,
            "total": max(job.total, done),
            "completed": done,
            "creditsUsed": done,
            "createdAt": _when(job.created),
            "expiresAt": _when((job.finished or time.time()) + KEEP),
            "next": following,
        }
        text = json.dumps(head, separators=(",", ":")).encode()
        return text[:-1] + b',"data":[' + b",".join(pages) + b"]}"

    def errors(self, kind: str, job_id: str) -> dict:
        return {"errors": list(self._job(kind, job_id).errors), "robotsBlocked": []}

    def cancel(self, kind: str, job_id: str) -> dict:
        job = self._job(kind, job_id)
        if job.task is not None and not job.task.done():
            job.task.cancel()
            job.status = "cancelled"
        return {"success": True, "status": job.status}

    async def close(self) -> None:
        """Stop every job, wait until their sessions are closed, remove their files."""
        tasks = [job.task for job in self._jobs.values() if job.task and not job.task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for job in self._jobs.values():
            job.close()
        self._jobs.clear()
