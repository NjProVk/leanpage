"""Prometheus metrics and the richer proxy statistics behind them."""

import asyncio
import contextlib
import gc
import http.client
import json
import re
import time

from helpers import closed_port, run
from leanpage import AsyncSession, ProxyError, ProxyPool, RequestTimeout
from leanpage import metrics as metrics_module
from leanpage import proxypool as proxypool_module
from leanpage import server as server_module
from leanpage.metrics import metrics_text
from leanpage.proxy import Proxy
from servers import AuthProxy

LABEL = r'[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\[\\"n])*"'
SAMPLE = re.compile(
    rf"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{{({LABEL}(?:,{LABEL})*)\}})? "
    r"(-?[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?|NaN|\+Inf|-Inf)$"
)


def families(text: str) -> dict[str, str]:
    """{name: type} of the exposition, failing on anything Prometheus would reject."""
    assert text.endswith("\n")
    kinds: dict[str, str] = {}
    current = None
    seen = set()
    for line in text.splitlines():
        if line.startswith("# HELP "):
            current = line.split(" ", 3)[2]
            assert current not in kinds, f"{current} appears twice"
            assert len(line.split(" ", 3)) == 4, f"{current} has no help text"
        elif line.startswith("# TYPE "):
            _, _, name, kind = line.split(" ")
            assert name == current and kind in {"counter", "gauge", "histogram"}, line
            kinds[name] = kind
            assert name.startswith("leanpage_"), name
            assert (kind == "counter") == name.endswith("_total"), name
        else:
            match = SAMPLE.match(line)
            assert match, f"not a sample line: {line!r}"
            name = match.group(1)
            allowed = {current}
            if kinds[current] == "histogram":
                allowed = {current + suffix for suffix in ("_bucket", "_sum", "_count")}
            assert name in allowed, f"{name} outside its family {current}"
            key = (name, match.group(2))
            assert key not in seen, f"duplicate sample {key}"
            seen.add(key)
    return kinds


def sample(text: str, name: str, **labels) -> float:
    inside = ",".join(f'{key}="{value}"' for key, value in labels.items())
    wanted = f"{name}{{{inside}}} " if labels else f"{name} "
    for line in text.splitlines():
        if line.startswith(wanted):
            return float(line[len(wanted) :])
    raise AssertionError(f"no sample {wanted.strip()}")


def frozen(pool: ProxyPool) -> list[float]:
    now = [1000.0]
    pool._clock = lambda: now[0]
    return now


def test_proxy_statistics_and_report():
    pool = ProxyPool(
        ["http://anna:t0p-secret@a:1", "b:2"], max_failures=2, cooldown=60, name="shop"
    )
    now = frozen(pool)
    anna, plain = Proxy.lenient("http://anna:t0p-secret@a:1"), Proxy.lenient("b:2")
    pool._report(anna, True, 1.0, status=200)
    pool._report(anna, True, 2.0, status=503)  # A 5xx is the site's answer: still a success.
    pool._report(anna, False, 0.5, status=403)
    pool._report(anna, False, 0.5, status=429)
    timeout = RequestTimeout("No document from http://site/ within 30 s")
    pool._report(anna, False, error=timeout)
    pool._report(plain, False, error=ProxyError("refused by http://anna:t0p-secret@a:1"))

    first, second = pool.stats()
    assert (first.proxy, first.requests, first.succeeded, first.failed) == ("anna@a:1", 5, 2, 3)
    assert (first.status_403, first.status_429, first.status_5xx) == (1, 1, 1)
    assert first.average_seconds == 1.5, "the mean of successful loads, as before"
    expected = 1.0
    for seconds in (2.0, 0.5, 0.5):
        expected += 0.2 * (seconds - expected)
    assert abs(first.moving_average_seconds - expected) < 1e-9
    assert first.failures_in_a_row == 3, "a rest does not clear the count"
    assert first.resting == 120, "a failure on probation doubles the rest"
    assert first.resting_until is not None
    assert abs(first.resting_until - (time.time() + 120)) < 5
    assert first.last_error == "RequestTimeout: No document from http://site/ within 30 s"
    assert second.last_error == "ProxyError: refused by http://anna:***@a:1"
    assert second.resting == 0 and second.resting_until is None and second.requests == 1

    report = pool.report()
    lines = report.splitlines()
    assert lines[0].startswith("shop: 2 proxies, 1 available")
    assert lines[1].split()[:3] == ["proxy", "requests", "ok"]
    assert lines[2].split()[:4] == ["anna@a:1", "5", "2", "3"]
    assert "resting 120 s" in lines[2] and "ready" in lines[3]
    assert "t0p-secret" not in report and "t0p-secret" not in repr(pool.stats())

    now[0] += 121
    pool._report(anna, True, 1.0)
    first = pool.stats()[0]
    assert first.failures_in_a_row == 0 and first.resting_until is None
    assert first.last_error is not None, "the last error stays on record"


