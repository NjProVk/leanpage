"""What one page costs in DevTools commands: nothing a fresh tab, a disposed context or a
read after wait_for does not need."""

import asyncio
import collections
import time

import pytest

import leanpage.cdp as cdp_module
from helpers import run
from leanpage import AsyncSession


@pytest.fixture
def commands(monkeypatch):
    """Every command sent while the test runs, by method, in order."""
    sent: list[str] = []
    send, send_all = cdp_module.CDP.send, cdp_module.CDP.send_all

    async def counted(self, method, params=None, session=None, timeout=None):
        sent.append(method)
        return await send(self, method, params, session, timeout)

    async def counted_all(self, calls, session=None, timeout=None):
        sent.extend(method for method, _ in calls)
        return await send_all(self, calls, session, timeout)

    monkeypatch.setattr(cdp_module.CDP, "send", counted)
    monkeypatch.setattr(cdp_module.CDP, "send_all", counted_all)
    return sent


def test_a_session_per_page_sends_nothing_it_does_not_need(commands):
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.start()
            await session._engine.identity()  # Its own tab, once per process, comes first.
            commands.clear()
            page = await session.get(origin.url("/shop"), wait_for="#data")
            assert 'id="data"' in page.text
        seen = collections.Counter(commands)
        # A context nothing has loaded in has no service worker to keep out.
        assert seen["Network.enable"] == 0
        assert seen["Network.setBlockedURLs"] == 0, "nothing to block: nothing to send"
        assert seen["Target.closeTarget"] == 0, "disposing the context closes its tab"
        assert seen["Runtime.evaluate"] == 1, "wait_for reads the page in the same call"
        assert seen["Target.disposeBrowserContext"] == 1
        assert seen["Fetch.continueRequest"] == 1, "the document stops once, at its response"

    run(scenario)


def test_a_fresh_tab_blocks_addresses_through_fetch(commands):
    # Without the Network domain Chromium would not drop them: they stop in Fetch instead.
    async def scenario(origin):
        async with AsyncSession() as session:
            page = await session.get(origin.url("/styled"), block_urls=["*/tracker.js"])
        assert 'id="scripted"' in page.text
        assert "/tracker.js" not in origin.paths(), "the address was blocked all the same"
        assert "Network.enable" not in commands

    run(scenario)


def test_bytes_are_counted_without_network_events():
    async def scenario(origin):
        url = origin.url("/styled")
        done = {"wait_until": "load"}  # Its async script too, every time.
        async with AsyncSession(max_bytes=10**9) as exact:  # A budget keeps exact counts.
            reference = await exact.get(url, **done)
        async with AsyncSession() as session:
            counted = await session.get(url, **done)  # A fresh context: the page's own count.
            again = await session.get(url, **done)  # Its tab again: Network events count.
        assert reference.transferred > len(reference.content)
        # The page counts each file's body and, as Chrome reports it, 300 bytes of headers.
        assert len(counted.content) < counted.transferred <= 3 * reference.transferred
        # Of a file that Chrome says has ended only once the page is read, the headers lack.
        assert abs(again.transferred - reference.transferred) <= 300

    run(scenario)


def test_the_place_is_looked_up_while_the_context_is_made(monkeypatch, commands):
    pytest.importorskip("curl_cffi", reason="the lookup needs no tab only with curl_cffi")

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/delay/400/geo"))
        made = {}

        async def watch():
            while "context" not in made:
                if "Target.createBrowserContext" in commands:
                    made["context"] = time.perf_counter()
                await asyncio.sleep(0.005)

        async with AsyncSession(timezone="auto", cookies={"mine": "yes"}) as session:
            await session.start()
            await session._engine.identity()
            commands.clear()
            watching = asyncio.ensure_future(watch())
            started = time.perf_counter()
            page = await session.get(origin.url("/"), evaluate=PROBE)
            await asyncio.wait_for(watching, 1)
        assert page.result == "Asia/Tokyo", "the tab got the place"
        assert made["context"] - started < 0.3, "the context did not wait for the answer"
        geo = origin.last["/delay/400/geo"]
        assert "cookie" not in geo, "the session's cookies stay out of the lookup"

    run(scenario)


PROBE = "Intl.DateTimeFormat().resolvedOptions().timeZone"
