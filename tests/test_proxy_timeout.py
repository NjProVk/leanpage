"""proxy_timeout: how long a proxy may say nothing before the request ends with ProxyError."""

import asyncio
import contextlib
import time

import pytest

import leanpage
import leanpage.persona as persona
import leanpage.relay as relay_module
from helpers import run
from leanpage import AsyncSession, NavigationError, ProxyError, ProxyPool, RequestTimeout
from leanpage import engine as engine_module
from leanpage.proxy import Proxy
from leanpage.relay import Relay, Resolver
from servers import AuthProxy, SocksProxy
from test_httpmode import needs_curl
from test_proxy_relay import scenario_with

LIMIT = 0.5  # Seconds. Without one a proxy gets 15, and the place lookup through it 5.


@pytest.fixture(autouse=True)
def relayed():
    """HTTP proxies go through the relay on every system, as they do on Linux."""
    saved = engine_module.options()
    leanpage.configure(proxy_relay=True)
    yield
    engine_module._options = saved


@contextlib.asynccontextmanager
async def silent_proxy():
    """The address, without a scheme, of a proxy that takes connections and says nothing."""

    async def quiet(reader, writer):
        with contextlib.suppress(OSError):
            while await reader.read(65536):
                pass
        writer.close()

    server = await asyncio.start_server(quiet, "127.0.0.1", 0)
    try:
        yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()


async def refused(request) -> tuple[str, float]:
    """What the ProxyError that ends the request says, and how many seconds it took."""
    started = time.monotonic()
    with pytest.raises(ProxyError) as caught:
        await request
    return str(caught.value), time.monotonic() - started


@pytest.mark.parametrize("scheme", ["http", "socks5"])
def test_a_silent_proxy_ends_the_request_when_its_time_is_up(scheme):
    given = (
        ({"proxy_timeout": LIMIT}, {}),
        ({"timeout": (LIMIT, 20)}, {}),  # As requests and curl_cffi take it.
        ({}, {"proxy_timeout": LIMIT}),
        ({"proxy_timeout": 20}, {"timeout": (LIMIT, 20)}),  # The request's own wins.
    )

    async def scenario():
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            proxy = f"{scheme}://anna:pw@{address}"
            for of_session, of_request in given:
                async with AsyncSession(proxy=proxy, **of_session) as session:
                    said, took = await refused(session.get("https://site.test/", **of_request))
                assert "did not answer within 0.5 s" in said, (of_session, of_request)
                assert LIMIT - 0.1 < took < 6, (of_session, of_request)
            async with AsyncSession(proxy=proxy, proxy_timeout=5) as session:
                with pytest.raises(RequestTimeout, match="within 0.5 s"):  # That one is shorter.
                    await session.get("https://site.test/", timeout=0.5)

    asyncio.run(scenario())


def test_a_timeout_before_the_proxys_own_names_the_tunnel():
    async def scenario():
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            async with AsyncSession(proxy=f"http://{address}", proxy_timeout=20) as session:
                # Long enough for a slow machine to have the tab ready meanwhile.
                with pytest.raises(RequestTimeout, match="had not opened a tunnel to the site"):
                    await session.get("https://site.test/", timeout=3)

    asyncio.run(scenario())


def test_a_socks_proxy_is_asked_for_an_http_page_and_a_live_one_too():
    async def scenario():
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            proxy = f"socks5://anna:pw@{address}"
            async with AsyncSession(proxy=proxy, proxy_timeout=LIMIT) as session:
                said, took = await refused(session.get("http://site.test/"))
                assert "did not answer within 0.5 s" in said and took < 6
                started = time.monotonic()
                with pytest.raises(NavigationError, match="ERR_SOCKS"):
                    await session.open("http://site.test/")
                assert time.monotonic() - started < 6

    asyncio.run(scenario())


def test_a_proxy_that_answers_in_time_is_not_cut_off():
    # Its answer to CONNECT takes a second. The page behind it takes longer than the limit.
    async def test(secure, plain, proxy):
        async with AsyncSession() as keeper:
            await keeper.start()
            options = {"proxy": proxy.url("anna"), "verify": False}
            async with AsyncSession(**options, proxy_timeout=2) as session:
                started = time.monotonic()
                assert (await session.get(secure.url("/headers"))).status_code == 200
                assert time.monotonic() - started > 2
            async with AsyncSession(**options, proxy_timeout=0.6) as session:
                said, _ = await refused(session.get(secure.url("/headers")))
                assert "did not answer within 0.6 s" in said

    scenario_with(test, delay=0.5)


