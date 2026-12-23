"""mode="http": what the session's Chrome would send, sent without it, on one cookie jar."""

import asyncio
import re
import tempfile
import time
from pathlib import Path

import pytest

import leanpage
from helpers import Served, closed_port, run
from leanpage import AsyncSession, BrowserClosedError, NavigationError, Session, httpmode
from leanpage import engine as engine_module
from leanpage.httpmode import (
    _cookie_line,
    _referrer,
    _relation,
    _set_cookie,
    build,
    impersonation,
    languages,
)
from servers import Origin, Pages, self_signed_certificate


def _curl_version() -> tuple[int, ...]:
    try:
        import curl_cffi
    except ImportError:
        return (0,)
    return tuple(int(part) for part in re.findall(r"\d+", curl_cffi.__version__)[:2])


needs_curl = pytest.mark.skipif(_curl_version() < (0, 17), reason="needs curl_cffi 0.17+")


def lines(origin, path="/headers"):
    return list(origin.last[path].lines)


@needs_curl
def test_an_address_typed_in_goes_out_as_chrome_sends_it():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/headers"), mode="raw")
            chrome = lines(origin)
            response = await session.get(origin.url("/headers?again"), mode="http")
        assert response.mode == "http" and response.status_code == 200
        assert response.json()["method"] == "GET"
        assert lines(origin) == chrome

    run(scenario)


@needs_curl
def test_a_scripts_fetch_goes_out_as_chrome_sends_it():
    async def scenario(origin):
        page_url = origin.url("/article")
        async with AsyncSession() as session:
            async with await session.open(page_url) as page:
                await page.evaluate("fetch('/headers', {headers: {'X-Token': 't'}})")
            chrome = lines(origin)
            await session.get(
                origin.url("/headers"), mode="http", fetch_from=page_url, headers={"X-Token": "t"}
            )
            assert lines(origin) == chrome
            async with await session.open(page_url) as page:
                await page.evaluate(
                    "fetch('/headers', {method: 'POST', headers: {'Content-Type': "
                    "'application/json'}, body: JSON.stringify({a: 1, b: 'ü'})})"
                )
            chrome = lines(origin)
            echo = await session.post(
                origin.url("/headers"), json={"a": 1, "b": "ü"}, mode="http", fetch_from=page_url
            )
        assert lines(origin) == chrome
        assert echo.json()["body"] == '{"a":1,"b":"ü"}'  # As JSON.stringify writes it.

    run(scenario)


@needs_curl
def test_a_cross_origin_fetch_sends_the_preflight_chrome_sends():
    async def scenario(origin):
        page_url = origin.url("/article")
        target = origin.url("/headers", host="localhost")  # Another site, the same server.
        options = (
            "{method: 'PUT', headers: {'Content-Type': 'application/json', 'X-Token': 't'},"
            " body: '{}'}"
        )
        async with AsyncSession() as session:
            async with await session.open(page_url) as page:
                await page.evaluate(f"fetch('{target}', {options}).catch(() => null)")
            chrome = [(method, path) for method, path in origin.hits if path == "/headers"]
            assert chrome == [("OPTIONS", "/headers")]  # The test server allows no CORS.
            preflight = lines(origin)
            with pytest.raises(NavigationError, match="refused the CORS preflight"):
                await session.request(
                    "PUT", target, data=b"{}", mode="http", fetch_from=page_url,
                    headers={"Content-Type": "application/json", "X-Token": "t"},
                )  # fmt: skip
        assert lines(origin) == preflight
        assert [method for method, path in origin.hits if path == "/headers"] == ["OPTIONS"] * 2

    run(scenario)


@needs_curl
def test_the_browser_and_http_mode_share_one_cookie_jar():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/cookie"), mode="http")
            jar = {cookie["name"]: cookie["value"] for cookie in await session.get_cookies()}
            await session.get(origin.url("/headers"), mode="raw")
            assert origin.last["/headers"]["cookie"] == f"sid={jar['sid']}"
            await session.get(origin.url("/cookie?browser"), mode="raw")
            jar = {cookie["name"]: cookie["value"] for cookie in await session.get_cookies()}
            await session.get(origin.url("/headers?again"), mode="http")
            assert origin.last["/headers"]["cookie"] == f"sid={jar['sid']}"

    run(scenario)


