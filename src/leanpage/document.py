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

    def _html_text(self) -> str:
        """`text` if it is an HTML document, else "": the helpers below then find nothing."""
        from .response import is_html

        content_type = self.headers.get("content-type", "").split(";")[0].strip().lower()
        return self.text if is_html(content_type) else ""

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

    def markdown(self, main: "bool | str" = True, **options) -> "str | list[str]":
        """The page as Markdown; `main=True` keeps only its main content, `main="auto"`
        always finds it by scoring. `include` and `exclude` take simple selectors. Options
        for language models: `max_chars`, `chunks`, `query`, `references`; see
        `extract.markdown`. A PDF gives its text, as `Response.markdown` does."""
        from .response import is_pdf

        content_type = self.headers.get("content-type", "").split(";")[0].strip().lower()
        if is_pdf(content_type, self.content[:5]):
            from .pdf import pdf_markdown

            return pdf_markdown(self.content, **options)
        from .extract import markdown

        options.pop("pdf_pages", None)
        options.pop("pdf_bytes", None)
        return markdown(self._html_text(), self.url, main, **options)

    def raise_for_status(self) -> "Document":
        if self.status_code >= 400:
            from .errors import HTTPError

            raise HTTPError(f"HTTP {self.status_code} for {self.url}", self)
        return self
