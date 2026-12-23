"""The four modes: fast and full pages, raw bytes, and the status code alone."""

import asyncio
import json
import re
import time
from dataclasses import replace

import pytest

import leanpage
import leanpage.cdp as cdp_module
from helpers import Served, run, settle
from leanpage import TRACKERS, AsyncSession, RequestTimeout, Session
from leanpage.errors import ProtocolError
from leanpage.response import decode
from leanpage.tab import Tab, _url_matcher
from servers import PIXEL, AuthProxy, Pages, SocksProxy


def asked(origin) -> list[str]:
    """Paths the site was asked for, without the icon Chromium fetches on its own account."""
    return [path for path in origin.paths() if path != "/favicon.ico"]


async def page_targets(engine, at_most: int | None = None) -> list[dict]:
    """Tabs Chromium has. It closes them a moment after saying so, hence the patience."""
    for _ in range(40):
        targets = (await engine.cdp.send("Target.getTargets"))["targetInfos"]
        pages = [target for target in targets if target["type"] == "page"]
        if at_most is None or len(pages) <= at_most:
            break
        await asyncio.sleep(0.05)
    return pages


def test_raw_returns_what_the_server_sent():
    async def scenario(origin):
        async with AsyncSession(mode="raw", headers={"X-Session": "one"}) as session:
            page = await session.get(origin.url("/"))
            assert page.status_code == 200 and page.mode == "raw" and page.complete
            assert page.headers["x-origin"] == "yes"
            assert "<script src=" in page.text, "the source, as sent"
            assert 'id="js"' not in page.text and "data-app" not in page.text, "no script ran"
            assert asked(origin) == ["/"], "nothing but the document was requested"
            assert page.content == page.text.encode()

            image = await session.get(origin.url("/pixel.png"))
            assert image.content == PIXEL, "bytes must arrive untouched"
            assert image.headers["content-type"] == "image/png"

            echo = (await session.get(origin.url("/headers"), params={"q": "1"})).json()
            assert echo["method"] == "GET" and echo["headers"]["x-session"] == "one"
            # A raw fetch is a real navigation as far as the server can tell.
            assert echo["headers"]["sec-fetch-dest"] == "document"
            assert echo["headers"]["sec-fetch-mode"] == "navigate"
            assert "headless" not in echo["headers"]["user-agent"].lower()

            posted = (await session.post(origin.url("/headers"), json={"k": 1})).json()
            assert posted["method"] == "POST" and posted["body"] == '{"k":1}'

            redirected = await session.get(origin.url("/redirect"))
            assert redirected.status_code == 200 and redirected.url == origin.url("/")
            missing = await session.get(origin.url("/status/404"))
            assert missing.status_code == 404 and "status 404" in missing.text
            accented = await session.get(origin.url("/latin1"))
            assert "café über" in accented.text
            assert accented.content == "<html><body>café über</body></html>".encode("latin-1")

            with pytest.raises(RequestTimeout):
                await session.get(origin.url("/hang"), timeout=1)
            for option in (
                {"wait_for": "p"},
                {"evaluate": "1"},
                {"screenshot": True},
                {"pdf": True},
            ):
                with pytest.raises(ValueError, match="raw mode"):
                    await session.get(origin.url("/"), **option)
            # One request can still ask for a page.
            rendered = await session.get(origin.url("/"), mode="full", wait_for="#js")
            assert rendered.mode == "full" and 'id="js"' in rendered.text

    run(scenario)
    with pytest.raises(ValueError):
        AsyncSession(mode="turbo")


def test_fast_is_the_default_mode():
    async def scenario(origin):
        async with AsyncSession() as session:
            response = await session.get(origin.url("/"))
            assert response.mode == "fast" and 'data-app="loaded"' in response.text

    run(scenario)
    with Served() as origin:  # The blocking API, outside any event loop.
        assert leanpage.get(origin.url("/")).mode == "fast"
        assert leanpage.get(origin.url("/status/200"), mode="raw").mode == "raw"


