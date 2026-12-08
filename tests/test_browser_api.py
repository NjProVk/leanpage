"""Smoke tests for the interactive API: plain HTTP, pages you script, context pools.

These need the `full` extra. They check that the pieces work together here, not every option.
"""

import asyncio

import pytest

from helpers import TEMP, Served, profiles, run

pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')
pytest.importorskip("selectolax", reason='needs pip install "leanpage[full]"')

from leanpage import AsyncBrowser, AsyncBrowserPool, Browser, HTTPError  # noqa: E402


def test_http_mode_never_starts_chromium():
    with Served() as origin:
        with Browser(temp_dir=TEMP) as browser:
            document = browser.get(origin.url("/"))
            assert document.status_code == 200 and document.mode == "http"
            assert document.css_first("#static").text() == "static"
            assert document.css_first("#js") is None, "no JavaScript ran"
            assert browser.get(origin.url("/headers"), params={"q": "1"}).json()["method"] == "GET"
            with pytest.raises(HTTPError):
                browser.get(origin.url("/status/404")).raise_for_status()
            assert not browser.browser_started and not profiles()


def test_page_can_be_scripted_filled_and_captured(tmp_path):
    with Served() as origin:
        with Browser(privacy=True, seed=7, temp_dir=TEMP) as browser:
            with browser.open(origin.url("/")) as page:
                page.wait_for("#js")
                assert page.evaluate("document.title") == "Origin"
                assert page.call("(a, b) => a + b", 2, 3) == 5
                assert page.text("#static") == "static"
                page.evaluate(
                    "document.body.insertAdjacentHTML('beforeend',"
                    " '<input id=q><button id=go onclick=\"document.title = q.value\">go</button>')"
                )
                page.fill("#q", "typed")
                page.click("#go")
                assert page.evaluate("document.title") == "typed"
                shot = tmp_path / "page.png"
                page.screenshot(shot)
                assert shot.read_bytes()[:4] == b"\x89PNG"
                snapshot = page.snapshot()
                assert snapshot.mode == "browser" and snapshot.status_code == 200
            assert browser.browser_started and len(profiles()) == 1
            rendered = browser.render(origin.url("/late"), wait_for="#late")
            assert rendered.css_first("#late").text() == "late"
    assert not profiles()


def test_pool_sessions_are_isolated_contexts():
    async def scenario(origin):
        async with AsyncBrowserPool(processes=1, max_pages=2, temp_dir=TEMP) as pool:
            sessions = [pool.session(seed=index) for index in range(3)]

            async def visit(session):
                await session.render(origin.url("/cookie"))
                async with await session.open(origin.url("/headers")) as page:
                    return (await page.call("() => JSON.parse(document.body.innerText)"))[
                        "headers"
                    ]["cookie"]

            cookies = await asyncio.gather(*(visit(session) for session in sessions))
            assert len(set(cookies)) == 3, "each pool session has its own cookie jar"
            assert pool.stats["browser_processes"] == 1 and pool.stats["contexts"] == 3
        async with AsyncBrowser(temp_dir=TEMP) as browser:
            document = await browser.render(origin.url("/"), wait_for="#js")
            assert document.css_first("#js") is not None

    run(scenario)
    assert not profiles()