def test_live_pools_are_found_and_forgotten():
    pool = ProxyPool(["a:1"], name="kept")
    gone = ProxyPool(["b:2"])
    number = gone.number
    assert gone.name == f"pool{number}"
    assert {pool, gone} <= set(proxypool_module.live_pools())
    del gone
    gc.collect()
    assert number not in [entry.number for entry in proxypool_module.live_pools()]
    assert pool in proxypool_module.live_pools()


def test_metrics_text_is_well_formed():
    pool = ProxyPool(["http://anna:t0p-secret@a:1", "b:2"], name='odd "name"\\')
    twin = ProxyPool(["c:3"], name=pool.name)
    pool._report(Proxy.lenient("http://anna:t0p-secret@a:1"), False, 0.25, status=429)
    text = metrics_text()
    kinds = families(text)
    assert kinds["leanpage_info"] == "gauge"
    assert kinds["leanpage_proxy_requests_total"] == "counter"
    assert not any(name.startswith("leanpage_server_") for name in kinds), "no server runs"
    assert not any(name.startswith("leanpage_browser_") for name in kinds), "no browser runs"
    label = 'pool="odd \\"name\\"\\\\",proxy="anna@a:1"'
    assert f"leanpage_proxy_requests_total{{{label}}} 1" in text
    assert f'leanpage_proxy_answers_total{{{label},code="429"}} 1' in text
    assert f"leanpage_proxy_response_seconds{{{label}}} 0.25" in text
    assert f'pool="odd \\"name\\"\\\\-{twin.number}"' in text, "same names are told apart"
    assert "t0p-secret" not in text


def test_every_numeric_browser_field_is_exported(monkeypatch):
    entry = {"running": True, "pid": 4242, "profile": "/tmp/x", "pages_loaded": 7}
    entry |= {"recycles": 2, "memory-mb": 310.5, "note": None}
    monkeypatch.setattr(metrics_module, "stats", lambda: [entry, entry | {"running": False}])
    text = metrics_text()
    kinds = families(text)
    assert sample(text, "leanpage_browser_running", browser="0") == 1
    assert sample(text, "leanpage_browser_running", browser="1") == 0
    assert sample(text, "leanpage_browser_pages_loaded_total", browser="1") == 7
    assert sample(text, "leanpage_browser_recycles", browser="0") == 2
    assert sample(text, "leanpage_browser_memory_mb", browser="0") == 310.5
    assert kinds["leanpage_browser_recycles"] == "gauge"
    assert "4242" not in text and "/tmp/x" not in text, "identities are not measures"