def test_status_mode_stops_at_the_headers():
    async def scenario(origin):
        async with AsyncSession(mode="status", headers={"X-Session": "one"}) as session:
            page = await session.get(origin.url("/"))
            assert page.status_code == 200 and page.mode == "status" and page.complete
            assert page.text == "" and page.content == b""
            assert page.headers["x-origin"] == "yes"
            assert asked(origin) == ["/"], "nothing but the document was requested"
            assert origin.last["/"]["x-session"] == "one"

            assert (await session.get(origin.url("/status/404"))).status_code == 404
            assert (await session.get(origin.url("/status/503"))).status_code == 503
            moved = await session.get(origin.url("/redirect"))
            assert moved.status_code == 200 and moved.url == origin.url("/")
            posted = await session.post(origin.url("/headers"), data={"a": "b"})
            assert posted.status_code == 200 and posted.content == b""

            # The body is never waited for: a server that never finishes sending is no obstacle.
            started = time.perf_counter()
            endless = await session.get(origin.url("/endless"), timeout=3)
            assert endless.status_code == 200 and endless.headers["x-endless"] == "yes"
            assert time.perf_counter() - started < 2.5
            with pytest.raises(RequestTimeout):  # Raw mode has to wait for that body.
                await session.get(origin.url("/endless"), mode="raw", timeout=1.5)

            with pytest.raises(ValueError, match="status mode"):
                await session.get(origin.url("/"), wait_for="p")
            with pytest.raises(RequestTimeout):
                await session.get(origin.url("/hang"), timeout=1)
            # The tab is still good for a rendered page afterwards.
            rendered = await session.get(origin.url("/"), mode="full", wait_for="#js")
            assert 'id="js"' in rendered.text

    run(scenario)


def test_a_page_that_asks_for_a_login_comes_back_as_the_site_sent_it():
    # Chrome would answer the site's request for a login itself and, having nobody to ask,
    # fail the navigation with ERR_INVALID_AUTH_CREDENTIALS.
    async def scenario(origin):
        async with AsyncSession() as session:
            for mode in ("fast", "full", "raw", "status"):  # Raw and status reuse the tab.
                page = await session.get(origin.url("/login"), mode=mode)
                assert page.status_code == 401 and page.url == origin.url("/login"), mode
                assert page.headers["www-authenticate"] == 'Basic realm="leanpage"', mode
                assert ("Sign in first" in page.text) == (mode != "status"), mode
            # A POST stops before it is sent too, as do pages given headers of their own.
            posted = await session.post(origin.url("/login"), data={"name": "x"})
            assert posted.status_code == 401 and "Sign in first" in posted.text
            cookies = {cookie["name"]: cookie["value"] for cookie in await session.get_cookies()}
            assert cookies["asked"] == "yes", "the page's cookie is kept, as a browser keeps it"
            assert 'id="js"' in (await session.get(origin.url("/"), wait_for="#js")).text

    run(scenario)


def test_behind_a_proxy_a_page_that_asks_for_a_login_comes_back_too():
    async def scenario(origin):
        http = await AuthProxy({"anna": "pw"}).start()  # Chrome hands its login to the tab.
        socks = await SocksProxy({"user": "secret"}).start()  # leanpage's relay logs in.
        try:
            for proxy in (http.url("anna"), socks.url("socks5", "user")):
                async with AsyncSession(proxy=proxy) as session:
                    page = await session.get(origin.url("/login"))
                    assert page.status_code == 401 and "Sign in first" in page.text, proxy
            assert http.served and socks.served, "the page came through each proxy"
        finally:
            await http.close()
            await socks.close()

    run(scenario)


def test_a_redirect_can_be_returned_instead_of_followed():
    async def scenario(origin):
        async with AsyncSession() as session:
            for mode in ("status", "raw", "fast", "full"):
                origin.hits.clear()
                moved = await session.get(origin.url("/redirect"), mode=mode, allow_redirects=False)
                assert moved.status_code == 302, mode
                assert moved.headers["location"] == "/", mode
                assert moved.url == origin.url("/redirect") and moved.text == "", mode
                assert "/" not in asked(origin), f"{mode}: the target must not be requested"
            followed = await session.get(origin.url("/redirect"), allow_redirects=True)
            assert followed.status_code == 200 and followed.url == origin.url("/")

    run(scenario)


