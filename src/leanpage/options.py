"""The options a request takes, spelled out for editors and type checkers.

`session.get(url, **options)` accepts these keywords; an editor that understands
`Unpack[RequestOptions]` completes them and checks their types. At run time the session
validates them itself, with clearer messages than a type checker gives.
"""

from collections.abc import Callable, Mapping, Sequence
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
    timeout: float | tuple[float, float]
    proxy_timeout: float
    mode: Mode
    wait_until: WaitUntil
    wait_for: str
    stop_when: str
    evaluate: str
    extract: Mapping[str, Any] | type  # A spec, or a pydantic model with selector() fields.
    capture: str | Sequence[str]
    screenshot: bool | str | Mapping[str, Any]
    pdf: bool | Mapping[str, Any]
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
    visible: bool
    html: bool
    expect_status: int | Sequence[int]
    scroll: int | Literal["end"]
    collect: str
    wait_for_response: str | Sequence[str]
    har: Any
    frames: bool | Literal["same-site"]
    block_consent: bool
    init_script: str | Sequence[str]


class ManyOptions(RequestOptions, total=False):
    """Keyword options of `map` and `stream`: those of a request, and how many at once."""

    concurrency: int
    method: str
    return_exceptions: bool


class SessionOptions(TypedDict, total=False):
    """Keyword options of `Session(...)`, the blocking twin of `AsyncSession`."""

    proxy: Any
    proxies: Any
    headers: Mapping[str, str]
    timeout: float | tuple[float, float]
    proxy_timeout: float
    verify: bool
    mode: Mode
    wait_until: WaitUntil
    block_resources: Sequence[Resource]
    block_urls: str | Sequence[str]
    fresh: bool
    cookies: Mapping[str, str] | Sequence[Mapping[str, Any]]
    allow_redirects: bool
    follow_redirects: bool
    retry: int | Retry
    retries: int | Retry
    rate_limit: Any
    viewport: tuple[int, int]
    base_url: str
    impersonate: str
    privacy: bool | Literal["extended"]
    fingerprint: Any
    seed: int | str
    timezone: str
    locale: str
    state: Any
    debug_dir: Any
    dev_cache: Any
    dev_cache_ttl: float
    max_bytes: int
    detect_blocks: bool | Callable[[Any], Any]
    static_cache: Any
    dns: str | Sequence[str]
    humanize: bool
    shadow_dom: bool
    visible: bool
    html: bool
    expect_status: int | Sequence[int]
    mobile: bool
    geolocation: tuple[float, float]
    auto_first: Literal["http", "raw"] | None
    geo: Literal["auto"] | Callable[[Any], Any] | None
    consent: Literal["reject"] | None
    frames: bool | Literal["same-site"]
    block_consent: bool
    init_script: str | Sequence[str]
