"""A page's requests changed on their way, its responses waited for, its traffic as HAR."""

import asyncio
import json

import pytest

from helpers import Served, run
from leanpage import AsyncSession, BrowserClosedError, Session
from leanpage.page import AsyncPage

READY = "body[data-ready=yes]"


def test_routes_answer_refuse_and_change_requests():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open() as page:
                seen = []

                async def items(route):
                    seen.append((route.request.method, route.request.resource_type))
                    await route.fulfill(json={"items": [{"name": "Mocked"}]})

                def meta(route):  # A plain function works too.
                    route.continue_(headers={**route.request.headers, "X-Debug": "1"})

                await page.route("*/api/items*", items)
                await page.route("*/api/meta", meta)
                await page.route("*/api/track", lambda route: route.abort())
                await page.goto(origin.url("/spa"))
                await page.wait_for(READY)
                assert await page.texts(".item") == ["Mocked EUR"]
                assert seen in ([("GET", "Fetch")], [("GET", "XHR")]), seen  # As Chrome names it.
                assert origin.last["/api/meta"]["x-debug"] == "1"
                assert "/api/items" not in origin.paths(), "answered here, never sent"
                assert "/api/track" not in origin.paths(), "refused"

                await page.unroute("*/api/items*")
                await page.route("*/api/meta", lambda route: None)  # Deciding nothing: sent.
                await page.goto(origin.url("/spa"))
                await page.wait_for(READY)
                assert await page.texts(".item") == ["Apple EUR", "Pear EUR"]
                with pytest.raises(ValueError):
                    await page.route("*", "not a function")

    run(scenario)


def test_a_page_without_routes_stops_no_request(monkeypatch):
    paused = []
    original = AsyncPage._request_paused

    async def spy(self, event):
        paused.append(event["request"]["url"])
        await original(self, event)

    monkeypatch.setattr(AsyncPage, "_request_paused", spy)

    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/spa")) as page:
                await page.wait_for(READY)
                await page.route("*/api/meta", lambda route: None)
                await page.unroute("*/api/meta")
                await page.goto(origin.url("/spa"))
                await page.wait_for(READY)
        assert paused == [], "routes cost nothing once they are gone"

    run(scenario)


def test_responses_are_waited_for_by_pattern():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open() as page:
                async with page.expect_response("*/api/meta") as meta:
                    await page.goto(origin.url("/spa"))
                answer = await meta.value
                assert answer["method"] == "POST" and answer["status"] == 200
                assert answer["json"] == {"currency": "EUR"}
                assert answer["request_body"] == "{}"
                await page.evaluate("setTimeout(() => fetch('/api/items?late=1'), 200), 1")
                late = await page.wait_for_response("*items?late=1", timeout=5)
                assert late["json"]["items"][0]["name"] == "Apple"
                with pytest.raises(TimeoutError):
                    await page.wait_for_response("*/never*", timeout=0.5)

            read = await session.get(origin.url("/spa"), wait_for_response="*/api/meta")
            calls = {record["url"].rsplit("/", 1)[-1]: record for record in read.captured}
            assert calls["meta"]["json"] == {"currency": "EUR"}
            with pytest.raises(ValueError):
                await session.get(origin.url("/spa"), mode="raw", wait_for_response="*")

    run(scenario)


def test_traffic_is_written_as_har(tmp_path):
    async def scenario(origin):
        async with AsyncSession() as session:
            page_file = tmp_path / "page.har"
            await session.get(origin.url("/styled"), block_resources=(), har=page_file)
            log = json.loads(page_file.read_text(encoding="utf-8"))["log"]
            assert log["version"] == "1.2" and log["creator"]["name"] == "leanpage"
            urls = [entry["request"]["url"].rsplit("/", 1)[-1] for entry in log["entries"]]
            assert urls[0] == "styled" and "style.css" in urls
            first = log["entries"][0]
            assert first["request"]["method"] == "GET" and first["response"]["status"] == 200
            assert first["startedDateTime"].endswith("Z") and first["time"] >= 0

            async with await session.open() as page:
                await page.har_start(content=True)
                await page.goto(origin.url("/spa"))
                await page.wait_for(READY)
                live = tmp_path / "live.har"
                await page.har_save(live)
            entries = json.loads(live.read_text(encoding="utf-8"))["log"]["entries"]
            items = next(e for e in entries if "/api/items" in e["request"]["url"])
            assert "Apple" in items["response"]["content"]["text"]
            meta = next(e for e in entries if e["request"]["url"].endswith("/api/meta"))
            assert meta["request"]["postData"]["text"] == "{}"

    run(scenario)


def test_blocking_pages_route_wait_and_record(tmp_path):
    with Served() as origin:
        with Session() as session:
            with session.open() as page:
                page.route("*/api/items*", lambda route: route.fulfill(json={"items": []}))
                with page.expect_response("*/api/meta") as meta:
                    page.goto(origin.url("/spa"))
                assert meta.value["json"] == {"currency": "EUR"}
                page.wait_for(READY)
                assert page.count(".item") == 0
                page.har_start()
                page.goto(origin.url("/"))
                page.har_save(tmp_path / "blocking.har")
    assert (tmp_path / "blocking.har").exists()


