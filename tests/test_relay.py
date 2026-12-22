"""SOCKS logins, SOCKS4 and SOCKS4a, and DNS servers of one's own: the relay on 127.0.0.1."""

import asyncio
import errno
import os
import socket
import sys
import time

import pytest

import leanpage
import leanpage.relay as relay_module
from helpers import TEMP, Served, run
from leanpage import AsyncSession, NavigationError, ProxyError
from leanpage import engine as engine_module
from leanpage.proxy import Proxy
from leanpage.relay import Relay, Resolver, needed
from servers import DnsServer, SocksProxy
from test_httpmode import needs_curl

ECHO = "() => JSON.parse(document.body.innerText)"
LINUX = sys.platform.startswith("linux")


def test_only_what_chromium_cannot_do_goes_through_the_relay():
    dns = Resolver("1.1.1.1")
    assert not needed(None, None)
    assert needed(None, dns)
    assert not needed(Proxy.parse("http://u:p@h:1"), None)
    assert not needed(Proxy.parse("http://h:1"), dns)  # An HTTP proxy looks names up itself.
    assert not needed(Proxy.parse("socks5://h:1"), None)
    assert not needed(Proxy.parse("socks4://h:1"), None)
    assert needed(Proxy.parse("socks5://u:p@h:1"), None)
    assert needed(Proxy.parse("socks4a://h:1"), None)
    assert needed(Proxy.parse("socks5h://h:1"), dns)


def test_proxy_addresses_for_chromium_and_curl():
    proxy = Proxy.parse("socks5h://us%40er:p%3Ass@h:1080")
    assert proxy.server == "socks5://h:1080"
    assert proxy.curl == "socks5h://us%40er:p%3Ass@h:1080"
    assert not proxy.http_login and Proxy.parse("http://u:p@h:1").http_login
    assert Proxy.parse("socks4a://h:1").curl == "socks4a://h:1"
    with pytest.raises(ValueError, match="socks4"):
        Proxy.parse("ftp://h:1")


@pytest.mark.parametrize("scheme", ["http", "socks5"])
def test_a_relay_takes_no_relay_for_a_proxy(scheme):
    # A proxy on this machine that is down: its port may be given to a relay, to the very one
    # that asks for it even, which then called itself until the process had no file left.
    asks = {
        "http": b"GET http://site.test/ HTTP/1.1\r\nHost: site.test\r\n\r\n",
        "socks5": b"\x05\x01\x00\x05\x01\x00\x03\x09site.test\x00\x50",
    }

    async def scenario() -> None:
        relay = Relay(None)
        port = int((await relay.start()).rsplit(":", 1)[1])
        relay.upstream = Proxy.parse(f"{scheme}://user:pw@127.0.0.1:{port}")
        served, serve = [], relay._serve

        async def noted(reader, writer) -> None:
            served.append(writer)
            await serve(reader, writer)

        relay._serve = noted
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(asks[scheme])
            await asyncio.wait_for(reader.read(), 10)
            writer.close()
            assert relay.failure is not None and relay.failure[1].dead
            assert len(served) <= 2, "its own call was taken for one of Chromium's"
        finally:
            await relay.close()

    asyncio.run(scenario())


def test_dns_servers_are_checked():
    resolver = Resolver(["1.1.1.1", "[2606:4700::1111]:53", "8.8.8.8:5353", "https://d.test/q"])
    assert resolver.servers == [
        ("udp", "1.1.1.1", 53),
        ("udp", "2606:4700::1111", 53),
        ("udp", "8.8.8.8", 5353),
        ("https", "https://d.test/q"),
    ]
    with pytest.raises(ValueError, match="IP addresses of DNS servers"):
        Resolver("dns.google")


def test_a_socks5_login_goes_through_the_relay():
    async def scenario(origin):
        socks = await SocksProxy({"user": "secret"}).start()
        try:
            async with AsyncSession(proxy=socks.url("socks5", "user")) as session:
                page = await session.get(origin.url("/"), wait_for="#js")
                raw = await session.get(origin.url("/headers"), mode="raw")
            assert page.status_code == raw.status_code == 200
            assert 'data-app="loaded"' in page.text  # The script from the other host too.
            assert ("user", "127.0.0.1", origin.port) in socks.served
            assert ("user", "localhost", origin.port) in socks.served  # Named, not looked up.
            wrong = socks.url("socks5", "user", password="wrong")
            async with AsyncSession(proxy=wrong, retry=0) as session:
                with pytest.raises(ProxyError, match="ERR_SOCKS"):
                    await session.get(origin.url("/headers"), mode="raw")
        finally:
            await socks.close()

    run(scenario)


