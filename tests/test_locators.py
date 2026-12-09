"""Selectors beyond CSS: text=, role= and xpath=."""

import pytest

from helpers import run
from leanpage import AsyncSession, JavaScriptError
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
