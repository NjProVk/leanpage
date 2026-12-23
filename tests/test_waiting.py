"""Reading a page early (stop_when) and once its DOM has settled (wait_until="settled")."""

import asyncio
import time

import pytest

from helpers import run
from leanpage import AsyncSession
from leanpage.tab import Tab
from servers import Pages


def test_stop_when_reads_the_page_as_soon_as_the_selector_matches():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.start()  # Chrome's start is not what is timed here.
            started = time.perf_counter()
            early = await session.get(origin.url("/early"), stop_when=".hit")
            took = time.perf_counter() - started
            assert early.complete and early.status_code == 200
            assert "found" in early.text and "tail" not in early.text
            assert took < 1.3  # The blocking script takes 1.5 s; it was not waited for.
            usual = await session.get(origin.url("/early?again"), stop_when=".missing")
            assert usual.complete and "tail" in usual.text  # No match: read as usual.
            again = await session.get(origin.url("/early?third"), stop_when=".hit")
            assert "found" in again.text  # The stopped tab serves the next request.

    run(scenario)


def test_stop_when_needs_a_rendered_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            for mode in ("raw", "status", "http"):
                with pytest.raises(ValueError, match="stop_when needs a rendered page"):
                    await session.get(origin.url("/early"), mode=mode, stop_when=".hit")

    run(scenario)


def items(response) -> int:
    return response.text.split('<ul id="list">')[1].split("</ul>")[0].count("<li>")


def test_settled_waits_until_the_dom_stops_changing():
    async def scenario(origin):
        async with AsyncSession() as session:
            parsed = await session.get(origin.url("/settling"))
            settled = await session.get(origin.url("/settling?again"), wait_until="settled")
        assert items(parsed) < 4
        assert settled.complete and items(settled) == 4

    run(scenario)


def test_a_live_page_can_wait_for_a_settled_dom_too():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open() as page:
                await page.goto(origin.url("/settling"), wait_until="settled")
                assert await page.evaluate("document.querySelectorAll('li').length") == 4
                with pytest.raises(ValueError, match="settled"):
                    await page.goto(origin.url("/settling"), wait_until="later")

    run(scenario)


def test_waiting_for_a_selector_watches_instead_of_asking_again(monkeypatch):
    # Asked every 25 or 50 ms, a 400 ms wait cost a dozen protocol round trips and found
    # the element up to 50 ms late; the page itself now says when it is there.
    asked = []
    original = Tab._send

    async def send(self, method, params=None, timeout=None):
        if method == "Runtime.evaluate" and "#late" in (params or {}).get("expression", ""):
            asked.append(time.perf_counter())
        return await original(self, method, params, timeout)

    monkeypatch.setattr(Tab, "_send", send)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/"))
            waited = await session.get(origin.url("/late"), wait_for="#late")
            assert 'id="late"' in waited.text
            early = await session.get(origin.url("/late"), stop_when="#late")
            assert 'id="late"' in early.text
            with pytest.raises(ValueError, match="Invalid CSS selector"):
                await session.get(origin.url("/"), wait_for="p[[")
        assert len(asked) <= 4, f"{len(asked)} evaluations for two waits"

    run(scenario)


def test_a_live_page_waits_for_an_element_by_watching(monkeypatch):
    from leanpage.page import AsyncPage

    asked = []
    original = AsyncPage.send

    async def send(self, method, params=None, **options):
        if method == "Runtime.evaluate" and "#late" in (params or {}).get("expression", ""):
            asked.append(method)
        return await original(self, method, params, **options)

    monkeypatch.setattr(AsyncPage, "send", send)

    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/")) as page:
                await page.goto(origin.url("/late"))
                started = time.perf_counter()
                await page.wait_for("#late", visible=True)
                assert time.perf_counter() - started < 1.5
                assert len(asked) <= 2, f"{len(asked)} evaluations for one wait"
                with pytest.raises(Exception, match="SyntaxError|valid selector"):
                    await page.wait_for("p[[", timeout=2)

    run(scenario)


def goes_on_to(path: str) -> tuple:
    """A page whose script goes on to another one, as a check for robots does."""
    script = f"setTimeout(() => location.replace('{path}'), 50)"
    return 200, {}, f"<title>first</title><p>wait</p><script>{script}</script>"


def test_any_selector_is_waited_for_as_it_is_written():
    async def scenario() -> None:
        page = "<p id=SELECTOR>one</p><p class=MOMENT>two</p><p title='MARKS SHADOW'>three</p>"
        async with Pages({"/": (200, {}, page)}) as site, AsyncSession(timeout=10) as session:
            for selector in ("#SELECTOR", ".MOMENT", "[title='MARKS SHADOW']"):
                read = await session.get(site.url("/"), wait_for=selector)
                assert "three" in read.text

    asyncio.run(scenario())


