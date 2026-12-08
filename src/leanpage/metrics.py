"""Prometheus metrics of this process: the shared browser, the proxy pools, the HTTP API.

    from leanpage.metrics import CONTENT_TYPE, metrics_text

    body = metrics_text()      # serve it as CONTENT_TYPE on /metrics of your own service

The text is Prometheus' text exposition format 0.0.4. Every name starts with `leanpage_`.
`leanpage serve` answers it on GET /metrics. Proxy labels are `user@host:port`, never with
the password.
"""

import math
import re
import threading
import weakref
from collections import Counter

from . import __version__
from .engine import stats
from .proxypool import live_pools

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Upper bounds of the request duration histogram, in seconds: a status check takes tens of
# milliseconds, a slow page tens of seconds, a batch longer still.
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)

# What `leanpage.stats()` reports, as metrics. Fields it may gain later are exported too, as
# gauges named after the field.
_BROWSER = {
    "running": ("leanpage_browser_running", "gauge", "1 while the shared Chromium runs."),
    "sessions": ("leanpage_browser_sessions", "gauge", "Sessions using the browser."),
    "open_tabs": ("leanpage_browser_open_tabs", "gauge", "Tabs loading a page or being emptied."),
    "idle_tabs": (
        "leanpage_browser_idle_tabs",
        "gauge",
        "Emptied tabs waiting for their session's next request.",
    ),
    "queued": ("leanpage_browser_queued_requests", "gauge", "Requests waiting for a free tab."),
    "max_pages": ("leanpage_browser_max_pages", "gauge", "Tabs allowed at the same time."),
    "pages_loaded": ("leanpage_browser_pages_loaded_total", "counter", "Page loads started."),
    "chromium_starts": (
        "leanpage_browser_starts_total",
        "counter",
        "Chromium starts; more than one after a crash or a restart.",
    ),
}
_NOT_MEASURES = frozenset({"pid"})  # An identity, not a quantity.
_UNSAFE = re.compile(r"[^a-zA-Z0-9_]")


class _Family:
    """One metric with its HELP and TYPE lines and its samples."""

    __slots__ = ("help", "kind", "name", "samples")

    def __init__(self, name: str, kind: str, help: str):
        self.name = name
        self.kind = kind
        self.help = help
        self.samples: list[tuple[str, dict, float]] = []

    def add(self, value, labels: dict | None = None, suffix: str = "") -> None:
        self.samples.append((self.name + suffix, labels or {}, value))


