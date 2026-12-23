"""AsyncSession: what a page load returns, and how sessions stay apart."""

import asyncio
import contextlib
import tempfile
import time
from pathlib import Path

import pytest

import leanpage
from helpers import assert_gone, closed_port, profiles, run, running
from leanpage import (
    AsyncSession,
    BrowserClosedError,
    HTTPError,
    NavigationError,
    ProxyError,
    RequestTimeout,
)
from leanpage.cdp import CDP
from servers import AuthProxy, Origin, self_signed_certificate


def test_renders_and_cleans_up():
    seen = {}

    async def scenario(origin):
        async with AsyncSession(timeout=20) as session:
            response = await session.get(origin.url("/"), wait_for="#js")
            seen["chromium"] = running(session)
            assert response.status_code == 200 and response.ok and response.complete
            assert response.url == origin.url("/")
            assert response.headers["x-origin"] == "yes"
            assert response.text.startswith("<!DOCTYPE html>")
            assert 'id="static"' in response.text
            assert 'data-app="loaded"' in response.text, "script from the second host"
            assert "rendered false" in response.text, "navigator.webdriver must be false"
            assert "Headless" not in response.text, "User-Agent still says HeadlessChrome"
            assert response.content == response.text.encode()
            assert response.attempts == 1 and response.proxy is None
            assert "/pixel.png" not in origin.paths(), "images are blocked by default"
            assert len(profiles()) == 1
            (state,) = leanpage.stats()
            assert state["running"] and state["sessions"] == 1 and state["pages_loaded"] == 1
            assert state["pid"] == seen["chromium"][0] and state["chromium_starts"] == 1

    run(scenario)
    assert_gone(*seen["chromium"])
    assert leanpage.stats() == []


def test_status_redirect_json():
    async def scenario(origin):
        async with AsyncSession() as session:
            missing = await session.get(origin.url("/status/404"))
            assert missing.status_code == 404 and not missing.ok
            assert "status 404" in missing.text
            with pytest.raises(HTTPError) as raised:
                missing.raise_for_status()
            assert raised.value.response is missing
            assert (await session.get(origin.url("/status/503"))).status_code == 503
            redirected = await session.get(origin.url("/redirect"))
            assert redirected.status_code == 200 and redirected.url == origin.url("/")
            echo = await session.get(origin.url("/headers"), params={"q": "a b"})
            assert echo.json()["method"] == "GET" and echo.url.endswith("?q=a+b")
            assert "headless" not in echo.json()["headers"]["user-agent"].lower()

    run(scenario)


def test_headers_and_post():
    async def scenario(origin):
        async with AsyncSession(headers={"X-Session": "one", "X-Both": "session"}) as session:
            echo = (
                await session.get(
                    origin.url("/headers"), headers={"x-both": "request", "Referer": "http://r/"}
                )
            ).json()
            assert echo["headers"]["x-session"] == "one"
            assert echo["headers"]["x-both"] == "request"
            assert echo["headers"]["referer"] == "http://r/"
            posted = (await session.post(origin.url("/headers"), json={"k": [1, 2]})).json()
            assert posted["method"] == "POST" and posted["body"] == '{"k":[1,2]}'  # stringify
            assert posted["headers"]["content-type"] == "application/json"
            form = (await session.post(origin.url("/headers"), data={"a": "1", "b": "x y"})).json()
            assert form["body"] == "a=1&b=x+y"
            # Only the page request carries them: the script from the other host does not.
            await session.get(origin.url("/"))
            assert origin.last["/"]["x-session"] == "one"
            assert "x-session" not in origin.last["/app.js"]
            with pytest.raises(ValueError):
                await session.get(origin.url("/"), data="x")
            with pytest.raises(TypeError):
                await session.get(origin.url("/"), no_such_option=1)
            with pytest.raises(ValueError):
                await session.get("ftp://example.com/")

    run(scenario)


