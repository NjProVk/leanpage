"""`leanpage install` and how browsers are found, checked without downloading anything."""

import datetime
import sys

import pytest

import leanpage.install as install
from helpers import run
from leanpage import AsyncSession, Response
from leanpage.chromium import find_browser
from leanpage.engine import as_chrome

LISTING = {
    "channels": {
        "Stable": {
            "version": "158.0.8127.107",
            "downloads": {
                "chrome": [
                    {"platform": key, "url": f"https://example.invalid/{key}.zip"}
                    for key in ("linux64", "win64", "win32", "mac-x64", "mac-arm64")
                ]
            },
        }
    }
}


def test_channels_resolve_to_this_machines_download(monkeypatch):
    monkeypatch.setattr(install, "_fetch_json", lambda url: LISTING)
    monkeypatch.setattr(install, "platform_key", lambda: "linux64")
    assert install.resolve("stable") == ("158.0.8127.107", "https://example.invalid/linux64.zip")
    with pytest.raises(ValueError):
        install.resolve("newest")


def test_installed_browsers_come_before_the_systems(monkeypatch, tmp_path):
    monkeypatch.setenv("LEANPAGE_BROWSERS_PATH", str(tmp_path))
    monkeypatch.delenv("LEANPAGE_EXECUTABLE", raising=False)
    key = install.platform_key()
    if key is None:
        pytest.skip("no Chrome for Testing builds for this machine")
    for version in ("129.0.6668.58", "158.0.8127.107"):
        executable = tmp_path / f"chrome-{version}-{key}" / install._EXECUTABLES[key]
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"")
    (tmp_path / "chrome-999.0.0.0-other").mkdir()  # Another platform's: ignored.
    found = install.installed()
    assert [version for version, _ in found] == ["158.0.8127.107", "129.0.6668.58"]
    assert find_browser() == str(found[0][1])


def test_outdated_browsers_are_named():
    today = datetime.date(2026, 12, 8)
    assert install.expected_major(today) == 158
    assert "version 129" in install.outdated("Mozilla/5.0 Chrome/129.0.0.0 Safari", today)
    assert install.outdated("Mozilla/5.0 Chrome/155.0.0.0 Safari", today) is None
    assert install.outdated("curl/8", today) is None


def test_chrome_for_testing_gets_chromes_brands():
    # Real Chrome: 129 lists Google Chrome first, 158 lists it last.
    assert as_chrome([{"brand": "Not=A?Brand", "version": "8"},
                      {"brand": "Chromium", "version": "129"}]) == [
        {"brand": "Google Chrome", "version": "129"},
        {"brand": "Not=A?Brand", "version": "8"},
        {"brand": "Chromium", "version": "129"},
    ]  # fmt: skip
    assert [brand["brand"] for brand in as_chrome(
        [{"brand": "Not.A/Brand", "version": "24"}, {"brand": "Chromium", "version": "158"}]
    )] == ["Chromium", "Not.A/Brand", "Google Chrome"]  # fmt: skip
    edge = [{"brand": "Microsoft Edge", "version": "158"}, {"brand": "Chromium", "version": "158"},
            {"brand": "Not.A/Brand", "version": "24"}]  # fmt: skip
    assert as_chrome(edge) == edge


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="ldd and deb.deps are Linux's")
def test_system_packages_come_from_the_archive(tmp_path):
    executable = tmp_path / "chrome"
    executable.write_bytes(b"")
    (tmp_path / "deb.deps").write_text("libnss3 (>= 2:3.35)\nlibgbm1\n\n")
    assert install.system_packages(executable) == ["libnss3 (>= 2:3.35)", "libgbm1"]


def test_titles():
    page = Response("u", 200, {"content-type": "text/html"}, "", 0.0)
    assert page.title is None
    assert Response("u", 200, {}, "<title>A &amp; B</title>", 0.0).title == "A & B"
    data = Response("u", 200, {"content-type": "application/json"}, '"<title>x</title>"', 0.0)
    assert data.title is None

    async def scenario(origin):
        async with AsyncSession() as session:
            assert (await session.get(origin.url("/form"))).title == "Form & Co"
            assert (await session.get(origin.url("/form"), mode="raw")).title == "Form & Co"
            assert (await session.get(origin.url("/form"), mode="status")).title is None

    run(scenario)