def test_socks4_and_socks4a():
    async def scenario(origin):
        socks = await SocksProxy().start()
        try:
            # SOCKS4 carries an address, SOCKS4a the name; how many connections is Chromium's to decide.
            for scheme, asked in (("socks4", "127.0.0.1"), ("socks4a", "localhost")):
                socks.served.clear()
                async with AsyncSession(proxy=socks.url(scheme)) as session:
                    answer = await session.get(origin.url("/headers", host="localhost"), mode="raw")
                assert answer.status_code == 200
                assert {host for _user, host, _port in socks.served} == {asked}
        finally:
            await socks.close()

    run(scenario)


def test_names_are_looked_up_through_the_given_dns():
    async def scenario(origin):
        dns = await DnsServer({"shop.test": "127.0.0.1"}).start()
        try:
            async with AsyncSession(dns=dns.address(), retry=0) as session:
                page = await session.get(f"http://shop.test:{origin.port}/headers", mode="raw")
                assert page.json()["headers"]["host"] == f"shop.test:{origin.port}"
                with pytest.raises(NavigationError, match="ERR_NAME_NOT_RESOLVED"):
                    await session.get(f"http://nowhere.test:{origin.port}/", mode="raw")
            assert {"shop.test", "nowhere.test"} <= set(dns.asked)
        finally:
            await dns.close()

    run(scenario)


def test_with_a_socks_proxy_the_given_dns_decides():
    async def scenario(origin):
        dns = await DnsServer({"shop.test": "127.0.0.1"}).start()
        socks = await SocksProxy({"user": "secret"}).start()
        try:
            proxy = socks.url("socks5h", "user")
            async with AsyncSession(proxy=proxy, dns=dns.address()) as session:
                page = await session.get(f"http://shop.test:{origin.port}/headers", mode="raw")
            assert page.status_code == 200
            # An address, never the name; how many connections is Chromium's to decide.
            assert set(socks.served) == {("user", "127.0.0.1", origin.port)}
        finally:
            await socks.close()
            await dns.close()

    run(scenario)


@needs_curl
def test_http_mode_logs_in_to_socks_and_uses_the_given_dns():
    async def scenario(origin):
        dns = await DnsServer({"shop.test": "127.0.0.1"}).start()
        socks = await SocksProxy({"user": "secret"}).start()
        try:
            async with AsyncSession(proxy=socks.url("socks5", "user")) as session:
                answer = await session.get(origin.url("/headers"), mode="http")
            assert answer.status_code == 200
            assert socks.served == [("user", "127.0.0.1", origin.port)]
            async with AsyncSession(dns=dns.address()) as session:
                named = await session.get(f"http://shop.test:{origin.port}/headers", mode="http")
            assert named.json()["headers"]["host"] == f"shop.test:{origin.port}"
        finally:
            await socks.close()
            await dns.close()

    run(scenario)


@needs_curl
def test_the_interactive_browser_uses_the_relay_too():
    from leanpage import AsyncBrowser, AsyncBrowserPool

    async def scenario(origin):
        dns = await DnsServer({"shop.test": "127.0.0.1"}).start()
        socks = await SocksProxy({"user": "secret"}).start()
        address = f"http://shop.test:{origin.port}/headers"
        try:
            options = {"proxy": socks.url("socks5", "user"), "dns": dns.address()}
            async with AsyncBrowser(temp_dir=TEMP, **options) as browser:
                async with await browser.open(address) as page:
                    assert (await page.call(ECHO))["headers"]["host"] == f"shop.test:{origin.port}"
                fetched = await browser.get(address)  # Its HTTP mode, through curl.
                assert fetched.status_code == 200
            async with AsyncBrowserPool(processes=1, temp_dir=TEMP) as pool:
                session = pool.session(**options)
                async with await session.open(address) as page:
                    assert (await page.call(ECHO))["method"] == "GET"
            assert all(user == "user" for user, _host, _port in socks.served)
            assert len(socks.served) >= 3 and "shop.test" in dns.asked
        finally:
            await socks.close()
            await dns.close()

    run(scenario)


