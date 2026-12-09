"""`leanpage install` and how browsers are found, checked without downloading anything."""

import datetime
import sys
import zipfile

import pytest

import leanpage.cli as cli
import leanpage.install as install
from helpers import run
from leanpage import AsyncSession, Response
from leanpage.chromium import find_browser
from leanpage.engine import as_chrome

KEYS = ("linux64", "linux-arm64", "win64", "win32", "mac-x64", "mac-arm64")
LISTING = {
    "channels": {
        "Stable": {
            "version": "158.0.8127.107",
            "downloads": {
                kind: [
                    {"platform": key, "url": f"https://example.invalid/{kind}-{key}.zip"}
                    for key in KEYS
                ]
                for kind in ("chrome", "chromedriver", "chrome-headless-shell")
            },
        }
    }
}


def test_channels_resolve_to_this_machines_download(monkeypatch):
    monkeypatch.setattr(install, "_fetch_json", lambda url: LISTING)
    monkeypatch.setattr(install, "platform_key", lambda: "linux64")
    assert install.resolve("stable") == (
        "158.0.8127.107",
        "https://example.invalid/chrome-linux64.zip",
    )
    assert install.resolve("stable", shell=True) == (
        "158.0.8127.107",
        "https://example.invalid/chrome-headless-shell-linux64.zip",
    )
    with pytest.raises(ValueError):
        install.resolve("newest")


@pytest.mark.parametrize(
    "system, machine, key",
    [
        ("linux", "x86_64", "linux64"),
        ("linux", "aarch64", "linux-arm64"),
        ("linux", "arm64", "linux-arm64"),
        ("linux", "armv7l", None),  # 32-bit ARM: no builds.
        ("win32", "AMD64", "win64"),
        ("win32", "x86", "win32"),
        ("darwin", "arm64", "mac-arm64"),
        ("darwin", "x86_64", "mac-x64"),
    ],
)
def test_platform_keys(monkeypatch, system, machine, key):
    monkeypatch.setattr(install.sys, "platform", system)
    monkeypatch.setattr(install.platform, "machine", lambda: machine)
    assert install.platform_key() == key


def test_linux_arm_resolves_to_its_own_build(monkeypatch):
    monkeypatch.setattr(install, "_fetch_json", lambda url: LISTING)
    monkeypatch.setattr(install, "platform_key", lambda: "linux-arm64")
    assert install.resolve("stable")[1] == "https://example.invalid/chrome-linux-arm64.zip"
    assert install.executable_path("chrome", "linux-arm64") == "chrome-linux-arm64/chrome"
    assert (
        install.executable_path("chrome-headless-shell", "win64")
        == "chrome-headless-shell-win64/chrome-headless-shell.exe"
    )


def _archive(path, member: str) -> None:
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr(member, b"#!/bin/sh")


@pytest.mark.parametrize(
    "shell, member, folder",
    [
        (False, "chrome-linux-arm64/chrome", "chrome-158.0.8127.107-linux-arm64"),
        # Older ARM archives name their folder as the x64 ones do: it is renamed.
        (False, "chrome-linux64/chrome", "chrome-158.0.8127.107-linux-arm64"),
        (
            True,
            "chrome-headless-shell-linux-arm64/chrome-headless-shell",
            "chrome-headless-shell-158.0.8127.107-linux-arm64",
        ),
    ],
)
def test_install_unpacks_where_sessions_look(monkeypatch, tmp_path, shell, member, folder):
    monkeypatch.setenv("LEANPAGE_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(install, "_fetch_json", lambda url: LISTING)
    monkeypatch.setattr(install, "platform_key", lambda: "linux-arm64")
    fetched = []

    def download(url, target, say):
        fetched.append(url)
        _archive(target, member)

    monkeypatch.setattr(install, "_download", download)
    executable = install.install("stable", shell=shell, say=lambda text: None)
    kind = "chrome-headless-shell" if shell else "chrome"
    assert fetched == [f"https://example.invalid/{kind}-linux-arm64.zip"]
    assert executable == tmp_path / folder / install.executable_path(kind, "linux-arm64")
    assert executable.is_file()
    assert install.installed() == [("158.0.8127.107", executable)]
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(".")]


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

    # A headless shell counts too: the newest wins, and Chrome at the same version.
    for version in ("158.0.8127.107", "160.0.8195.19"):
        shell = install.executable_path("chrome-headless-shell", key)
        executable = tmp_path / f"chrome-headless-shell-{version}-{key}" / shell
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"")
    found = install.installed()
    assert [version for version, _ in found] == [
        "160.0.8195.19",
        "158.0.8127.107",
        "158.0.8127.107",
        "129.0.6668.58",
    ]
    assert "headless-shell" in found[0][1].name and "headless-shell" not in found[1][1].name


def test_the_install_command_passes_its_choices(monkeypatch, tmp_path, capsys):
    asked = []

    def fake(version, *, force=False, shell=False, say=print):
        asked.append((version, force, shell))
        return tmp_path / "chrome"

    monkeypatch.setattr(install, "install", fake)
    monkeypatch.setattr(cli, "missing_libraries", lambda executable: [])
    for argv in (["install"], ["install", "beta", "--shell", "--force"]):
        args = cli._parser().parse_args(argv)
        assert cli._install(args) == cli.EXIT_OK
    assert asked == [("stable", False, False), ("beta", True, True)]
    with pytest.raises(SystemExit):
        cli.main(["install", "--help"])
    assert "fingerprint differs" in " ".join(capsys.readouterr().out.split())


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