def test_connect_and_read_make_one_budget_as_before():
    async def scenario(origin):
        async with AsyncSession(timeout=(LIMIT, 19.5)) as session:

            def times(**options) -> tuple:
                plan = session._plan("GET", origin.url("/headers"), options)
                return plan.timeout, plan.proxy_timeout

            assert times() == (20.0, LIMIT)
            assert times(timeout=7) == (7.0, LIMIT)
            assert times(timeout=(1, 4)) == (5.0, 1.0)
            assert times(proxy_timeout=3) == (20.0, 3.0)
            # No proxy to be silent: a site that takes longer than that is waited for.
            page = await session.get(origin.url("/delay/1000/headers"))
            assert page.status_code == 200
            started = time.monotonic()
            with pytest.raises(RequestTimeout, match="within 2 s"):
                await session.get(origin.url("/hang"), timeout=(LIMIT, 1.5))
            assert time.monotonic() - started > 1.9

    run(scenario)


@pytest.mark.parametrize(
    "wrong", [{"proxy_timeout": 0}, {"proxy_timeout": -1}, {"timeout": (0, 5)}, {"timeout": (5,)}]
)
def test_times_that_make_no_sense_are_refused(wrong):
    with pytest.raises(ValueError, match="timeout"):
        AsyncSession(**wrong)
    with pytest.raises(ValueError, match="timeout"):
        AsyncSession()._plan("GET", "https://site.test/", wrong)


def test_the_same_limit_given_twice_must_be_the_same():
    AsyncSession(timeout=(3, 7), proxy_timeout=3)
    with pytest.raises(TypeError, match="same option"):
        AsyncSession(timeout=(3, 7), proxy_timeout=4)


@pytest.mark.parametrize("first", ["hasty", "patient"])
def test_a_request_s_own_limit_is_not_another_s(first):
    # Two requests of a new session at once, through one relay. The proxy takes a second to
    # reach one site and never reaches the other. The first one's tunnel opens ahead.
    async def test(secure, plain, proxy):
        async def connect(host, port):
            await asyncio.sleep(1.0 if port == secure.port else 60)
            return await asyncio.open_connection(host, port)

        proxy.connect = connect
        async with AsyncSession() as keeper:
            await keeper.start()
            async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
                nowhere = f"https://127.0.0.1:{plain.port}/"
                requests = {
                    "hasty": refused(session.get(nowhere, proxy_timeout=LIMIT)),
                    "patient": session.get(secure.url("/headers")),
                }
                order = sorted(requests, key=lambda name: name != first)
                answers = await asyncio.gather(*(requests[name] for name in order))
                found = dict(zip(order, answers, strict=True))
                assert not session._asked, "nothing is kept of requests that ended"
        said, took = found["hasty"]
        assert "did not answer within 0.5 s" in said and took < 6
        assert found["patient"].status_code == 200

    scenario_with(test)


def test_requests_to_one_site_at_once_get_the_longest_of_their_limits():
    # Chromium's connections there may serve any of them: none is cut before its own limit.
    session = AsyncSession(proxy="http://anna:pw@proxy.test:1", proxy_timeout=4)
    proxy, site = session._proxy, ("site.test", 443)
    limits = []

    def under_way(**options):
        return session._through(proxy, session._plan("GET", "https://Site.test/", options))

    with under_way(proxy_timeout=1), under_way(proxy_timeout=1):
        limits.append(session._limit_for(proxy, site))
        with under_way(proxy_timeout=2):
            limits.append(session._limit_for(proxy, site))
        with under_way():
            limits.append(session._limit_for(proxy, site))
        limits.append(session._limit_for(proxy, ("other.test", 443)))
        limits.append(session._limit_for(proxy, site))
    limits.append(session._limit_for(proxy, site))
    assert limits == [1, 2, 4, 4, 1, 4] and not session._asked


@contextlib.asynccontextmanager
async def proxy_of(client):
    """The address, a login in it, of a proxy whose connections `client` serves."""
    server = await asyncio.start_server(client, "127.0.0.1", 0)
    try:
        yield f"http://anna:pw@127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()