def test_a_failing_handler_ends_the_request_at_once(monkeypatch):
    """An error while a request is paused must surface now, not when the timeout runs out."""

    async def broken(*_args, **_kwargs):
        raise RuntimeError("handler failed")

    async def scenario(origin):
        async with AsyncSession(timeout=20) as session:
            await session.get(origin.url("/status/200"))
            monkeypatch.setattr(Tab, "_stop_at", broken)
            started = time.perf_counter()
            with pytest.raises(RuntimeError, match="handler failed"):
                await session.get(origin.url("/"), mode="raw")
            assert time.perf_counter() - started < 5, "the request waited for its timeout"
            monkeypatch.undo()
            assert (await session.get(origin.url("/"), mode="raw")).status_code == 200

    run(scenario)


def test_raw_and_rendered_requests_share_cookies_and_proxy():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw"}).start()
        try:
            async with AsyncSession(proxy=proxy.url("anna")) as session:
                await session.get(origin.url("/cookie"))  # A rendered page sets the cookie...
                echo = (await session.get(origin.url("/headers"), mode="raw")).json()
                assert echo["headers"]["cookie"].startswith("sid="), "...a raw fetch sends it"
                assert echo["headers"]["x-proxy-user"] == "anna"
                (cookie,) = await session.get_cookies()
                # And the other way round.
                async with AsyncSession(proxy=proxy.url("anna"), mode="raw") as other:
                    await other.get(origin.url("/cookie"))
                    seen = (await other.get(origin.url("/headers"), mode="full")).json()
                    assert seen["headers"]["cookie"].startswith("sid=")
                    assert seen["headers"]["cookie"] != f"sid={cookie['value']}", "own jar"
        finally:
            await proxy.close()

    run(scenario)


def test_decoding_raw_bodies():
    assert decode("café".encode(), "text/html; charset=utf-8") == "café"
    assert decode("café".encode("cp1252"), 'text/html; charset="windows-1252"') == "café"
    assert decode(b"\xef\xbb\xbfhi", "text/plain") == "hi"
    assert decode("привет".encode("utf-16"), "") == "привет"
    russian = '<html><head><meta charset="windows-1251"></head>привет'.encode("cp1251")
    assert decode(russian, "text/html").endswith("привет")
    assert decode(b"plain", "text/html; charset=no-such-charset") == "plain"
    # As browsers read them: Latin-1 is Windows-1252, GB2312 all of GB18030, and a byte order
    # mark weighs more than the header.
    assert decode("“10 €”".encode("cp1252"), "text/html; charset=ISO-8859-1") == "“10 €”"
    assert decode("朱镕基".encode("gbk"), "text/html; charset=gb2312") == "朱镕基"
    assert decode(b"\xef\xbb\xbf{}", "application/json; charset=utf-8") == "{}"
    for named, encoding, text in (
        ("x-sjis", "cp932", "日本語"),
        ("x-gbk", "gbk", "中文"),
        ("x-cp1251", "cp1251", "привет"),
        ("windows-949", "cp949", "한국어"),
        ("iso-8859-8-i", "iso8859-8", "שלום"),
    ):
        assert decode(text.encode(encoding), f"text/html; charset={named}") == text
        assert decode(f"<meta charset={named}>{text}".encode(encoding), "text/html").endswith(text)
    # A feed says it in its first line. A <meta> that could be read at all is not in UTF-16.
    feed = '<?xml version="1.0" encoding="windows-1251"?><title>привет</title>'
    assert decode(feed.encode("cp1251"), "application/rss+xml") == feed
    assert decode("<meta charset=utf-16>привет".encode(), "text/html").endswith("привет")
    # Python has more under a name than encodings, and one is a server's slip.
    for named in ("undefined", "hex", "idna", "punycode", "utf-7", "unicode_escape", "cp037"):
        text = "a\\x41 +AGE- привет"
        assert decode(text.encode(), f"text/html; charset={named}") == text
    assert decode(b"\xff\xfe\xfd", "application/octet-stream")  # Never raises.


