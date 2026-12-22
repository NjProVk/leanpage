import codecs
import html
import json
import re
from http import HTTPStatus
from typing import Any

from .errors import HTTPError

_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)
_XML_CHARSET = re.compile(rb"\s*<\?xml[^>]+encoding\s*=\s*[\"']([\w.:-]+)")
# What browsers read these encodings as: the larger one each is a part of.
_READ_AS = {
    "ascii": "cp1252",
    "iso8859-1": "cp1252",
    "iso8859-9": "cp1254",
    "iso8859-11": "cp874",
    "tis-620": "cp874",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "shift_jis": "cp932",
    "euc_kr": "cp949",
    "big5": "big5hkscs",
}
# The same in every encoding a page may be in, UTF-16 aside, and in none of what else Python
# has under a name ("undefined", which some servers send, "hex", "utf-7", "unicode_escape").
_ASCII = b"a\\x41+AGE-<"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_HEAD_END = re.compile(r"</head\s*>", re.IGNORECASE)
_TITLE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)


class Headers(dict):
    """Response headers: names are kept lower-case and found in any case, as requests and
    httpx let you write `headers["Content-Type"]`. Still a dict, so it is JSON as it is."""

    def __init__(self, items=(), **more):
        super().__init__()
        self.update(items, **more)

    def __getitem__(self, name):
        return super().__getitem__(name.lower())

    def __setitem__(self, name, value):
        super().__setitem__(name.lower(), value)

    def __delitem__(self, name):
        super().__delitem__(name.lower())

    def __contains__(self, name):
        return isinstance(name, str) and super().__contains__(name.lower())

    def get(self, name, default=None):
        return super().get(name.lower(), default) if isinstance(name, str) else default

    def pop(self, name, *default):
        return super().pop(name.lower(), *default)

    def setdefault(self, name, default=None):
        return super().setdefault(name.lower(), default)

    def update(self, items=(), **more):
        for name, value in dict(items, **more).items():
            self[name] = value

    def copy(self) -> "Headers":
        return Headers(self)


def charset_of(body: bytes, content_type: str = "") -> str:
    """The encoding of a raw body, as a browser finds it: a byte order mark, the header's
    charset, an XML declaration, a <meta>, UTF-8.

    Returned as Python's name for it; a charset that is not known counts as UTF-8.
    """
    if body.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if body.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    declared = _HEADER_CHARSET.search(content_type)
    if declared:
        return _named(declared.group(1))
    start = body[:4096]
    said = _XML_CHARSET.match(start) or _META_CHARSET.search(start)
    name = _named(said.group(1).decode("ascii")) if said else "utf-8"
    return "utf-8" if name.startswith("utf-16") else name  # It could not have been read so far.


def _named(charset: str) -> str:
    """Python's name for the encoding browsers read under this one; UTF-8 for an unknown."""
    name = charset.lower()
    # Names that browsers know and Python does not: x-cp1251, windows-949, iso-8859-8-i.
    plain = re.sub("^(windows|dos)-", "cp", name)
    for known in (name, name.removeprefix("x-"), plain, name.removesuffix("-i")):
        try:
            found = codecs.lookup(known).name
            found = _READ_AS.get(found, found)
            if found.startswith("utf-16") or _ASCII.decode(found, "replace") == _ASCII.decode():
                return found
        except (LookupError, UnicodeError):
            continue
    return "utf-8"


def title_of(text: str, content_type: str = "") -> str | None:
    """A document's <title> as a browser tab shows it, or None when it has none.

    Entities are decoded and runs of whitespace become one space. Only the <head> is
    searched when there is one: an SVG in the body has <title> elements of its own.
    """
    if content_type and "html" not in content_type and "xml" not in content_type:
        return None
    end = _HEAD_END.search(text)
    found = _TITLE.search(text, 0, end.start() if end else len(text))
    if found is None:
        return None
    return " ".join(html.unescape(found.group(1)).split())


def is_html(content_type: str) -> bool:
    """Whether a media type ("text/html", without parameters) is HTML; none counts as HTML."""
    return not content_type or "html" in content_type


_PDF_TYPES = frozenset({"application/pdf", "application/x-pdf"})
_UNTYPED = frozenset({"", "application/octet-stream", "binary/octet-stream"})


def is_pdf(content_type: str, start: bytes) -> bool:
    """Whether a body is a PDF: by its media type, or by its first bytes (`start`) when the
    server sent none or a generic one."""
    if content_type in _PDF_TYPES:
        return True
    return content_type in _UNTYPED and start[:5] == b"%PDF-"


