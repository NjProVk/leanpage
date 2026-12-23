"""An HTTP proxy's login through the relay: sent with the first request, the first tunnel
opened ahead, a refusal known before the page loads."""

import asyncio
import base64
import contextlib
import errno
import gc
import os
import socket
import struct
import sys
import tempfile
from pathlib import Path

import pytest

import leanpage
from helpers import closed_port
from leanpage import AsyncSession, ProxyError
from leanpage import engine as engine_module
from leanpage import relay as relay_module
from leanpage import session as session_module
from leanpage.proxy import Proxy
from leanpage.relay import Relay, key
from leanpage.tab import Tab
from servers import AuthProxy, Origin, self_signed_certificate

CONNECT_HEADERS = ["Host", "Proxy-Connection", "User-Agent", "Proxy-Authorization"]


@contextlib.contextmanager
def relay_setting(on: bool):
    saved = engine_module.options()
    leanpage.configure(proxy_relay=on)
    try:
        yield
    finally:
        engine_module._options = saved


def scenario_with(test, **proxy_options) -> None:
    """Run `test(secure, plain, proxy)` with an HTTPS origin, an HTTP one and a proxy."""

    async def wrapped():
        with tempfile.TemporaryDirectory(prefix="leanpage-cert-") as directory:
            certificate = self_signed_certificate(Path(directory))
            if certificate is None:
                pytest.skip("the openssl tool is not installed")
            secure = await Origin().start(certificate)
            plain = await Origin().start()
            proxy = await AuthProxy({"anna": "pw"}, **proxy_options).start()
            try:
                await test(secure, plain, proxy)
            finally:
                await proxy.close()
                await plain.close()
                await secure.close()

    asyncio.run(wrapped())


def connects(proxy: AuthProxy) -> list[list[tuple[str, str]]]:
    return [lines for _, method, _, lines in proxy.heads if method == "CONNECT"]


def test_the_login_goes_with_the_first_request_as_chromium_would_send_it():
    async def test(secure, plain, proxy):
        async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
            assert (await session.get(secure.url("/headers"))).status_code == 200
            assert (await session.get(plain.url("/headers"))).json()["headers"][
                "x-proxy-user"
            ] == "anna"
        assert proxy.challenges == 0, "the proxy never had to ask"
        tunnels = connects(proxy)
        assert tunnels and all([name for name, _ in lines] == CONNECT_HEADERS for lines in tunnels)
        agents = {value for lines in tunnels for name, value in lines if name == "User-Agent"}
        assert agents and not any("Headless" in agent for agent in agents)
        # An http:// page stays a request in absolute form, the login where Chromium puts it.
        (names,) = [
            [name for name, _ in lines]
            for _, method, target, lines in proxy.heads
            if method == "GET" and target.startswith("http://") and target.endswith("/headers")
        ]
        assert names[:3] == ["Host", "Proxy-Connection", "Proxy-Authorization"]

    with relay_setting(True):
        scenario_with(test, close_after_challenge=True)


def test_without_the_relay_chromium_logs_in_when_asked():
    async def test(secure, plain, proxy):
        async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
            assert (await session.get(secure.url("/headers"))).status_code == 200
        assert proxy.challenges >= 1
        assert not any("Proxy-Authorization" in dict(lines) for lines in connects(proxy)[:1])

    with relay_setting(False):
        scenario_with(test)


def test_the_first_tunnel_is_open_before_the_page_asks_for_it(monkeypatch):
    navigated: list[float] = []
    navigate = Tab.navigate

    async def noted(self):
        navigated.append(asyncio.get_running_loop().time())
        return await navigate(self)

    monkeypatch.setattr(Tab, "navigate", noted)

    async def test(secure, plain, proxy):
        async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
            assert (await session.get(secure.url("/headers"))).status_code == 200
        first = min(when for when, method, _, _ in proxy.heads if method == "CONNECT")
        assert first < navigated[0], "the tunnel was asked for before the page"

    with relay_setting(True):
        scenario_with(test, delay=0.1)