def test_fast_mode_reads_early_and_skips_what_content_does_not_need():
    async def scenario(origin):
        async with AsyncSession(timeout=20) as session:
            full = await session.get(origin.url("/styled"), mode="full", wait_until="networkidle")
            assert 'id="scripted"' in full.text and 'data-tracked="yes"' in full.text
            assert "/style.css" in origin.paths() and "/tracker.js" in origin.paths()

            origin.hits.clear()
            block = ["*/tracker.js"]
            fast = await session.get(origin.url("/styled"), mode="fast", block_urls=block)
            assert fast.mode == "fast" and fast.complete
            assert 'id="scripted"' in fast.text, "scripts still run: they build the content"
            await asyncio.sleep(0.3)
            assert "/style.css" not in origin.paths(), "stylesheets are skipped"
            assert "/tracker.js" not in origin.paths(), "blocked URLs are never requested"

            # Fast mode does not wait for `load`: a script that never arrives is no obstacle.
            started = time.perf_counter()
            early = await session.get(origin.url("/never-loads"), mode="fast")
            assert early.complete and 'id="early"' in early.text
            assert time.perf_counter() - started < 5
            late = await session.get(origin.url("/late"), mode="fast", wait_for="#late")
            assert 'id="late"' in late.text
            # What the request asks for beats what the mode implies. Waiting for `load`
            # makes sure the stylesheet and the script were asked for before the page is read.
            origin.hits.clear()
            await session.get(
                origin.url("/styled"),
                mode="fast",
                block_resources=(),
                block_urls=(),
                wait_until="load",
            )
            assert "/style.css" in origin.paths() and "/tracker.js" in origin.paths()

        async with AsyncSession(mode="fast", block_urls="*/tracker.js") as fast_session:
            origin.hits.clear()
            page = await fast_session.get(origin.url("/styled"))
            assert page.mode == "fast" and 'id="scripted"' in page.text
            await asyncio.sleep(0.3)
            assert asked(origin) == ["/styled"]

    run(scenario)


def test_a_revisited_page_is_asked_for_again_unless_told_otherwise():
    async def scenario(origin):
        for mode in ("full", "raw"):
            origin.counts.clear()
            async with AsyncSession(mode=mode) as session:
                first = await session.get(origin.url("/cached"))
                assert "visit 1" in first.text
                assert "cache-control" not in origin.last["/cached"], "a first visit is untouched"
                again = await session.get(origin.url("/cached"))
                assert "visit 2" in again.text, "a cached page must not be served stale"
                assert origin.last["/cached"]["cache-control"] == "max-age=0"
                if mode == "full":
                    # The cache may answer when that is what was asked for.
                    stale = await session.get(origin.url("/cached"), fresh=False)
                    assert "visit 2" in stale.text and origin.counts["cached"] == 2
                mine = {"Cache-Control": "no-cache"}
                await session.get(origin.url("/cached"), headers=mine)
                assert origin.last["/cached"]["cache-control"] == "no-cache", "yours wins"

        origin.counts.clear()
        async with AsyncSession(fresh=False) as relaxed:
            await relaxed.get(origin.url("/cached"))
            assert "visit 1" in (await relaxed.get(origin.url("/cached"))).text
            assert origin.counts["cached"] == 1

    run(scenario)


def test_tracker_patterns():
    matcher = _url_matcher(TRACKERS)
    for url in (
        "https://www.google-analytics.com/analytics.js",
        "https://google-analytics.com/collect?v=1",
        "https://www.googletagmanager.com/gtm.js?id=GTM-X",
        "https://stats.g.doubleclick.net/j/collect",
        "http://mc.yandex.ru/metrika/tag.js",
    ):
        assert matcher.fullmatch(url), url
    for url in (
        "https://example.com/analytics.js",
        "https://notgoogle-analytics.com/x",
        "https://example.com/",
    ):
        assert not matcher.fullmatch(url), url
    assert _url_matcher(()) is None