def test_sessions_do_not_share_cookies():
    async def scenario(origin):
        async with AsyncSession() as first, AsyncSession() as second:
            await asyncio.gather(
                first.get(origin.url("/cookie")), second.get(origin.url("/cookie"))
            )
            one = (await first.get(origin.url("/headers"))).json()["headers"]["cookie"]
            two = (await second.get(origin.url("/headers"))).json()["headers"]["cookie"]
            assert one.startswith("sid=") and two.startswith("sid=") and one != two
            cookies = await first.get_cookies()
            assert [cookie["name"] for cookie in cookies] == ["sid"]
            assert f"sid={cookies[0]['value']}" == one
            assert first._engine is second._engine

    run(scenario)


def test_forty_authenticated_proxies_share_one_chromium():
    seen = {}

    async def scenario(origin):
        users = {f"user{index}": f"secret{index}" for index in range(40)}
        gateway = await AuthProxy(users).start()  # One address, forty accounts.
        single = await AuthProxy({"solo": "pw"}).start()
        try:

            async def job(user: str) -> tuple[str, str, bool, str]:
                async with AsyncSession(proxy=gateway.url(user), timeout=30) as session:
                    echo = await session.get(origin.url("/headers"))
                    page = await session.get(origin.url("/"))
                    seen.setdefault("chromium", running(session))
                    seen["peak"] = max(seen.get("peak", 0), len(session._engine.sessions))
                    assert running(session) == seen["chromium"], "a second Chromium was started"
                    served_by = echo.json()["headers"]["x-proxy-user"]
                    return user, served_by, 'data-app="loaded"' in page.text, echo.proxy

            results = await asyncio.gather(*(job(user) for user in users))
            assert all(asked == used for asked, used, _, _ in results), "wrong proxy used"
            assert all(loaded for _, _, loaded, _ in results), "subresources must pass the proxy"
            assert all(
                label == f"{user}@127.0.0.1:{gateway.port}" for user, _, _, label in results
            ), "response.proxy must name the proxy without its password"
            assert seen["peak"] > 8, "sessions were supposed to overlap"
            # Chromium must not use the customer's proxies for traffic of its own.
            foreign = [
                target for _, _, target in gateway.served
                if "127.0.0.1" not in target and "localhost" not in target
            ]  # fmt: skip
            assert not foreign, f"Chromium's own traffic went through a proxy: {foreign}"
            # host:port:user:password, as proxy lists are often sold.
            listed = f"127.0.0.1:{single.port}:solo:pw"
            async with AsyncSession(proxies={"https": listed}) as session:
                echo = await session.get(origin.url("/headers"))
                assert echo.json()["headers"]["x-proxy-user"] == "solo"
        finally:
            await gateway.close()
            await single.close()

    run(scenario)
    assert_gone(*seen["chromium"])


def test_proxy_failures_are_proxy_errors():
    async def scenario(origin):
        proxy = await AuthProxy({"good": "pw"}).start()
        try:
            wrong = f"http://good:WRONG@127.0.0.1:{proxy.port}"
            async with AsyncSession(proxy=wrong, timeout=15) as session:
                with pytest.raises(ProxyError):
                    await session.get(origin.url("/"))
        finally:
            await proxy.close()
        async with AsyncSession(proxy=f"http://127.0.0.1:{closed_port()}", timeout=15) as session:
            with pytest.raises(ProxyError):
                await session.get(origin.url("/"))

    run(scenario)
    with pytest.raises(ValueError):  # Not a proxy leanpage can use: said up front.
        AsyncSession(proxy="ftp://user:pw@127.0.0.1:1080")
    with pytest.raises(ValueError):
        AsyncSession(proxy=[])