def test_a_proxy_that_takes_another_login_is_answered_by_chromium_through_the_relay():
    async def test(secure, plain, proxy):
        async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
            assert (await session.get(secure.url("/headers"))).status_code == 200
            assert (await session.get(plain.url("/headers"))).json()["headers"][
                "x-proxy-user"
            ] == "anna"
        assert proxy.challenges >= 1
        answers = [dict(lines).get("Proxy-Authorization", "") for lines in connects(proxy)]
        assert any(answer.startswith("Digest ") for answer in answers)

    with relay_setting(True):
        scenario_with(test, digest=True)


def test_a_dead_proxy_or_a_refused_login_ends_the_request_before_the_page_loads(monkeypatch):
    prepare, navigate = Tab.prepare, Tab.navigate
    navigated: list[str] = []

    async def slow(self, plan, identity):  # The proxy's answer comes first.
        _, ahead = self.owner._aheads.get(self.context, (None, None))
        if ahead is not None:  # Windows tries a refused connection again for 2 s.
            await asyncio.wait([ahead], timeout=10)
        return await prepare(self, plan, identity)

    async def noted(self):
        navigated.append(self.plan.url)
        return await navigate(self)

    monkeypatch.setattr(Tab, "prepare", slow)
    monkeypatch.setattr(Tab, "navigate", noted)

    async def test(secure, plain, proxy):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed = probe.getsockname()[1]
        dead = f"http://anna:pw@127.0.0.1:{closed}"
        async with AsyncSession(proxy=dead, verify=False, retry=0) as session:
            with pytest.raises(ProxyError, match="ERR_PROXY_CONNECTION_FAILED.*cannot connect"):
                await session.get(secure.url("/headers"))
        wrong = proxy.url("anna").replace(":pw@", ":nope@")
        async with AsyncSession(proxy=wrong, verify=False, retry=0) as session:
            with pytest.raises(ProxyError, match=r"rejected the credentials \(407\)"):
                await session.get(secure.url("/headers"))
            assert not session._contexts, "the context went with the request"
        assert navigated == []
        assert proxy.challenges == 1, "asked once, and never again"

    with relay_setting(True):
        scenario_with(test)


def test_a_refusal_later_than_the_tab_ends_the_request_before_the_page_loads(monkeypatch):
    navigated: list[str] = []
    navigate = Tab.navigate

    async def noted(self):
        navigated.append(self.plan.url)
        return await navigate(self)

    monkeypatch.setattr(Tab, "navigate", noted)

    async def test(secure, plain, proxy):
        async with AsyncSession() as keeper:
            await keeper.start()
            await keeper.get(plain.url("/headers"))
            navigated.clear()
            wrong = proxy.url("anna").replace(":pw@", ":nope@")
            async with AsyncSession(proxy=wrong, verify=False, retry=0) as session:
                with pytest.raises(ProxyError, match=r"rejected the credentials \(407\)"):
                    await session.get(secure.url("/headers"))
            assert navigated == [], "Chromium showed no page of its own for it"
            async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
                page = await session.get(secure.url("/headers"))
        assert page.status_code == 200 and page.timings["navigate"] >= 0.2

    with relay_setting(True):
        scenario_with(test, delay=0.5)


