"""The options a request takes, spelled out for editors and type checkers.

`session.get(url, **options)` accepts these keywords; an editor that understands
`Unpack[RequestOptions]` completes them and checks their types. At run time the session
validates them itself, with clearer messages than a type checker gives.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from .retry import Retry

Mode = Literal["fast", "full", "raw", "status", "auto", "http"]
WaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle", "settled"]
Resource = Literal["Image", "Media", "Font", "Stylesheet", "Script", "Other"]


class RequestOptions(TypedDict, total=False):
    """Keyword options of `get`, `post`, `request`, `stream` and `map`."""

    params: Mapping[str, Any] | Sequence[tuple[str, Any]]
    headers: Mapping[str, str]
    data: Mapping[str, Any] | str | bytes
    json: Any
    cookies: Mapping[str, str] | Sequence[Mapping[str, Any]]
    timeout: float
    mode: Mode
    wait_until: WaitUntil
    wait_for: str
    stop_when: str
    evaluate: str
    extract: Mapping[str, Any]
    capture: str | Sequence[str]
    screenshot: bool | Literal["viewport", "full"]
    pdf: bool
    viewport: tuple[int, int]
    verify: bool
    block_resources: Sequence[Resource]
    block_urls: str | Sequence[str]
    fresh: bool
    allow_redirects: bool
    follow_redirects: bool
    retry: int | Retry
    retries: int | Retry
    impersonate: str
    fetch_from: str
    humanize: bool
    shadow_dom: bool
    scroll: int | Literal["end"]
    collect: str