def decode(body: bytes, content_type: str = "") -> str:
    """Text of a raw response body, decoded as `charset_of` says."""
    return body.decode(charset_of(body, content_type), errors="replace")


class Response:
    """What a page load produced.

    url          final address, after redirects
    status_code  HTTP status of the final document; also `status`
    reason       its reason phrase, as the server sent it or else the standard one ("OK")
    headers      its response headers, names in lower case
    title        the document's <title>, or None (also for JSON and in status mode)
    text         fast and full mode: the document after its scripts ran (JSON and plain text
                 as they were sent); empty with html=False. Raw mode: the body the server
                 sent, decoded. Status mode: empty.
    content      raw mode: the exact bytes the server sent; status mode: empty.
                 Otherwise `text` as UTF-8.
    encoding     the encoding of `content`
    history      the redirects that led here, oldest first, each a Response without a body
    mode         "fast", "full", "raw", "status" or "http": how this response was obtained
    complete     False when the document arrived but the page did not finish in time
    elapsed      seconds this attempt took, without waiting for a free tab
    attempts     how many attempts were made (1 unless retries happened)
    proxy        `user@host:port` of the proxy that served it, or None; never the password
    blocked      with `detect_blocks`: what answered instead of the site ("cloudflare",
                 "captcha", "rate-limit", ...; see `leanpage.blocks`), or None
    transferred  bytes received from the network for it: headers and bodies as they came,
                 compressed; in fast and full mode with the page's scripts, styles and data.
                 Raw and status mode count the headers and the declared body length.
    result       value of the `evaluate` script, if one was given
    data         what an `extract` spec found in the page, if one was given
    captured     responses of the page's own requests that matched `capture`, each a dict
                 with url, method, status, headers, and json or text
    screenshot   PNG bytes, if a screenshot was requested
    pdf          PDF bytes, if a PDF was requested
    visible_html with `visible=True` in fast and full mode: the HTML of what a visitor
                 sees, without what the page's styles hide; else None. `text` stays the
                 whole document, for `meta`, `json_ld()` and the rest

    Names used by other HTTP clients work too: `status` (aiohttp), `reason_phrase`
    (httpx), `is_success`, `is_redirect`, `is_error`, `content_type`.

    Parsing helpers read `text`: `links()`, `meta`, `json_ld()`, `tables()`, `markdown()`
    (see `leanpage.extract`). They find nothing in a response that is not HTML.
    """

    __slots__ = (
        "_body",
        "_reason",
        "_seen",
        "_title",
        "_tree",
        "_visible",
        "attempts",
        "blocked",
        "captured",
        "collected",
        "complete",
        "timings",
        "data",
        "elapsed",
        "encoding",
        "headers",
        "history",
        "mode",
        "pdf",
        "proxy",
        "result",
        "screenshot",
        "status_code",
        "text",
        "transferred",
        "url",
        "visible_html",
    )

    def __init__(
        self,
        url: str,
        status_code: int,
        headers: dict[str, str],
        text: str,
        elapsed: float,
        complete: bool = True,
        *,
        mode: str = "fast",
        body: bytes | None = None,
        reason: str = "",
    ):
        self.url = url
        self.status_code = status_code
        self.headers = Headers(headers)
        self.text = text
        self.elapsed = elapsed
        self.complete = complete
        self.mode = mode
        self.attempts = 1
        self.proxy: str | None = None
        self.result: Any = None
        self.data: Any = None
        self.captured: list[dict] = []
        self.collected: list[str] = []  # With collect=: HTML of each match, in order.
        # Browser modes: seconds spent waiting for the proxy's place, queued for a tab,
        # getting the context and the tab ready, on the navigation, waiting, looking around
        # (humanize, scroll), reading; reused_tab.
        self.timings: dict = {}
        self.screenshot: bytes | None = None
        self.pdf: bytes | None = None
        self.history: list[Response] = []
        self.transferred = 0
        self.blocked: str | None = None
        self._body = body
        self._reason = reason
        self._title: str | None = None  # The page's own, when it came without its HTML.
        self._seen = None  # What such a page found of the block marks (blocks.Seen).
        self._tree = None
        self.visible_html: str | None = None
        self._visible = False  # The request asked for visible=True: markdown() follows it.
        # Rendered text is re-encoded as UTF-8; raw bytes keep the server's encoding.
        self.encoding = (
            "utf-8" if body is None else charset_of(body, headers.get("content-type", ""))
        )

    @property
    def status(self) -> int:
        """The same as `status_code`, under aiohttp's name."""
        return self.status_code

    @property
    def reason(self) -> str:
        if self._reason:
            return self._reason
        try:
            return HTTPStatus(self.status_code).phrase
        except ValueError:
            return ""

    @property
    def reason_phrase(self) -> str:
        """The same as `reason`, under httpx's name."""
        return self.reason

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def is_redirect(self) -> bool:
        """A redirect that names where to go, as `allow_redirects=False` returns it."""
        return self.status_code in _REDIRECTS and "location" in self.headers

    @property
    def is_error(self) -> bool:
        return self.status_code >= 400

    @property
    def title(self) -> str | None:
        """The page's <title>, as a browser tab shows it; None when there is none."""
        if self._title is not None:
            return self._title
        return title_of(self.text, self.content_type)

    @property
    def content_type(self) -> str:
        """The media type without its parameters, in lower case: "text/html"."""
        return self.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8") if self._body is None else self._body

    def json(self, **options) -> Any:
        """`text` parsed as JSON; options go to `json.loads`."""
        return json.loads(self.text, **options)

    def raise_for_status(self) -> "Response":
        if self.status_code >= 400:
            raise HTTPError(f"HTTP {self.status_code} for {self.url}", self)
        return self

    def _parsed(self):
        if self._tree is None:
            try:
                from selectolax.lexbor import LexborHTMLParser
            except ImportError as exc:
                raise ImportError(
                    'CSS selectors need selectolax: pip install "leanpage[parse]"'
                ) from exc
            self._tree = LexborHTMLParser(self.text)
        return self._tree

    def css(self, selector: str) -> list:
        """Elements matching a CSS selector (selectolax nodes: `.text()`, `.attributes`)."""
        return self._parsed().css(selector)

    def css_first(self, selector: str):
        """The first matching element, or None."""
        return self._parsed().css_first(selector)

    def _html_text(self) -> str:
        """`text` if it is an HTML document, else "": the helpers below then find nothing."""
        return self.text if is_html(self.content_type) else ""

    def _pdf(self) -> bool:
        """Whether this is a PDF: by its type, or by its first bytes."""
        start = self._body[:5] if self._body is not None else self.text[:5].encode()
        return is_pdf(self.content_type, start)

    def links(self, internal: bool | None = None) -> list[str]:
        """Absolute http(s) addresses of the page's links, each once, without fragments.

        `internal=True` keeps links to this page's host, `internal=False` links elsewhere.
        """
        from .extract import links

        return links(self._html_text(), self.url, internal)

    @property
    def meta(self) -> dict:
        """title, description, canonical, lang, robots, og and twitter; see `extract.meta`."""
        from .extract import meta

        return meta(self._html_text(), self.url)

    def json_ld(self) -> list:
        """The page's JSON-LD blocks, parsed; an array in a block contributes its items."""
        from .extract import json_ld

        return json_ld(self._html_text())

    def tables(self) -> list[list[list[str]]]:
        """Every table as rows of cell texts."""
        from .extract import tables

        return tables(self._html_text())

    def page_data(self) -> dict:
        """The JSON the page carries for its scripts (__NEXT_DATA__, __NUXT_DATA__,
        window.__INITIAL_STATE__, ...), by where it came from; see `extract.page_data`."""
        from .extract import page_data

        return page_data(self._html_text())

    def markdown(
        self, main: "bool | str" = True, *, visible: bool | None = None, **options
    ) -> "str | list[str]":
        """The page as Markdown; `main=True` keeps only its main content, `main="auto"`
        always finds it by scoring. `include` and `exclude` take simple selectors. Options
        for language models: `max_chars`, `chunks`, `query`, `references`; see
        `extract.markdown`.

        `visible=True`, the default when the request asked for it: only what a visitor
        sees. From `visible_html` where the page was rendered with `visible=True`, with the
        page's real styles; otherwise what the HTML itself hides is left out (`hidden`,
        `aria-hidden`, inline styles), as stylesheet rules are not known without a browser.

        A PDF gives its text, page by page with `---` between pages; it needs pypdfium2
        (`leanpage[pdf]`). Raw and http mode keep a PDF's bytes; fast and full mode do not,
        and give "". `pdf_pages=500` and `pdf_bytes=50 MiB` bound what is read."""
        if self._pdf():
            from .pdf import pdf_markdown

            return pdf_markdown(self._body or b"", **options)
        from .extract import markdown

        options.pop("pdf_pages", None)
        options.pop("pdf_bytes", None)
        if visible is None:
            visible = self._visible
        html = self.visible_html if visible and self.visible_html is not None else None
        if html is None:
            html = self._html_text()
        return markdown(html, self.url, main, visible=bool(visible), **options)

    def __repr__(self) -> str:
        return f"<Response [{self.status_code}]>"