def test_a_page_does_not_wait_for_the_tunnel_to_another_site():
    # Two requests of a new session at once: the proxy never answers for the first one's site.
    async def silent(_reader, _writer):
        await asyncio.sleep(60)

    async def test(secure, plain, proxy):
        nowhere = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = nowhere.sockets[0].getsockname()[1]
        opened = proxy._host

        async def connect(host, wanted):
            if int(wanted) == port:  # The proxy goes on trying.
                await asyncio.sleep(60)
            return await asyncio.open_connection(opened(host), wanted)

        proxy.connect = connect
        async with AsyncSession() as keeper:
            await keeper.start()
            async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
                first = asyncio.ensure_future(session.get(f"https://127.0.0.1:{port}/"))
                await asyncio.sleep(0)
                started = asyncio.get_running_loop().time()
                pages = [session.get(secure.url("/headers")), session.get(plain.url("/headers"))]
                for page in await asyncio.gather(*pages):
                    assert page.status_code == 200
                assert asyncio.get_running_loop().time() - started < 6
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        nowhere.close()

    with relay_setting(True):
        scenario_with(test)


def test_the_relay_is_on_where_it_can_tell_whose_a_connection_is(monkeypatch):
    monkeypatch.delenv("LEANPAGE_PROXY_RELAY", raising=False)
    assert engine_module.Options().proxy_relay is sys.platform.startswith("linux")
    monkeypatch.setenv("LEANPAGE_PROXY_RELAY", "0")
    assert engine_module.Options().proxy_relay is False
    monkeypatch.setenv("LEANPAGE_PROXY_RELAY", "1")
    assert engine_module.Options().proxy_relay is True


def test_the_login_goes_where_chromium_puts_it():
    relay = Relay(Proxy.parse("http://u:p@h:1"))
    tunnel = relay._signed(
        [("Host", "a:443"), ("Proxy-Connection", "keep-alive"), ("User-Agent", "x")]
    )
    assert [name for name, _ in tunnel] == CONNECT_HEADERS
    request = relay._signed(
        [("Host", "a"), ("Proxy-Connection", "keep-alive"), ("Accept", "*/*")], request=True
    )
    assert [name for name, _ in request] == [
        "Host",
        "Proxy-Connection",
        "Proxy-Authorization",
        "Accept",
    ]
    own = [("Host", "a:443"), ("Proxy-Authorization", "Digest x")]
    assert relay._signed(own) is own, "Chromium's own answer goes on as it is"
    assert key("[::1]", 443) == ("::1", 443) and key("Example.COM", 443) == ("example.com", 443)
    assert key("пример.рф", 443) == ("xn--e1afmkfd.xn--p1ai", 443)


def test_a_refused_tunnel_is_forgotten_through_whatever_waited_for_it():
    async def scenario():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed = probe.getsockname()[1]
        relay = Relay(Proxy.parse(f"http://u:p@127.0.0.1:{closed}"))

        async def waited():  # As a session waits while the browser is still starting.
            return await relay.ahead("example.com", 443)

        for forget in ("itself", "its waiter"):
            ahead = relay.ahead("example.com", 443)
            waiter = asyncio.ensure_future(waited())
            await asyncio.wait([ahead, waiter], timeout=10)
            assert isinstance(waiter.exception(), relay_module.RelayError)
            relay.discard(ahead if forget == "itself" else waiter)
            again = relay.ahead("example.com", 443)
            assert again is not ahead, f"forgotten through {forget}: the next try asks again"
            again.cancel()
            relay.discard(again)
        await relay.close()

    asyncio.run(scenario())