@pytest.mark.parametrize("way", ["closes", "far"])
def test_a_proxy_that_fails_two_sites_at_once_fails_both(way, monkeypatch):
    # The relay remembers the last failure alone: the other site's hides this one's.
    asked, both = [], asyncio.Event()
    connect = asyncio.open_connection

    async def closes(reader, writer):  # Unanswered, both at once.
        with contextlib.suppress(asyncio.IncompleteReadError):
            asked.append(await reader.readuntil(b"\r\n\r\n"))
            if len(asked) == 2:
                both.set()
            await both.wait()
        writer.close()

    async def scenario() -> None:
        async with proxy_of(closes) as address:

            async def far(host, port, **options):  # No connection to the proxy ever comes.
                if way == "far" and str(port) == address.rpartition(":")[2]:
                    await asyncio.sleep(60)
                return await connect(host, port, **options)

            monkeypatch.setattr(relay_module.asyncio, "open_connection", far)
            async with AsyncSession(proxy=address, retry=0, timeout=10, proxy_timeout=1) as session:
                pages = [session.get(f"http://{name}.test/") for name in ("one", "two")]
                errors = await asyncio.gather(*pages, return_exceptions=True)
        assert [type(error) for error in errors] == [ProxyError, ProxyError], errors

    asyncio.run(scenario())


def test_a_connection_chromium_gave_up_is_not_one_the_proxy_closed():
    # The first request's time is over, and Chromium closes its connection; the proxy then
    # closes its own. The second one is still waiting for the same slow site.
    async def patient(reader, writer):
        with contextlib.suppress(OSError):
            while await reader.read(65536):
                pass
        writer.close()

    async def scenario() -> None:
        async with proxy_of(patient) as address:
            async with AsyncSession(proxy=address, retry=0) as session:
                pages = [session.get("http://slow.test/", timeout=seconds) for seconds in (1, 3)]
                errors = await asyncio.gather(*pages, return_exceptions=True)
        assert [type(error) for error in errors] == [RequestTimeout, RequestTimeout], errors

    asyncio.run(scenario())


def test_no_tunnel_is_opened_for_a_session_that_has_closed(monkeypatch):
    # The browser is still starting: the tunnel waits for its User-Agent.
    known = asyncio.Event()
    identify = engine_module.Engine._identify

    async def late(chromium):
        await known.wait()
        return await identify(chromium)

    monkeypatch.setattr(engine_module.Engine, "_identify", staticmethod(late))

    async def scenario() -> None:
        proxy = await AuthProxy({"anna": "pw"}).start()
        async with AsyncSession() as keeper:
            starting = asyncio.ensure_future(keeper.start())
            session = AsyncSession(proxy=proxy.url("anna"))
            request = asyncio.ensure_future(session.get("https://127.0.0.1:9/"))
            for _ in range(500):
                if session._aheads:
                    break
                await asyncio.sleep(0.02)
            assert session._aheads, "its context is there, and the tunnel is wanted"
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
            await session.close()
            known.set()
            await starting
            await asyncio.sleep(0.3)
        await proxy.close()
        assert not proxy.heads, f"asked of the proxy after close(): {proxy.heads[0][1:3]}"

    asyncio.run(scenario())


def test_a_spare_context_keeps_to_the_limit_of_the_session_that_takes_it():
    leanpage.configure(spare_contexts=1)

    async def scenario():
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            for _ in range(200):
                if keeper._engine.spares:
                    break
                await asyncio.sleep(0.05)
            relay = keeper._engine.spares[0][0]
            async with AsyncSession(proxy=f"http://{address}", proxy_timeout=LIMIT) as session:
                said, took = await refused(session.get("https://site.test/"))
            assert "did not answer within 0.5 s" in said and took < 6
            assert relay.failure is not None, "the session took the spare context"

    asyncio.run(scenario())


def test_a_pool_goes_on_to_the_next_proxy_when_one_is_silent():
    async def test(secure, plain, proxy):
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            pool = ProxyPool([f"http://anna:pw@{address}", proxy.url("anna")], max_failures=1)
            options = {"retry": 1, "verify": False, "proxy_timeout": LIMIT}
            async with AsyncSession(proxy=pool, **options) as session:
                page = await session.get(secure.url("/headers"))
        assert page.status_code == 200 and page.attempts == 2
        silent, good = pool.stats()
        assert silent.failed == 1 and silent.resting > 0
        assert silent.last_error.startswith("ProxyError") and "within 0.5 s" in silent.last_error
        assert (good.succeeded, good.failed) == (1, 0)

    scenario_with(test)


