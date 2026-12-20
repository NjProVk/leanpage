"""Capturing a page's API calls, auto mode, many pages at once, state, evidence, dev cache."""

import asyncio
import json
import time

import pytest

from helpers import Served, run
from leanpage import AsyncSession, RequestTimeout, Session
from leanpage.auto import needs_rendering, runs_scripts


def test_capture_records_the_pages_own_api_calls():
    async def scenario(origin):
        async with AsyncSession() as session:
            # The tracking call goes out unawaited as the items appear: its answer is there
            # once the network is quiet, not yet the moment .item is.
            page = await session.get(
                origin.url("/spa"), wait_for=".item", wait_until="networkidle", capture="*/api/*"
            )
            only = await session.get(origin.url("/spa"), wait_for=".item", capture=["*/items*"])
            plain = await session.get(origin.url("/spa"), wait_for=".item")
        calls = {record["url"].rsplit("/", 1)[-1]: record for record in page.captured}
        assert set(calls) == {"items?page=1", "meta", "track"}
        items = calls["items?page=1"]
        assert items["method"] == "GET" and items["status"] == 200
        assert items["json"]["items"][1]["name"] == "Pear"
        assert items["headers"]["content-type"] == "application/json"
        assert calls["meta"]["method"] == "POST" and calls["meta"]["request_body"] == "{}"
        assert calls["meta"]["json"] == {"currency": "EUR"}
        assert calls["track"]["status"] == 204 and "json" not in calls["track"]
        assert [record["url"].rsplit("/", 1)[-1] for record in only.captured] == ["items?page=1"]
        assert plain.captured == []

    run(scenario)


def test_capture_needs_a_rendered_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            with pytest.raises(ValueError, match="capture needs a rendered page"):
                await session.get(origin.url("/spa"), mode="raw", capture="*")

    run(scenario)


def test_rendering_is_needed_for_app_shells_and_checks_only():
    shell = '<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
    article = "<html><body><p>" + "Plain words. " * 30 + "</p></body></html>"
    tiny = '<html><body><p>Hi</p><script type="application/ld+json">{}</script></body></html>'
    challenge = "<html><title>Just a moment...</title><body>cf-chl</body></html>"
    assert needs_rendering(200, "text/html", shell)
    assert not needs_rendering(200, "text/html", article)
    assert not needs_rendering(200, "text/html", tiny), "JSON-LD is data, not a script"
    assert needs_rendering(503, "text/html", challenge)
    assert not needs_rendering(200, "application/json", shell)
    assert needs_rendering(200, "text/html", "<noscript>Please enable JavaScript</noscript>")
    assert runs_scripts("<script>x()</script>") and not runs_scripts('<script type="text/x">')


def _plain_mode() -> str:
    from leanpage.session import _has_curl

    return "http" if _has_curl() else "raw"


# How auto mode reads a page it does not render: without a tab where curl_cffi is there.
PLAIN = _plain_mode()


def test_auto_mode_reads_through_http_first_without_a_tab():
    async def scenario(origin):
        async with AsyncSession(mode="auto", auto_first="raw") as session:
            assert (await session.get(origin.url("/static-list"))).mode == "raw"
        if PLAIN != "http":
            return
        async with AsyncSession(mode="auto") as session:
            plain = await session.get(origin.url("/static-list"))
            assert plain.mode == "http" and session._attach().tabs == 0, "no tab was opened"
            origin.hits.clear()
            page = await session.get(origin.url("/shell"))
            assert page.mode == "fast" and "<h1>Rendered</h1>" in page.text
            assert origin.paths().count("/shell") == 1, "rendered from what http mode read"
        with pytest.raises(ValueError, match="auto_first"):
            AsyncSession(auto_first="curl")

    run(scenario)


def test_auto_mode_renders_only_what_needs_it():
    async def scenario(origin):
        async with AsyncSession(mode="auto") as session:
            static = await session.get(origin.url("/static-list"))
            shell = await session.get(origin.url("/shell"))
            again = await session.get(origin.url("/shell"))
            article = await session.get(origin.url("/article"))
            data = await session.get(origin.url("/data.json"))
            waited = await session.get(origin.url("/static-list"), wait_for=".item")
            posted = await session.post(origin.url("/headers"), data={"a": "1"})
        assert static.mode == PLAIN and static.text.count('class="item"') == 2
        assert shell.mode == "fast" and "Rendered" in shell.text
        assert again.mode == "fast", "a section that needed rendering goes straight there"
        # Asked once each time: the first raw read is rendered without asking again, and the
        # second time the shell went straight to rendering.
        assert origin.paths().count("/shell") == 2
        assert article.mode == PLAIN and data.mode == PLAIN
        assert waited.mode == "fast", "wait_for needs a rendered page"
        assert posted.mode == "fast" and origin.paths().count("/headers") == 1, "sent once"

    run(scenario)


