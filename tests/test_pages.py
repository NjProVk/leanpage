"""Live pages: clicks, typing, forms, dialogs and frames, from sessions and from Browser."""

import pytest

from helpers import TEMP, Served, run
from leanpage import AsyncSession, LeanpageError, Session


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
    await page.press(None, "Control+a")  # The focus is still in #name.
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