@needs_curl
def test_http_mode_reads_the_jar_again_only_after_a_change(monkeypatch):
    from leanpage.cdp import CDP

    reads = []
    original = CDP.send

    async def send(self, method, params=None, *args, **kwargs):
        if method == "Storage.getCookies" and params and "browserContextId" in params:
            reads.append(method)
        return await original(self, method, params, *args, **kwargs)

    monkeypatch.setattr(CDP, "send", send)

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/headers?1"), mode="http")
            await session.get(origin.url("/headers?2"), mode="http")
            assert len(reads) == 1, "nothing changed the jar: it was not read again"
            await session.get(origin.url("/cookie"), mode="http")  # Set-Cookie: changed.
            await session.get(origin.url("/headers?3"), mode="http")
            jar = {cookie["name"]: cookie["value"] for cookie in await session.get_cookies()}
            assert origin.last["/headers"]["cookie"] == f"sid={jar['sid']}"
            await session.get(origin.url("/cookie?browser"), mode="raw")  # A tab changed it.
            await session.get(origin.url("/headers?4"), mode="http")
            jar = {cookie["name"]: cookie["value"] for cookie in await session.get_cookies()}
            assert origin.last["/headers"]["cookie"] == f"sid={jar['sid']}"

    run(scenario)


@needs_curl
def test_requests_at_the_same_time_count_their_own_bytes():
    async def scenario(origin):
        async with AsyncSession() as session:
            slow, quick = origin.url("/delay/400/shop"), origin.url("/static-list")
            alone = [(await session.get(url, mode="http")).transferred for url in (slow, quick)]
            together = await asyncio.gather(
                session.get(slow, mode="http"), session.get(quick, mode="http")
            )
        # One request's bytes must not end up in the other's count.
        for single, both in zip(alone, (answer.transferred for answer in together), strict=True):
            assert abs(both - single) < 100, (alone, [answer.transferred for answer in together])

    run(scenario)


@needs_curl
def test_redirects_are_followed_one_hop_at_a_time():
    async def scenario(origin):
        async with AsyncSession() as session:
            response = await session.get(origin.url("/chain/3"), mode="http")
            first = await session.get(origin.url("/chain/3"), mode="http", follow_redirects=False)
        assert response.status_code == 200 and response.url == origin.url("/chain/0")
        assert [hop.status_code for hop in response.history] == [301, 307, 302]
        assert first.status_code == 301 and first.headers["location"] == "/chain/2"

    run(scenario)


@needs_curl
def test_a_critical_client_hint_is_asked_for_again_as_chrome_does():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/critical"), mode="http")
            assert origin.paths().count("/critical") == 2
            assert origin.last["/critical"]["sec-ch-ua-arch"]
            await session.get(origin.url("/headers"), mode="http")
            assert origin.last["/headers"]["sec-ch-ua-arch"]  # The site asked for it before.

    run(scenario)


@needs_curl
def test_https_over_http1_goes_out_as_chrome_sends_it():
    async def scenario(origin):
        with tempfile.TemporaryDirectory(prefix="leanpage-cert-") as directory:
            certificate = self_signed_certificate(Path(directory))
            if certificate is None:
                pytest.skip("the openssl tool is not installed")
            secure = await Origin().start(certificate)
            try:
                async with AsyncSession(verify=False, cookies={"a": "1", "b": "2"}) as session:
                    await session.get(secure.url("/headers"), mode="raw")
                    chrome = lines(secure)
                    # Unknown, a site is taken to speak HTTP/2, with a field per cookie.
                    await session.get(secure.url("/headers?first"), mode="http")
                    assert ("Cookie", "b=2") in lines(secure)
                    await session.get(secure.url("/headers?again"), mode="http")
                    assert lines(secure) == chrome
                async with AsyncSession(verify=False, cookies={"a": "1", "b": "2"}) as session:
                    await session.get(secure.url("/headers?seen"), mode="fast")
                    await session.get(secure.url("/headers?after"), mode="http")
                    assert lines(secure) == chrome  # Chrome told which protocol it spoke.
            finally:
                await secure.close()

    run(scenario)


@needs_curl
def test_http_mode_refuses_what_needs_a_page_and_fails_like_a_page_load():
    async def scenario(origin):
        async with AsyncSession(retry=0) as session:
            with pytest.raises(ValueError, match="wait_for needs a rendered page"):
                await session.get(origin.url("/"), mode="http", wait_for="body")
            with pytest.raises(ValueError, match='fetch_from is for mode="http"'):
                await session.get(origin.url("/"), fetch_from=origin.url("/"))
            with pytest.raises(NavigationError, match="ERR_CONNECTION_REFUSED"):
                await session.get(f"http://127.0.0.1:{closed_port()}/", mode="http")

    run(scenario)


