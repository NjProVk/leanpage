"""The HTTP API of `leanpage.server`, served in-process and called with http.client."""

import asyncio
import base64
import contextlib
import http.client
import json
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest

import leanpage
from helpers import Served, closed_port, profiles, python, run
from leanpage import server as server_module
from servers import PIXEL


class Reply:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    def json(self):
        return json.loads(self.body)

    @property
    def error(self) -> dict:
        return self.json()["error"]


def _call(port, method, path, body=None, headers=None, connection=None) -> Reply:
    own = connection is None
    connection = connection or http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        answer = connection.getresponse()
        data = answer.read()
        return Reply(answer.status, {k.lower(): v for k, v in answer.getheaders()}, data)
    finally:
        if own:
            connection.close()


class Client:
    def __init__(self, port: int, token: str | None = None):
        self.port = port
        self.token = token

    async def call(self, method, path, payload=None, *, body=None, headers=None) -> Reply:
        sent = dict(headers or {})
        if self.token:
            sent.setdefault("Authorization", f"Bearer {self.token}")
        if payload is not None:
            body = json.dumps(payload).encode()
            sent.setdefault("Content-Type", "application/json")
        return await asyncio.to_thread(_call, self.port, method, path, body, sent)

    async def fetch(self, **payload) -> Reply:
        return await self.call("POST", "/fetch", payload)

    async def batch(self, **payload) -> tuple[Reply, list[dict]]:
        reply = await self.call("POST", "/batch", payload)
        if reply.status != 200:
            return reply, []
        return reply, [json.loads(line) for line in reply.body.splitlines()]


