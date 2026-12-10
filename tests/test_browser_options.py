"""Browser options for embedding leanpage: a filter for local files, dialogs left to the caller."""

import asyncio

import pytest

from helpers import TEMP, Served, run
from leanpage.chromium import _with_disabled_features

pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')

from leanpage import AsyncBrowser, AsyncSession, NavigationError  # noqa: E402
from leanpage.page import AsyncPage


@pytest.fixture
def site(tmp_path):
    """Local files: a page that shows an allowed image and frame, and a secret frame."""
    (tmp_path / "top.html").write_text(
        '<html><body><h1 id="top">top</h1><img id="pic" src="pic.png">'
        '<iframe id="open" src="open.html"></iframe>'
        '<iframe id="secret" src="secret.html"></iframe></body></html>'
    )
    (tmp_path / "open.html").write_text("<html><body>open frame</body></html>")
    (tmp_path / "secret.html").write_text("<html><body>secret frame</body></html>")
    (tmp_path / "pic.png").write_bytes(b"")
    return tmp_path


def test_file_filter_decides_every_file_request(site):
    asked: list[str] = []

    def allow(url: str) -> bool:
        asked.append(url.rsplit("/", 1)[-1])
        return "secret" not in url

    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP, file_filter=allow) as browser:
            page = await browser.open((site / "top.html").as_uri(), allow_file=True)
            await asyncio.sleep(0.3)  # The frames finish loading.
            assert await page.text("#top") == "top"
            # Each file:// page is an origin of its own: read the frames through leanpage.
            assert await (await page.frame("#open")).text() == "open frame"
            secret = await page.frame("#secret")
            assert await secret.text() != "secret frame", "refused: an error page instead"
            assert {"top.html", "open.html", "secret.html", "pic.png"} <= set(asked)
            with pytest.raises(NavigationError, match="ACCESS_DENIED"):
                await page.goto((site / "secret.html").as_uri(), allow_file=True)

            # A popup that leanpage attaches gets the same filter.
            await page.evaluate("window.open('about:blank', 'popup')")
            await asyncio.sleep(0.3)
            targets = (await page.send("Target.getTargets"))["targetInfos"]
            popup_id = next(
                info["targetId"]
                for info in targets
                if info["type"] == "page" and info["targetId"] != page.target_id
            )
            popup = await browser.attach_page(popup_id)
            with pytest.raises(NavigationError, match="ACCESS_DENIED"):
                await popup.goto((site / "secret.html").as_uri(), allow_file=True)
            await popup.goto((site / "open.html").as_uri(), allow_file=True)
            assert await popup.text() == "open frame"
            await popup.close()
            await page.close()

    run(scenario)


def test_an_async_or_failing_filter(site):
    async def slow_allow(url: str) -> bool:
        await asyncio.sleep(0.01)
        return url.endswith("open.html")

    def broken(url: str) -> bool:
        raise RuntimeError("no idea")

    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP, file_filter=slow_allow) as browser:
            async with await browser.open((site / "open.html").as_uri(), allow_file=True) as page:
                assert await page.text() == "open frame"
                with pytest.raises(NavigationError, match="ACCESS_DENIED"):
                    await page.goto((site / "top.html").as_uri(), allow_file=True)
        async with AsyncBrowser(temp_dir=TEMP, file_filter=broken) as browser:
            page = await browser.new_page()
            with pytest.raises(NavigationError, match="ACCESS_DENIED"):
                await page.goto((site / "open.html").as_uri(), allow_file=True)
            await page.close()
        with pytest.raises(TypeError):
            AsyncBrowser(file_filter="no")

    run(scenario)


