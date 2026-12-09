"""When to try a page load again, and how fast a host may be asked."""

import asyncio
import random
import time
from dataclasses import dataclass

from .errors import NavigationError, ProxyError, RequestTimeout

# Trying again cannot change these: the address, the certificate or a local policy is wrong.
_PERMANENT = ("ERR_CERT", "ERR_NAME_NOT_RESOLVED", "ERR_INVALID", "ERR_UNSAFE", "ERR_BLOCKED")


def is_transient(error: BaseException) -> bool:
    """A failure that another attempt, or another proxy, could plausibly avoid."""
    if isinstance(error, (RequestTimeout, ProxyError)):
        return True
    if isinstance(error, NavigationError):
        return not any(mark in str(error) for mark in _PERMANENT)
    return False


@dataclass(frozen=True)
class Retry:
    """Repeat a failed page load.

        AsyncSession(retry=3)                              # three more attempts
        AsyncSession(retry=Retry(5, statuses={403, 429}))  # your own rules

    total        attempts after the first one
    statuses     answers worth repeating; the last answer is returned when attempts run out
    backoff      pause before the first repeat in seconds; it doubles each time, with jitter
    max_backoff  ceiling for that pause, and for a `Retry-After` header the server sends
    methods      methods that may be repeated. POST is not: it may have been delivered.
    timeouts     repeat when no document arrived in time
    errors       repeat on proxy and connection failures (not on certificate or DNS errors)
    blocks       repeat when `detect_blocks` recognised a protection's page instead of the
                 site's (see `leanpage.blocks`)

    With a `ProxyPool`, each repeat goes through a proxy this request has not used yet.
    """

    total: int = 2
    statuses: frozenset[int] = frozenset({429, 500, 502, 503, 504})
    backoff: float = 0.5
    max_backoff: float = 30.0
    methods: frozenset[str] = frozenset({"GET"})
    timeouts: bool = True
    errors: bool = True
    blocks: bool = True

    def __post_init__(self):
        if self.total < 0 or self.backoff < 0 or self.max_backoff < 0:
            raise ValueError("Retry counts and pauses cannot be negative")
        object.__setattr__(self, "statuses", frozenset(self.statuses))
        object.__setattr__(self, "methods", frozenset(m.upper() for m in self.methods))

    @classmethod
    def of(cls, value) -> "Retry":
        """None, False or 0: never repeat. A number: that many repeats with the defaults."""
        if isinstance(value, cls):
            return value
        if not value:
            return cls(total=0)
        if isinstance(value, bool):
            return cls()
        return cls(total=int(value))

    def covers_error(self, error: BaseException) -> bool:
        if isinstance(error, RequestTimeout):
            return self.timeouts
        return self.errors and is_transient(error)

    def pause(self, attempt: int, retry_after: str | None = None) -> float:
        """Seconds to wait after failed attempt number `attempt` (1 for the first)."""
        pause = min(self.max_backoff, self.backoff * 2 ** (attempt - 1))
        pause *= random.uniform(0.5, 1.0)  # Sessions that failed together do not return together.
        try:
            asked = float(retry_after) if retry_after else 0.0
        except ValueError:
            asked = 0.0  # An HTTP date: rare, and the backoff still applies.
        return max(pause, min(asked, self.max_backoff))


class RateLimit:
    """At most `per_second` page loads per second for each host.

        AsyncSession(rate_limit=2)          # this session: 2 per second per host
        limit = RateLimit(2)                # or one budget shared by several sessions
        AsyncSession(rate_limit=limit), AsyncSession(rate_limit=limit)

    `burst` loads may start at once before the pacing begins. Waiting happens before a tab
    is taken, so a paced request does not hold one of the `max_pages` slots.
    """

    def __init__(self, per_second: float, *, burst: int = 1):
        if per_second <= 0 or burst < 1:
            raise ValueError("per_second must be positive and burst at least 1")
        self.interval = 1.0 / per_second
        self.burst = burst
        self._due: dict[str, float] = {}  # Per host: when its next load is nominally due.

    @classmethod
    def of(cls, value) -> "RateLimit | None":
        if value is None or isinstance(value, cls):
            return value
        return cls(float(value))

    def reserve(self, host: str, now: float) -> float:
        """Book the next slot for `host` and return how long to wait for it."""
        if len(self._due) > 4096:  # Forget hosts whose turn passed long ago.
            self._due = {name: due for name, due in self._due.items() if due > now}
        due = max(self._due.get(host, now), now)
        self._due[host] = due + self.interval
        return max(0.0, due - (self.burst - 1) * self.interval - now)

    async def wait(self, host: str) -> None:
        delay = self.reserve(host, time.monotonic())
        if delay > 0:
            await asyncio.sleep(delay)