@pytest.mark.parametrize("scheme", ["http", "socks4", "socks5"])
def test_a_proxy_without_a_login_gets_the_relay_for_the_session_s_limit(scheme):
    class Open(AuthProxy):
        def _user(self, method, headers):
            return "anyone"

    async def scenario(origin):
        alive = await (Open({}) if scheme == "http" else SocksProxy()).start()
        try:
            async with silent_proxy() as address, AsyncSession() as keeper:
                await keeper.start()
                async with AsyncSession(proxy=f"{scheme}://{address}", proxy_timeout=LIMIT) as s:
                    said, took = await refused(s.get("https://127.0.0.1:8443/"))
                    assert "did not answer within 0.5 s" in said and took < 6
                proxy = f"{scheme}://127.0.0.1:{alive.port}"
                for options in ({"proxy_timeout": 5}, {}):
                    async with AsyncSession(proxy=proxy, **options) as session:
                        page = await session.get(origin.url("/headers"))
                        assert page.status_code == 200
                        assert bool(session._relays) is bool(options), "Chromium's own without it"
                if scheme == "http":  # Asked for the page, as Chromium does, not for a tunnel.
                    assert {method for _, method, _ in alive.served} == {"GET"}
        finally:
            await alive.close()

    run(scenario)


def test_a_proxy_that_wants_a_login_nobody_gave_ends_the_same_through_the_relay():
    async def test(secure, plain, proxy):
        for options in ({}, {"proxy_timeout": 5}):
            async with AsyncSession(proxy=proxy.url(), verify=False, **options) as session:
                for site in (secure, plain):
                    said, _ = await refused(session.get(site.url("/headers")))
                    assert "wants a login (407)" in said

    scenario_with(test)


@needs_curl
def test_http_mode_gives_up_on_a_silent_proxy_and_waits_for_a_slow_site():
    async def scenario(origin):
        socks = await SocksProxy({"anna": "pw"}).start()
        try:
            async with silent_proxy() as address, AsyncSession() as keeper:
                await keeper.get(origin.url("/headers"), mode="http")  # Its headers are known.
                options = {"mode": "http", "proxy_timeout": LIMIT}
                for scheme in ("http", "socks5"):
                    proxy = f"{scheme}://anna:pw@{address}"
                    async with AsyncSession(proxy=proxy, **options) as session:
                        said, took = await refused(session.get("https://site.test/"))
                    assert "within 0.5 s" in said and "pw" not in said and took < 6
                async with AsyncSession(proxy=socks.url("socks5", "anna"), **options) as session:
                    page = await session.get(origin.url("/delay/1000/headers"))
                    assert page.status_code == 200
        finally:
            await socks.close()

    run(scenario)


@needs_curl
@pytest.mark.parametrize("tab", ["free", "taken", "of a new browser"])
def test_the_place_of_a_silent_proxy_is_not_waited_for(tab, monkeypatch):
    # Where the proxy sends from is asked through it too: its tunnel says first that it is
    # silent, also when the only tab is another's or learns the new browser's headers.
    monkeypatch.setattr(persona, "GEO_SERVICES", ())  # Only the stand-in: nothing outside.
    leanpage.configure(max_pages=1)

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        async with silent_proxy() as address, AsyncSession() as keeper:
            await keeper.start()
            if tab != "of a new browser":
                await keeper.get(origin.url("/headers"), mode="http")  # Its headers are known.
            others = []
            if tab == "taken":
                others.append(asyncio.ensure_future(keeper.get(origin.url("/delay/4000/headers"))))
                while keeper._engine.slots._value:
                    await asyncio.sleep(0.01)
            started = time.monotonic()
            options = {"timezone": "auto", "proxy_timeout": LIMIT}
            async with AsyncSession(proxy=f"http://anna:pw@{address}", **options) as session:
                said, _ = await refused(session.get("https://site.test/"))
            assert "did not answer within 0.5 s" in said
            assert time.monotonic() - started < 4.5, "with its session closed"
            for page in await asyncio.gather(*others):
                assert page.status_code == 200

    run(scenario)