def test_a_tab_is_reused_and_carries_nothing_over():
    async def scenario(origin):
        async with AsyncSession() as session:
            first = await session.get(
                origin.url("/sticky"),
                viewport=(800, 600),
                headers={"User-Agent": "custom-agent/1.0", "X-Once": "yes"},
                evaluate="[innerWidth, navigator.userAgent, window.leftover]",
            )
            assert first.result == [800, "custom-agent/1.0", "from the sticky page"]
            engine = session._engine
            # The page asks "leave?" when the tab moves on; that must not hold it.
            second = await session.get(
                origin.url("/headers"),
                evaluate="[innerWidth, typeof window.leftover, sessionStorage.length]",
            )
            assert second.result[0] != 800, "the viewport of the previous request leaked"
            assert second.result[1] == "undefined", "the previous page leaked"
            assert second.result[2] == 0, "sessionStorage of the previous page leaked"
            echo = second.json()["headers"]
            assert "x-once" not in echo and "custom-agent" not in echo["user-agent"]
            for mode in ("raw", "fast", "full", "raw", "full"):
                assert (await session.get(origin.url("/status/200"), mode=mode)).status_code == 200
            await settle(engine)
            assert engine.tabs == 1, "sequential requests of one session need one tab"
            assert len(await page_targets(engine, 1)) == 1
            (state,) = leanpage.stats()
            assert state["idle_tabs"] == 1 and state["open_tabs"] == 0

            # Dialogs are answered instead of freezing the tab.
            talkative = await session.get(origin.url("/alert"), timeout=10)
            assert talkative.complete and "after the dialogs" in talkative.text

    run(scenario)


def test_a_tab_that_goes_straight_on_takes_nothing_from_the_page_before(tmp_path):
    """A reused tab goes from its last page straight to the next address. That page runs
    until the next one replaces it: what it asks for meanwhile is no later request's."""

    async def scenario(origin):
        async with AsyncSession(mode="full") as session:
            alone = await session.get(origin.url("/delay/400/tall"))
            for round in range(3):
                await session.get(origin.url("/polling"))
                har = tmp_path / f"after-{round}.har"
                after = await session.get(
                    origin.url("/delay/400/tall"), capture="*/data.json*", har=har
                )
                assert after.timings["reused_tab"]
                assert after.captured == [], "the page before was captured"
                assert after.transferred < alone.transferred + 1500, "and counted"
                entries = json.loads(har.read_text())["log"]["entries"]
                assert not [e for e in entries if "data.json" in e["request"]["url"]]

    run(scenario)


def test_an_answer_to_the_page_before_is_known_by_when_it_came(monkeypatch):
    """When the loop is busy, it is let on only once the next page is there."""
    real, held = Tab._paused, []

    def late(self, event):
        letting_on = real(self, event)
        if not self.leftover or self.commits or "responseStatusCode" not in event:
            return letting_on
        if "/data.json" not in event["request"]["url"]:
            return letting_on
        held.append(event)

        async def once_the_next_page_is_there():
            while not self.commits:
                await asyncio.sleep(0.01)
            await letting_on

        return once_the_next_page_is_there()

    monkeypatch.setattr(Tab, "_paused", late)

    async def scenario(origin):
        async with AsyncSession(mode="full") as session:
            await session.get(origin.url("/polling"))
            # It asks on until the next page is there, which takes a moment to answer.
            after = await session.get(origin.url("/delay/300/headers"), capture="*/data.json*")
            assert after.timings["reused_tab"] and held
            assert after.captured == [], "the page before was captured"

    run(scenario)


def test_what_a_page_asks_for_counts_before_the_reply_to_its_navigation_is_read(monkeypatch):
    """When the loop is busy, events of the new page may be handled ahead of that reply."""
    real = cdp_module.CDP.send

    async def late(self, method, params=None, session=None, timeout=None):
        reply = await real(self, method, params, session, timeout=timeout)
        if method == "Page.navigate" and params["url"].startswith("http"):
            await asyncio.sleep(0.5)
        return reply

    monkeypatch.setattr(cdp_module.CDP, "send", late)
    show = "document.body.append(Object.assign(document.createElement('b'), {id: 'done'}))"
    page = f"<p>page</p><script>fetch('/api').then(r => r.json()).then(() => {show})</script>"
    api = (200, {"Content-Type": "application/json"}, '{"a": 1}')

    async def scenario():
        async with (
            Pages({"/page": (200, {}, page), "/api": api}) as site,
            AsyncSession() as session,
        ):
            for reused in (False, True, True):
                read = await session.get(site.url("/page"), wait_for="#done", capture="*/api")
                assert read.timings["reused_tab"] is reused
                assert [record["json"] for record in read.captured] == [{"a": 1}]

    asyncio.run(scenario())


