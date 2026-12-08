"""What a session's pages say about the machine: screen, devices, timezone, language, GPU."""

import pytest

import leanpage.engine as engine_module
from helpers import run
from leanpage import AsyncSession, Fingerprint

PROBE = r"""(async () => {
  const gl = document.createElement('canvas').getContext('webgl');
  const info = gl && gl.getExtension('WEBGL_debug_renderer_info');
  const getParameter = WebGLRenderingContext.prototype.getParameter;
  const options = Intl.DateTimeFormat().resolvedOptions();
  return {
    renderer: info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : null,
    native: Function.prototype.toString.call(getParameter),
    name: getParameter.name,
    timezone: options.timeZone,
    locale: options.locale,
    languages: navigator.languages,
    cores: navigator.hardwareConcurrency,
    memory: navigator.deviceMemory,
    screen: [screen.width, screen.height],
    window: [innerWidth, innerHeight],
    devices: (await navigator.mediaDevices.enumerateDevices()).map(d => d.kind).sort(),
  };
})()"""


def test_plain_sessions_look_like_a_desktop():
    async def scenario(origin):
        async with AsyncSession(mode="full") as session:
            seen = (await session.get(origin.url("/"), evaluate=PROBE)).result
            assert seen["screen"] == [1920, 1080]
            assert seen["devices"] == ["audioinput", "audiooutput", "videoinput"]
            assert seen["native"] == "function getParameter() { [native code] }"

    run(scenario)


def test_the_screen_is_full_size_without_the_newer_flag(monkeypatch):
    # Chromium before ~130 ignores --screen-info and reports 800x600, less than the window.
    old = tuple(arg for arg in engine_module.LEAN_ARGS if not arg.startswith("--screen-info"))
    monkeypatch.setattr(engine_module, "LEAN_ARGS", old)

    async def scenario(origin):
        async with AsyncSession(mode="full") as session:
            first = (await session.get(origin.url("/"), evaluate=PROBE)).result
            narrow = await session.get(origin.url("/"), evaluate=PROBE, viewport=(800, 600))
            again = (await session.get(origin.url("/"), evaluate=PROBE)).result
            assert first["screen"] == narrow.result["screen"] == again["screen"] == [1920, 1080]
            assert narrow.result["window"] == [800, 600]
            assert again["window"] == first["window"], "the window size comes back"

    run(scenario)


def test_privacy_gives_a_consistent_profile():
    profile = Fingerprint.generate(5)

    async def scenario(origin):
        async with AsyncSession(mode="full", privacy=True, seed=5) as session:
            seen = (await session.get(origin.url("/"), evaluate=PROBE)).result
            echo = (await session.get(origin.url("/headers"))).json()
            async with await session.open(origin.url("/")) as page:
                on_page = await page.evaluate(PROBE)
        assert seen["renderer"] == profile.webgl_renderer
        assert seen["native"] == "function getParameter() { [native code] }"
        assert seen["name"] == "getParameter"
        assert seen["timezone"] == profile.timezone and seen["locale"] == profile.locale
        assert seen["languages"] == profile.languages
        assert seen["cores"] == profile.hardware_concurrency
        assert seen["memory"] == profile.device_memory
        assert seen["screen"] == [profile.width, profile.height]
        assert echo["headers"]["accept-language"].startswith(profile.locale)
        assert on_page == seen, "pages from open() say the same"

    run(scenario)


def test_timezone_and_locale_alone():
    async def scenario(origin):
        async with AsyncSession(mode="full", timezone="Asia/Tokyo", locale="ja-JP") as session:
            seen = (await session.get(origin.url("/"), evaluate=PROBE)).result
            echo = (await session.get(origin.url("/headers"))).json()
        assert seen["timezone"] == "Asia/Tokyo" and seen["locale"] == "ja-JP"
        assert seen["languages"] == ["ja-JP", "ja"]
        assert echo["headers"]["accept-language"].startswith("ja-JP")

    run(scenario)


def test_auto_timezone_is_looked_up_once_per_proxy(monkeypatch):
    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        async with AsyncSession(mode="full", timezone="auto") as session:
            first = (await session.get(origin.url("/"), evaluate=PROBE)).result
            second = (await session.get(origin.url("/"), evaluate=PROBE)).result
            async with await session.open(origin.url("/")) as page:
                on_page = await page.evaluate(PROBE)
        assert first["timezone"] == second["timezone"] == on_page["timezone"] == "Asia/Tokyo"
        assert origin.paths().count("/geo") == 1

    run(scenario)


def test_privacy_options_are_checked():
    with pytest.raises(ValueError):
        AsyncSession(privacy="maximum")
    with pytest.raises(TypeError):
        AsyncSession(fingerprint={"locale": "en-US"})
    with pytest.raises(ValueError):
        AsyncSession(timezone="  ")
