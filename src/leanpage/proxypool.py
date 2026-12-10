"""A list of proxies that takes care of itself: rotation, failure counting, time-outs."""

import collections
import itertools
import random
import re
import secrets
import threading
import time
import weakref
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .errors import ProxyError
from .proxy import Proxy

# The newest response time counts for this share of the moving average: about the last ten
# answers decide it, so a proxy that became slow shows it after a few requests.
_SMOOTHING = 0.2
# user:password@ inside an address, wherever an error message quotes one.
_CREDENTIALS = re.compile(r"(?<=//)([^/\s:@]*):[^/\s@]*@")
_LONGEST_ERROR = 300
_RETIRED_KEPT = 1000  # Replaced identities remembered for sessions to catch up with.


def _size(count: int) -> str:
    """Bytes for a table: "512 B", "3.4 kB", "12.1 MB", "1.03 GB"."""
    if count < 1000:
        return f"{count} B"
    for unit, scale in (("kB", 1e3), ("MB", 1e6), ("GB", 1e9)):
        if count < scale * 1000 or unit == "GB":
            value = count / scale
            return f"{value:.3g} {unit}" if value < 100 else f"{value:.0f} {unit}"
    return f"{count} B"


def hide_passwords(text: str, proxies: Iterable[Proxy] = ()) -> str:
    """`text` without the passwords of `proxies` and without any `user:password@` in it."""
    for proxy in proxies:
        if proxy.password:
            text = text.replace(proxy.password, "***")
    return _CREDENTIALS.sub(r"\1:***@", text)


_GLANCE = 16  # Proxies a round-robin pick looks at before it weighs them all.


@dataclass(frozen=True)
class ProxyStats:
    """One proxy's record. `proxy` is `user@host:port`; the password is never included.

    succeeded               accepted answers
    failed                  failures: errors, time-outs, and 403, 407 and 429 answers
    resting                 seconds until it is used again; 0 when available
    average_seconds         mean duration of its successful page loads
    requests                outcomes recorded, successes and failures
    failures_in_a_row       failures since its last success
    resting_until           Unix time at which its rest ends; None when available
    moving_average_seconds  its response time, a moving average that follows recent answers
    status_403, status_429, status_5xx
                            answers with these status codes
    last_error              the last failure: "ProxyError: ...", "HTTP 429", ...; None so far
    received                bytes its answers brought (see `Response.transferred`)
    blocked                 answers that `detect_blocks` recognised as a protection's page
    blocked_on              the sites it rests for after such an answer, until its rest ends
    """

    proxy: str
    succeeded: int
    failed: int
    resting: float
    average_seconds: float
    # Later additions have defaults, so code that builds a record by position still works.
    requests: int = 0
    failures_in_a_row: int = 0
    resting_until: float | None = None
    moving_average_seconds: float = 0.0
    status_403: int = 0
    status_429: int = 0
    status_5xx: int = 0
    last_error: str | None = None
    received: int = 0
    blocked: int = 0
    blocked_on: tuple[str, ...] = ()


class _State:
    __slots__ = (
        "failed",
        "in_a_row",
        "last_error",
        "moving",
        "blocked",
        "proxy",
        "received",
        "requests",
        "sites",
        "rests",
        "resting_until",
        "seconds",
        "status_403",
        "status_429",
        "status_5xx",
        "streak",
        "succeeded",
    )

    def __init__(self, proxy: Proxy):
        self.proxy = proxy
        self.requests = 0
        self.succeeded = 0
        self.failed = 0
        self.seconds = 0.0
        self.moving: float | None = None
        self.streak = 0  # Failures towards the next rest.
        self.in_a_row = 0  # Failures since the last success; a rest does not clear it.
        self.rests = 0  # Rests in a row; a success clears it.
        self.resting_until = 0.0
        self.status_403 = self.status_429 = self.status_5xx = 0
        self.received = 0  # Bytes its answers brought.
        self.blocked = 0
        # Sites that answered it with a protection's page: site -> (rests so far, rest end).
        self.sites: dict[str, tuple[int, float]] = {}
        self.last_error: str | None = None


