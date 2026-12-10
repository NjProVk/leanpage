"""Static files kept for sessions to share: scripts, stylesheets, fonts, images. Opt-in.

    cache = StaticCache(max_mb=256)
    AsyncSession(static_cache=cache)    # or static_cache=True: one cache for the process

Every session starts with an empty browser cache, so each one downloads a site's scripts
again. With a static cache the next session gets them from memory: no request, no traffic.

Only files the server says never change are kept: Cache-Control `immutable`, or a max-age of
30 days or more, the way versioned bundles are served. Never a private or no-store answer,
one that sets a cookie, or one that varies by anything but its encoding. Entries are kept
per proxy and per site of the page, as Chrome keys its own cache by site: a file fetched
through one proxy is not served to another, so a site that sends each country its own script
cannot mix them up, and one site cannot tell what another site loaded.
"""

import base64
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

KINDS = frozenset({"Script", "Stylesheet", "Font", "Image"})
_LONG = 30 * 86400  # A max-age this long is a promise that the file does not change.
LARGEST_KEPT = 20_000_000  # Larger files are not kept.
_DROPPED = frozenset(
    {"content-encoding", "content-length", "transfer-encoding", "connection", "keep-alive"}
)
_MAX_AGE = re.compile(r"max-age\s*=\s*(\d+)")


@dataclass
class _Entry:
    headers: list[dict]  # As Fetch.fulfillRequest takes them.
    body: str  # Base64, as Fetch.fulfillRequest takes it.
    size: int  # Bytes it holds: the base64 body.
    expires: float  # time.monotonic() at which it is dropped.


def keepable(status: int, headers: dict[str, str]) -> float | None:
    """For how many seconds an answer may be kept and shared, or None when it may not."""
    if status != 200 or "set-cookie" in headers:
        return None
    control = headers.get("cache-control", "").lower()
    if any(word in control for word in ("no-store", "no-cache", "private")):
        return None
    vary = {name.strip().lower() for name in headers.get("vary", "").split(",") if name.strip()}
    if vary - {"accept-encoding"}:
        return None
    found = _MAX_AGE.search(control)
    seconds = int(found.group(1)) if found else 0
    if "immutable" not in control and seconds < _LONG:
        return None
    return float(seconds or _LONG)


class StaticCache:
    """Static files shared by the sessions given it, in memory, least recently used first out.

    max_mb    how much the files may take together (256 MB)
    max_age   the longest a file is kept, in seconds, whatever the server allows (7 days)
    """

    def __init__(self, max_mb: float = 256, max_age: float = 7 * 86400):
        if max_mb <= 0 or max_age <= 0:
            raise ValueError("max_mb and max_age must be positive")
        self.max_bytes = int(max_mb * 1_000_000)
        self.max_age = float(max_age)
        self._entries: OrderedDict[tuple, _Entry] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()
        self.hits = self.misses = self.stored = 0
        self.saved = 0  # Bytes served from here instead of the network.

    def get(self, key: tuple) -> _Entry | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.expires <= time.monotonic():
                self._drop(key)
                entry = None
            if entry is None:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            self.saved += entry.size
            return entry

    def put(self, key: tuple, headers: dict[str, str], body: bytes, seconds: float) -> None:
        if len(body) > LARGEST_KEPT or len(body) > self.max_bytes:
            return
        self.put_base64(key, headers, base64.b64encode(body).decode("ascii"), seconds)

    def put_base64(self, key: tuple, headers: dict[str, str], encoded: str, seconds: float) -> None:
        """As put(), for a body already in base64, as Chromium hands files over."""
        if len(encoded) // 4 * 3 > LARGEST_KEPT or len(encoded) > self.max_bytes:
            return
        kept = [
            {"name": name, "value": value}
            for name, value in headers.items()
            if name not in _DROPPED
        ]
        entry = _Entry(
            kept,
            encoded,
            len(encoded),  # What it holds in memory: base64 is a third larger than the file.
            time.monotonic() + min(seconds, self.max_age),
        )
        with self._lock:
            if key in self._entries:
                self._drop(key)
            self._entries[key] = entry
            self._size += entry.size
            self.stored += 1
            while self._size > self.max_bytes:
                self._drop(next(iter(self._entries)))

    def _drop(self, key: tuple) -> None:
        self._size -= self._entries.pop(key).size

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._size = 0

    def stats(self) -> dict:
        """files, bytes held, hits, misses, stored, and bytes `saved` by serving from here."""
        with self._lock:
            return {
                "files": len(self._entries),
                "bytes": self._size,
                "hits": self.hits,
                "misses": self.misses,
                "stored": self.stored,
                "saved": self.saved,
            }


_shared: StaticCache | None = None
_shared_lock = threading.Lock()


def shared() -> StaticCache:
    """The cache `static_cache=True` gives a session: one for the whole process."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = StaticCache()
        return _shared