def test_timeouts():
    async def scenario(origin):
        async with AsyncSession(mode="full", timeout=20) as session:  # Waits for `load`.
            # A cold start of Chromium is outside any request's budget; on a slow CI machine
            # it alone could pass the wall-clock bound below.
            await session.warm()
            started = time.perf_counter()
            with pytest.raises(RequestTimeout) as raised:
                await session.get(origin.url("/hang"), timeout=1.5)
            assert isinstance(raised.value, TimeoutError)
            assert time.perf_counter() - started < 6
            # The document arrived, one of its scripts never does: partial page, not an error.
            # The hung tab was dropped: this one starts a renderer, slow on some CI machines.
            partial = await session.get(origin.url("/never-loads"), timeout=4)
            assert partial.status_code == 200 and not partial.complete
            assert 'id="early"' in partial.text
            fast = await session.get(origin.url("/never-loads"), wait_until="domcontentloaded")
            assert fast.complete and 'id="early"' in fast.text
            late = await session.get(origin.url("/late"), wait_for="#late")
            assert late.complete and 'id="late"' in late.text
            absent = await session.get(origin.url("/late"), wait_for="#nope", timeout=4)
            assert not absent.complete and absent.status_code == 200
            idle = await session.get(origin.url("/late"), wait_until="networkidle")
            assert 'id="late"' in idle.text

    run(scenario)


def test_a_timeout_says_what_was_waited_for(monkeypatch):
    held: dict[str, asyncio.Event] = {}  # Commands kept from Chromium until the event is set.
    send = CDP.send

    async def holding(self, method, *args, **options):
        if method in held:
            await held[method].wait()
        return await send(self, method, *args, **options)

    async def proxy(reader, writer):
        head = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            while True:
                asked = await reader.readuntil(b"\r\n\r\n")
                if b"/page" in asked:
                    writer.write(head + b"Content-Length: 4\r\n\r\npage")
                elif b"/half " in asked:
                    writer.write(head + b"Content-Length: 8\r\n\r\nhalf")
                elif b"/dropped " in asked:
                    break
        writer.close()

    async def scenario():
        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        address = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

        async def said(path: str, hold: str = "", **options) -> str:
            # The tab this first page leaves is ready at once: starting one takes its time.
            assert (await session.get("http://site.test/page")).text
            if hold:
                held[hold] = asyncio.Event()
            with pytest.raises(RequestTimeout) as caught:
                await session.get(f"http://site.test/{path}", timeout=2, **options)
            if hold:
                held.pop(hold).set()
            start, _, end = str(caught.value).partition(" within 2 s: ")
            assert start == f"No document from http://site.test/{path}"
            return end

        try:
            async with AsyncSession(proxy=address, timeout=30) as session:
                assert await said("silent") == "no answer had come through the proxy"
                assert await said("half", mode="raw") == (
                    "the answer had come, but not all of its body"
                )
                assert await said("page?again", "Fetch.continueRequest") == (
                    "the answer (200) had come, but no page yet"
                )
                settings = "Emulation.setDeviceMetricsOverride"
                assert await said("page", settings, viewport=(500, 400)) == (
                    "its tab was not ready yet"
                )
                assert (await said("dropped", "Fetch.continueRequest")).startswith(
                    "the connection had failed ("
                )
                held["Target.createTarget"] = asyncio.Event()
                async with AsyncSession(proxy=address, timeout=1) as other:
                    with pytest.raises(RequestTimeout, match="had not given it a tab"):
                        await other.get("http://site.test/page")
                    held.pop("Target.createTarget").set()
        finally:
            server.close()

    monkeypatch.setattr(CDP, "send", holding)
    asyncio.run(scenario())


def test_invalid_certificate_needs_verify_false():
    async def scenario(origin):
        with tempfile.TemporaryDirectory(prefix="leanpage-cert-") as directory:
            certificate = self_signed_certificate(Path(directory))
            if certificate is None:
                pytest.skip("the openssl tool is not installed")
            secure = await Origin().start(certificate)
            try:
                async with AsyncSession(timeout=15) as strict:
                    with pytest.raises(NavigationError, match="CERT"):
                        await strict.get(secure.url("/"))
                async with AsyncSession(timeout=15, verify=False) as relaxed:
                    response = await relaxed.get(secure.url("/"))
                    assert response.status_code == 200 and 'data-app="loaded"' in response.text
            finally:
                await secure.close()

    run(scenario)