def test_a_refusal_the_page_goes_on_to_ends_the_wait_at_once():
    # Cut at its response, it leaves the first page in the tab, where nothing would match.
    later = [
        (200, {}, "<title>room</title><script>setTimeout(() => location.reload(), 50)</script>"),
        (503, {"X-Visit": "2"}, "busy"),
        (200, {"X-Visit": "3"}, "<ul id=list><li>one</li></ul>"),
    ]
    pages = {
        "/first": goes_on_to("/sorry"),
        "/sorry": (429, {"Retry-After": "7"}, "<title>sorry</title>unusual traffic"),
        "/room": later,
    }

    async def scenario() -> None:
        async with Pages(pages) as site, AsyncSession(expect_status=200, timeout=20) as session:
            await session.start()
            for options in ({"wait_for": "#list"}, {"wait_for": "#list", "stop_when": "#none"}):
                started = time.perf_counter()
                page = await session.get(site.url("/first"), **options)
                assert time.perf_counter() - started < 5, "not the whole timeout"
                assert page.status_code == 429 and page.headers["retry-after"] == "7"
                assert "unusual traffic" in page.text and page.url == site.url("/sorry")
            page = await session.get(site.url("/room"), wait_for="#list")
            assert (page.status_code, page.headers["x-visit"], page.text) == (503, "2", "busy")

    asyncio.run(scenario())


def test_a_page_that_replaces_the_first_is_waited_for_as_the_first_is():
    # Its container comes at once, what is in it half a second later.
    async def slow(writer) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n"
            b"<!doctype html><title>list</title><ul id=list>"
        )
        await writer.drain()
        await asyncio.sleep(0.5)
        writer.write(b"<li>one</li><li>two</li></ul><p id=end>end</p>")
        writer.close()

    async def scenario() -> None:
        async with Pages({"/first": goes_on_to("/list"), "/list": slow}) as site:
            async with AsyncSession() as session:
                for path in ("/list", "/first"):
                    page = await session.get(site.url(path), wait_for="#list")
                    assert page.complete and page.title == "list"
                    assert page.text.count("<li>") == 2 and 'id="end"' in page.text, path
                soon = await session.get(site.url("/first"), wait_for="#list", wait_until="commit")
                assert 'id="end"' not in soon.text, "with commit, as soon as it is there"

    asyncio.run(scenario())


def test_an_answer_that_shows_no_page_does_not_speak_for_the_one_shown():
    # The page's script starts a download, or asks for an address with nothing to show.
    pages = {
        "/nothing": (204, {"X-Page": "nothing"}, ""),
        "/file": (200, {"X-Page": "file", "Content-Disposition": "attachment"}, "PK"),
        "/moved": (302, {"Location": "/file"}, ""),
        "/last": (200, {"X-Page": "last"}, "<title>last</title>"),
    }
    first = "<title>first</title><p id=p>text</p><script>location.href = '{}'</script>"
    for path in tuple(pages):
        pages[f"/to{path}"] = (200, {"X-Page": "first"}, first.format(path))
    wait = "new Promise(done => setTimeout(done, 400))"

    async def scenario() -> None:
        async with Pages(pages) as site, AsyncSession() as session:
            for path in ("/nothing", "/file", "/moved"):
                page = await session.get(site.url(f"/to{path}"), wait_for="#p", evaluate=wait)
                assert (page.status_code, page.headers["x-page"]) == (200, "first"), path
                assert page.url == site.url(f"/to{path}") and not page.history
                assert page.title == "first"
            page = await session.get(site.url("/to/last"), wait_until="settled")
            assert (page.headers["x-page"], page.title) == ("last", "last"), "shown: it speaks"

    asyncio.run(scenario())


def test_a_page_that_stops_itself_as_it_is_parsed_is_not_waited_for_in_vain():
    # Chromium parses such a page no further and never says DOMContentLoaded of it.
    page = "<title>first</title><p id=p>text</p><script>{}</script><p id=after>after</p>"
    ways = {
        "/nothing": "location.href = '/empty'",
        "/app": "location.href = 'tg://resolve?domain=x'",
        "/stop": "window.stop()",
    }
    pages = {path: (200, {}, page.format(script)) for path, script in ways.items()}
    pages["/empty"] = (204, {}, "")

    async def scenario() -> None:
        async with Pages(pages) as site, AsyncSession(timeout=20) as session:
            await session.start()
            for path in ways:
                for options in ({}, {"wait_for": "#p"}, {"wait_until": "load"}):
                    started = time.perf_counter()
                    page = await session.get(site.url(path), **options)
                    assert time.perf_counter() - started < 5, (path, options)
                    assert page.complete and "text" in page.text and page.status_code == 200

    asyncio.run(scenario())