def test_an_anchor_lets_a_chrome_make_tabs_outside_a_window_and_goes_with_them(monkeypatch):
    """Status and raw tabs need no window. A Chrome that makes one only while some window
    is open gets a blank tab for that, which goes once no tab outside a window is left."""
    made = Tab.create

    async def create(self):
        if self.hidden and self.owner._engine._anchor is None:
            raise ProtocolError("Target.createTarget", {"message": "No window to open it in"})
        await made(self)

    monkeypatch.setattr(Tab, "create", create)

    async def scenario(origin):
        async with AsyncSession(mode="status") as session:
            assert (await session.get(origin.url("/status/200"))).status_code == 200
            engine = session._engine
            anchor = engine._anchor
            assert anchor is not None
            assert [tab.hidden for tabs in engine.parked.values() for tab in tabs] == [True]
            async with AsyncSession(mode="status") as other:
                assert (await other.get(origin.url("/status/200"))).status_code == 200
            await settle(engine)
            assert engine._anchor == anchor, "kept while a tab outside a window is"
            engine.options = replace(engine.options, tab_ttl=0.2)
            await session.get(origin.url("/status/200"))
            await asyncio.sleep(0.6)  # The last tab outside a window ages out.
            await settle(engine)
            assert engine.tabs == 0 and engine._anchor is None
            targets = (await engine.cdp.send("Target.getTargets"))["targetInfos"]
            assert anchor not in {target["targetId"] for target in targets}

    run(scenario)


def test_service_workers_never_answer_for_the_server():
    """A site's service worker would serve later visits itself: no status, its own content."""

    async def scenario(origin):
        async with AsyncSession(mode="full", timeout=10) as session:
            first = await session.get(origin.url("/sw-page"), wait_for="title")
            assert "worker ready" in first.text, "the worker must be installed for this test"
            for mode in ("full", "fast", "raw", "status"):
                again = await session.get(origin.url("/sw-page"), mode=mode)
                assert again.status_code == 200, mode
                assert "from-worker" not in again.text, f"{mode}: the worker answered"
            assert origin.paths().count("/sw-page") == 5, "every visit reached the server"

    run(scenario)


def test_idle_tabs_are_closed_and_never_exceed_the_limit():
    async def scenario(origin):
        sessions = [AsyncSession() for _ in range(12)]
        try:
            await sessions[0].get(origin.url("/status/200"))
            engine = sessions[0]._engine
            engine.options = replace(engine.options, tab_ttl=0.4)
            limit = engine.options.max_pages
            for _ in range(3):
                await asyncio.gather(*(s.get(origin.url("/status/200")) for s in sessions))
                assert engine.tabs <= limit
            await settle(engine)
            assert 0 < len(await page_targets(engine, limit)) <= limit, "renderers are bounded"
            await asyncio.sleep(1.2)
            assert engine.tabs == 0 and not engine.parked
            assert await page_targets(engine, 0) == [], "idle tabs must be closed after tab_ttl"
            assert (await sessions[3].get(origin.url("/status/200"))).status_code == 200
        finally:
            await asyncio.gather(*(session.close() for session in sessions))

    run(scenario)


def test_without_tab_reuse_every_request_gets_a_new_tab():
    leanpage.configure(tab_ttl=0)
    try:

        async def scenario(origin):
            async with AsyncSession() as session:
                for _ in range(3):
                    assert (await session.get(origin.url("/status/200"))).status_code == 200
                engine = session._engine
                await settle(engine)
                assert engine.tabs == 0 and await page_targets(engine, 0) == []

        run(scenario)
    finally:
        leanpage.configure(tab_ttl=3.0)
    with pytest.raises(ValueError):
        leanpage.configure(tab_ttl=-1)


def test_warm_starts_chromium_before_the_first_request():
    async def scenario(origin):
        async with AsyncSession() as session:
            assert leanpage.stats() == [] or not leanpage.stats()[0]["running"]
            await session.warm()
            (state,) = leanpage.stats()
            assert state["running"] and state["pages_loaded"] == 0
            started = time.perf_counter()
            assert (await session.get(origin.url("/status/200"))).status_code == 200
            assert time.perf_counter() - started < 2

    run(scenario)
    with Served() as origin:
        with Session(mode="raw") as session:
            session.warm()
            assert session.get(origin.url("/status/200")).mode == "raw"


