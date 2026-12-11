"""Fast-mode sessions in a browser whose pages never request images or web fonts."""

import pytest

import leanpage
from helpers import run
from leanpage import AsyncSession
from leanpage import engine as engine_module


@pytest.fixture
def configure():
    saved = engine_module.options()
    yield leanpage.configure
    engine_module._options = saved


def test_a_fast_session_never_requests_images(configure):
    configure(imageless=True)

    async def scenario(origin):
        async with AsyncSession() as session:
            page = await session.get(origin.url("/shop"), wait_for="#data")
            assert 'id="data"' in page.text
            assert session._engine.imageless
        assert not [path for path in origin.paths() if "pixel.png" in path]

    run(scenario)


def test_a_session_that_needs_images_moves_to_an_ordinary_browser(configure):
    configure(imageless=True)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/cookie"))
            first = session._engine
            assert first.imageless
            shot = await session.get(origin.url("/picture"), screenshot=True)
            assert shot.screenshot and not session._engine.imageless
            assert "/pixel.png" in origin.paths(), "the picture's image was loaded"
            echo = (await session.get(origin.url("/headers"))).json()
            assert "sid=" in echo["headers"].get("cookie", ""), "its cookies came along"
            async with await session.open(origin.url("/headers")) as page:
                assert "sid=" in await page.text()
            assert session._engine is not first and not first.alive

    run(scenario)


def test_learning_chromes_headers_needs_no_second_browser(configure):
    # mode="http" learns the headers from a page of leanpage's own on the session's browser.
    pytest.importorskip("curl_cffi", reason='mode="http" needs curl_cffi')
    configure(imageless=True)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/"))
            assert session._engine.imageless
            assert (await session.get(origin.url("/headers"), mode="http")).status_code == 200
            assert len(leanpage.stats()) == 1, "one browser, the one without images"

    run(scenario)


def test_a_live_page_first_gets_an_ordinary_browser(configure):
    configure(imageless=True)

    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/headers")):
                assert not session._engine.imageless

    run(scenario)


def test_without_imageless_fast_sessions_block_images_as_before(configure):
    configure(imageless=False)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/shop"), wait_for="#data")
            assert not session._engine.imageless

    run(scenario)
