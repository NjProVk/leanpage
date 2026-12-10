"""More than HTML: script results, screenshots, PDFs, viewport, CSS selectors."""

import struct

import pytest

from helpers import Served, run
from leanpage import AsyncSession, JavaScriptError, LeanpageError, Session


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return struct.unpack(">II", data[16:24])


def test_evaluate_returns_values_and_reports_errors():
    async def scenario(origin):
        async with AsyncSession() as session:
            response = await session.get(
                origin.url("/"),
                wait_for="#js",
                evaluate="({title: document.title, paragraphs: document.querySelectorAll('p').length})",
            )
            assert response.result == {"title": "Origin", "paragraphs": 2}
            # A promise is awaited; a change the script makes shows in the returned HTML.
            changed = await session.get(
                origin.url("/"),
                evaluate="new Promise(done => setTimeout(() => {"
                " document.body.setAttribute('data-touched', 'yes'); done(42); }, 50))",
            )
            assert changed.result == 42 and 'data-touched="yes"' in changed.text
            assert (await session.get(origin.url("/"))).result is None
            with pytest.raises(JavaScriptError, match="boom"):
                await session.get(origin.url("/"), evaluate="(() => { throw new Error('boom') })()")
            with pytest.raises(JavaScriptError):
                await session.get(origin.url("/"), evaluate="this is not javascript")

    run(scenario)


def test_screenshot_pdf_and_viewport():
    async def scenario(origin):
        async with AsyncSession(viewport=(800, 600)) as session:
            plain = await session.get(origin.url("/picture"), wait_until="networkidle")
            assert plain.screenshot is None and plain.pdf is None
            assert "/pixel.png" not in origin.paths(), "images are blocked for ordinary loads"

            shot = await session.get(
                origin.url("/picture"),
                screenshot=True,
                evaluate="[innerWidth, innerHeight, document.title]",
            )
            assert png_size(shot.screenshot) == (800, 600)
            assert shot.result == [800, 600, "image 1"], "a screenshot loads the images"
            assert "/pixel.png" in origin.paths()

            whole = await session.get(origin.url("/tall"), screenshot="full")
            width, height = png_size(whole.screenshot)
            assert width == 800 and height >= 3000

            wide = await session.get(origin.url("/tall"), screenshot=True, viewport=(1024, 400))
            assert png_size(wide.screenshot) == (1024, 400)

            document = await session.get(origin.url("/tall"), pdf=True)
            assert document.pdf[:5] == b"%PDF-" and len(document.pdf) > 1000
            assert document.status_code == 200 and "tall" in document.text

            with pytest.raises(LeanpageError, match="no visible element matches"):
                await session.get(origin.url("/"), screenshot="everything")  # A selector.

        # Fast mode reads content early, but a picture still waits for the loaded page.
        async with AsyncSession(mode="fast") as fast:
            picture = await fast.get(
                origin.url("/picture"), screenshot=True, evaluate="document.title"
            )
            assert picture.result == "image 1" and png_size(picture.screenshot)[0] > 0

    run(scenario)
    with pytest.raises(ValueError):
        AsyncSession(viewport=(0, 600))


def test_blocking_capture_and_css_selectors():
    with Served() as origin:
        with Session() as session:
            response = session.get(origin.url("/"), wait_for="#js", screenshot=True)
            assert png_size(response.screenshot)[0] > 0
            pytest.importorskip("selectolax", reason='needs pip install "leanpage[parse]"')
            assert response.css_first("#static").text() == "static"
            assert [node.attributes["id"] for node in response.css("p")] == ["static", "js"]
            assert response.css_first("#missing") is None


def test_screenshots_of_elements_in_other_formats_and_pdf_options():
    import re

    def media_box(pdf: bytes) -> tuple[float, float]:
        found = re.search(rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)", pdf)
        return float(found[1]), float(found[2])

    async def scenario(origin):
        async with AsyncSession(viewport=(800, 600)) as session:
            element = await session.get(origin.url("/"), screenshot="p")
            width, height = png_size(element.screenshot)
            assert 0 < height < 600, "only the element"
            jpeg = await session.get(
                origin.url("/"), screenshot={"area": "full", "format": "jpeg", "quality": 40}
            )
            assert jpeg.screenshot[:3] == b"\xff\xd8\xff"
            sharp = await session.get(origin.url("/"), screenshot={"scale": 2})
            assert png_size(sharp.screenshot) == (1600, 1200)
            printed = await session.get(
                origin.url("/tall"),
                pdf={"format": "A4", "landscape": True, "margin": "1cm", "footer": "<span></span>"},
            )
            wide, tall = media_box(printed.pdf)
            assert printed.pdf[:5] == b"%PDF-" and wide > tall, "A4, turned"
            for wrong in ({"format": "gif"}, {"format": "png", "quality": 5}, 5):
                with pytest.raises(ValueError):
                    await session.get(origin.url("/"), screenshot=wrong)
            with pytest.raises(ValueError, match="pdf format"):
                await session.get(origin.url("/"), pdf={"format": "B7"})
            async with await session.open(origin.url("/")) as page:
                webp = await page.screenshot(selector="p", format="webp", quality=60)
                assert webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
                letter = await page.pdf(format="Letter")
                assert letter[:5] == b"%PDF-" and media_box(letter) == (612, 792)

    run(scenario)