def test_closing_a_session_ends_its_requests():
    async def scenario(origin):
        async with AsyncSession() as keeper:  # Keeps Chromium up while the other one closes.
            await keeper.get(origin.url("/status/200"))
            session = AsyncSession(timeout=30)
            pending = asyncio.ensure_future(session.get(origin.url("/hang")))
            await asyncio.sleep(0.5)
            await session.close()
            await session.close()
            outcome = (await asyncio.gather(pending, return_exceptions=True))[0]
            assert isinstance(outcome, (BrowserClosedError, NavigationError)), repr(outcome)
            with pytest.raises(BrowserClosedError):
                await session.get(origin.url("/"))
            assert (await keeper.get(origin.url("/status/200"))).status_code == 200

    run(scenario)


def test_past_many_addresses_only_seen_ones_are_asked_fresh(monkeypatch):
    # Once the set of seen addresses was full, every request went out as a reload
    # (Cache-Control: max-age=0), a first visit too: an odd thing for a crawl to send.
    import leanpage.session as session_module

    monkeypatch.setattr(session_module, "_SEEN_LIMIT", 3)

    async def scenario(origin):
        async with AsyncSession(mode="raw") as session:
            for index in range(5):
                await session.get(origin.url(f"/static-list?{index}"))
            new = (await session.get(origin.url("/headers?new"))).json()["headers"]
            assert "cache-control" not in new, "a first visit is sent as Chromium sends it"
            again = (await session.get(origin.url("/headers?new"))).json()["headers"]
            assert again["cache-control"] == "max-age=0"

    run(scenario)


def test_a_page_stuck_in_a_script_is_still_read():
    async def scenario(origin):
        async with AsyncSession() as session:
            started = time.perf_counter()
            stuck = await session.get(origin.url("/busy"), timeout=3)
            assert not stuck.complete and "Before the loop" in stuck.text
            assert time.perf_counter() - started < 9, "reads did not wait behind the script"
            again = await session.get(origin.url("/"))
            assert again.ok, "the tab works after it"

    run(scenario)


def test_frames_and_consent_banners_can_be_left_out():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/framed"), wait_until="load")
            assert origin.paths().count("/inner") == 2
            origin.hits.clear()
            page = await session.get(origin.url("/framed"), frames=False, wait_until="load")
            assert "The page itself" in page.text and "/inner" not in origin.paths()
            origin.hits.clear()
            await session.get(origin.url("/framed"), frames="same-site", wait_until="load")
            assert origin.paths().count("/inner") == 1, "only the frame of the page's own site"
            with pytest.raises(ValueError, match="frames must be"):
                await session.get(origin.url("/"), frames="none")

        from leanpage.blocking import CONSENT
        from leanpage.tab import _url_matcher

        assert _url_matcher(CONSENT).fullmatch("https://cdn.cookielaw.org/scripttemplates/x.js")
        async with AsyncSession(block_consent=True) as session:
            plan = session._plan("GET", origin.url("/framed"), {})
            assert set(CONSENT) <= set(plan.block_urls)
            assert not set(CONSENT) & set(
                session._plan("GET", origin.url("/"), {"block_consent": False}).block_urls
            )

    run(scenario)


def test_init_scripts_and_local_storage_in_the_state_file(tmp_path):
    import json

    async def scenario(origin):
        async with AsyncSession(init_script="window.mark = 'session'") as session:
            both = await session.get(
                origin.url("/"),
                init_script="window.extra = 2",
                evaluate="[window.mark, window.extra]",
            )
            assert both.result == ["session", 2]
            plain = await session.get(origin.url("/"), evaluate="[window.mark, window.extra]")
            assert plain.result == ["session", None], "the request's script went with it"
            with pytest.raises(ValueError, match="does not render"):
                await session.get(origin.url("/"), mode="raw", init_script="1")
            async with await session.open(origin.url("/")) as page:
                assert await page.evaluate("window.mark") == "session"

        state = tmp_path / "state.json"
        async with AsyncSession(state=state) as session:
            await session.get(origin.url("/"), evaluate="localStorage.setItem('token', 'abc')")
        kept = json.loads(state.read_text(encoding="utf-8"))
        assert kept["origins"] == [
            {"origin": origin.url("/")[:-1], "localStorage": [["token", "abc"]]}
        ]
        async with AsyncSession(state=state) as session:
            back = await session.get(origin.url("/"), evaluate="localStorage.getItem('token')")
            assert back.result == "abc", "put back in a new session"
            async with await session.open(origin.url("/")) as page:
                await page.evaluate("localStorage.setItem('token', 'new')")
                await page.reload()
                assert await page.evaluate("localStorage.getItem('token')") == "new"
        kept = json.loads(state.read_text(encoding="utf-8"))
        assert kept["origins"][0]["localStorage"] == [["token", "new"]], "as the page left it"

    run(scenario)


