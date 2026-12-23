"""Live pages: clicks, typing, forms, dialogs and frames, from sessions and from Browser."""

import asyncio

import pytest

import leanpage
from helpers import TEMP, Served, run
from leanpage import AsyncSession, LeanpageError, Session
from leanpage import engine as engine_module
from servers import AuthProxy, Pages


async def exercise(page, files) -> None:
    """Everything a person does on /form, checked from the page's side."""
    assert await page.title() == "Form & Co"
    await page.fill("#bio", "about me")
    assert await page.value("#bio") == "about me"

    await page.type("#name", "Ab1!")
    await page.press("#name", "Enter")
    assert await page.text("#keys") == "Shift,A,b,1,Shift,!,Enter"
    assert await page.text("#out") == "enter:Ab1!"
    await page.type("#name", " ёж")  # No key on a US keyboard: typed as text.
    await page.press(None, "ControlOrMeta+a")  # The focus is still in #name.
    await page.press(None, "Backspace")
    assert await page.value("#name") == ""

    assert await page.select("#one", "b") == ["b"]
    assert await page.select("#one", label="Alpha") == ["a"]
    assert await page.select("#many", ["x", "z"]) == ["x", "z"]
    assert await page.select("#many", index=[1]) == ["y"]
    with pytest.raises(LeanpageError):
        await page.select("#one", "nope")

    await page.check("#agree")
    await page.check("#agree")  # Already checked: nothing changes.
    assert await page.evaluate("document.querySelector('#agree').checked")
    await page.uncheck("#agree")
    await page.check("#hidden")  # Invisible itself; its label takes the click.
    await page.check("#r2")
    assert await page.evaluate("[r1.checked, r2.checked, hidden.checked]") == [False, True, True]

    await page.upload("#file", *files)
    assert await page.text("#out") == "a.txt:3,b.txt:5"

    await page.click("#go")
    assert await page.text("#out") == "clicked 0"
    await page.click("#go", count=2)
    assert await page.text("#out") == "double"
    assert await page.count("#out") == 1
    await page.hover("#hover")
    assert await page.text("#hover") == "hovered"
    await page.click("#far")  # 1500 pixels down: scrolled to first.
    assert await page.text("#far") == "far clicked"
    assert await page.attribute("#same", "name") == "same"
    assert await page.attribute("#same", "nope") is None
    assert await page.texts("select#one option") == ["Alpha", "Beta"]

    await page.click("#ask")
    assert await page.text("#out") == "confirm:true", "dialogs are accepted by default"
    assert page.last_dialog["type"] == "confirm" and page.last_dialog["message"] == "Sure?"
    page.dialogs = "dismiss"
    await page.click("#ask")
    assert await page.text("#out") == "confirm:false"
    page.dialogs = lambda dialog: dialog["message"] == "Sure?"
    await page.click("#ask")
    assert await page.text("#out") == "confirm:true"
    with pytest.raises(ValueError):
        page.dialogs = "maybe"

    # Frames: one from this site, one from another, and one inside each of them.
    same = await page.frame("#same")
    other = await page.frame(url="*inner?other")
    assert same.name == "same" and (await page.frame(name="same")).id == same.id
    assert "/inner?other" in other.url
    for frame, label in ((same, "same"), (other, "other")):
        await frame.fill("#field", label)
        await frame.click("#press")
        assert await frame.text("#said") == f"inner:{label}"
        assert await frame.title() == "Inner"
        # Its own JavaScript world: the frame's document, not its scripts' variables.
        assert await frame.evaluate("typeof window.secret") == "undefined"
        leaf = await frame.frame("#leaf")
        await leaf.click("#deep")
        assert await leaf.text("#deep") == "deep clicked", label
    assert len(await page.frames()) == 4
    with pytest.raises(LeanpageError):
        await page.frame("#go")  # A button, not an iframe.
    with pytest.raises(TimeoutError):
        await page.frame(name="nowhere", timeout=0.5)


@pytest.fixture
def files(tmp_path):
    (tmp_path / "a.txt").write_text("abc")
    (tmp_path / "b.txt").write_text("hello")
    return [tmp_path / "a.txt", tmp_path / "b.txt"]