def test_stream_yields_as_loads_finish_and_map_keeps_order():
    async def scenario(origin):
        slow = origin.url("/delay/600/article")
        fast = origin.url("/static-list")
        async with AsyncSession(mode="raw") as session:
            seen = [url async for url, _ in session.stream([slow, fast], concurrency=2)]
            assert seen == [fast, slow], "the quick one comes first"
            results = await session.map(
                [fast, "not-a-url", origin.url("/status/404"), origin.url("/hang")],
                timeout=1.5,
            )
            assert results[0].status == 200 and results[2].status == 404
            assert isinstance(results[1], ValueError) and isinstance(results[3], RequestTimeout)
            with pytest.raises(ValueError):
                await session.map(["not-a-url", fast], return_exceptions=False)

            # Concurrency bounds the loads in flight: four slow loads, two at a time, from
            # an iterator (any iterable works, read as workers free up).
            started = time.perf_counter()
            urls = (origin.url(f"/delay/400/static-list?{index}") for index in range(4))
            done = await session.map(urls, concurrency=2)
            elapsed = time.perf_counter() - started
            assert len(done) == 4 and 0.75 < elapsed < 3.0, elapsed

    run(scenario)


def test_blocking_stream_and_map():
    with Served() as origin:
        with Session(mode="raw") as session:
            pages = [origin.url("/static-list"), origin.url("/article")]
            titles = sorted(response.title for _url, response in session.stream(pages))
            assert titles == ["Pears & apples", "Shop"]
            assert [response.title for response in session.map(pages)] == ["Shop", "Pears & apples"]
            many = [origin.url("/delay/300/static-list")] * 6
            for _url, response in session.stream(many, concurrency=2):
                assert response.status == 200
                break  # The rest is cancelled; closing the session must not wait for it.


def test_auto_mode_renders_what_it_read_without_asking_again():
    # The raw answer was not the page a browser shows; rendering it used to download the
    # document a second time, paid for twice through a proxy and seen twice by the site.
    async def scenario(origin):
        async with AsyncSession(mode="auto") as session:
            origin.hits.clear()
            page = await session.get(origin.url("/shell"))
            assert page.mode == "fast" and "<h1>Rendered</h1>" in page.text
            assert page.status_code == 200 and page.title == "App"
            assert origin.paths().count("/shell") == 1, origin.paths()
            assert "/app-bundle.js" in origin.paths(), "the page's own files still load"

    run(scenario)


def test_response_headers_are_found_in_any_case():
    from leanpage import Response

    response = Response(
        "https://example.com/", 200, {"content-type": "text/html", "x-id": "7"}, "", 0.0
    )
    headers = response.headers
    assert headers["Content-Type"] == headers["content-type"] == "text/html"
    assert "X-ID" in headers and headers.get("X-Id") == "7" and headers.get("Nope") is None
    assert list(headers) == ["content-type", "x-id"], "names stay as they came: lower-case"
    assert json.loads(json.dumps(headers)) == {"content-type": "text/html", "x-id": "7"}
    headers["Set-Me"] = "1"
    assert headers["set-me"] == "1"


def test_a_slow_reader_holds_the_loads_back():
    pulled = 0

    def addresses(origin):
        nonlocal pulled
        for index in range(40):
            pulled += 1
            yield origin.url(f"/static-list?{index}")

    async def scenario(origin):
        async with AsyncSession(mode="raw") as session:
            stream = session.stream(addresses(origin), concurrency=2)
            await stream.__anext__()
            await asyncio.sleep(1.5)  # A reader that takes its time.
            assert pulled <= 8, f"{pulled} loads ran ahead of the reader"
            await stream.aclose()

    run(scenario)
    pulled = 0
    with Served() as origin:
        with Session(mode="raw") as session:
            for _url, _response in session.stream(addresses(origin), concurrency=2):
                time.sleep(1.5)
                break
    assert pulled <= 10, f"{pulled} loads ran ahead of the blocking reader"


def test_state_keeps_cookies_between_sessions(tmp_path):
    state = tmp_path / "state.json"

    async def scenario(origin):
        async with AsyncSession(state=state):
            pass  # Nothing loaded: an existing file must not be replaced by an empty one.
        assert not state.exists()
        async with AsyncSession(state=state) as session:
            await session.get(origin.url("/cookie"))
        saved = json.loads(state.read_text())
        assert [cookie["name"] for cookie in saved["cookies"]] == ["sid"]
        async with AsyncSession(state=state) as session:
            echo = (await session.get(origin.url("/headers"))).json()
            assert echo["headers"]["cookie"].startswith("sid=")
            other = tmp_path / "copy.json"
            await session.save_state(other)
            assert json.loads(other.read_text())["cookies"][0]["name"] == "sid"

    run(scenario)