def test_a_client_that_says_nothing_is_dropped(monkeypatch):
    monkeypatch.setattr(relay_module, "_HANDSHAKE", 0.5)

    async def scenario(origin):
        relay = Relay(None, Resolver("127.0.0.1"))
        address = await relay.start()
        try:
            port = int(address.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            started = time.monotonic()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            assert time.monotonic() - started < 3, "dropped at the handshake timeout"
            writer.close()
        finally:
            await relay.close()

    run(scenario)


def test_the_resolver_keeps_a_bounded_number_of_names(monkeypatch):
    async def scenario(origin):
        resolver = Resolver("127.0.0.1")

        async def ask(name, kind):
            return ["10.0.0.1"], 300

        monkeypatch.setattr(resolver, "_ask", ask)
        for index in range(relay_module._KEPT_NAMES + 50):
            await resolver.resolve(f"host{index}.test")
        assert len(resolver._kept) <= relay_module._KEPT_NAMES

    run(scenario)


@pytest.mark.skipif(not LINUX, reason="Linux says whose a socket is")
@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_the_relay_knows_whose_connection_it_is(host):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        server = socket.create_server((host, 0), family=family)
    except OSError:
        pytest.skip(f"no {host} here")
    with server, socket.create_connection(server.getsockname()[:2]) as client:
        ours = server.getsockname()
        with server.accept()[0]:
            peer = client.getsockname()
            assert relay_module._diag_uid(peer, ours) == os.getuid()  # Asked of the kernel.
            assert asyncio.run(relay_module._owner_uid(peer, ours)) == os.getuid()
            if family == socket.AF_INET:  # The table lists IPv4 only, where the relay listens.
                assert relay_module._proc_uid(peer, ours) == os.getuid()
        # No such connection; nor is a listener on the local port asked about its socket.
        assert relay_module._diag_uid((host, 1), ours) is None
        assert relay_module._diag_uid(ours, (host, 9)) is None
    assert relay_module._diag_works


@pytest.mark.skipif(not LINUX, reason="Linux says whose a socket is")
def test_a_socket_the_kernel_does_not_find_is_looked_up_in_the_table():
    # Bound to a device, a socket escapes the kernel's lookup by addresses, and any user may
    # bind one: another user's connection must not pass for nobody's.
    with socket.create_server(("127.0.0.1", 0)) as server, socket.socket() as client:
        try:
            client.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"lo")
        except OSError:
            pytest.skip("SO_BINDTODEVICE is not allowed here")
        client.connect(server.getsockname())
        with server.accept()[0]:
            peer, ours = client.getsockname(), server.getsockname()
            assert relay_module._diag_uid(peer, ours) is None
            assert asyncio.run(relay_module._owner_uid(peer, ours)) == os.getuid()


@pytest.mark.skipif(not LINUX, reason="Linux says whose a socket is")
def test_a_connection_its_program_has_closed_is_nobody_s(caplog):
    # Chromium closes some connections before it uses them. The kernel gives user 0 for a
    # closed socket: not another user's, and nothing to warn of.
    with socket.create_server(("127.0.0.1", 0)) as server:
        client = socket.create_connection(server.getsockname())
        peer, ours = client.getsockname(), server.getsockname()
        client.close()
        with server.accept()[0]:
            assert relay_module._diag_uid(peer, ours) == relay_module._NOBODY
            assert relay_module._proc_uid(peer, ours) == relay_module._NOBODY

    async def scenario():
        relay = Relay(None)
        port = int((await relay.start()).rsplit(":", 1)[1])
        try:
            socket.create_connection(("127.0.0.1", port)).close()  # Gone before it is accepted.
            await asyncio.sleep(0.1)
        finally:
            await relay.close()

    asyncio.run(scenario())
    assert not caplog.records


def test_the_table_is_read_only_when_the_kernel_says_nothing(monkeypatch):
    read = []

    def table(local, remote):
        read.append(local)
        return 2000

    monkeypatch.setattr(relay_module, "_proc_uid", table)
    where = (("127.0.0.1", 5), ("127.0.0.1", 6))
    monkeypatch.setattr(relay_module, "_diag_uid", lambda local, remote: 1000)
    assert asyncio.run(relay_module._owner_uid(*where)) == 1000
    assert not read, "the kernel answered: the table is not read"
    monkeypatch.setattr(relay_module, "_diag_uid", lambda local, remote: None)
    assert asyncio.run(relay_module._owner_uid(*where)) == 2000
    assert read == [where[0]]


