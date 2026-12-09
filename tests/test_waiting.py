"""Reading a page early (stop_when) and once its DOM has settled (wait_until="settled")."""

import time

import pytest

from helpers import run
from leanpage import AsyncSession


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
