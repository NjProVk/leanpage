import json
from dataclasses import dataclass
from functools import cached_property
from typing import Any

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
    def html(self) -> LexborHTMLParser:
        return LexborHTMLParser(self.text)

    def css(self, selector: str) -> list[LexborNode]:
        return self.html.css(selector)

    def css_first(self, selector: str) -> LexborNode | None:
        return self.html.css_first(selector)

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> "Document":
        if self.status_code >= 400:
            from .errors import HTTPError

            raise HTTPError(f"HTTP {self.status_code} for {self.url}", self)
        return self
