"""Explicit HTTP downloads without buffering the response body in memory."""

import contextlib
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from curl_cffi.curl import CURL_WRITEFUNC_ERROR

from .errors import NavigationError

if TYPE_CHECKING:
    from .browser import AsyncBrowser


@dataclass(frozen=True)
class Download:
    """Completed HTTP transfer; only metadata is retained, not response content."""

    path: Path
    url: str
    status_code: int
    headers: dict[str, str]
    bytes_written: int
    elapsed: float


async def download(
    browser: "AsyncBrowser", url: str, path: str | Path, *, method: str = "GET", **kwargs
) -> Download:
    """Write curl chunks to disk and publish the file only after a complete response.

    Small synchronous writes in curl's callback apply disk backpressure without an
    unbounded chunk queue. A slow destination can briefly delay this event loop.
    Existing destination files survive HTTP errors, transfer failures and cancellation.
    The destination parent must already exist; Chromium is never started here.
    """
    browser._check()
    if urlsplit(url).scheme not in {"http", "https"}:
        raise ValueError("HTTP mode requires an http(s) URL")
    if "proxy" in kwargs or "proxies" in kwargs:
        raise ValueError("Set proxy on Browser/AsyncBrowser, not on individual requests")
    if "stream" in kwargs or "content_callback" in kwargs:
        raise ValueError("download manages stream and content_callback internally")

    target = Path(path).expanduser().absolute()  # Short setup, like the callback's own file IO.
    if target.is_dir():
        raise IsADirectoryError(target)
    temporary = None
    started = time.perf_counter()
    written = 0
    write_error = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{target.name}.", suffix=".part", dir=target.parent, delete=False
        ) as output:
            temporary = Path(output.name)

            def write(chunk: bytes) -> int:
                nonlocal written, write_error
                try:
                    count = output.write(chunk)
                    if count != len(chunk):
                        raise OSError("Incomplete write to download destination")
                    written += count
                    return count
                except Exception as exc:
                    # CFFI callbacks must return curl's error sentinel rather
                    # than raise: preserve the original disk error for the caller.
                    write_error = exc
                    return CURL_WRITEFUNC_ERROR

            try:
                response = await browser._session().request(
                    method, url, content_callback=write, stream=False, **kwargs
                )
            except Exception as exc:
                if write_error is not None:
                    raise write_error from exc
                raise
            if write_error is not None:
                raise write_error
            if response.status_code >= 400:
                raise NavigationError(f"HTTP {response.status_code} for {response.url}")
        # Closing the file first is required for atomic replacement on Windows.
        # The temporary file is on the same filesystem as the destination.
        os.replace(temporary, target)
        return Download(
            path=target,
            url=response.url,
            status_code=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            bytes_written=written,
            elapsed=time.perf_counter() - started,
        )
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)