def test_a_tunnel_passes_bytes_both_ways_and_what_came_before_it():
    async def scenario():
        accepted: asyncio.Queue = asyncio.Queue()
        server = await asyncio.start_server(
            lambda reader, writer: accepted.put_nowait((reader, writer)), "127.0.0.1", 0
        )
        port = server.sockets[0].getsockname()[1]
        client = await asyncio.open_connection("127.0.0.1", port)
        near = await accepted.get()  # The relay's side of Chromium's connection.
        far = await asyncio.open_connection("127.0.0.1", port)
        site = await accepted.get()
        client[1].write(b"early")  # Read into the stream before the tunnel stands.
        await asyncio.sleep(0.1)
        tunnel = asyncio.ensure_future(relay_module._tunnel(near, far))
        assert await asyncio.wait_for(site[0].readexactly(5), 5) == b"early"
        body = os.urandom(4 << 20)  # More than any buffer holds: the sender is slowed down.
        site[1].write(body)
        assert await asyncio.wait_for(client[0].readexactly(len(body)), 10) == body
        client[1].write_eof()
        assert await asyncio.wait_for(site[0].read(), 5) == b""  # The end passes too.
        site[1].close()
        await asyncio.wait_for(tunnel, 5)
        assert await asyncio.wait_for(client[0].read(), 5) == b""
        client[1].close()
        # A far side that ended, or was reset, before the tunnel stood.
        for reset in (False, True):
            client = await asyncio.open_connection("127.0.0.1", port)
            near = await accepted.get()
            far = await asyncio.open_connection("127.0.0.1", port)
            site = await accepted.get()
            if reset:
                linger = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
                site[1].get_extra_info("socket").setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, linger
                )
            site[1].transport.abort()
            await asyncio.sleep(0.1)
            tunnel = asyncio.ensure_future(relay_module._tunnel(near, far))
            assert await asyncio.wait_for(client[0].read(), 5) == b""
            client[1].close()  # An end passes on and waits for the other one; a reset does not.
            await asyncio.wait_for(tunnel, 5)
        server.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("spoken", ["http", "socks"])
def test_a_connection_to_a_proxy_that_never_answers_goes_with_its_relay(spoken):
    # A session closes while a script of its page still waits for the proxy: each such
    # connection left open would bring a checker of thousands of proxies to its limit of files.
    async def scenario():
        open_: list[asyncio.StreamWriter] = []

        async def silent(reader, writer):
            open_.append(writer)
            with contextlib.suppress(ConnectionError):
                while await reader.read(65536):
                    pass
            open_.remove(writer)
            writer.close()

        proxy = await asyncio.start_server(silent, "127.0.0.1", 0)
        port = proxy.sockets[0].getsockname()[1]
        relay = Relay(Proxy.parse(f"http://anna:pw@127.0.0.1:{port}"))
        ours = int((await relay.start()).rsplit(":", 1)[1])
        clients = []
        for n in range(3):
            reader, writer = await asyncio.open_connection("127.0.0.1", ours)
            clients.append(writer)
            if spoken == "http":
                writer.write(f"CONNECT site{n}.test:443 HTTP/1.1\r\n\r\n".encode())
            else:
                writer.write(b"\x05\x01\x00")
                await reader.readexactly(2)
                name = f"site{n}.test".encode()
                writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + b"\x01\xbb")
        while len(open_) < 3:
            await asyncio.sleep(0.01)
        await relay.close()
        for _ in range(100):
            if not open_:
                break
            await asyncio.sleep(0.01)
        assert not open_, f"{len(open_)} connection(s) to the proxy left open"
        for writer in clients:
            writer.close()
        proxy.close()

    asyncio.run(scenario())


def test_a_machine_out_of_files_does_not_make_a_proxy_a_dead_one(monkeypatch):
    async def none_left(*_, **__):
        raise OSError(errno.EMFILE, "Too many open files")

    async def scenario():
        relay = Relay(Proxy.parse("http://anna:pw@127.0.0.1:9"))
        monkeypatch.setattr(relay_module.asyncio, "open_connection", none_left)
        with pytest.raises(relay_module.RelayError) as failed:
            await relay.ahead("site.test", 443)
        error = session_module._proxy_failure(failed.value, "https://site.test/")
        assert not isinstance(error, ProxyError) and "Too many open files" in str(error)
        await relay.close()

    asyncio.run(scenario())