def test_where_netlink_is_not_allowed_the_table_answers_from_then_on(monkeypatch):
    class Sockets:  # The socket module, where a netlink socket cannot be opened.
        AF_NETLINK = 16
        failure = OSError()

        def __getattr__(self, name):
            return getattr(socket, name)

        def socket(self, *args):
            raise self.failure

    sockets = Sockets()
    monkeypatch.setattr(relay_module, "socket", sockets)
    monkeypatch.setattr(relay_module, "_diag_works", True)
    where = (("127.0.0.1", 5), ("127.0.0.1", 6))
    sockets.failure = OSError(errno.EMFILE, "Too many open files")
    assert relay_module._diag_uid(*where) is None
    assert relay_module._diag_works, "too many open files passes"
    sockets.failure = PermissionError(errno.EACCES, "Permission denied")
    assert relay_module._diag_uid(*where) is None
    assert not relay_module._diag_works, "a sandbox that refuses netlink does not"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no user ids")
def test_a_connection_of_another_user_is_turned_away(monkeypatch):
    async def greeted(port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(b"\x05\x01\x00")  # SOCKS5, one method: no login.
            return await asyncio.wait_for(reader.read(2), 5)
        except ConnectionResetError:
            return b""  # Closed with the greeting unread.
        finally:
            writer.close()

    async def scenario():
        relay = Relay(None)
        port = int((await relay.start()).rsplit(":", 1)[1])
        try:
            monkeypatch.setattr(relay_module, "_diag_uid", lambda local, remote: os.getuid() + 1)
            assert await greeted(port) == b"", "closed without a word"
            monkeypatch.setattr(relay_module, "_diag_uid", lambda local, remote: os.getuid())
            assert await greeted(port) == b"\x05\x00"
        finally:
            await relay.close()

    asyncio.run(scenario())


def test_one_lookup_answers_names_asked_at_once(monkeypatch):
    resolver = Resolver("1.1.1.1")
    asked = []

    async def ask(name, kind):
        asked.append(name)
        await asyncio.sleep(0.05)
        return ["192.0.2.7"], 300

    monkeypatch.setattr(resolver, "_ask", ask)

    async def scenario():
        answers = await asyncio.gather(*(resolver.resolve("shop.test") for _ in range(5)))
        assert answers == [["192.0.2.7"]] * 5
        assert asked == ["shop.test"], "one question for five connections"

    asyncio.run(scenario())


def test_dns_over_https_keeps_its_connection(monkeypatch):
    import http.client

    from leanpage.relay import _Https

    opened = []

    class Connection:
        def __init__(self, host, port, timeout, context):
            opened.append((host, port))

        def request(self, method, path, body, headers):
            self.path = path

        def getresponse(self):
            reply = type("Reply", (), {"status": 200})()
            reply.read = lambda: b"answer:" + self.path.encode()
            return reply

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    service = _Https("https://dns.test/dns-query?ct=1")
    assert [service.ask(b"q") for _ in range(3)] == [b"answer:/dns-query?ct=1"] * 3
    assert opened == [("dns.test", 443)], "one TLS connection for three questions"
    service.close()


def test_spare_contexts_take_their_proxy_through_the_relay():
    # A context made ahead learns its proxy when a session takes it: the relay logs in at
    # once, so the proxy never has to ask, and each session keeps to its own login.
    saved = engine_module.options()
    leanpage.configure(spare_contexts=1)

    async def ready(engine) -> None:
        for _ in range(100):
            if engine.spares:
                return
            await asyncio.sleep(0.05)
        raise AssertionError("no spare context was made")

    async def scenario(origin, proxy) -> None:
        async with AsyncSession() as keeper:
            await keeper.start()
            engine = keeper._engine
            for user in ("ann", "bob"):
                await ready(engine)
                async with AsyncSession(proxy=proxy.url(user)) as session:
                    page = await session.get(origin.url("/headers"))
                    assert page.status_code == 200
                    assert session._ready_made, "the session took the spare context"
                    async with await session.open(origin.url("/headers")) as live:
                        assert "user-agent" in await live.text()

    try:
        with Served(users={"ann": "one", "bob": "two"}) as (origin, proxy):
            asyncio.run(scenario(origin, proxy))
            assert proxy.challenges == 0, "the relay logged in without being asked"
            tunnels = [(user, method) for user, method, _ in proxy.served]
            assert ("ann", "CONNECT") in tunnels and ("bob", "CONNECT") in tunnels
    finally:
        engine_module._options = saved