def test_session_pages_click_type_fill_and_enter_frames(files):
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/form")) as page:
                await exercise(page, files)
            # The page's slot is free again: a request runs at once.
            assert (await session.get(origin.url("/"), timeout=5)).ok

    run(scenario)


def test_a_frame_is_found_by_the_address_it_comes_to():
    # Asked for as it loads: it has no address yet, and then one of another site, which
    # Chromium runs in a process of its own and the page itself hears nothing of.
    pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')
    from leanpage import AsyncBrowser

    async def scenario() -> None:
        asked = asyncio.Event()

        async def inner(writer) -> None:
            await asked.wait()
            body = b"<p id=in>inside</p>"
            head = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
            writer.write(f"{head}{len(body)}\r\n\r\n".encode() + body)

        async with Pages({"/inner": inner}) as site, AsyncBrowser(temp_dir=TEMP) as browser:
            other = site.url("/inner").replace("127.0.0.1", "localhost")
            site.pages["/"] = (200, {}, f"<h1>Page</h1><iframe name=slow src='{other}'></iframe>")
            async with await browser.open(site.url("/"), wait_until="domcontentloaded") as page:
                assert (await page.frame(name="slow")).url != other, "still on its way"
                asked.set()
                frame = await page.frame(url="*/inner", timeout=10)
                assert frame.url == other and frame.name == "slow"
                assert await frame.text("#in") == "inside"

    asyncio.run(scenario())


def test_browser_pages_reach_frames_in_other_processes(files):
    pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')
    from leanpage import AsyncBrowser

    async def scenario(origin):
        # Without the session engine's settings, Chromium runs other sites' frames in
        # processes of their own: input then needs their position on the page.
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.open(origin.url("/form")) as page:
                await exercise(page, files)

    run(scenario)


def test_session_pages_show_what_a_site_that_asks_for_a_login_sent():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/login")) as page:
                shown = await page.snapshot()
                assert shown.status_code == 401 and "Sign in first" in shown.text
                assert origin.paths().count("/login") == 2, "asked again, as Chrome does"
                await page.goto(origin.url("/"))
                await page.goto(origin.url("/login"))  # Chrome would give up on it again.
                shown = await page.snapshot()
                assert shown.status_code == 401 and "Sign in first" in shown.text
                assert origin.paths().count("/login") == 3, "now shown the first time"

    run(scenario)


@pytest.mark.parametrize("relay", [False, True])
def test_a_proxy_login_is_given_and_a_sites_is_not(relay):
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw"}).start()
        try:  # The proxy's request for a login gets its credentials, the site's does not.
            async with AsyncSession(proxy=proxy.url("anna")) as session:
                async with await session.open(origin.url("/login")) as page:
                    shown = await page.snapshot()
                    assert shown.status_code == 401 and "Sign in first" in shown.text
            assert proxy.served
            # Chromium answers the proxy when it asks; the relay logs in before it can.
            assert bool(proxy.challenges) is not relay
        finally:
            await proxy.close()

    saved = engine_module.options()
    leanpage.configure(proxy_relay=relay)
    try:
        run(scenario)
    finally:
        engine_module._options = saved


def test_browser_pages_show_what_a_site_that_asks_for_a_login_sent():
    pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')
    from leanpage import AsyncBrowser

    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.open(origin.url("/login")) as page:
                shown = await page.snapshot()
                assert shown.status_code == 401 and "Sign in first" in shown.text

    run(scenario)


def test_blocking_session_pages(files):
    with Served() as origin:
        with Session() as session:
            with session.open(origin.url("/form")) as page:
                page.fill("#name", "blocking")
                page.click("#go")
                assert page.text("#out") == "clicked 0"
                frame = page.frame("#same")
                frame.fill("#field", "x")
                frame.click("#press")
                assert frame.text("#said") == "inner:x"
                assert [f.name for f in page.frames()][:1] == ["same"]
            page = session.open()  # A blank page, loaded later.
            page.goto(origin.url("/form"))
            assert page.title() == "Form & Co"
        assert page._page._closed, "closing the session closes its pages"