def test_a_request_hears_when_its_turn_for_a_tab_is_near():
    async def scenario():
        engine = engine_module.Engine(asyncio.get_running_loop())
        engine.slots = engine_module._Slots(2, engine._returned)
        await engine.take_slot("a")
        await engine.take_slot("b")  # Both tabs in use.
        now = engine.loop.time()
        engine._turns.clear()
        engine._turns.extend(now - 8 + 2 * n for n in range(5))  # A turn every 2 s, just now.
        heard: list[str] = []
        first = asyncio.ensure_future(
            engine.take_slot("c", near=lambda: heard.append("c"), lead=1.0)
        )
        second = asyncio.ensure_future(
            engine.take_slot("d", near=lambda: heard.append("d"), lead=1.0)
        )
        await asyncio.sleep(0.2)
        assert heard == [], "the first in line is 2 s from its turn"
        await asyncio.sleep(1.1)
        assert heard == ["c"], "a second later it is a second from it; the next one 3 s"
        engine.slots.release()  # The first gets its tab; the other is first in line now.
        await asyncio.wait_for(first, 1)
        await asyncio.sleep(0.3)
        assert heard == ["c"]
        await asyncio.sleep(1.0)
        assert heard == ["c", "d"] and not second.done()
        engine.slots.release()
        await asyncio.wait_for(second, 1)

    asyncio.run(scenario())


def test_a_queue_at_the_start_does_not_open_every_tunnel_at_once():
    async def scenario():
        engine = engine_module.Engine(asyncio.get_running_loop())
        engine.slots = engine_module._Slots(2, engine._returned)
        await engine.take_slot("a")
        await engine.take_slot("b")  # Both free at once: no pace of tabs coming free in that.
        heard: list[str] = []
        queued = [
            asyncio.ensure_future(engine.take_slot(name, near=lambda n=name: heard.append(n)))
            for name in "cdefg"
        ]
        await asyncio.sleep(0.4)
        assert heard == [], "nothing is known yet of when their turns come"
        for task in queued:
            task.cancel()
        await asyncio.gather(*queued, return_exceptions=True)

    asyncio.run(scenario())


def test_with_tabs_taken_the_tunnel_opens_before_the_tab():
    async def test(secure, plain, proxy):
        proxy.users = {"ann": "pw", "bob": "pw"}
        url = lambda user: f"http://{user}:pw@127.0.0.1:{proxy.port}"  # noqa: E731
        answered: list[float] = []

        async def check(user: str, after: float):
            await asyncio.sleep(after)
            async with AsyncSession(proxy=url(user), verify=False) as session:
                await session.get(secure.url("/headers"))
                answered.append(asyncio.get_running_loop().time())  # Its tab is free again.

        async with AsyncSession() as keeper:  # One browser for all, as a checker keeps it.
            await keeper.start()
            engine = keeper._engine
            now = engine.loop.time()  # A turn every 0.1 s: the next in line is about to go.
            engine._turns.extend(now - 0.4 + n / 10 for n in range(5))
            await asyncio.gather(check("ann", 0), check("bob", 0.05))
        second = base64.b64encode(b"bob:pw").decode()
        tunnels = [
            when
            for when, method, _, lines in proxy.heads
            if method == "CONNECT" and ("Proxy-Authorization", f"Basic {second}") in lines
        ]
        # The second session's tunnel went while the first one still had the only tab.
        assert tunnels and min(tunnels) < answered[0] - 0.1

    saved = engine_module.options()
    leanpage.configure(proxy_relay=True, max_pages=1)
    try:
        scenario_with(test, delay=0.2)
    finally:
        engine_module._options = saved


def test_requests_of_a_new_session_at_once_share_one_relay(monkeypatch):
    # The tunnel to the first page opens before the request has its context, and so for both
    # requests at once: a relay each would leave one listening with nobody to close it.
    started: list[Relay] = []
    start = Relay.start

    async def noted(self):
        started.append(self)
        return await start(self)

    monkeypatch.setattr(Relay, "start", noted)

    async def test(secure, plain, proxy):
        async with AsyncSession(proxy=proxy.url("anna"), verify=False) as session:
            pages = [session.get(secure.url("/headers")), session.get(secure.url("/state"))]
            assert [page.status_code for page in await asyncio.gather(*pages)] == [200, 200]
        assert len(started) == 1
        assert started[0]._server is None, "closed with its session"

    with relay_setting(True):
        scenario_with(test, delay=0.05)