def test_debug_dir_keeps_evidence_of_what_went_wrong(tmp_path):
    async def scenario(origin):
        async with AsyncSession(debug_dir=tmp_path) as session:
            await session.get(origin.url("/static-list"))
            await session.get(origin.url("/status/404"))
            with pytest.raises(RequestTimeout):
                await session.get(origin.url("/hang"), timeout=1.5)
        kept = sorted(tmp_path.iterdir())
        assert len(kept) == 2, "a page that worked leaves nothing"
        by_reason = {folder.name.split("-")[-2]: folder for folder in kept}
        page = by_reason["404"]
        assert {"info.json", "page.html", "page.png"} <= {p.name for p in page.iterdir()}
        assert json.loads((page / "info.json").read_text())["status"] == 404
        timeout = by_reason["RequestTimeout"]
        info = json.loads((timeout / "info.json").read_text())
        assert info["error"]["type"] == "RequestTimeout" and info["url"].endswith("/hang")

    run(scenario)


def test_dev_cache_asks_the_site_once(tmp_path):
    async def scenario(origin):
        async with AsyncSession(dev_cache=tmp_path) as session:
            first = await session.get(origin.url("/spa"), wait_for=".item", capture="*/api/*")
            second = await session.get(origin.url("/spa"), wait_for=".item", capture="*/api/*")
            other = await session.get(origin.url("/spa"), wait_for=".item")  # Other options.
        assert origin.paths().count("/spa") == 2
        assert second.text == first.text and second.status == 200
        assert second.captured == first.captured and other.captured == []
        async with AsyncSession(dev_cache=tmp_path, dev_cache_ttl=0.01) as session:
            await asyncio.sleep(0.05)
            await session.get(origin.url("/spa"), wait_for=".item", capture="*/api/*")
        assert origin.paths().count("/spa") == 3, "an expired answer is asked for again"

    run(scenario)


def test_extract_finds_the_same_data_rendered_or_raw():
    pytest.importorskip("selectolax", reason='raw extraction needs "leanpage[parse]"')
    spec = {
        "heading": "h1",
        "items": [".item"],
        "products": [{"_": "li.item", "name": ""}],
        "language": "@lang",
    }

    async def scenario(origin):
        async with AsyncSession() as session:
            rendered = await session.get(origin.url("/static-list"), extract=spec)
            raw = await session.get(origin.url("/static-list"), mode="raw", extract=spec)
            auto = await session.get(origin.url("/static-list"), mode="auto", extract=spec)
            built = await session.get(origin.url("/spa"), wait_for=".item", extract=spec)
            with pytest.raises(ValueError, match=r"spec\['x'\]"):
                await session.get(origin.url("/"), extract={"x": 5})
            with pytest.raises(ValueError, match="status mode downloads none"):
                await session.get(origin.url("/"), mode="status", extract=spec)
        assert rendered.data == raw.data == auto.data
        assert auto.mode == PLAIN, "a spec does not force rendering when selectolax is there"
        assert rendered.data["items"] == ["Apple EUR", "Pear EUR"]
        assert rendered.data["products"] == [{"name": "Apple EUR"}, {"name": "Pear EUR"}]
        assert built.data["items"] == ["Apple EUR", "Pear EUR"], "content a script added"

    run(scenario)


def test_sessions_work_without_with():
    with Served() as origin:
        session = Session()
        session.start()
        assert not session.closed
        page = session.open(origin.url("/form"))
        page.fill("#name", "by hand")
        assert page.value("#name") == "by hand"
        page.close()
        assert session.get(origin.url("/static-list")).ok
        session.close()
        session.close()  # Closing twice is harmless.
        assert session.closed
        with pytest.raises(Exception, match="closed"):
            session.get(origin.url("/static-list"))

    async def scenario(origin):
        session = AsyncSession()
        await session.start()
        assert (await session.get(origin.url("/static-list"))).ok
        await session.close()
        assert session.closed

    run(scenario)


def test_typed_options_name_every_option_the_session_takes():
    import inspect

    from leanpage import ManyOptions, SessionOptions

    taken = set(inspect.signature(AsyncSession.__init__).parameters) - {"self"}
    assert taken == set(SessionOptions.__annotations__), "Session(...) completes all of them"
    assert {"concurrency", "method", "return_exceptions"} <= set(ManyOptions.__annotations__)


def test_responses_say_where_their_time_went_and_stats_count_reused_tabs():
    import leanpage

    async def scenario(origin):
        async with AsyncSession() as session:
            first = await session.get(origin.url("/"))
            second = await session.get(origin.url("/static-list"))
            browser = leanpage.stats()[0]
        for response in (first, second):
            phases = response.timings
            names = ("place", "queued", "context", "tab", "navigate", "wait", "read")
            assert set(names) <= phases.keys()
            assert all(phases[name] >= 0 for name in names)
            spent = sum(phases[name] for name in ("tab", "navigate", "wait", "read"))
            assert spent <= response.elapsed + 0.05
            assert phases["place"] == 0, "nothing set to auto"
        assert first.timings["reused_tab"] is False and second.timings["reused_tab"] is True
        assert first.timings["context"] > second.timings["context"], "the second had it"
        assert browser["tabs_created"] >= 1 and browser["tabs_reused"] >= 1

    run(scenario)
