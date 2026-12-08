import json
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser, LexborNode


@dataclass
class Document:
    url: str
    status_code: int
    headers: dict[str, str]
    content: bytes
    text: str
    elapsed: float
    mode: str = "http"

    @cached_property
    def html(self) -> "LexborHTMLParser":
        try:
            from selectolax.lexbor import LexborHTMLParser
        except ImportError as exc:
            raise ImportError(
                'CSS selectors need selectolax: pip install "leanpage[parse]"'
            ) from exc
        return LexborHTMLParser(self.text)

    def css(self, selector: str) -> "list[LexborNode]":
        return self.html.css(selector)

    def css_first(self, selector: str) -> "LexborNode | None":
        return self.html.css_first(selector)

    @property
    def title(self) -> str | None:
        """The page's <title>, as a browser tab shows it; None when there is none."""
        from .response import title_of

        return title_of(self.text, self.headers.get("content-type", "").split(";")[0].lower())

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> "Document":
        if self.status_code >= 400:
            from .errors import HTTPError

            raise HTTPError(f"HTTP {self.status_code} for {self.url}", self)
        return self