def test_a_relay_whose_request_is_cancelled_as_it_starts_does_not_go_on_listening():
    def listening() -> list:
        # Not isinstance(): it follows a weak reference, to something gone maybe.
        servers = [o for o in gc.get_objects() if type(o) is asyncio.base_events.Server]
        return [server for server in servers if server.is_serving()]

    async def scenario():
        before = len(listening())
        for turns in range(8):  # At every point of its start.
            session = AsyncSession(proxy="http://anna:pw@127.0.0.1:9")
            starting = asyncio.ensure_future(session._relay(session._proxy))
            for _ in range(turns):
                await asyncio.sleep(0)
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
            await session.close()
            await asyncio.gather(*(relay.close() for relay in session._relays.values()))
            assert len(listening()) == before, f"left listening when cancelled after {turns} turns"

    asyncio.run(scenario())


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_a_dead_proxy_is_a_proxy_error_to_every_request_at_once(scheme):
    async def scenario():
        dead = f"http://anna:pw@127.0.0.1:{closed_port()}"
        async with AsyncSession() as keeper:
            await keeper.start()
            for _ in range(3):
                async with AsyncSession(proxy=dead, verify=False, retry=0) as session:
                    pages = [session.get(f"{scheme}://site.test/{n}") for n in range(3)]
                    errors = await asyncio.gather(*pages, return_exceptions=True)
                for error in errors:
                    assert isinstance(error, ProxyError), repr(error)
                    assert "ERR_PROXY_CONNECTION_FAILED" in str(error)

    with relay_setting(True):
        asyncio.run(scenario())


@pytest.mark.parametrize("sooner", [False, True], ids=["after the request", "at once"])
@pytest.mark.parametrize("scheme", ["https", "http"])
def test_a_proxy_that_closes_in_place_of_an_answer_is_a_proxy_error(scheme, sooner):
    async def closes(reader, writer):
        if sooner:  # And resets it: the request may still be on its way.
            linger = struct.pack("HH" if sys.platform == "win32" else "ii", 1, 0)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        else:
            await reader.readuntil(b"\r\n\r\n")
        writer.close()

    async def scenario():
        proxy = await asyncio.start_server(closes, "127.0.0.1", 0)
        address = f"http://anna:pw@127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
        async with AsyncSession(proxy=address, retry=0) as session:
            for n in range(5):
                with pytest.raises(ProxyError):
                    await session.get(f"{scheme}://site.test/{n}")
        proxy.close()

    with relay_setting(True):
        asyncio.run(scenario())


def test_a_site_the_proxy_refuses_does_not_end_the_request_to_another(monkeypatch):
    # Both are the first of their session: they share its context, whose tunnel opened ahead
    # is the first one's.
    prepare = Tab.prepare

    async def slow(self, plan, identity):  # The proxy's answer comes meanwhile.
        await prepare(self, plan, identity)
        await asyncio.sleep(0.7 if plan.url.endswith("/headers") else 0.5)

    monkeypatch.setattr(Tab, "prepare", slow)

    async def test(secure, plain, proxy):
        proxy.blocked = (443,)
        async with AsyncSession() as keeper:
            await keeper.start()
            async with AsyncSession(proxy=proxy.url("anna"), verify=False, retry=0) as session:
                pages = [session.get("https://127.0.0.1/"), session.get(secure.url("/headers"))]
                refused, allowed = await asyncio.gather(*pages, return_exceptions=True)
        assert isinstance(refused, ProxyError) and "403" in str(refused)
        assert not isinstance(allowed, Exception), repr(allowed)
        assert allowed.status_code == 200

    with relay_setting(True):
        scenario_with(test, delay=0.25)