def test_session_pages_carry_the_session_identity():
    async def scenario(origin):
        headers = {"X-Team": "blue", "User-Agent": "Agent/1.0"}
        async with AsyncSession(headers=headers, cookies={"seen": "yes"}) as session:
            async with await session.open(origin.url("/headers")) as page:
                echo = await page.evaluate("JSON.parse(document.body.innerText)")
                assert echo["headers"]["x-team"] == "blue"
                assert echo["headers"]["user-agent"] == "Agent/1.0"
                assert echo["headers"]["cookie"] == "seen=yes"
                assert await page.evaluate("[screen.width, screen.height]") == [1920, 1080]

    run(scenario)


def test_windows_downloads_and_history_of_a_live_page(tmp_path):
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/opener")) as page:
                async with page.expect_popup() as opened:
                    await page.click("#tab")
                article = await opened.value
                await article.wait_for("h1")
                assert "/article" in article.url and await article.title()
                async with page.expect_popup() as opened:
                    await page.click("#window")
                listing = await opened.value
                await listing.wait_for(".item")

                async with page.expect_download(tmp_path) as download:
                    await page.click("#file")
                saved = await download.value
                assert saved.filename == "report.csv" and saved.path == tmp_path / "report.csv"
                assert saved.path.read_text() == "name,count\napple,2\npear,3\n"
                assert saved.size == saved.path.stat().st_size

                await page.goto(origin.url("/article"))
                assert await page.go_back() is page and page.url.endswith("/opener")
                assert await page.go_forward() is page and page.url.endswith("/article")
                assert await page.go_forward() is None, "nothing further"
                origin.hits.clear()
                await page.reload()
                assert origin.paths().count("/article") == 1
            assert article._closed and listing._closed, "closed with the page that opened them"

            target = tmp_path / "data.bin"
            answer = await session.download(origin.url("/bytes/3000000"), target)
            assert answer.status_code == 200 and answer.content == b""
            assert target.read_bytes() == (bytes(range(256)) * 11719)[:3000000]
            missing = await session.download(origin.url("/status/404"), tmp_path / "gone.bin")
            assert missing.status_code == 404 and not (tmp_path / "gone.bin").exists()
            assert not list(tmp_path.glob(".*.part")), "no part left behind"

    run(scenario)


def test_blocking_pages_take_windows_and_history():
    with Served() as origin:
        with Session() as session:
            with session.open(origin.url("/opener")) as page:
                with page.expect_popup() as opened:
                    page.click("#tab")
                article = opened.value
                article.wait_for("h1")
                assert "/article" in article.url
                page.goto(origin.url("/article"))
                assert page.go_back() is page and page.url.endswith("/opener")
                assert page.reload() is page


def test_visible_html_leaves_out_what_a_visitor_does_not_see():
    with Served() as origin, Session() as session:
        with session.open(origin.url("/hidden")) as page:
            html = page.visible_html()
    assert "Shown paragraph for every visitor." in html and "<title>Hidden</title>" in html
    for hidden in ("Gone by", "Hidden from readers", "Transparent", "Not displayed", "<script"):
        assert hidden not in html


def test_a_late_document_of_an_earlier_navigation_does_not_end_goto(monkeypatch):
    """The error page of a navigation that failed can commit after the next goto() began,
    as it does after a file the file filter refused: goto() waits for its own document."""

    def deliver(page, method: str, params: dict) -> None:
        for callback in tuple(page._cdp._listeners.get((page.session_id, method), ())):
            result = callback(params)
            if hasattr(result, "__await__"):
                asyncio.ensure_future(result)

    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/")) as page:
                send = page.send

                async def late(method, params=None, **options):
                    reply = await send(method, params, **options)
                    if method == "Page.navigate":
                        top, url = page._frame_id, "chrome-error://chromewebdata/"
                        stale = {"id": top, "loaderId": "EARLIER", "url": url}
                        deliver(page, "Page.frameNavigated", {"frame": stale, "type": "Navigation"})
                        loaded = {"frameId": top, "loaderId": "EARLIER", "name": "DOMContentLoaded"}
                        deliver(page, "Page.lifecycleEvent", loaded)
                    return reply

                monkeypatch.setattr(page, "send", late)
                # Its answer comes at once; a blocking script holds DOMContentLoaded back.
                await page.goto(origin.url("/early"))
                assert await page.text("#tail") == "tail"
                assert page.url.endswith("/early")

    run(scenario)