def test_a_dropped_or_refused_answer_leaves_the_page_working():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/")) as page:

                async def slow(route):
                    await asyncio.sleep(1)  # The page moves on meanwhile: Chrome drops it.
                    route.continue_()

                await page.route("*/api/items*", slow)
                await page.evaluate("fetch('/api/items?page=1').catch(() => 0), 1")
                await asyncio.sleep(0.2)
                await page.goto(origin.url("/"))
                await asyncio.sleep(1.2)
                assert await page.evaluate("1 + 1") == 2, "no error left over from that request"

                await page.unroute("*/api/items*")
                await page.route(
                    "*/api/items*", lambda route: route.fulfill(headers={"Bad Name": "x"})
                )
                fetched = "fetch('/api/items?page=1').then(() => 'answered', () => 'failed')"
                assert await page.evaluate(fetched, timeout=10) == "failed"
                assert await page.evaluate("1 + 1") == 2

    run(scenario)


def test_a_wait_for_a_response_ends_with_its_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            page = await session.open(origin.url("/"))
            waiting = asyncio.ensure_future(page.wait_for_response("*/never*", timeout=30))
            await asyncio.sleep(0.1)
            await page.close()
            with pytest.raises(BrowserClosedError):
                await asyncio.wait_for(waiting, 5)
            with pytest.raises(BrowserClosedError):
                page.expect_response("*")

    run(scenario)


def test_blocking_handlers_may_use_their_page():
    with Served() as origin:
        with Session() as session:
            with session.open() as page:

                def items(route):
                    total = page.evaluate("1 + 1")  # Would wait for itself on the loop thread.
                    route.fulfill(json={"items": [{"name": f"From {total}"}]})

                page.route("*/api/items*", items)
                page.goto(origin.url("/spa"))
                page.wait_for(READY)
                assert page.texts(".item") == ["From 2 EUR"]
                page.unroute("*/api/items*", items)
                page.goto(origin.url("/spa"))
                page.wait_for(READY)
                assert page.texts(".item") == ["Apple EUR", "Pear EUR"]

            async def nested():
                return session.get(origin.url("/"))

            with pytest.raises(RuntimeError, match="own thread"):
                session._call(nested())


class _Wire:
    """Just enough of a CDP connection for a recorder fed by hand."""

    def __init__(self, bodies):
        self.listeners, self.bodies = {}, bodies

    def on(self, method, callback, session=None):
        self.listeners[method] = callback
        return lambda: self.listeners.pop(method, None)

    async def send(self, method, params=None, session=None, **options):
        return self.bodies[params["requestId"]]


def test_har_keeps_bodies_as_sent_and_requests_once(tmp_path):
    from leanpage.network import HarRecorder

    async def scenario():
        sent = '{"n": 1e2,  "same": 1, "same": 2}'
        wire = _Wire({"1": {"body": sent, "base64Encoded": False}})
        har = HarRecorder(wire, "s", content=True)
        request = {"url": "https://a.test/api", "method": "GET", "headers": {}}
        response = {
            "url": request["url"],
            "status": 200,
            "headers": {},
            "mimeType": "application/json",
        }
        wire.listeners["Network.requestWillBeSent"]({"requestId": "1", "request": request})
        wire.listeners["Network.requestWillBeSent"]({"requestId": "1", "request": request})
        wire.listeners["Network.responseReceived"]({"requestId": "1", "response": response})
        wire.listeners["Network.loadingFinished"]({"requestId": "1", "encodedDataLength": 40})
        document = await har.save(tmp_path / "hand.har")
        entries = document["log"]["entries"]
        assert len(entries) == 1, "a request told twice is one entry"
        assert entries[0]["response"]["content"]["text"] == sent, "the body as it came"
        assert entries[0]["response"]["content"]["size"] == len(sent.encode())

    asyncio.run(scenario())


def test_har_of_a_raw_read_has_the_document_answer(tmp_path):
    async def scenario(origin):
        async with AsyncSession() as session:
            raw_file = tmp_path / "raw.har"
            await session.get(origin.url("/styled"), mode="raw", har=raw_file)
            first = json.loads(raw_file.read_text(encoding="utf-8"))["log"]["entries"][0]
            assert first["response"]["status"] == 200
            assert "_error" not in first["response"]
            with pytest.raises(ValueError, match="path"):
                await session.get(origin.url("/"), har=True)

    run(scenario)


def test_a_captured_stream_is_not_waited_for():
    async def scenario(origin):
        async with AsyncSession() as session:
            read = await session.get(
                origin.url("/live"),
                capture=["*/events", "*/api/meta"],
                wait_for="body[data-ready=yes]",
                timeout=8,
            )
            calls = {record["url"].rsplit("/", 1)[-1]: record for record in read.captured}
            assert calls["events"]["skipped"] and calls["meta"]["json"] == {"currency": "EUR"}
            assert read.elapsed < 5, "a stream's body never ends: it is not read"

    run(scenario)