def _number(value) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    value = float(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(value)


def _escape(text, quote: bool = True) -> str:
    text = str(text).replace("\\", "\\\\").replace("\n", "\\n")
    return text.replace('"', '\\"') if quote else text


def _render(families: list[_Family]) -> str:
    lines = []
    for family in families:
        if not family.samples:
            continue
        lines.append(f"# HELP {family.name} {_escape(family.help, quote=False)}")
        lines.append(f"# TYPE {family.name} {family.kind}")
        for name, labels, value in family.samples:
            if labels:
                inside = ",".join(f'{key}="{_escape(text)}"' for key, text in labels.items())
                lines.append(f"{name}{{{inside}}} {_number(value)}")
            else:
                lines.append(f"{name} {_number(value)}")
    return "\n".join(lines) + "\n"


class ServerCounters:
    """What the HTTP API of `leanpage.server` answered, counted for the whole process.

    A server calls `request()` once per answered request and `page()` once per page load,
    and registers itself with `attach()` while it runs so that its gauges are reported.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._requests: Counter = Counter()  # (endpoint, status code) -> answers
        self._pages: Counter = Counter()  # outcome -> page loads
        # endpoint -> [count per bucket (not cumulative), count above the last, sum]
        self._durations: dict[str, list] = {}
        self._servers: weakref.WeakSet = weakref.WeakSet()

    def attach(self, server) -> None:
        """`server` has `connections`, `in_flight` and `named_sessions` (numbers)."""
        with self._lock:
            self._servers.add(server)

    def detach(self, server) -> None:
        with self._lock:
            self._servers.discard(server)

    def request(self, endpoint: str, code: int, seconds: float) -> None:
        with self._lock:
            self._requests[endpoint, code] += 1
            counts = self._durations.setdefault(endpoint, [0] * (len(BUCKETS) + 1) + [0.0])
            slot = next(
                (index for index, bound in enumerate(BUCKETS) if seconds <= bound), len(BUCKETS)
            )
            counts[slot] += 1
            counts[-1] += seconds

    def page(self, outcome: str) -> None:
        with self._lock:
            self._pages[outcome] += 1

    def families(self) -> list[_Family]:
        with self._lock:
            servers = list(self._servers)
            if not servers:
                return []
            requests = dict(self._requests)
            pages = dict(self._pages)
            durations = {endpoint: list(counts) for endpoint, counts in self._durations.items()}
        running = _Family("leanpage_server_running", "gauge", "HTTP API servers running.")
        running.add(len(servers))
        connections = _Family("leanpage_server_connections", "gauge", "Open client connections.")
        connections.add(sum(server.connections for server in servers))
        busy = _Family(
            "leanpage_server_in_flight_requests", "gauge", "Requests being answered now."
        )
        busy.add(sum(server.in_flight for server in servers))
        named = _Family("leanpage_server_named_sessions", "gauge", "Named sessions open.")
        named.add(sum(server.named_sessions for server in servers))

        answered = _Family(
            "leanpage_server_requests_total",
            "counter",
            "Requests answered, by endpoint and HTTP status code.",
        )
        for (endpoint, code), count in sorted(requests.items()):
            answered.add(count, {"endpoint": endpoint, "code": str(code)})
        loads = _Family(
            "leanpage_server_pages_total",
            "counter",
            "Page loads made for /fetch and /batch, by outcome.",
        )
        for outcome, count in sorted(pages.items()):
            loads.add(count, {"outcome": outcome})
        timing = _Family(
            "leanpage_server_request_duration_seconds",
            "histogram",
            "Time from a request's arrival to the end of its answer.",
        )
        for endpoint, counts in sorted(durations.items()):
            cumulative = 0
            for bound, count in zip(BUCKETS, counts[: len(BUCKETS)], strict=True):
                cumulative += count
                timing.add(cumulative, {"endpoint": endpoint, "le": _number(bound)}, "_bucket")
            total = cumulative + counts[len(BUCKETS)]
            timing.add(total, {"endpoint": endpoint, "le": "+Inf"}, "_bucket")
            timing.add(counts[-1], {"endpoint": endpoint}, "_sum")
            timing.add(total, {"endpoint": endpoint}, "_count")
        return [running, connections, busy, named, answered, loads, timing]


server_counters = ServerCounters()


def _browsers() -> list[_Family]:
    families: dict[str, _Family] = {}
    for index, entry in enumerate(stats()):
        labels = {"browser": str(index)}
        for key, value in entry.items():
            if key in _NOT_MEASURES or isinstance(value, str) or value is None:
                continue
            if not isinstance(value, (bool, int, float)):
                continue
            name, kind, text = _BROWSER.get(
                key,
                (
                    "leanpage_browser_" + _UNSAFE.sub("_", key),
                    "gauge",
                    f"The {key} field of leanpage.stats().",
                ),
            )
            if name not in families:
                families[name] = _Family(name, kind, text)
            families[name].add(value, labels)
    return list(families.values())


def _pools() -> list[_Family]:
    def family(name: str, kind: str, text: str) -> _Family:
        return _Family("leanpage_proxy_" + name, kind, text)

    size = family("pool_size", "gauge", "Proxies in the pool.")
    available = family("pool_available", "gauge", "Proxies of the pool that are not resting.")
    requests = family("requests_total", "counter", "Page loads through the proxy with an outcome.")
    successes = family("successes_total", "counter", "Accepted answers through the proxy.")
    failures = family(
        "failures_total", "counter", "Errors, time-outs, and 403, 407 or 429 answers."
    )
    in_a_row = family("failures_in_a_row", "gauge", "Failures since the proxy's last success.")
    resting = family("resting", "gauge", "1 while the proxy rests after failures.")
    left = family("resting_seconds", "gauge", "Seconds until the resting proxy is used again.")
    timing = family(
        "response_seconds", "gauge", "Moving average of the proxy's response time, in seconds."
    )
    answers = family(
        "answers_total", "counter", "Answers with status 403, 429 or 5xx, by status code."
    )
    seen: set[str] = set()
    for pool in live_pools():
        name = pool.name if pool.name not in seen else f"{pool.name}-{pool.number}"
        seen.add(name)
        entries = pool.stats()
        size.add(len(entries), {"pool": name})
        available.add(sum(entry.resting_until is None for entry in entries), {"pool": name})
        for entry in entries:
            labels = {"pool": name, "proxy": entry.proxy}
            requests.add(entry.requests, labels)
            successes.add(entry.succeeded, labels)
            failures.add(entry.failed, labels)
            in_a_row.add(entry.failures_in_a_row, labels)
            resting.add(entry.resting_until is not None, labels)
            left.add(entry.resting, labels)
            timing.add(entry.moving_average_seconds, labels)
            for code, count in (
                ("403", entry.status_403),
                ("429", entry.status_429),
                ("5xx", entry.status_5xx),
            ):
                answers.add(count, labels | {"code": code})
    return [
        size,
        available,
        requests,
        successes,
        failures,
        in_a_row,
        resting,
        left,
        timing,
        answers,
    ]


def metrics_text() -> str:
    """This process's metrics in Prometheus' text format 0.0.4 (see `CONTENT_TYPE`)."""
    info = _Family("leanpage_info", "gauge", "The leanpage version, as a label.")
    info.add(1, {"version": __version__})
    families = [info, *_browsers(), *_pools(), *server_counters.families()]
    return _render(families)