@contextlib.asynccontextmanager
async def serving(**options):
    """The server on a free port of this event loop, stopped and cleaned up afterwards."""
    ready = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(server_module.serve(port=0, ready=ready, **options))
    try:
        await asyncio.wait({ready, task}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            task.result()  # It failed to start: say why.
        yield Client(ready.result()[1], options.get("token"))
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def raw_exchange(port: int, data: bytes, *, wait: float = 10.0) -> bytes:
    """Send bytes as they are and read until the server closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(data)
        await writer.drain()
        return await asyncio.wait_for(reader.read(), wait)
    finally:
        writer.close()


def test_health_and_protocol_details():
    async def scenario(origin):
        async with serving() as client:
            health = await client.call("GET", "/health")
            assert health.status == 200 and health.headers["content-type"] == "application/json"
            assert health.json() == {"ok": True, "version": leanpage.__version__}

            def twice():
                connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
                try:
                    first = _call(client.port, "GET", "/health", connection=connection)
                    sock = connection.sock
                    second = _call(client.port, "HEAD", "/health", connection=connection)
                    return first, second, sock is connection.sock
                finally:
                    connection.close()

            first, head, reused = await asyncio.to_thread(twice)
            assert first.status == head.status == 200 and reused, "keep-alive"
            assert head.body == b"" and int(head.headers["content-length"]) == len(first.body)

            missing = await client.call("GET", "/nothing")
            assert missing.status == 404 and missing.error["type"] == "NotFound"
            wrong = await client.call("GET", "/fetch")
            assert wrong.status == 405 and wrong.headers["allow"] == "POST"

            broken = await client.call("POST", "/fetch", body=b"{not json")
            assert broken.status == 400 and broken.error["type"] == "BadRequest"
            assert "JSON" in broken.error["message"]
            assert (await client.call("POST", "/fetch", [1, 2])).status == 400
            assert (await client.call("POST", "/fetch", {"method": "GET"})).status == 400
            not_a_flag = await client.fetch(url=origin.url("/"), text="yes")
            assert not_a_flag.status == 400 and '"text"' in not_a_flag.error["message"]
            assert (await client.call("POST", "/batch", {"urls": "x"})).status == 400

            huge = b"POST /fetch HTTP/1.1\r\nHost: x\r\nContent-Length: 2000000\r\n\r\n"
            answer = await raw_exchange(client.port, huge)
            assert answer.startswith(b"HTTP/1.1 413 ") and b"Connection: close" in answer
            garbage = await raw_exchange(client.port, b"HELLO\r\n\r\n")
            assert garbage.startswith(b"HTTP/1.1 400 ")
            long_head = b"GET /health HTTP/1.1\r\nX-Big: " + b"a" * 40_000 + b"\r\n\r\n"
            assert (await raw_exchange(client.port, long_head)).startswith(b"HTTP/1.1 431 ")
            chunked = (
                b"POST /fetch HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                b"Connection: close\r\n\r\n5\r\n[1,2]\r\n0\r\n\r\n"
            )
            answer = await raw_exchange(client.port, chunked)
            assert answer.startswith(b"HTTP/1.1 400 ") and b"JSON object" in answer

            metrics = await client.call("GET", "/metrics")
            assert metrics.status == 200
            assert metrics.headers["content-type"].startswith("text/plain; version=0.0.4")
            text = metrics.body.decode()
            assert 'leanpage_server_requests_total{endpoint="health",code="200"}' in text
            assert 'leanpage_server_requests_total{endpoint="fetch",code="400"}' in text
        assert not leanpage.stats(), "the server's sessions are closed"

    run(scenario)


def test_token_is_required():
    async def scenario(origin):
        async with serving(token="s3cret") as client:
            stranger = Client(client.port)
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "s3cret"}):
                refused = await stranger.call("GET", "/health", headers=headers)
                assert refused.status == 401 and refused.error["type"] == "Unauthorized"
                assert refused.headers["www-authenticate"].startswith("Bearer")
            hidden = await stranger.call("GET", "/nothing")
            assert hidden.status == 401, "no token, no hints about what exists"
            page = await stranger.fetch(url=origin.url("/"))
            assert page.status == 401, "nothing is loaded without the token"
            assert (await client.call("GET", "/health")).status == 200
            assert (await client.call("GET", "/nothing")).status == 404

    run(scenario)


def test_web_pages_cannot_use_the_api():
    async def scenario(origin):
        async with serving() as client:
            # A page the user has open could post a plain-text body here without any CORS
            # preflight, or reach it through DNS rebinding: browsers always say where from.
            for site in ("https://evil.example", "null", f"http://127.0.0.1:{client.port}"):
                headers = {"Origin": site, "Content-Type": "text/plain"}
                body = json.dumps({"url": origin.url("/")}).encode()
                refused = await client.call("POST", "/fetch", body=body, headers=headers)
                assert refused.status == 403 and refused.error["type"] == "Forbidden", site
                assert "web page" in refused.error["message"]
            fetched = await client.fetch(url=origin.url("/"))  # Programs send no Origin.
            assert fetched.status == 200

    run(scenario)


def test_slow_and_idle_clients_do_not_block_others(monkeypatch):
    monkeypatch.setattr(server_module, "IDLE_TIMEOUT", 0.5)

    async def scenario(origin):
        async with serving() as client:
            reader, writer = await asyncio.open_connection("127.0.0.1", client.port)
            writer.write(b"GET /hea")  # And then nothing more.
            await writer.drain()
            started = time.monotonic()
            assert (await client.call("GET", "/health")).status == 200
            assert time.monotonic() - started < 0.4, "a slow client held up another one"
            assert await asyncio.wait_for(reader.read(), 5) == b"", "an idle connection is closed"
            writer.close()

    run(scenario)


def test_fetch_answers_like_a_response():
    async def scenario(origin):
        async with serving() as client:
            page = await client.fetch(url=origin.url("/article"))
            assert page.status == 200
            answer = page.json()
            assert answer["status"] == 200 and answer["url"] == origin.url("/article")
            assert answer["title"] == "Pears & apples"
            assert "<h1>Pears &amp; apples</h1>" in answer["text"]
            assert answer["headers"]["content-type"] == "text/html; charset=utf-8"
            assert answer["elapsed"] > 0 and answer["attempts"] == 1
            assert answer["proxy"] is None and answer["complete"] and answer["mode"] == "fast"
            assert answer["history"] == [] and answer["result"] is None
            assert answer["captured"] == [] and answer["data"] is None

            echo = await client.fetch(
                url=origin.url("/headers"), headers={"X-Api": "yes"}, text=False
            )
            assert echo.status == 200 and "text" not in echo.json()
            assert origin.last["/headers"]["x-api"] == "yes"

            moved = (await client.fetch(url=origin.url("/redirect"), evaluate="1 + 1")).json()
            assert moved["url"] == origin.url("/") and moved["result"] == 2
            assert moved["history"] == [{"url": origin.url("/redirect"), "status": 302}]

            pixel = (await client.fetch(url=origin.url("/pixel.png"), mode="raw")).json()
            assert "text" not in pixel and base64.b64decode(pixel["content_base64"]) == PIXEL
            data = (await client.fetch(url=origin.url("/data.json"), mode="raw")).json()
            assert json.loads(data["text"])["items"][0] == "first"
            shot = (await client.fetch(url=origin.url("/tall"), screenshot=True)).json()
            assert base64.b64decode(shot["screenshot"]).startswith(b"\x89PNG")

            unknown = await client.fetch(url=origin.url("/"), wait_for_selector="#x")
            assert unknown.status == 400 and unknown.error["type"] == "TypeError"
            assert "wait_for_selector" in unknown.error["message"]
            invalid = await client.fetch(url=origin.url("/"), mode="warp")
            assert invalid.status == 400 and invalid.error["type"] == "ValueError"
            script = await client.fetch(url=origin.url("/"), evaluate="no.such.thing")
            assert script.status == 400 and script.error["type"] == "JavaScriptError"

            slow = await client.fetch(url=origin.url("/delay/3000/"), timeout=0.5)
            assert slow.status == 504 and slow.error["type"] == "RequestTimeout"
            refused = await client.fetch(url=f"http://127.0.0.1:{closed_port()}/")
            assert refused.status == 502 and refused.error["type"] == "NavigationError"

            metrics = (await client.call("GET", "/metrics")).body.decode()
            assert 'leanpage_server_pages_total{outcome="timeout"} ' in metrics
            assert 'leanpage_server_requests_total{endpoint="fetch",code="504"}' in metrics

    run(scenario)


def test_fetch_and_batch_convert_pages_off_the_event_loop(monkeypatch):
    threads = []
    convert = server_module._converted

    def spy(response, wanted):
        threads.append(threading.current_thread())
        return convert(response, wanted)

    monkeypatch.setattr(server_module, "_converted", spy)

    async def scenario(origin):
        async with serving() as client:
            asked = {"markdown": True, "links": True, "meta": True, "json_ld": True, "text": False}
            answer = (await client.fetch(url=origin.url("/article"), **asked)).json()
            assert answer["markdown"].startswith("# Pears & apples\n\nFruit is **good**")
            assert origin.url("/shop?x=1") in answer["links"]
            assert answer["meta"]["description"] == "Everything about fruit."
            assert [item["@type"] for item in answer["json_ld"]] == ["Product", "BreadcrumbList"]
            assert "text" not in answer
            plain = (await client.fetch(url=origin.url("/article"))).json()
            assert not {"markdown", "links", "meta", "json_ld"} & plain.keys(), "only when asked"
            options = {"max_chars": 16, "main": False, "exclude": ["nav"]}
            short = (await client.fetch(url=origin.url("/article"), markdown=options)).json()
            assert short["markdown"] == "# Pears & apples"
            found = await client.fetch(url=origin.url("/article"), markdown={"query": "price"})
            assert "| Pear | 1.20 |" in found.json()["markdown"]

            for wrong in ({"markdown": {"nope": 1}}, {"markdown": {"max_chars": 0}},
                          {"markdown": {"include": ["a > b"]}}, {"markdown": "yes"},
                          {"links": "yes"}):  # fmt: skip
                refused = await client.fetch(url=origin.url("/article"), **wrong)
                assert refused.status == 400, wrong
            assert len(threads) == 3, "refused before anything was loaded"

            _, lines = await client.batch(
                urls=[origin.url("/article"), origin.url("/static-list")],
                options={"markdown": True, "text": False},
            )
            assert all(line["markdown"].startswith("#") for line in lines), lines
            bad, _ = await client.batch(urls=[origin.url("/")], options={"meta": 1})
            assert bad.status == 400
            assert threads and threading.main_thread() not in threads, "converted on the loop"

    run(scenario)


def test_a_client_that_hangs_up_frees_its_tab():
    async def scenario(origin):
        async with serving() as client:
            assert (await client.fetch(url=origin.url("/"))).status == 200  # Chromium is up.
            for _ in range(100):  # That call's tab is closed in the background.
                if not leanpage.stats()[0]["open_tabs"]:
                    break
                await asyncio.sleep(0.05)
            body = json.dumps({"url": origin.url("/delay/5000/"), "timeout": 30}).encode()
            head = b"POST /fetch HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body)
            reader, writer = await asyncio.open_connection("127.0.0.1", client.port)
            writer.write(head + body)
            await writer.drain()
            for _ in range(50):
                await asyncio.sleep(0.05)
                if leanpage.stats()[0]["open_tabs"]:
                    break
            assert leanpage.stats()[0]["open_tabs"] == 1, "the slow page is loading"
            writer.close()
            left = time.monotonic()
            while leanpage.stats()[0]["open_tabs"] and time.monotonic() - left < 5:
                await asyncio.sleep(0.05)
            assert time.monotonic() - left < 3, "the page load went on without its client"
            metrics = (await client.call("GET", "/metrics")).body.decode()
            assert 'leanpage_server_requests_total{endpoint="fetch",code="499"} 1' in metrics

    run(scenario)


def test_named_sessions_keep_cookies_and_anonymous_calls_do_not():
    async def scenario(origin):
        async with serving() as client:

            async def cookie(**options) -> str | None:
                reply = await client.fetch(url=origin.url("/headers"), **options)
                assert reply.status == 200, reply.body
                return json.loads(reply.json()["text"])["headers"].get("cookie")

            assert (await client.fetch(url=origin.url("/cookie"), session="alice")).status == 200
            kept = await cookie(session="alice")
            assert kept and kept.startswith("sid="), "a named session keeps its cookies"
            assert await cookie(session="alice") == kept
            assert await cookie() is None, "a call without a session sees no one's cookies"
            assert await cookie(session="bob") is None, "sessions do not share cookies"

            conflict = await client.fetch(
                url=origin.url("/"), session="alice", proxy=f"http://127.0.0.1:{closed_port()}"
            )
            assert conflict.status == 409 and conflict.error["type"] == "Conflict"

            closed = await client.call("DELETE", "/sessions/alice")
            assert closed.status == 200 and closed.json() == {"closed": "alice"}
            assert (await client.call("DELETE", "/sessions/alice")).status == 404
            assert await cookie(session="alice") is None, "a closed session starts anew"

    run(scenario)


def test_session_limit_and_expiry():
    async def scenario(origin):
        async with serving(max_sessions=1, session_idle=0.6) as client:
            assert (await client.fetch(url=origin.url("/cookie"), session="first")).status == 200
            full = await client.fetch(url=origin.url("/"), session="second")
            assert full.status == 503 and full.error["type"] == "TooManySessions"
            await asyncio.sleep(1.0)
            again = await client.fetch(url=origin.url("/headers"), session="second")
            assert again.status == 200, "an expired session makes room"
            metrics = (await client.call("GET", "/metrics")).body.decode()
            assert "leanpage_server_named_sessions 1\n" in metrics
            await asyncio.sleep(1.0)
            first = await client.fetch(url=origin.url("/headers"), session="first")
            assert "cookie" not in json.loads(first.json()["text"])["headers"]

    run(scenario)


def test_batch_streams_every_address_as_it_finishes():
    async def scenario(origin):
        async with serving() as client:
            urls = [
                origin.url("/delay/1500/headers"),
                origin.url("/article"),
                origin.url("/status/404"),
                "ftp://example.com/",
                origin.url("/headers"),
            ]
            reply, lines = await client.batch(urls=urls, options={"text": False}, concurrency=4)
            assert reply.status == 200 and reply.headers["content-type"] == "application/x-ndjson"
            assert reply.headers["transfer-encoding"] == "chunked"
            assert sorted(line["index"] for line in lines) == [0, 1, 2, 3, 4]
            assert lines[-1]["index"] == 0, "lines come in the order the pages finished"
            by_index = {line["index"]: line for line in lines}
            assert by_index[1]["title"] == "Pears & apples" and by_index[2]["status"] == 404
            assert by_index[3] == {
                "index": 3,
                "url": "ftp://example.com/",
                "error": {"type": "ValueError", "message": "The URL must be http(s)"},
            }
            assert not any("text" in line for line in lines)

            _, shared = await client.batch(
                urls=[origin.url("/cookie"), origin.url("/headers")],
                session="crawler",
                concurrency=1,
            )
            assert [line["index"] for line in shared] == [0, 1]
            assert "sid=" in json.loads(shared[1]["text"])["headers"]["cookie"]

            bad, _ = await client.batch(urls=urls, options={"bogus": 1})
            assert bad.status == 400 and bad.error["type"] == "TypeError"
            assert (await client.batch(urls=urls, url=urls[0]))[0].status == 400
            assert (await client.batch(urls=urls, concurrency=0))[0].status == 400
            empty, nothing = await client.batch(urls=[])
            assert empty.status == 200 and nothing == []

    run(scenario)


def test_a_proxy_per_request_and_no_password_in_answers():
    async def scenario(origin):
        from servers import AuthProxy

        proxy = await AuthProxy({"anna": "s3cret-pass"}).start()
        try:
            async with serving() as client:
                through = await client.fetch(url=origin.url("/headers"), proxy=proxy.url("anna"))
                assert through.status == 200
                assert through.json()["proxy"] == f"anna@127.0.0.1:{proxy.port}"
                assert json.loads(through.json()["text"])["headers"]["x-proxy-user"] == "anna"
                wrong = f"http://anna:not-the-pass@127.0.0.1:{proxy.port}"
                rejected = await client.fetch(url=origin.url("/"), proxy=wrong)
                assert rejected.status == 502 and rejected.error["type"] == "ProxyError"
                invalid = await client.fetch(url=origin.url("/"), proxy="ftp://u:pw@h:1")
                assert invalid.status == 400
                for reply in (through, rejected, invalid):
                    assert b"s3cret-pass" not in reply.body and b"not-the-pass" not in reply.body
        finally:
            await proxy.close()

    run(scenario)


def test_bad_server_options_fail_at_once():
    async def scenario(origin):
        with pytest.raises(TypeError):
            await server_module.serve(port=0, no_such_option=1)
        with pytest.raises(ValueError):
            await server_module.serve(port=0, mode="warp")
        with pytest.raises(ValueError):
            await server_module.serve(port=0, token="")
        with pytest.raises(ValueError):
            await server_module.serve(port=0, rate_limit=0)

    run(scenario)


@pytest.mark.child
def test_run_stops_cleanly_on_a_signal():
    code = (
        "from leanpage import server\n"
        "server.run(port=0, ready=lambda host, port: print(port, flush=True))\n"
        "print('stopped', flush=True)\n"
    )
    windows = sys.platform == "win32"
    flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if windows else {}
    with Served() as origin:
        child = python(code, **flags)
        try:
            port = int(child.stdout.readline())
            reply = _call(
                port, "POST", "/fetch", json.dumps({"url": origin.url("/article")}).encode()
            )
            assert reply.status == 200 and reply.json()["title"] == "Pears & apples"
            assert profiles(), "Chromium runs"
            child.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
            assert child.stdout.readline().strip() == "stopped"
            assert child.wait(30) == 0
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
    deadline = time.monotonic() + 10
    while profiles() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not profiles(), "the profile was removed before the process ended"
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0, "the port is closed"