def test_a_body_larger_than_one_protocol_message_comes_whole(monkeypatch):
    # Chromium hands a body over in one message unless it is read as a stream; a message
    # over the connection's limit closed it, and every session's requests failed with it.
    monkeypatch.setattr(cdp_module, "MAX_MESSAGE", 1024 * 1024)

    async def scenario(origin):
        async with AsyncSession() as session:
            big = await session.get(origin.url("/bytes/3000000"), mode="raw")
            assert len(big.content) == 3_000_000
            assert big.content[:512] == bytes(range(256)) * 2
            assert (await session.get(origin.url("/"))).ok, "the browser is still there"

    run(scenario)


def test_blocked_addresses_never_stop_on_their_way(monkeypatch):
    # Chromium drops them itself, so no blocked request costs a pause and a round trip; that
    # needs the Network domain, which a tab has once its context has loaded a page.
    paused = []
    original = Tab._paused

    async def spy(self, event):
        paused.append(event["request"]["url"])
        await original(self, event)

    monkeypatch.setattr(Tab, "_paused", spy)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/status/200"))
            page = await session.get(origin.url("/styled"), block_urls=["*/tracker.js"])
            assert 'id="scripted"' in page.text
            page = await session.get(origin.url("/styled"), block_urls=(), wait_until="load")
            assert "/tracker.js" in origin.paths(), "the next request on the tab blocks nothing"
        assert not [url for url in paused if url.endswith("/tracker.js")]

    run(scenario)


def test_without_native_blocking_fetch_blocks_the_addresses(monkeypatch):
    # A Chromium that has dropped the deprecated Network.setBlockedURLs.
    original = Tab._send

    async def send(self, method, params=None, timeout=None):
        if method == "Network.setBlockedURLs":
            raise ProtocolError(method, {"message": "'Network.setBlockedURLs' wasn't found"})
        return await original(self, method, params, timeout)

    monkeypatch.setattr(Tab, "_send", send)
    monkeypatch.setattr(Tab, "native_blocking", True)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/status/200"))  # From now its tab uses Network.
            page = await session.get(origin.url("/styled"), block_urls=["*/tracker.js"])
            assert 'id="scripted"' in page.text
            await asyncio.sleep(0.3)
            assert "/tracker.js" not in origin.paths()
        assert Tab.native_blocking is False

    run(scenario)


def test_shadow_roots_come_flattened_into_the_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            plain = await session.get(origin.url("/shadow"))
            assert "Shadow price 42" not in plain.text, "outerHTML leaves shadow roots out"
            flat = await session.get(origin.url("/shadow"), shadow_dom=True)
        text = flat.text
        assert '<h2 id="inside"><span slot="title">Light title</span></h2>' in text
        assert '<div class="price">Shadow price 42</div><b>light body</b>' in text
        assert "<inner-part><i>nested</i></inner-part>" in text
        assert 'lang="en"' in text and "<template" not in text
        assert flat.title == "Cards"

    run(scenario)


def test_scroll_loads_a_feed_and_collect_keeps_rows_a_list_drops():
    async def scenario(origin):
        async with AsyncSession() as session:
            first = await session.get(origin.url("/feed"))
            assert "item 10" in first.text and "item 11" not in first.text
            fed = await session.get(origin.url("/feed"), scroll="end")
            assert "item 50" in fed.text
            late = await session.get(origin.url("/feed?late"), scroll="end")
            assert "item 50" in late.text, "items a script brings after the document"
            rows = await session.get(origin.url("/feed?virtual"), scroll="end", collect=".item")
            assert "item 50" in rows.text and "item 1<" not in rows.text, "the list dropped it"
            texts = [re.sub("<[^>]+>", "", row) for row in rows.collected]
            assert texts == [f"item {n}" for n in range(1, 51)]
            two = await session.get(origin.url("/feed"), scroll=2)
            assert "item 20" in two.text and "item 50" not in two.text
            wheel = await session.get(origin.url("/feed"), scroll="end", humanize=True)
            assert "item 50" in wheel.text, "with humanize the wheel scrolls"
            with pytest.raises(ValueError):
                await session.get(origin.url("/feed"), scroll=0)

    run(scenario)