def test_a_page_the_network_breaks_off_is_read_as_far_as_it_came():
    # Chromium shows what came of it, and never says DOMContentLoaded.
    half = b"<title>half</title><p id=p>text</p><script>window.ran = true</script><p>and"
    length = b"Content-Length: 5000\r\n\r\n" + half
    chunked = b"Transfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n" % (len(half), half)

    def broken_off(rest: bytes):
        async def answer(writer) -> None:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n" + rest)
            await writer.drain()
            await asyncio.sleep(0.2)  # At once, and Chromium may show nothing of it.
            writer.close()

        return answer

    async def scenario() -> None:
        pages = {"/length": broken_off(length), "/chunked": broken_off(chunked)}
        async with Pages(pages) as site, AsyncSession(timeout=20) as session:
            await session.start()
            for path in pages:
                for options, most in (
                    ({}, 2),
                    ({"wait_for": "#p"}, 2),
                    ({"wait_for": "#q"}, 6),
                    ({"wait_for": "#q", "wait_until": "commit"}, 6),
                    ({"wait_until": "networkidle"}, 4),
                ):
                    started = time.perf_counter()
                    page = await session.get(site.url(path), **options)
                    assert time.perf_counter() - started < most, (path, options)
                    assert page.status_code == 200 and "text" in page.text
                    assert not page.complete, "it is not all of the page"

    asyncio.run(scenario())


def test_a_loaded_page_that_writes_itself_anew_is_not_one_the_network_broke_off():
    # document.write() after the page has loaded, without document.close(): such a document
    # says "loading" for ever, as one does whose connection broke off.
    later = "setTimeout(() => { document.querySelector('#app').innerHTML = '<b id=late>' }, 3000)"
    script = f"onload = () => document.write('<p id=app>app</p><script>{later}<\\/script>')"
    script = script.replace("'#app'", "`#app`").replace("'<b id=late>'", "`<b id=late>`")

    async def scenario() -> None:
        async with Pages({"/": (200, {}, f"<title>x</title><script>{script}</script>")}) as site:
            async with AsyncSession(timeout=15) as session:
                page = await session.get(site.url("/"), wait_for="#late")
        assert page.complete and 'id="late"' in page.text, page.text

    asyncio.run(scenario())


@pytest.mark.parametrize("answers_after", [0, 1.6])
def test_an_app_link_s_way_back_to_the_web_is_still_followed(answers_after):
    # The page tries an app, and a moment later goes on to its web page, slow to come or not.
    script = "setTimeout(() => { location.href = '/web' }, 300); location.href = 'tg://open?x=1'"

    async def web(writer) -> None:
        await asyncio.sleep(answers_after)
        body = "<title>web</title>"
        head = f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {len(body)}"
        writer.write(f"{head}\r\n\r\n{body}".encode())

    pages = {"/": (200, {}, f"<title>opening</title><script>{script}</script><p>rest"), "/web": web}

    async def scenario() -> None:
        async with Pages(pages) as site, AsyncSession(timeout=10) as session:
            page = await session.get(site.url("/"))
        assert page.title == "web", (page.title, page.complete)

    asyncio.run(scenario())


def test_the_page_before_goes_nowhere_while_the_next_is_asked_for():
    # As its request is cut off it goes to /error. Taken for the next request's navigation,
    # that one had the POST's body and headers, and the POST went out as a GET.
    async def never(writer) -> None:
        await asyncio.sleep(60)

    leaves = "fetch('/never').catch(() => { location.href = '/error' })"
    pages = {
        "/one": (200, {}, f"<title>one</title><p id=p>x</p><script>{leaves}</script>"),
        "/never": never,
        "/error": (500, {}, "<title>error</title>"),
        "/save": (200, {}, "<title>saved</title>"),
    }

    async def scenario() -> None:
        async with Pages(pages) as site, AsyncSession(headers={"X-Api": "1"}) as session:
            for _ in range(15):
                await session.get(site.url("/one"), wait_for="#p")
                page = await session.post(site.url("/save"), json={"n": 1})
                assert (page.status_code, page.title) == (200, "saved")
            seen = [(method, target) for method, target, _, _ in site.seen]
            assert seen.count(("POST", "/save")) == 15 and ("GET", "/save") not in seen
            assert not [target for _, target in seen if target == "/error"]
            sent = [headers for _, target, headers, _ in site.seen if target == "/save"]
            assert all(headers.get("x-api") == "1" for headers in sent)

    asyncio.run(scenario())
