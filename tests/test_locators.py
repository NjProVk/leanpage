"""Selectors beyond CSS: text=, role=, xpath=, and the refs of page.outline()."""

import pytest

from helpers import Served, run
from leanpage import AsyncSession, JavaScriptError, Session
from leanpage.locators import parse_role, query


def test_css_selectors_are_left_exactly_as_they_were():
    assert query("#save") == 'document.querySelector("#save")'
    assert query("ul > li", every=True) == 'document.querySelectorAll("ul > li")'


def test_role_selectors_are_checked_before_anything_is_sent():
    assert parse_role('role=button[name="Save draft"]') == (
        "button",
        "save draft",
        "exact",
        {},
    )
    assert parse_role("role=heading[level=2][name*='pri']") == (
        "heading",
        "pri",
        "contains",
        {"level": 2},
    )
    assert parse_role("role=checkbox[checked]")[3] == {"checked": True}
    assert parse_role("role=checkbox[checked=false]")[3] == {"checked": False}
    for wrong in ("role=", "role=button[", 'role=button[name="x"', "role=button[colour=red]"):
        with pytest.raises(ValueError):
            parse_role(wrong)


def test_text_role_and_xpath_find_elements_on_a_live_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/locators")) as page:
                # text=: visible elements, the innermost that holds the text; case and spacing
                # do not count, unless the text is quoted, which asks for all of it exactly.
                assert await page.count("text=save") == 1, "the hidden button does not count"
                assert await page.count('text="Save"') == 0
                assert await page.count('text="Save draft"') == 1
                await page.click("text=Save draft")
                assert await page.text("#out") == "saved"
                await page.click("text=Log in")  # An input button's text is its value.
                assert await page.text("#out") == "login"
                assert await page.text("text=two") == "Two"

                # role=: the role a screen reader announces, and the accessible name.
                await page.click('role=button[name="Close dialog"]')
                assert await page.text("#out") == "closed"
                assert await page.count("role=button") == 3, "save, close, send; not hidden ones"
                await page.fill('role=textbox[name="email address"]', "me@example.com")
                assert await page.value("#email") == "me@example.com"
                await page.check("role=checkbox[name='I agree']")
                assert await page.evaluate("agree.checked")
                assert await page.text("role=heading[level=2]") == "Prices"
                assert await page.texts("role=listitem") == ["One", "Two"]
                assert await page.attribute("role=link[name*=home]", "href") == "/x"
                assert await page.value("role=combobox[name=Size]") == "Large"

                # xpath=, or a selector that starts with //.
                assert await page.text("xpath=//ul/li[2]") == "Two"
                assert await page.texts("//ul/li") == ["One", "Two"]
                assert await page.count("xpath=//button") == 3, "as CSS: hidden ones too"
                with pytest.raises(JavaScriptError):
                    await page.count("xpath=//[")

                # Waiting works the same way.
                await page.wait_for("text=Arrived later", visible=True, timeout=5)
                await page.wait_for("text=nowhere", hidden=True, timeout=1)
                with pytest.raises(TimeoutError):
                    await page.wait_for("role=button[name=Nowhere]", timeout=0.3)

    run(scenario)


def test_locators_work_in_frames():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/form")) as page:
                frame = await page.frame("#same")
                await frame.fill("role=textbox", "framed")
                await frame.click("text=Press")
                assert await frame.text("xpath=//*[@id='said']") == "inner:framed"

    run(scenario)


def test_an_outline_lists_what_can_be_used_with_refs_that_act():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/locators")) as page:
                await page.fill("#email", "me@example.com")
                outline = await page.outline()
                lines = outline.splitlines()
                assert lines[0] == '@e1 link "Home"'
                assert "# Account" in lines and "## Prices" in lines
                assert '@e2 button "Save draft"' in lines
                assert '@e3 button "Close dialog"' in lines
                assert '@e4 textbox "Email address" value="me@example.com"' in lines
                assert '@e5 textbox "Password" filled' in lines, "never the password itself"
                assert '@e6 button "Log in"' in lines
                assert '@e7 checkbox "I agree"' in lines
                assert '@e8 combobox "Size" value="Large" options="Small | Large"' in lines
                assert "Decor" not in outline and "ghost" not in outline, "hidden: left out"
                assert len(outline) < 600, "a few hundred characters for a small page"

                await page.click("@e3")
                assert await page.text("#out") == "closed"
                await page.fill("@e4", "you@example.com")
                assert await page.value("#email") == "you@example.com"
                await page.check("@e7")
                assert '@e7 checkbox "I agree" checked' in (await page.outline()).splitlines()
                assert await page.select("@e8", label="Small") == ["Small"]
                assert await page.text("@e2") == "Save\n  draft"
                assert await page.count("@e1") == 1

                # The page's own scripts cannot see the refs.
                assert (
                    await page.evaluate(
                        "Object.getOwnPropertyNames(window).some(n => n.includes('leanpage'))"
                    )
                    is False
                )

                await page.wait_for("text=Arrived later")  # Added 300 ms after the load.
                short = await page.outline(limit=2)
                assert short.splitlines()[-1].startswith("… 7 more")
                await page.goto(origin.url("/locators"))
                with pytest.raises(JavaScriptError, match="outline"):
                    await page.click("@e3", timeout=2)

    run(scenario)


def test_frames_have_outlines_of_their_own():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/form")) as page:
                frame = await page.frame("#same")
                outline = await frame.outline()
                assert outline.splitlines()[:2] == ["@e1 textbox", '@e2 button "Press"']
                await frame.fill("@e1", "by ref")
                await frame.click("@e2")
                assert await frame.text("#said") == "inner:by ref"

    run(scenario)


def test_blocking_pages_have_outlines():
    with Served() as origin:
        with Session() as session:
            with session.open(origin.url("/locators")) as page:
                page.wait_for("text=Arrived later")  # Added 300 ms after the load.
                lines = page.outline(limit=1).splitlines()
                assert lines[0] == '@e1 link "Home"' and lines[-1].startswith("… 8 more")
                page.click("@e1")


def test_frames_are_found_by_any_selector():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/form")) as page:
                same = await page.frame("xpath=//iframe[@name='same']")
                assert same.name == "same"
                await same.fill("#field", "found")
                await same.click("text=Press")
                assert await same.text("#said") == "inner:found"

    run(scenario)


def test_a_frame_found_before_its_document_has_come_knows_its_name():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/slow-frame")) as page:
                frame = await page.frame("iframe")
                assert frame.name == "slow"
                await frame.wait_for("#said")
                assert frame.url.endswith("/delay/1500/inner")

    run(scenario)


def test_text_in_scripts_and_styles_is_not_page_text():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/locators")) as page:
                # Only the page's <script> says this; <body> holds it in textContent alone.
                assert await page.count("text=setTimeout") == 0
                assert await page.count("text=Account") == 1

    run(scenario)