@needs_curl
def test_http_mode_goes_through_the_sessions_proxy():
    with Served(users={"user": "secret"}) as (origin, proxy):
        with Session(proxy=proxy.url("user")) as session:
            response = session.get(origin.url("/headers"), mode="http")
    assert response.status_code == 200 and response.mode == "http"
    assert ("user", "GET", origin.url("/headers")) in proxy.served


# The rules, without a browser.


def test_languages_are_written_as_chrome_writes_them():
    assert languages("de-DE,de") == "de-DE,de;q=0.9"
    assert languages("fr-CH, fr;q=0.9, en;q=0.8") == "fr-CH,fr;q=0.9,en;q=0.8"
    many = languages(",".join(f"l{index}" for index in range(12)))
    assert many.endswith("l9;q=0.1,l10;q=0.1,l11;q=0.1")


def test_cookies_go_where_chrome_sends_them():
    jar = [
        {"name": "strict", "value": "1", "domain": "shop.test", "path": "/", "sameSite": "Strict"},
        {"name": "lax", "value": "2", "domain": ".shop.test", "path": "/"},
        {"name": "none", "value": "3", "domain": "shop.test", "path": "/", "sameSite": "None",
         "secure": True},
        {"name": "deep", "value": "4", "domain": "shop.test", "path": "/cart"},
        {"name": "other", "value": "5", "domain": "elsewhere.test", "path": "/"},
        {"name": "old", "value": "6", "domain": "shop.test", "path": "/", "expires": 1.0},
    ]  # fmt: skip
    url = "https://shop.test/cart/items"
    assert _cookie_line(jar, url, "all") == "deep=4; strict=1; lax=2; none=3"
    assert _cookie_line(jar, url, "lax") == "deep=4; lax=2; none=3"
    assert _cookie_line(jar, url, "none") == "none=3"
    assert _cookie_line(jar, "http://shop.test/", "all") == "strict=1; lax=2"
    assert _cookie_line(jar, "https://www.shop.test/", "all") == "lax=2"


def test_set_cookie_is_refused_where_chrome_refuses_it():
    url = "https://shop.test/a/b"
    assert _set_cookie("sid=1; Path=/; Secure; HttpOnly; SameSite=Lax", url) == {
        "name": "sid",
        "value": "1",
        "path": "/",
        "url": "https://shop.test/",
        "secure": True,
        "httpOnly": True,
        "sameSite": "Lax",
    }
    assert _set_cookie("a=1", url)["path"] == "/a"
    assert _set_cookie("a=1; Domain=shop.test", url)["domain"] == ".shop.test"
    assert _set_cookie("a=1; Domain=other.test", url) is None
    assert _set_cookie("a=1; Domain=test", url) is None
    assert _set_cookie("a=1; Secure", "http://shop.test/") is None
    assert _set_cookie("a=1; SameSite=None", url) is None
    assert _set_cookie("__Host-a=1; Secure; Path=/; Domain=shop.test", url) is None
    assert _set_cookie("__Host-a=1; Secure; Path=/", url) is not None
    assert (
        _set_cookie("a=1; Max-Age=0; Expires=Wed, 21 Oct 2099 07:28:00 GMT", url)["expires"]
        <= time.time()
    )
    assert _set_cookie("a=1; Expires=Wed, 21-Oct-2099 07:28:00 GMT", url)["expires"] > 4e9


def test_referer_and_fetch_site_follow_chromes_default_policy():
    assert _referrer("https://a.test/p?q=1", "https://a.test/x") == "https://a.test/p?q=1"
    assert _referrer("https://a.test/p", "https://b.test/") == "https://a.test/"
    assert _referrer("https://a.test/p", "http://a.test/") is None
    assert _relation("https://www.a.test/", "https://api.a.test/") == "same-site"
    assert _relation("https://a.co.uk/", "https://b.co.uk/") == "cross-site"
    assert _relation("https://a.test/", "https://a.test/x", "cross-site") == "cross-site"