def test_visible_reads_only_what_a_visitor_sees():
    hidden = ("Gone by", "Hidden from readers", "Transparent", "Not displayed")

    async def scenario(origin):
        async with AsyncSession(mode="fast") as session:
            plain = await session.get(origin.url("/hidden"))
            # Fast mode reads at DOMContentLoaded; the hiding stylesheet takes 1.5 s.
            seen = await session.get(origin.url("/hidden"), visible=True)
            raw = await session.get(origin.url("/hidden"), mode="raw", visible=True)
        async with AsyncSession(mode="raw", visible=True) as session:  # For every request.
            every = await session.get(origin.url("/hidden"))
        assert "Hidden from readers" not in every.markdown()
        assert plain.visible_html is None and "Gone by" in plain.markdown()
        assert "Gone by" in seen.text and seen.title == "Hidden", "text stays the whole page"
        assert "Shown paragraph" in seen.visible_html
        written = seen.markdown()
        assert "Shown paragraph for every visitor." in written
        assert not [phrase for phrase in hidden if phrase in written], written
        assert "Gone by" in seen.markdown(visible=False)
        # Without a browser, what the HTML itself hides; the stylesheet's rules are unknown.
        assert raw.visible_html is None
        written = raw.markdown()
        assert "Gone by" in written and "Shown paragraph" in written
        assert not [phrase for phrase in hidden[1:] if phrase in written], written

    run(scenario)


def test_consent_reject_answers_google_before_it_asks():
    async def scenario(origin):
        async with AsyncSession(consent="reject") as session:
            await session.get(origin.url("/"))
            told = {
                cookie["domain"]: cookie["value"]
                for cookie in await session.get_cookies()
                if cookie["name"] == "SOCS"
            }
            assert told[".google.de"] == told[".google.com"] == told[".youtube.com"] == "CAI"
            assert ".google.co.uk" in told and ".google.ch" in told
            async with await session.open(origin.url("/")) as page:
                assert await page.evaluate("1 + 1") == 2  # Pages share the answer.
        async with AsyncSession() as session:
            await session.get(origin.url("/"))
            assert not [c for c in await session.get_cookies() if c["name"] == "SOCS"]
        with pytest.raises(ValueError, match="consent takes"):
            AsyncSession(consent="accept")

    run(scenario)


def test_an_answer_with_another_status_is_read_at_once():
    # A proxy checker waits for a selector only the results page has. Google's "unusual
    # traffic" page (429) never gets it: without these it would wait out the timeout.
    async def scenario(origin):
        async with AsyncSession(timeout=8, mode="fast") as session:
            started = time.monotonic()
            refused = await session.get(
                origin.url("/slow-down/expected"), wait_for="#never", expect_status=200
            )
            assert refused.status_code == 429 and "slow down" in refused.text
            assert time.monotonic() - started < 4, "read at its response, not waited out"
            page = await session.get(origin.url("/"), wait_for="#js", expect_status=(200, 304))
            assert 'data-app="loaded"' in page.text, "the status asked for is rendered"
            first = await session.get(origin.url("/slow-down/auto"), mode="auto", expect_status=200)
            assert first.status_code == 429 and first.mode in ("http", "raw"), "not rendered"
            for wrong in ("200", 99, [], True):
                with pytest.raises(ValueError):
                    await session.get(origin.url("/"), expect_status=wrong)
        async with AsyncSession(timeout=8, mode="fast", detect_blocks=True) as session:
            started = time.monotonic()
            limited = await session.get(origin.url("/slow-down/blocks"), wait_for="#never")
            assert limited.blocked == "rate-limit" and time.monotonic() - started < 4

    run(scenario)
