"""A page's requests changed on their way, its responses waited for, its traffic as HAR."""

import json

import pytest

from helpers import Served, run
from leanpage import AsyncSession, Session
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
