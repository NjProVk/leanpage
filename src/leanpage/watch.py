"""Which pages changed since the last look.

    with ChangeWatch("watch.json") as watch:
        for url in urls:
            change = watch.check(session, url)          # raw mode, conditional
            if change.status != "unchanged":
                print(change.status, url)
                print(change.diff)

Per address the file keeps the ETag, the Last-Modified date and a hash of the content, and
the content itself for a diff. In raw and http mode a request then carries If-None-Match and
If-Modified-Since, so that a server that knows its page did not change answers 304 without a
body. Pages that send neither are compared by their content.
"""

import asyncio
import dataclasses
import difflib
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

# Modes in which a request carries the conditions: the request is the request, nothing
# renders. In a rendered mode a 304 would leave the browser with no page.
_CONDITIONAL = ("raw", "http")
_KEPT_TEXT = 200_000  # Characters of content kept per address, for the next diff.


@dataclasses.dataclass
class Change:
    """The outcome of one check."""

    url: str
    status: str  # "new", "changed" or "unchanged"
    diff: str  # Lines that went ("-") and came ("+"); "" unless changed.
    response: Any  # The response: its status_code is 304 when the server said "unchanged".

    def __bool__(self) -> bool:
        """True when the page is new or changed."""
        return self.status != "unchanged"


class ChangeWatch:
    """Remembers pages in a JSON file and tells which changed. See the module's docstring.

    content     what is compared: "markdown" (the default: the main content of an HTML
                page, as `response.markdown()` gives it; other pages as they are), "text"
                (the whole body as it came), or a function of the response that returns a
                string
    diff_lines  at most this many lines of diff (40)
    """

    def __init__(self, path, *, content="markdown", diff_lines: int = 40):
        if content not in ("markdown", "text") and not callable(content):
            raise ValueError('content is "markdown", "text" or a function of the response')
        self.path = Path(path)
        self.content = content
        self.diff_lines = diff_lines
        self.pages: dict[str, dict] = {}
        if self.path.exists():
            self.pages = json.loads(self.path.read_text(encoding="utf-8") or "{}")

    def known(self) -> list[str]:
        """The addresses the file has seen."""
        return list(self.pages)

    def headers(self, url: str) -> dict[str, str]:
        """If-None-Match and If-Modified-Since for a request to `url`, from the last look."""
        seen = self.pages.get(url, {})
        conditions = {}
        if seen.get("etag"):
            conditions["If-None-Match"] = seen["etag"]
        if seen.get("last_modified"):
            conditions["If-Modified-Since"] = seen["last_modified"]
        return conditions

    def _text(self, response) -> str:
        if callable(self.content):
            return str(self.content(response))
        if self.content == "markdown" and "html" in (response.content_type or "text/html"):
            return response.markdown()
        return response.text

    def update(self, url: str, response) -> Change:
        """Note what a response to `url` says, and whether that is new, changed or not."""
        return self._note(url, response, self._compare(self.pages.get(url), response))

    def _compare(self, seen: dict | None, response) -> tuple[str, dict | None, str]:
        """What a response says against the last look: (status, record, diff). It changes
        nothing, so the slow part, the text and its diff, can run on another thread."""
        if response.status_code == 304 and seen is not None:
            return "unchanged", None, ""
        text = self._text(response)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        record = {
            "etag": response.headers.get("etag"),
            "last_modified": response.headers.get("last-modified"),
            "status": response.status_code,
            "hash": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(),
            "text": text[:_KEPT_TEXT],
            "checked": now,
            "changed": now,
        }
        if seen is None:
            return "new", record, ""
        if record["hash"] == seen.get("hash") and response.status_code == seen.get("status"):
            return "unchanged", record, ""
        return "changed", record, self._diff(seen, record)

    def _note(self, url: str, response, compared: tuple[str, dict | None, str]) -> Change:
        status, record, diff = compared
        seen = self.pages.get(url)
        if record is None:  # 304: the server says nothing changed.
            seen["checked"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        elif status == "unchanged" and seen is not None:
            seen.update(record, changed=seen.get("changed", record["changed"]))
        else:
            self.pages[url] = record
        return Change(url, status, diff, response)

    def _diff(self, before: dict, after: dict) -> str:
        lines = []
        if before.get("status") != after["status"]:
            lines.append(f"HTTP {before.get('status')} -> {after['status']}")
        for line in difflib.unified_diff(
            (before.get("text") or "").splitlines(), after["text"].splitlines(), lineterm="", n=0
        ):
            if line.startswith(("---", "+++", "@@")) or line in ("+", "-"):
                continue
            lines.append(line)
        if len(lines) > self.diff_lines:
            more = len(lines) - self.diff_lines
            lines = [*lines[: self.diff_lines], f"... {more} more lines"]
        return "\n".join(lines)

    def _options(self, url: str, options: dict) -> dict:
        options = dict(options)
        mode = options.setdefault("mode", "raw")
        if mode in _CONDITIONAL:
            headers = dict(options.get("headers") or {})
            options["headers"] = headers | self.headers(url)
        return options

    async def acheck(self, session, url: str, **options) -> Change:
        """Load `url` with an `AsyncSession` (raw mode unless `mode=` says otherwise; other
        request options too) and tell whether it changed."""
        response = await session.get(url, **self._options(url, options))
        # Markdown of a big page and its diff take a while: off the event loop, the
        # session's other pages go on meanwhile. A `content` function runs there too.
        compared = await asyncio.to_thread(self._compare, self.pages.get(url), response)
        return self._note(url, response, compared)

    def check(self, session, url: str, **options) -> Change:
        """The same as `acheck`, with a blocking `Session`."""
        return self.update(url, session.get(url, **self._options(url, options)))

    def save(self) -> None:
        """Write the file: to a temporary file first, which then replaces it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(self.pages, ensure_ascii=False, indent=1), "utf-8")
        os.replace(temporary, self.path)

    def __enter__(self) -> "ChangeWatch":
        return self

    def __exit__(self, *_) -> None:
        self.save()
