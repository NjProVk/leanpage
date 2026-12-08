"""A list of proxies that takes care of itself: rotation, failure counting, time-outs."""

import random
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .errors import ProxyError
from .proxy import Proxy


@dataclass(frozen=True)
class ProxyStats:
    """One proxy's record. `proxy` is `user@host:port`; the password is never included."""

    proxy: str
    succeeded: int
    failed: int
    resting: float  # Seconds until it is used again; 0 when available.
    average_seconds: float  # Mean duration of its successful page loads.


class _State:
    __slots__ = ("failed", "proxy", "rests", "resting_until", "seconds", "streak", "succeeded")

    def __init__(self, proxy: Proxy):
        self.proxy = proxy
        self.succeeded = 0
        self.failed = 0
        self.seconds = 0.0
        self.streak = 0  # Failures in a row.
        self.rests = 0  # Rests in a row; a success clears it.
        self.resting_until = 0.0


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
    """

    def __init__(
        self,
        proxies: Iterable[str] = (),
        *,
        strategy: str = "round_robin",
        max_failures: int = 3,
        cooldown: float = 60.0,
    ):
        if strategy not in {"round_robin", "random"}:
            raise ValueError('strategy must be "round_robin" or "random"')
        if max_failures < 1 or cooldown < 0:
            raise ValueError("max_failures must be at least 1 and cooldown not negative")
        self.strategy = strategy
        self.max_failures = max_failures
        self.cooldown = cooldown
        self._states: list[_State] = []
        self._cursor = 0
        self._lock = threading.Lock()
        self._clock = time.monotonic
        for proxy in proxies:
            self.add(proxy)

    @classmethod
    def from_file(cls, path: str | Path, **options) -> "ProxyPool":
        """One proxy per line; empty lines and lines starting with # are skipped."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        wanted = (line for line in lines if line.strip() and not line.lstrip().startswith("#"))
        return cls(wanted, **options)

    def add(self, proxy: str) -> None:
        parsed = Proxy.lenient(proxy)
        parsed.validate_browser()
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
        with self._lock:
            return [
                ProxyStats(
                    state.proxy.label,
                    state.succeeded,
                    state.failed,
                    max(0.0, state.resting_until - now),
                    state.seconds / state.succeeded if state.succeeded else 0.0,
                )
                for state in self._states
            ]

    def _pick(self, tried: Iterable[Proxy] = ()) -> Proxy:
        tried = set(tried)
        with self._lock:
            if not self._states:
                raise ProxyError("The proxy pool is empty")
            count = len(self._states)
            # Rotation order starting at the cursor, so a round robin stays fair.
            order = [self._states[(self._cursor + step) % count] for step in range(count)]
            fresh = [state for state in order if state.proxy not in tried] or order
            now = self._clock()
            ready = [state for state in fresh if state.resting_until <= now]
            if not ready:
                chosen = min(fresh, key=lambda state: state.resting_until)
            elif self.strategy == "random":
                chosen = random.choice(ready)
            else:
                chosen = ready[0]
            self._cursor = (self._states.index(chosen) + 1) % count
            return chosen.proxy

    def _report(self, proxy: Proxy, succeeded: bool, seconds: float = 0.0) -> None:
        with self._lock:
            state = next((state for state in self._states if state.proxy == proxy), None)
            if state is None:
                return  # Removed while a request was using it.
            if succeeded:
                state.succeeded += 1
                state.seconds += seconds
                state.streak = state.rests = 0
                return
            state.failed += 1
            state.streak += 1
            if state.streak >= (1 if state.rests else self.max_failures):
                state.rests += 1
                state.streak = 0
                rest = self.cooldown * min(2 ** (state.rests - 1), 8)
                state.resting_until = self._clock() + rest
