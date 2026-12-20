"""An HTTP proxy's login through the relay: sent with the first request, the first tunnel
opened ahead, a refusal known before the page loads."""

import asyncio
import contextlib
import os
import socket
import struct
import sys
import tempfile
from pathlib import Path

import pytest

import leanpage
from leanpage import AsyncSession, ProxyError
from leanpage import engine as engine_module
from leanpage import relay as relay_module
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
        ahead = self.owner._aheads.get(self.context)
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
