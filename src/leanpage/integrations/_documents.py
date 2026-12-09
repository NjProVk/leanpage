"""What the LangChain and LlamaIndex loaders share: pages in, (content, metadata) out."""

import logging
from collections.abc import AsyncIterator, Iterable, Iterator

from ..response import Response

log = logging.getLogger("leanpage")

CONTENTS = ("markdown", "text", "html")
_VISIBLE_TEXT = "document.body ? document.body.innerText : document.documentElement.textContent"


class Pages:
    """The pages of a loader, read with one session as markdown, visible text or HTML.

    urls                one address or several
    content             "markdown" (default), "text": what a reader of the page sees (needs
                        a rendered page, so not raw, status or http mode), or "html"
    main_content        markdown: only the page's main content (default True)
    raise_for_status    raise `HTTPError` for a status of 400 or above (default False)
    continue_on_failure log and skip pages that fail to load instead of raising
    concurrency         loads at once; default: the browser's `max_pages`
    session_options     for the `Session` or `AsyncSession`: proxy, mode, privacy, ...
    request_options     for every request: wait_for, timeout, headers, ...

    Pages are yielded as they finish, which is not always the order of `urls`. A body that
    is not HTML (JSON, plain text) is kept as it is.
    """

    def __init__(
        self,
        urls: str | Iterable[str],
        *,
        content: str = "markdown",
        main_content: bool = True,
        raise_for_status: bool = False,
        continue_on_failure: bool = False,
        concurrency: int | None = None,
        session_options: dict | None = None,
        **request_options,
    ):
        if content not in CONTENTS:
            raise ValueError(f"content must be one of {', '.join(CONTENTS)}, not {content!r}")
        if content == "text" and "evaluate" in request_options:
            raise ValueError('content="text" runs its own script: leave out evaluate')
        self.urls = [urls] if isinstance(urls, str) else list(urls)
        self.content = content
        self.main_content = main_content
        self.raise_for_status = raise_for_status
        self.continue_on_failure = continue_on_failure
        self.concurrency = concurrency
        self.session_options = dict(session_options or {})
        self.request_options = dict(request_options)
        if content == "text":
            self.request_options["evaluate"] = _VISIBLE_TEXT

    def _kept(self, url: str, outcome) -> tuple[str, dict] | None:
        if isinstance(outcome, Exception):
            if not self.continue_on_failure:
                raise outcome
            log.warning("Skipping %s: %s: %s", url, type(outcome).__name__, outcome)
            return None
        if self.raise_for_status:
            outcome.raise_for_status()
        return self.content_of(outcome), metadata_of(url, outcome)

    def content_of(self, response: Response) -> str:
        if self.content == "html" or "html" not in (response.content_type or "text/html"):
            return response.text
        if self.content == "text":
            return response.result if isinstance(response.result, str) else response.text
        return response.markdown(main=self.main_content)

    def __iter__(self) -> Iterator[tuple[str, dict]]:
        from ..session import Session

        with Session(**self.session_options) as session:
            for url, outcome in session.stream(
                self.urls, concurrency=self.concurrency, **self.request_options
            ):
                kept = self._kept(url, outcome)
                if kept is not None:
                    yield kept

    async def __aiter__(self) -> AsyncIterator[tuple[str, dict]]:
        from ..session import AsyncSession

        async with AsyncSession(**self.session_options) as session:
            async for url, outcome in session.stream(
                self.urls, concurrency=self.concurrency, **self.request_options
            ):
                kept = self._kept(url, outcome)
                if kept is not None:
                    yield kept


def metadata_of(url: str, response: Response) -> dict:
    """source (the address asked for), url (after redirects), status_code, title,
    description, language, content_type and mode; values a page lacks are left out."""
    meta = response.meta
    found = {
        "source": url,
        "url": response.url,
        "status_code": response.status_code,
        "title": response.title,
        "description": meta.get("description"),
        "language": meta.get("lang"),
        "content_type": response.content_type or None,
        "mode": response.mode,
    }
    return {key: value for key, value in found.items() if value is not None}