def test_metrics_of_a_running_server_with_a_proxy_pool():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "t0p-secret"}).start()
        listed = [proxy.url("anna"), f"http://127.0.0.1:{closed_port()}"]
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.ensure_future(
            server_module.serve(port=0, ready=ready, proxy=listed, retry=2, timeout=15)
        )
        try:
            port = (await ready)[1]

            def call(method: str, path: str, payload=None) -> tuple[int, bytes]:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
                try:
                    body = json.dumps(payload).encode() if payload is not None else None
                    connection.request(method, path, body=body)
                    answer = connection.getresponse()
                    return answer.status, answer.read()
                finally:
                    connection.close()

            for _ in range(3):
                status, body = await asyncio.to_thread(
                    call, "POST", "/fetch", {"url": origin.url("/headers")}
                )
                assert status == 200 and json.loads(body)["proxy"].startswith("anna@")
            status, body = await asyncio.to_thread(call, "GET", "/metrics")
            text = body.decode()
            kinds = families(text)
            for name in (
                "leanpage_browser_running",
                "leanpage_browser_sessions",
                "leanpage_browser_pages_loaded_total",
                "leanpage_browser_open_tabs",
                "leanpage_browser_queued_requests",
                "leanpage_browser_starts_total",
                "leanpage_server_requests_total",
                "leanpage_server_request_duration_seconds",
                "leanpage_server_pages_total",
                "leanpage_server_in_flight_requests",
                "leanpage_proxy_requests_total",
                "leanpage_proxy_resting",
            ):
                assert name in kinds, name
            assert kinds["leanpage_server_request_duration_seconds"] == "histogram"
            assert sample(text, "leanpage_browser_running", browser="0") == 1
            assert sample(text, "leanpage_browser_pages_loaded_total", browser="0") >= 3
            assert sample(text, "leanpage_server_pages_total", outcome="ok") >= 3
            assert sample(text, "leanpage_server_in_flight_requests") == 1, "this request"
            label = f"anna@127.0.0.1:{proxy.port}"
            (pool,) = [
                entry
                for entry in proxypool_module.live_pools()
                if any(record.proxy == label for record in entry.stats())
            ]
            anna = {"pool": pool.name, "proxy": label}
            assert sample(text, "leanpage_proxy_successes_total", **anna) == 3
            assert sample(text, "leanpage_proxy_response_seconds", **anna) > 0
            down = {"pool": pool.name, "proxy": f"127.0.0.1:{listed[1].rsplit(':', 1)[1]}"}
            assert sample(text, "leanpage_proxy_failures_total", **down) >= 1
            assert "t0p-secret" not in text
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await proxy.close()
        left = [name for name in families(metrics_text()) if name.startswith("leanpage_server_")]
        assert not left, "a stopped server is no longer reported"

    run(scenario)


def test_proxy_statistics_through_a_session():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw"}).start()
        try:
            pool = ProxyPool([f"http://127.0.0.1:{closed_port()}", proxy.url("anna")])
            async with AsyncSession(proxy=pool, retry=1, timeout=15) as session:
                # Each request tries the proxy that is down first, then anna.
                for path in ("/headers", "/headers", "/status/429"):
                    await session.get(origin.url(path))
            down, anna = pool.stats()
            assert down.requests == down.failed == down.failures_in_a_row == 3
            assert down.succeeded == 0 and down.last_error and down.resting_until
            assert anna.requests == 3 and anna.succeeded == 2 and anna.failed == 1
            assert anna.moving_average_seconds > 0 and anna.failures_in_a_row == 1
            report = pool.report()
            assert "anna@127.0.0.1" in report and "resting" in report
        finally:
            await proxy.close()

    run(scenario)


def test_server_counters_add_up():
    counters = metrics_module.ServerCounters()

    class Running:
        connections, in_flight, named_sessions = 2, 1, 0

    server = Running()
    counters.attach(server)
    counters.request("fetch", 200, 0.07)
    counters.request("fetch", 504, 31.0)
    counters.request("health", 200, 0.001)
    counters.page("ok")
    text = metrics_module._render(counters.families())
    families(text)
    name = "leanpage_server_request_duration_seconds"
    assert sample(text, name + "_bucket", endpoint="fetch", le="0.05") == 0
    assert sample(text, name + "_bucket", endpoint="fetch", le="0.1") == 1
    assert sample(text, name + "_bucket", endpoint="fetch", le="60.0") == 2
    assert sample(text, name + "_bucket", endpoint="fetch", le="+Inf") == 2
    assert sample(text, name + "_count", endpoint="fetch") == 2
    assert abs(sample(text, name + "_sum", endpoint="fetch") - 31.07) < 1e-9
    assert sample(text, "leanpage_server_requests_total", endpoint="fetch", code="504") == 1
    assert sample(text, "leanpage_server_connections") == 2
    counters.detach(server)
    assert counters.families() == []