# Every pool that still exists, for `leanpage.metrics`. Weak: a registry must not keep a
# pool, or the proxies of finished sessions, alive.
_live: "weakref.WeakSet[ProxyPool]" = weakref.WeakSet()
_live_lock = threading.Lock()
_numbers = itertools.count(1)


def live_pools() -> list["ProxyPool"]:
    """Every `ProxyPool` that still exists, oldest first."""
    with _live_lock:
        pools = list(_live)
    return sorted(pools, key=lambda pool: pool.number)


class ProxyPool:
    """Hand a session many proxies instead of one.

        pool = ProxyPool(["http://user:pw@a:8080", "b:8080:user:pw"])
        async with AsyncSession(proxy=pool, retry=3) as session:
            response = await session.get(url)   # response.proxy tells which one served it

    Each request takes the next proxy. A proxy that fails `max_failures` times in a row rests
    for `cooldown` seconds. When it returns it is on probation: one more failure sends it
    back for twice as long (up to eight times the cooldown), one success clears its record.
    A request that is retried avoids the proxies it has already tried.

    If every proxy is resting, the one due back soonest is used anyway. The pool never
    falls back to a direct connection and never blocks.

    One pool can be shared by several sessions; they then share its knowledge of what works.

    strategy      "round_robin" (default) or "random"
    max_failures  failures in a row before a proxy rests
    cooldown      length of the first rest, in seconds
    name          how `leanpage.metrics` labels this pool; default "pool1", "pool2", ...
    """

    def __init__(
        self,
        proxies: Iterable[str] = (),
        *,
        strategy: str = "round_robin",
        max_failures: int = 3,
        cooldown: float = 60.0,
        name: str | None = None,
    ):
        if strategy not in {"round_robin", "random"}:
            raise ValueError('strategy must be "round_robin" or "random"')
        if max_failures < 1 or cooldown < 0:
            raise ValueError("max_failures must be at least 1 and cooldown not negative")
        self.strategy = strategy
        self.max_failures = max_failures
        self.cooldown = cooldown
        self.number = next(_numbers)
        self.name = name or f"pool{self.number}"
        self._states: list[_State] = []
        self._cursor = 0
        self._lock = threading.Lock()
        self._clock = time.monotonic
        # sticky(): the gateway address with {id}, and when an identity is replaced.
        self._template: str | None = None
        self._renew_on: frozenset = frozenset()
        # Identities replaced so far, numbered, for sessions to drop what they kept of them.
        self._retired: collections.deque = collections.deque(maxlen=_RETIRED_KEPT)
        self._retirements = 0
        for proxy in proxies:
            self.add(proxy)
        with _live_lock:
            _live.add(self)

    @classmethod
    def sticky(
        cls, template: str, size: int = 10, *, renew_on=(403, 429), **options
    ) -> "ProxyPool":
        """Identities from one rotating gateway, as residential and mobile providers sell
        them: `{id}` in the address is a session id of the provider's, and each identity
        gets its own, so its own exit address and, in a session, its own cookies:

            pool = ProxyPool.sticky("http://user-session-{id}-country-de:pw@gw.example:7777", 50)

        An identity a site answers with a status in `renew_on`, or with a page that
        `detect_blocks` recognises, is replaced by a new one, a new address, and a session
        forgets the cookies it had there. Other options as for ProxyPool."""
        if "{id}" not in template:
            raise ValueError("sticky() needs {id} in the address, where the session id goes")
        if size < 1:
            raise ValueError("size must be at least 1")
        pool = cls((), **options)
        pool._template = template
        pool._renew_on = frozenset(renew_on)
        for _ in range(size):
            pool.add(pool._fresh())
        return pool

    def _fresh(self) -> str:
        return self._template.replace("{id}", secrets.token_hex(5))

    def _retire(self, state: _State) -> None:
        """Give an identity of a sticky pool a new id; with the lock held."""
        old = state.proxy
        state.__init__(Proxy.lenient(self._fresh()))
        self._retirements += 1
        self._retired.append((self._retirements, old))

    def retired_since(self, seen: int) -> tuple[int, list[Proxy]]:
        """(the latest number, the identities replaced after number `seen`)."""
        with self._lock:
            return self._retirements, [proxy for number, proxy in self._retired if number > seen]

    @classmethod
    def from_file(cls, path: str | Path, **options) -> "ProxyPool":
        """One proxy per line; empty lines and lines starting with # are skipped."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        wanted = (line for line in lines if line.strip() and not line.lstrip().startswith("#"))
        return cls(wanted, **options)

    def add(self, proxy: str) -> None:
        parsed = Proxy.lenient(proxy)
        with self._lock:
            if all(state.proxy != parsed for state in self._states):
                self._states.append(_State(parsed))

    def remove(self, proxy: str) -> None:
        """Remove by the string it was added with, or by its `user@host:port` label."""
        try:
            parsed = Proxy.lenient(proxy)
        except ValueError:
            parsed = None
        with self._lock:
            self._states = [
                state
                for state in self._states
                if state.proxy != parsed and state.proxy.label != proxy
            ]

    def __len__(self) -> int:
        return len(self._states)

    @property
    def available(self) -> int:
        """How many proxies are not resting right now."""
        now = self._clock()
        return sum(state.resting_until <= now for state in self._states)

    def stats(self) -> list[ProxyStats]:
        now = self._clock()
        wall = time.time()
        with self._lock:
            return [
                ProxyStats(
                    state.proxy.label,
                    state.succeeded,
                    state.failed,
                    max(0.0, state.resting_until - now),
                    state.seconds / state.succeeded if state.succeeded else 0.0,
                    requests=state.requests,
                    failures_in_a_row=state.in_a_row,
                    resting_until=(
                        wall + state.resting_until - now if state.resting_until > now else None
                    ),
                    moving_average_seconds=state.moving or 0.0,
                    status_403=state.status_403,
                    status_429=state.status_429,
                    status_5xx=state.status_5xx,
                    last_error=state.last_error,
                    received=state.received,
                    blocked=state.blocked,
                    blocked_on=tuple(
                        sorted(site for site, (_, until) in state.sites.items() if until > now)
                    ),
                )
                for state in self._states
            ]

    def report(self) -> str:
        """The pool as a plain-text table, one proxy per row, for logs and terminals."""
        entries = self.stats()
        ready = sum(entry.resting_until is None for entry in entries)
        summary = (
            f"{self.name}: {len(entries)} proxies, {ready} available; {self.strategy}, "
            f"rest after {self.max_failures} failures in a row, cooldown {self.cooldown:g} s"
        )
        header = ("proxy", "requests", "ok", "failed", "in a row", "403", "429", "5xx")
        header += ("avg s", "received", "blocked", "state", "last error")
        rows = [header]
        for entry in entries:
            error = entry.last_error or "-"
            if len(error) > 60:
                error = error[:57] + "..."
            rows.append(
                (
                    entry.proxy,
                    str(entry.requests),
                    str(entry.succeeded),
                    str(entry.failed),
                    str(entry.failures_in_a_row),
                    str(entry.status_403),
                    str(entry.status_429),
                    str(entry.status_5xx),
                    f"{entry.moving_average_seconds:.3f}" if entry.moving_average_seconds else "-",
                    _size(entry.received),
                    str(entry.blocked),
                    f"resting {entry.resting:.0f} s" if entry.resting_until else "ready",
                    error,
                )
            )
        widths = [max(len(row[column]) for row in rows) for column in range(len(header))]
        # Names and words read from the left, numbers from the right.
        lefts = {0, 11, 12}
        lines = [summary]
        for row in rows:
            cells = [
                cell.ljust(width) if column in lefts else cell.rjust(width)
                for column, (cell, width) in enumerate(zip(row, widths, strict=True))
            ]
            lines.append("  ".join(cells).rstrip())
        return "\n".join(lines)

    def _pick(self, tried: Iterable[Proxy] = (), site: str | None = None) -> Proxy:
        """The next proxy to use: not one tried for this request, not one resting, and not
        one resting for `site` after it was answered there with a protection's page."""
        tried = set(tried)
        with self._lock:
            if not self._states:
                raise ProxyError("The proxy pool is empty")
            count = len(self._states)
            now = self._clock()

            def free_at(state: _State) -> float:
                return max(state.resting_until, state.sites.get(site, (0, 0.0))[1])

            if self.strategy != "random":
                # Usually the next one in turn will do: a look at a few, not the whole pool.
                for step in range(min(count, _GLANCE)):
                    index = (self._cursor + step) % count
                    state = self._states[index]
                    if state.proxy not in tried and free_at(state) <= now:
                        self._cursor = (index + 1) % count
                        return state.proxy
            # Rotation order starting at the cursor, so a round robin stays fair.
            order = [self._states[(self._cursor + step) % count] for step in range(count)]
            fresh = [state for state in order if state.proxy not in tried] or order

            ready = [state for state in fresh if free_at(state) <= now]
            if not ready:
                chosen = min(fresh, key=free_at)
            elif self.strategy == "random":
                chosen = random.choice(ready)
            else:
                chosen = ready[0]
            self._cursor = (self._states.index(chosen) + 1) % count
            return chosen.proxy

    def _report(
        self,
        proxy: Proxy,
        succeeded: bool,
        seconds: float = 0.0,
        status: int | None = None,
        error: BaseException | None = None,
        received: int = 0,
        site: str | None = None,
        blocked: str | None = None,
    ) -> None:
        """Record one page load through `proxy`.

        seconds   how long the answer took; 0 when none came
        status    the HTTP status of the answer, when one came
        error     the exception, when none came
        received  bytes the answer brought
        blocked   what answered instead of `site` (see `leanpage.blocks`): the proxy rests
                  for that site only, longer each time, and stays in use for others
        """
        if self._template is not None and (blocked or status in self._renew_on):
            with self._lock:
                state = next((state for state in self._states if state.proxy == proxy), None)
                if state is not None:
                    self._retire(state)  # Refused: a new identity takes its place.
            return
        if blocked and site:
            with self._lock:
                state = next((state for state in self._states if state.proxy == proxy), None)
                if state is None:
                    return
                state.requests += 1
                state.received += received
                state.blocked += 1
                state.failed += 1
                state.last_error = f"blocked on {site}: {blocked}"
                rests = state.sites.get(site, (0, 0.0))[0] + 1
                rest = self.cooldown * min(2 ** (rests - 1), 8)
                state.sites[site] = (rests, self._clock() + rest)
            return
        if succeeded:
            problem = None
        elif error is not None:
            message = " ".join(str(error).split())
            problem = hide_passwords(f"{type(error).__name__}: {message}", (proxy,))
            problem = problem[:_LONGEST_ERROR]
        elif status is not None:
            problem = f"HTTP {status}"
        else:
            problem = "failed"
        with self._lock:
            state = next((state for state in self._states if state.proxy == proxy), None)
            if state is None:
                return  # Removed while a request was using it.
            state.requests += 1
            state.received += received
            if seconds > 0:
                if state.moving is None:
                    state.moving = seconds
                else:
                    state.moving += _SMOOTHING * (seconds - state.moving)
            if status == 403:
                state.status_403 += 1
            elif status == 429:
                state.status_429 += 1
            elif status is not None and 500 <= status < 600:
                state.status_5xx += 1
            if succeeded:
                state.succeeded += 1
                state.seconds += seconds
                state.streak = state.rests = state.in_a_row = 0
                return
            state.failed += 1
            state.in_a_row += 1
            state.last_error = problem
            state.streak += 1
            if state.streak >= (1 if state.rests else self.max_failures):
                state.rests += 1
                state.streak = 0
                rest = self.cooldown * min(2 ** (state.rests - 1), 8)
                state.resting_until = self._clock() + rest