def test_the_filter_and_a_proxy_login_share_one_interception(site):
    with Served(users={"anna": "secret"}) as (origin, proxy):

        async def scenario():
            async with AsyncBrowser(
                temp_dir=TEMP, proxy=proxy.url("anna"), file_filter=lambda url: "secret" not in url
            ) as browser:
                async with await browser.open(origin.url("/headers")) as page:
                    echo = await page.evaluate("JSON.parse(document.body.innerText)")
                    assert echo["headers"]["x-proxy-user"] == "anna", "the proxy login works"
                    await page.goto((site / "open.html").as_uri(), allow_file=True)
                    assert await page.text() == "open frame"
                    with pytest.raises(NavigationError, match="ACCESS_DENIED"):
                        await page.goto((site / "secret.html").as_uri(), allow_file=True)
                    await page.goto(origin.url("/headers"))  # And the proxy still answers.
                    echo = await page.evaluate("JSON.parse(document.body.innerText)")
                    assert echo["headers"]["x-proxy-user"] == "anna"

        asyncio.run(scenario())


def test_a_proxy_login_stops_only_documents(monkeypatch):
    # Chromium keeps the login per context: the page's scripts and styles need no stop.
    paused = []
    original = AsyncPage._request_paused

    async def spy(self, event):
        paused.append(event["request"]["url"])
        await original(self, event)

    monkeypatch.setattr(AsyncPage, "_request_paused", spy)
    with Served(users={"anna": "secret"}) as (origin, proxy):

        async def scenario():
            async with AsyncBrowser(temp_dir=TEMP, proxy=proxy.url("anna")) as browser:
                async with await browser.open(origin.url("/styled"), wait_until="load") as page:
                    assert await page.evaluate("document.documentElement.dataset.tracked")

        asyncio.run(scenario())
    assert any(url.endswith("/styled") for url in paused)
    assert not [url for url in paused if url.endswith((".js", ".css"))], paused


def test_dialogs_can_be_left_to_the_caller():
    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP, dialogs=None) as browser:
            page = await browser.open(origin.url("/form"))
            assert page.dialogs is None
            opened: asyncio.Queue = asyncio.Queue()
            page._cdp.on("Page.javascriptDialogOpening", opened.put_nowait, page.session_id)
            click = asyncio.create_task(page.click("#ask"))
            dialog = await asyncio.wait_for(opened.get(), 10)
            assert dialog["type"] == "confirm" and dialog["message"] == "Sure?"
            await asyncio.sleep(0.2)
            assert not click.done() or await page.evaluate("out.textContent") == "", "waiting"
            await page.send("Page.handleJavaScriptDialog", {"accept": False})
            await click
            assert await page.text("#out") == "confirm:false"
            assert page.last_dialog["message"] == "Sure?"
            page.dialogs = "accept"  # And back to answering by itself.
            await page.click("#ask")
            assert await page.text("#out") == "confirm:true"
            await page.close()
        async with AsyncBrowser(temp_dir=TEMP, dialogs="dismiss") as browser:
            async with await browser.open(origin.url("/form")) as page:
                await page.click("#ask")
                assert await page.text("#out") == "confirm:false"
        with pytest.raises(ValueError):
            AsyncBrowser(dialogs="maybe")

    run(scenario)


def test_disabled_features_are_merged_into_one_switch():
    merged = _with_disabled_features(
        ["--a", "--disable-features=Foo,PreconnectToSearch", "--b", "--disable-features=Bar"],
        ("PreconnectToSearch", "SearchEnginePreconnect2"),
    )
    switches = [arg for arg in merged if arg.startswith("--disable-features=")]
    assert switches == ["--disable-features=Foo,PreconnectToSearch,Bar,SearchEnginePreconnect2"]
    assert merged[:2] == ["--a", "--b"], "other switches keep their order"


def test_chromium_runs_without_the_testing_set_of_experiments():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.start()
            chromium = session._engine.chromium
            switches = chromium.process.args
        # Chrome for Testing would otherwise send a TLS extension Chrome never sends.
        assert "--disable-field-trial-config" in switches

    run(scenario)