def test_headers_are_written_per_protocol_as_chrome_writes_them():
    template = [
        ("Host", "h"),
        ("Connection", "keep-alive"),
        ("sec-ch-ua", "x"),
        ("sec-ch-ua-arch", '"x86"'),
        ("User-Agent", "agent"),
        ("Accept-Language", "en"),
        ("Cookie", "c=0"),
    ]
    values = {"cookie": "a=1; b=2", "accept-language": "de"}
    added = [("X-Own", "1")]
    http2, order = build(template, values, added, frozenset(), h1=False, priority="u=0, i")
    assert http2 == [
        ("Connection", "keep-alive"),  # curl leaves it out over HTTP/2 by itself.
        ("sec-ch-ua", "x"),
        ("User-Agent", "agent"),
        ("Accept-Language", "de"),
        ("Cookie", "a=1"),
        ("Cookie", "b=2"),
        ("X-Own", "1"),
        ("priority", "u=0, i"),
    ]
    assert order == "host,connection,sec-ch-ua,user-agent,accept-language,cookie,x-own,priority"
    hinted = frozenset({"sec-ch-ua-arch"})
    http1, _ = build(template, values, [], hinted, h1=True, priority="u=0, i")
    assert ("sec-ch-ua-arch", '"x86"') in http1 and ("Cookie", "a=1; b=2") in http1
    assert all(name != "priority" for name, _ in http1)


@needs_curl
def test_the_tls_profile_is_the_newest_not_newer_than_chrome():
    for major in (158, 131, 120):
        profile = impersonation(major)
        assert profile.startswith("chrome") and int(profile[len("chrome") :]) <= major


@needs_curl
def test_http_mode_ignores_proxies_the_environment_names(monkeypatch):
    dead = f"http://127.0.0.1:{closed_port()}"  # Chromium ignores these; so must curl.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, dead)

    async def scenario(origin):
        async with AsyncSession() as session:
            answer = await session.get(origin.url("/headers"), mode="http")
        assert answer.status_code == 200

    run(scenario)


@needs_curl
def test_a_session_keeps_a_bounded_number_of_clients(monkeypatch):
    monkeypatch.setattr(httpmode, "_CLIENTS_KEPT", 3)
    users = {f"u{n}": "pw" for n in range(6)}

    with Served(users=users) as (origin, proxy):

        async def scenario():
            async with AsyncSession(proxy=[proxy.url(user) for user in users]) as session:
                for _ in range(8):  # Each proxy in turn, the first ones once more.
                    page = await session.get(origin.url("/headers"), mode="http")
                    assert page.status_code == 200
                assert len(session._http._clients) == 3 and not session._http._working

        asyncio.run(scenario())
        asked = [user for user, _, target in proxy.served if target.endswith("/headers")]
        assert len(asked) == 8 and set(asked) == set(users)


@needs_curl
@pytest.mark.parametrize("path", ["/hang", "/half"])
def test_an_http_mode_request_ends_with_its_session(path):
    # curl_cffi ends what is under way when its client closes as if it had been answered.
    asked = asyncio.Event()

    async def hang(writer) -> None:
        asked.set()
        await asyncio.sleep(30)

    async def half(writer) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5000\r\n\r\nhalf of it")
        await writer.drain()
        await asyncio.sleep(0.3)
        await hang(writer)

    async def scenario() -> None:
        async with Pages({"/hang": hang, "/half": half}) as site:
            session = AsyncSession(mode="http", timeout=10)
            request = asyncio.ensure_future(session.get(site.url(path)))
            await asyncio.wait_for(asked.wait(), 20)
            await session.close()
            with pytest.raises(BrowserClosedError):
                response = await request
                pytest.fail(f"answered: {response!r} {response.text!r}")

    asyncio.run(scenario())


@needs_curl
def test_a_request_that_outlives_its_browser_keeps_its_cookies_in_the_next(monkeypatch):
    # It holds no tab, so a browser due for replacement does not wait for it.
    saved = engine_module.options()
    leanpage.configure(recycle_after=2)

    async def scenario():
        replaced = asyncio.Event()

        async def cookie(writer):  # Answers only once there is another browser.
            await replaced.wait()
            head = "HTTP/1.1 200 OK\r\nSet-Cookie: sid=1; Path=/\r\nContent-Length: 2\r\n\r\n"
            writer.write(f"{head}ok".encode())

        async with (
            Pages({"/page": (200, {}, "page"), "/cookie": cookie}) as site,
            AsyncSession(retry=0) as session,
        ):

            def asked() -> int:
                return [target for _, target, _, _ in site.seen].count("/cookie")

            await session.get(site.url("/page"), mode="http")  # Its headers are learnt.
            engine = session._engine
            first = engine.generation
            asking = asyncio.ensure_future(session.get(site.url("/cookie"), mode="http"))
            while not asked():
                await asyncio.sleep(0.01)
            while engine.generation == first:
                await session.get(site.url("/page"), mode="status")
            assert not asking.done()
            replaced.set()
            assert (await asking).status_code == 200
            assert [cookie["name"] for cookie in await session.get_cookies()] == ["sid"]
            assert asked() == 1, "the site was asked once"

    try:
        asyncio.run(scenario())
    finally:
        engine_module._options = saved
