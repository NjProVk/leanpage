import json
import re
from typing import Any

from .errors import HTTPError

_HEADER_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)
_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)


def decode(body: bytes, content_type: str = "") -> str:
    """Text of a raw response body: the header's charset, a byte order mark, a <meta>, UTF-8."""
    declared = _HEADER_CHARSET.search(content_type)
    if declared:
        charset = declared.group(1)
    elif body.startswith(b"\xef\xbb\xbf"):
        charset = "utf-8-sig"
    elif body.startswith((b"\xff\xfe", b"\xfe\xff")):
        charset = "utf-16"
    else:
        meta = _META_CHARSET.search(body[:4096])
        charset = meta.group(1).decode("ascii") if meta else "utf-8"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:  # A charset name Python does not know.
        return body.decode("utf-8", errors="replace")


class Response:
    """What a page load produced.

    url          final address, after redirects
    status_code  HTTP status of the final document
    headers      its response headers, names in lower case
    text         full and fast mode: the document after its scripts ran (JSON and plain text
                 as they were sent). Raw mode: the body the server sent, decoded.
    content      raw mode: the exact bytes the server sent. Otherwise `text` as UTF-8.
    mode         "full", "fast" or "raw": how this response was obtained
    complete     False when the document arrived but the page did not finish in time
    elapsed      seconds this attempt took, without waiting for a free tab
    attempts     how many attempts were made (1 unless retries happened)
    proxy        `user@host:port` of the proxy that served it, or None; never the password
    result       value of the `evaluate` script, if one was given
    screenshot   PNG bytes, if a screenshot was requested
    pdf          PDF bytes, if a PDF was requested
    """

    __slots__ = (
        "_body",
        "_tree",
        "attempts",
        "complete",
        "elapsed",
        "headers",
        "mode",
        "pdf",
        "proxy",
        "result",
        "screenshot",
        "status_code",
        "text",
        "url",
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
        mode: str = "full",
        body: bytes | None = None,
    ):
        self.url = url
        self.status_code = status_code
        self.headers = headers
        self.text = text
        self.elapsed = elapsed
        self.complete = complete
        self.mode = mode
        self.attempts = 1
        self.proxy: str | None = None
        self.result: Any = None
        self.screenshot: bytes | None = None
        self.pdf: bytes | None = None
        self._body = body
        self._tree = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8") if self._body is None else self._body

    def json(self) -> Any:
        return json.loads(self.text)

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

    def __repr__(self) -> str:
        return f"<Response [{self.status_code}]>"