def test_a_browser_that_runs_elsewhere_is_used_and_left_running(monkeypatch):
    # Browserless, Steel, a Chrome in a container next to this one: leanpage opens its
    # contexts and tabs there and starts or stops no browser of its own.
    from dataclasses import replace

    import leanpage.engine as engine_module
    from leanpage.chromium import Chromium
    from leanpage.errors import LeanpageError

    async def scenario(origin):
        outside = Chromium(temp_dir=TEMP)
        await outside.start()
        try:
            port = (outside.profile_path / "DevToolsActivePort").read_text().split()[0]
            remote = replace(engine_module.options(), browser_url=f"http://127.0.0.1:{port}")
            monkeypatch.setattr(engine_module, "_options", remote)
            async with AsyncSession() as session:
                page = await session.get(origin.url("/headers"), headers={"X-Team": "red"})
                assert page.json()["headers"]["x-team"] == "red"
                assert session._engine.chromium.process is None, "no browser of our own"
            async with AsyncSession(proxy="socks5://u:p@127.0.0.1:9") as relayed:
                with pytest.raises(LeanpageError, match="relay"):
                    await relayed.get(origin.url("/"))
            assert outside.process.poll() is None, "the browser elsewhere is still running"
            targets = await outside.cdp.send("Target.getTargets")
            assert not [t for t in targets["targetInfos"] if t["url"].startswith("http")]
        finally:
            await outside.close()

    run(scenario)


def test_browser_api_chromium_stays_quiet():
    # Chromium's own services (translation, hints, media discovery, autofill, certificate
    # lists) talk to their servers through the browser's proxy, and built-in extensions
    # with background pages cost a process per context. The session engine never had
    # them; the Browser API and its pools now start without them too.
    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.open(origin.url("/")) as page:
                assert await page.title() == "Origin"
            args = browser._engine.process.args
        disabled = ",".join(arg.split("=", 1)[1] for arg in args if "--disable-features=" in arg)
        for feature in ("Translate", "OptimizationHints", "MediaRouter"):
            assert feature in disabled.split(","), feature
        assert "--disable-component-extensions-with-background-pages" in args

    run(scenario)


def test_a_login_moves_between_session_and_browser_state_files(tmp_path):
    # One format each: a login kept by a Session could not be loaded by a Browser.
    import json as json_module

    session_file, browser_file = tmp_path / "session.json", tmp_path / "browser.json"

    async def scenario(origin):
        async with AsyncSession(state=session_file) as session:
            await session.get(origin.url("/cookie"))
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.new_page() as page:  # State goes into an open browser.
                loaded = await browser.load_storage_state(session_file)
                assert loaded["cookies"] == 1
                await page.goto(origin.url("/headers"))
                echo = await page.evaluate("JSON.parse(document.body.innerText)")
                assert echo["headers"]["cookie"].startswith("sid=")
                await browser.save_storage_state(browser_file)
        assert json_module.loads(browser_file.read_text())["version"] == 1
        async with AsyncSession(state=browser_file) as session:
            echo = (await session.get(origin.url("/headers"))).json()
            assert echo["headers"]["cookie"].startswith("sid=")

    run(scenario)


def test_storage_state_can_skip_origins_without_a_page(tmp_path):
    saved = tmp_path / "state.json"

    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.open(origin.url("/cookie")) as page:
                await page.evaluate("localStorage.setItem('kept', 'yes')")
                await browser.save_storage_state(saved)
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            async with await browser.new_page() as page:  # Blank: no saved origin is open.
                with pytest.raises(ValueError, match='missing="skip"'):
                    await browser.load_storage_state(saved)
                loaded = await browser.load_storage_state(saved, missing="skip")
                assert loaded["cookies"] == 1 and loaded["origins"] == 0
                assert loaded["skipped_origins"] == [origin.url("/").rstrip("/")]
                await page.goto(origin.url("/headers"))
                echo = await page.evaluate("JSON.parse(document.body.innerText)")
                assert echo["headers"]["cookie"].startswith("sid=")
                with pytest.raises(ValueError, match="missing takes"):
                    await browser.load_storage_state(saved, missing="ignore")

    run(scenario)
