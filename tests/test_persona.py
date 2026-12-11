"""What a session's pages say about the machine: screen, devices, timezone, language, GPU."""

import json
import re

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
    webgl: !!gl,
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
        # Chrome for Testing on Linux ARM64 has no WebGL at all: nothing to report then.
        assert seen["renderer"] == (profile.webgl_renderer if seen["webgl"] else None)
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


def test_geo_auto_takes_language_and_place_from_the_proxy(monkeypatch):
    where = """async () => {
      const coords = await new Promise((resolve, reject) =>
        navigator.geolocation.getCurrentPosition(p => resolve(p.coords), reject));
      return {timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
              languages: navigator.languages, latitude: coords.latitude};
    }"""

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        async with AsyncSession(mode="full", geo="auto") as session:
            seen = (await session.get(origin.url("/"), evaluate=f"({where})()")).result
            echo = (await session.get(origin.url("/headers"))).json()
            async with await session.open(origin.url("/")) as page:
                on_page = await page.evaluate(f"({where})()")
        assert (
            seen
            == on_page
            == {
                "timezone": "Asia/Tokyo",
                "languages": ["ja-JP", "ja"],
                "latitude": 35.69,
            }
        )
        assert echo["headers"]["accept-language"].startswith("ja-JP")
        assert origin.paths().count("/geo") == 1, "asked once for the proxy"
        with pytest.raises(ValueError, match="geo takes"):
            AsyncSession(geo="Tokyo")

    run(scenario)


def test_privacy_options_are_checked():
    with pytest.raises(ValueError):
        AsyncSession(privacy="maximum")
    with pytest.raises(TypeError):
        AsyncSession(fingerprint={"locale": "en-US"})
    with pytest.raises(ValueError):
        AsyncSession(timezone="  ")


PHONE = """async () => {
  const where = await new Promise((resolve, reject) =>
    navigator.geolocation.getCurrentPosition(p => resolve(p.coords), reject));
  const data = navigator.userAgentData;
  const hints = await data.getHighEntropyValues(['platform', 'model']);
  return {agent: navigator.userAgent, mobile: data.mobile, platform: hints.platform,
          touch: navigator.maxTouchPoints, coarse: matchMedia('(pointer: coarse)').matches,
          width: screen.width, ratio: devicePixelRatio,
          latitude: where.latitude, longitude: where.longitude};
}"""


def test_a_mobile_session_is_a_phone_where_it_says():
    async def scenario(origin):
        async with AsyncSession(mobile=True, geolocation=(52.52, 13.405)) as session:
            sent = (await session.get(origin.url("/headers"), mode="raw")).json()["headers"]
            assert "Android" in sent["user-agent"] and "Mobile Safari" in sent["user-agent"]
            assert sent["sec-ch-ua-mobile"] == "?1" and sent["sec-ch-ua-platform"] == '"Android"'
            page = await session.get(origin.url("/"), evaluate=f"({PHONE})()")
            phone = page.result
            assert phone["mobile"] is True and phone["platform"] == "Android"
            assert phone["touch"] > 0 and phone["coarse"] and phone["width"] < 500
            assert phone["ratio"] > 2
            assert (phone["latitude"], phone["longitude"]) == (52.52, 13.405)
            async with await session.open(origin.url("/")) as live:
                assert (await live.call(PHONE))["mobile"] is True
            with pytest.raises(ValueError):
                await session.get(origin.url("/"), mode="http")
        async with AsyncSession() as desktop:
            agent = await (await desktop.open(origin.url("/"))).evaluate("navigator.userAgent")
            assert "Mobile" not in agent

    run(scenario)


def test_workers_report_the_same_profile_as_their_page():
    # A page script could compare: the worker said the server's own CPU count.
    from dataclasses import replace

    profile = replace(Fingerprint.generate(1), hardware_concurrency=3)

    async def scenario(origin):
        async with AsyncSession(fingerprint=profile) as session:
            for _ in range(2):  # The second time on a reused tab.
                page = await session.get(origin.url("/worker"), wait_for="#seen:not(:empty)")
                seen = json.loads(re.search(r'<pre id="seen">(.*?)</pre>', page.text)[1])
                assert seen["page"][0] == 3 and seen["worker"] == seen["page"], seen
            async with await session.open(origin.url("/worker")) as live:
                await live.wait_for("#seen:not(:empty)")
                seen = json.loads(await live.text("#seen"))
                assert seen["worker"] == seen["page"], seen

    run(scenario)


def test_a_place_is_asked_once_for_every_session_of_the_process(monkeypatch):
    # A proxy checker opens a session per proxy: what one session learnt, the next one knows.
    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        for _ in range(2):
            async with AsyncSession(geo="auto") as session:
                seen = (await session.get(origin.url("/"), mode="fast", evaluate=PROBE)).result
                assert seen["timezone"] == "Asia/Tokyo"
        assert origin.paths().count("/geo") == 1

    run(scenario)


def test_a_dead_proxy_fails_at_once_with_geo_auto(monkeypatch):
    import time

    from helpers import closed_port
    from leanpage import ProxyError

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        proxy = f"http://127.0.0.1:{closed_port()}"
        async with AsyncSession(geo="auto", proxy=proxy, timeout=20) as session:
            started = time.monotonic()
            with pytest.raises(ProxyError):
                await session.get(origin.url("/"), mode="fast")
            assert time.monotonic() - started < 8, "not after a lookup per service"

    run(scenario)