@needs_curl
def test_a_refused_tunnel_ends_the_wait_for_the_place_without_a_limit_too(monkeypatch):
    monkeypatch.setattr(persona, "GEO_SERVICES", ())  # Only the stand-in: nothing outside.

    async def test(secure, plain, proxy):
        monkeypatch.setenv("LEANPAGE_GEO_URL", plain.url("/delay/4000/geo"))
        proxy.blocked = (443,)
        async with AsyncSession() as keeper:
            await keeper.get(plain.url("/headers"), mode="http")  # Its headers are known.
            async with AsyncSession(proxy=proxy.url("anna"), timezone="auto") as session:
                said, took = await refused(session.get("https://127.0.0.1/"))
        assert "403" in said and took < 3

    scenario_with(test, delay=0.3)  # The refusal comes once the tab waits for the place.


async def asked(relay: Relay, way: str) -> tuple[bytes, float]:
    """What a client of the relay, as Chromium is one, reads when it asks for site.test, and
    how many seconds later its connection ends."""
    reader, writer = await asyncio.open_connection("127.0.0.1", relay._port)
    asks = {
        "tunnel": b"CONNECT site.test:443 HTTP/1.1\r\nHost: site.test:443\r\n\r\n",
        "page": b"GET http://site.test/ HTTP/1.1\r\nHost: site.test\r\n\r\n",
        "socks": b"\x05\x01\x00\x05\x01\x00\x03\x09site.test\x01\xbb",
    }
    started = time.monotonic()
    writer.write(asks[way])
    if way == "tunnel":  # After a refusal the relay waits for another try.
        answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
    else:
        answer = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return answer, time.monotonic() - started


@pytest.mark.parametrize("way", ["tunnel", "page", "socks"])
def test_connecting_to_the_proxy_counts_in_its_time(way, monkeypatch):
    async def scenario():
        connect = asyncio.open_connection
        async with silent_proxy() as address:
            relay = Relay(Proxy.parse(f"http://anna:pw@{address}"), limit=lambda where: 1.0)
            await relay.start()

            async def far(host, port, **options):  # The proxy, 0.7 s away or not there at all.
                if port == relay.upstream.port:
                    await asyncio.sleep(60 if way == "page" else 0.7)
                return await connect(host, port, **options)

            monkeypatch.setattr(relay_module.asyncio, "open_connection", far)
            try:
                answer, took = await asked(relay, way)
            finally:
                await relay.close()
        # A page's own answer is not the proxy's alone: only its connection has that long.
        ended = {"tunnel": b"HTTP/1.1 502", "page": b"", "socks": b"\x05\x00\x05\x01"}
        assert answer[:12] == ended[way] or answer[:4] == ended[way]
        assert 0.9 < took < 1.6, "one limit for all of it"
        assert "did not answer within 1 s" in str(relay.failure[1])

    asyncio.run(scenario())


def test_names_looked_up_here_are_not_the_proxy_s_time(monkeypatch):
    async def scenario(origin):
        resolver = Resolver("127.0.0.1")

        async def slow(name, kind):
            await asyncio.sleep(1.0)
            return ["127.0.0.1"], 300

        monkeypatch.setattr(resolver, "_ask", slow)
        socks = await SocksProxy({"anna": "pw"}).start()
        relay = Relay(Proxy.parse(socks.url("socks5", "anna")), resolver, limit=lambda where: LIMIT)
        try:
            _, writer = await relay.ahead("shop.test", origin.port)
            writer.close()
            assert socks.served == [("anna", "127.0.0.1", origin.port)]
        finally:
            await relay.close()
            await socks.close()

    run(scenario)


def test_what_a_crawl_reads_for_itself_gets_the_same_times():
    given = []

    class Noted(AsyncSession):
        async def get(self, url, **options):
            given.append((options.get("timeout"), options.get("proxy_timeout")))
            return await super().get(url, **options)

    async def scenario(origin):
        async with Noted(mode="raw") as session:
            times = {"timeout": 20, "proxy_timeout": 3}
            crawl = session.crawl(origin.url("/site/"), robots=True, max_pages=1, **times)
            assert [page.status_code async for _, page in crawl] == [200]
        assert given and set(given) == {(20, 3)}

    run(scenario)
