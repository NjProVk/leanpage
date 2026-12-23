"""What Chromium cannot do with a proxy itself, done on 127.0.0.1: a small SOCKS5 relay.

Chromium cannot log in to a SOCKS proxy, does not speak SOCKS4a, and has no DNS setting per
browser context. For a session that needs one of these, leanpage runs a SOCKS5 server on
127.0.0.1 without a password and points the session's browser context at it. Chromium sends
it each connection with the site's host name; the relay looks the name up through the DNS
servers given, if any, logs in to the real proxy, if there is one, and passes the bytes on.
TLS still runs between Chromium and the site, so the site sees the same browser.

    Resolver("1.1.1.1")                               # plain DNS, UDP port 53
    Resolver(["1.1.1.1", "8.8.8.8:53"])               # the next one when one does not answer
    Resolver("https://cloudflare-dns.com/dns-query")  # DNS over HTTPS (RFC 8484)
"""

import asyncio
import base64
import contextlib
import errno
import functools
import ipaddress
import logging
import os
import random
import socket
import struct
import threading
import time
from urllib.parse import urlsplit

from . import compat
from .proxy import Proxy

log = logging.getLogger(__name__)

_CHUNK = 65536
PROXY_TIMEOUT = 15.0  # For one connection to the next hop, its login and its answer.
_HANDSHAKE = 10.0  # For a client to say where it wants to go; Chromium does at once.
# How long a tunnel opened ahead waits for Chromium. A site may close a connection that
# says nothing for long; Chromium normally comes within a fraction of a second.
_AHEAD_KEPT = 5.0
_HEAD_LIMIT = 1 << 18  # The longest HTTP head taken from Chromium or a proxy.
_KEPT_NAMES = 10_000  # Names the resolver remembers; the oldest go first.
_A, _AAAA = 1, 28
# SOCKS5 answers to Chromium: Chromium names the failure after them.
_FAILED, _NOT_ALLOWED, _UNREACHABLE, _REFUSED = 1, 2, 4, 5
_ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"
_ours: set[int] = set()  # The ports of 127.0.0.1 that relays of this process listen on.
_BAD_GATEWAY = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"


def needed(proxy: Proxy | None, resolver: "Resolver | None") -> bool:
    """Whether Chromium needs the relay for this proxy and these DNS servers."""
    if proxy is None:
        return resolver is not None
    if not proxy.scheme.startswith("socks"):
        return False  # HTTP(S): Chromium logs in itself, and the proxy looks names up.
    return resolver is not None or proxy.username is not None or proxy.scheme == "socks4a"


class RelayError(Exception):
    """A connection the relay could not make; `reply` is the SOCKS5 code for Chromium.

    `reached`: whether the proxy answered at all; `dead`: it cannot even be connected to;
    `local`: it was not asked, as this machine had no file or memory left for a connection.
    `login`: whether it refused the login the relay gave it, the only kind it takes. From an
    HTTP proxy, `status` is its answer to CONNECT, `answer` that answer as Chromium may read
    it, and `streams` the connection to it when that stays open for another try. `target`:
    where the connection was to go.
    """

    def __init__(
        self,
        message: str,
        reply: int = _FAILED,
        *,
        reached: bool = True,
        dead: bool = False,
        local: bool = False,
        login: bool = False,
        status: int = 0,
        answer: bytes = b"",
        streams=None,
    ):
        super().__init__(message)
        self.reply = reply
        self.reached = reached
        self.dead = dead
        self.local = local
        self.login = login
        self.status = status
        self.answer = answer
        self.streams = streams
        self.target: tuple[str, int] | None = None


# DNS.


_TIMEOUTS = (OSError, asyncio.TimeoutError)  # Python 3.10 keeps asyncio's apart.


def _ascii(name: str) -> bytes:
    """A host name as it goes on the wire; Chromium sends international ones in punycode."""
    try:
        return name.encode("ascii")
    except UnicodeEncodeError:
        return name.encode("idna")


def _query(name: str, kind: int) -> tuple[int, bytes]:
    ident = random.getrandbits(16)
    labels = b"".join(bytes([len(label)]) + label for label in _ascii(name.rstrip(".")).split(b"."))
    header = struct.pack(">HHHHHH", ident, 0x0100, 1, 0, 0, 0)  # Recursion desired.
    return ident, header + labels + b"\0" + struct.pack(">HH", kind, 1)


def _skip_name(data: bytes, offset: int) -> int:
    while True:
        length = data[offset]
        if length & 0xC0 == 0xC0:  # A pointer ends the name.
            return offset + 2
        offset += 1 + length
        if length == 0:
            return offset


def _answers(data: bytes, ident: int, kind: int) -> tuple[list[str], int, bool]:
    """(addresses, shortest TTL, truncated) of a DNS reply."""
    got, flags, questions, count = struct.unpack(">HHHH", data[:8])
    if got != ident:
        raise ValueError("an answer to another question")
    if flags & 0x0200:
        return [], 0, True
    if flags & 0x000F not in (0, 3):  # 3: no such name, an answer too.
        raise OSError(f"DNS error {flags & 0x000F}")
    offset = 12
    for _ in range(questions):
        offset = _skip_name(data, offset) + 4
    found, shortest = [], 3600
    for _ in range(count):
        offset = _skip_name(data, offset)
        record, _klass, ttl, length = struct.unpack(">HHIH", data[offset : offset + 10])
        offset += 10
        value = data[offset : offset + length]
        offset += length
        if record == kind == _A and length == 4:
            found.append(socket.inet_ntop(socket.AF_INET, value))
        elif record == kind == _AAAA and length == 16:
            found.append(socket.inet_ntop(socket.AF_INET6, value))
        else:
            continue
        shortest = min(shortest, ttl)
    return found, shortest, False


class _Datagram(asyncio.DatagramProtocol):
    def __init__(self):
        self.reply: asyncio.Future = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, _address):
        if not self.reply.done():
            self.reply.set_result(data)

    def error_received(self, exc):
        if not self.reply.done():
            self.reply.set_exception(exc)


class Resolver:
    """Host names to addresses through the DNS servers given, not the system's.

    `servers` is one server or a list: "1.1.1.1", "[2606:4700::1111]:53", or the address of a
    DNS-over-HTTPS service, "https://...". They are asked in turn until one answers. IPv4
    addresses come first, IPv6 when a name has no IPv4 one. Answers are kept for their TTL.
    "localhost" and names under it are 127.0.0.1, as in Chromium.
    """

    def __init__(self, servers):
        if isinstance(servers, str):
            servers = [servers]
        self.servers: list[tuple] = []
        self._https: dict[str, _Https] = {}  # Kept connections to DNS-over-HTTPS services.
        self._asking: dict[str, asyncio.Future] = {}  # Lookups under way, by name.
        for server in servers:
            server = str(server).strip()
            if server.startswith("https://"):
                self.servers.append(("https", server))
                self._https[server] = _Https(server)
                continue
            host, port = server, 53
            if server.startswith("["):
                host, _, rest = server[1:].partition("]")
                port = int(rest.lstrip(":") or 53)
            elif server.count(":") == 1:
                host, port_text = server.split(":")
                port = int(port_text)
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise ValueError(
                    f"dns takes IP addresses of DNS servers or https:// addresses: {server!r}"
                ) from None
            self.servers.append(("udp", host, port))
        if not self.servers:
            raise ValueError("dns needs at least one server")
        self._kept: dict[str, tuple[float, list[str]]] = {}

    async def resolve(self, name: str) -> list[str]:
        name = name.rstrip(".").lower()
        try:
            ipaddress.ip_address(name.strip("[]"))
            return [name.strip("[]")]
        except ValueError:
            pass
        if name == "localhost" or name.endswith(".localhost"):
            return ["127.0.0.1", "::1"]
        kept = self._kept.get(name)
        if kept and kept[0] > time.monotonic():
            return kept[1]
        # Chromium opens several connections to a host at once: one lookup answers them all.
        asking = self._asking.get(name)
        if asking is None:
            asking = asyncio.ensure_future(self._lookup(name))
            self._asking[name] = asking
            asking.add_done_callback(lambda done: self._ended(name, done))
        return list(await asyncio.shield(asking))

    def _ended(self, name: str, done: asyncio.Future) -> None:
        self._asking.pop(name, None)
        if not done.cancelled():
            done.exception()  # Read here too: every caller may have gone meanwhile.

    def close(self) -> None:
        """Close the connections kept to DNS-over-HTTPS services."""
        for service in self._https.values():
            service.close()

    async def _lookup(self, name: str) -> list[str]:
        found, ttl = await self._ask(name, _A)
        if not found:
            found, ttl = await self._ask(name, _AAAA)
        if not found:
            raise OSError(f"{name} has no address")
        self._kept[name] = (time.monotonic() + max(30, min(ttl, 3600)), found)
        while len(self._kept) > _KEPT_NAMES:
            del self._kept[next(iter(self._kept))]
        return found

    async def _ask(self, name: str, kind: int) -> tuple[list[str], int]:
        problem: Exception | None = None
        for server in self.servers:
            ident, question = _query(name, kind)
            try:
                if server[0] == "https":
                    reply = await asyncio.to_thread(self._https[server[1]].ask, question)
                    found, ttl, _ = _answers(reply, ident, kind)
                else:
                    found, ttl, truncated = await self._over_udp(server, question, ident, kind)
                    if truncated:
                        reply = await self._over_tcp(server, question)
                        found, ttl, _ = _answers(reply, ident, kind)
                return found, ttl
            except (*_TIMEOUTS, ValueError, struct.error, IndexError) as exc:
                problem = exc
                log.debug("DNS server %s did not answer for %s: %r", server[1], name, exc)
        raise OSError(f"no DNS server answered for {name}: {problem}")

    async def _over_udp(self, server, question, ident, kind):
        loop = asyncio.get_running_loop()
        transport, protocol = await loop.create_datagram_endpoint(
            _Datagram, remote_addr=(server[1], server[2])
        )
        try:
            for _attempt in range(2):
                transport.sendto(question)
                try:
                    reply = await asyncio.wait_for(asyncio.shield(protocol.reply), 2.5)
                    return _answers(reply, ident, kind)
                except asyncio.TimeoutError:
                    continue
            raise OSError("no answer")
        finally:
            transport.close()

    async def _over_tcp(self, server, question) -> bytes:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(server[1], server[2]), 5)
        try:
            writer.write(struct.pack(">H", len(question)) + question)
            await writer.drain()
            length = struct.unpack(">H", await asyncio.wait_for(reader.readexactly(2), 5))[0]
            return await asyncio.wait_for(reader.readexactly(length), 5)
        finally:
            writer.close()


class _Https:
    """A DNS-over-HTTPS service, its connections kept open: a TLS handshake for every
    name would cost more than the lookup. Straight to the service, never through the
    proxies the environment names."""

    _KEPT = 4  # Idle connections kept; more are opened while lookups overlap.

    def __init__(self, url: str):
        parts = urlsplit(url)
        self.host, self.port = parts.hostname or "", parts.port or 443
        self.path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._idle: list = []
        self._lock = threading.Lock()

    def ask(self, question: bytes) -> bytes:
        import http.client  # Only for DNS over HTTPS, and slow to import.
        import ssl

        with self._lock:
            connection = self._idle.pop() if self._idle else None
        for attempt in range(2):
            kept = connection is not None
            if connection is None:
                connection = http.client.HTTPSConnection(
                    self.host, self.port, timeout=5, context=ssl.create_default_context()
                )
            try:
                connection.request(
                    "POST",
                    self.path,
                    body=question,
                    headers={
                        "Content-Type": "application/dns-message",
                        "Accept": "application/dns-message",
                    },
                )
                reply = connection.getresponse()
                data = reply.read()
                break
            except (OSError, http.client.HTTPException) as error:
                connection.close()
                connection = None
                if not kept or attempt:  # A kept one may have been closed by the service.
                    raise OSError(f"DNS over HTTPS failed: {error!r}") from error
        with self._lock:
            if len(self._idle) < self._KEPT:
                self._idle.append(connection)
                connection = None
        if connection is not None:
            connection.close()
        if reply.status != 200:
            raise OSError(f"DNS over HTTPS answered {reply.status}")
        return data

    def close(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for connection in idle:
            connection.close()


# The relay.


async def _read(reader: asyncio.StreamReader, count: int) -> bytes:
    return await reader.readexactly(count)


_SOCK_DIAG = 4  # NETLINK_SOCK_DIAG
_BY_FAMILY = 20  # SOCK_DIAG_BY_FAMILY
_REQUEST = 1  # NLM_F_REQUEST, without NLM_F_DUMP: the one socket asked about
_ALL_STATES = 0xFFFFFFFF
_NO_COOKIE = 0xFFFFFFFF  # INET_DIAG_NOCOOKIE, in both halves: matched by addresses alone
# Errors that pass: too many open files, too little memory. Any other one means the kernel
# cannot be asked here (a sandbox, a kernel without netlink), and /proc/net/tcp answers.
_PASSING = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})
_diag_works = hasattr(socket, "AF_NETLINK")  # Linux
# Instead of a user id: no program has the socket any more. Chromium closes some of the
# connections it opens before it uses them, and the kernel gives user 0 for those.
_NOBODY = -1


def _diag_uid(local, remote) -> int | None:
    """The user id of the TCP socket from `local` to `remote` (address, port), asked of the
    kernel through netlink sock_diag: microseconds, where reading /proc/net/tcp takes
    milliseconds on a machine with thousands of sockets. None when the kernel says nothing
    about that very socket: it knows no such socket, or cannot be asked here."""
    global _diag_works
    if not _diag_works:
        return None
    try:
        family = socket.AF_INET6 if ":" in local[0] else socket.AF_INET
        asked = struct.pack(">HH", local[1], remote[1])
        asked += socket.inet_pton(family, local[0]).ljust(16, b"\0")
        asked += socket.inet_pton(family, remote[0]).ljust(16, b"\0")
    except (OSError, TypeError, IndexError, struct.error):
        return None  # Not an IP address and port: no question to ask.
    request = struct.pack("=BBBBI", family, socket.IPPROTO_TCP, 0, 0, _ALL_STATES)
    request += asked + struct.pack("=III", 0, _NO_COOKIE, _NO_COOKIE)
    header = struct.pack("=IHHII", 16 + len(request), _BY_FAMILY, _REQUEST, 1, 0)
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, _SOCK_DIAG) as kernel:
            kernel.settimeout(1.0)  # The answer is queued before send() returns.
            kernel.send(header + request)
            reply = kernel.recv(8192)
    except OSError as error:
        if error.errno not in _PASSING:
            _diag_works = False
        return None
    # No such socket: an error message. No such connection, but a listener on the local port
    # asked about: the kernel answers about the listener. Only the very socket asked counts.
    if len(reply) < 84 or struct.unpack_from("=H", reply, 4)[0] != _BY_FAMILY:
        return None
    if reply[20:56] != asked:  # inet_diag_msg.id: the ports and addresses
        return None
    uid, inode = struct.unpack_from("=II", reply, 80)  # inet_diag_msg.idiag_uid, idiag_inode
    return uid if inode else _NOBODY


def _proc_uid(local, remote) -> int | None:
    """The same from /proc/net/tcp, which lists every IPv4 TCP socket of the machine: slow
    with many sockets, but it finds every one. None where the system does not say."""

    def hexed(address) -> str:
        host, port = address[0], address[1]
        return f"{socket.inet_aton(host)[::-1].hex().upper()}:{port:04X}"

    try:
        wanted = (hexed(local), hexed(remote))
        with open("/proc/net/tcp", encoding="ascii") as table:
            for line in table:
                fields = line.split()
                if len(fields) > 9 and (fields[1], fields[2]) == wanted:
                    return int(fields[7]) if int(fields[9]) else _NOBODY  # Its uid, its inode.
    except (OSError, ValueError, TypeError, IndexError):
        return None
    return None


async def _owner_uid(local, remote) -> int | None:
    """The user id of the TCP socket from `local` to `remote` (address, port) on this
    machine; _NOBODY when it is closed; None where the system does not say (not Linux)."""
    owner = _diag_uid(local, remote)  # On the loop: one socket, asked of the kernel.
    # The kernel does not find a socket bound to a device (SO_BINDTODEVICE, which any user
    # may set since Linux 5.7), so where it says nothing the table decides, off the loop: it
    # lists every socket of the machine.
    if owner is None:
        owner = await asyncio.to_thread(_proc_uid, local, remote)
    return owner


class Relay:
    """A proxy server on 127.0.0.1, without a password, for one proxy and DNS setting.

    `upstream` is the proxy to go through (HTTP, SOCKS4, SOCKS4a or SOCKS5, with or without
    a login), or None for direct connections; `resolver` looks names up, or None to leave
    that to the proxy (SOCKS5, SOCKS4a, HTTP) or the system (direct, SOCKS4).

    Chromium speaks SOCKS5 to it, or, in front of an HTTP proxy, HTTP: then every request
    goes on as Chromium sent it, with the login added, so the proxy never has to ask for it.
    `ahead()` opens the tunnel for a page before Chromium asks for it.

    `limit(where)` gives the seconds the proxy has for a connection to `where`, (host, port):
    to be connected to, to log in and to answer, all together. PROXY_TIMEOUT without it.
    """

    def __init__(self, upstream: Proxy | None, resolver: Resolver | None = None, limit=None):
        self.upstream = upstream
        self.resolver = resolver
        self.limit = limit
        self.address = ""
        # The User-Agent of a CONNECT to an HTTP proxy, as the page's requests carry it;
        # None keeps the one Chromium sends.
        self.agent: str | None = None
        # Names the resolver did not know, and when: Chromium reports every failed SOCKS
        # connection alike, so the session tells a missing name from a failure by these.
        self.unresolved: dict[str, float] = {}
        # The last connection the proxy could not make, and when: Chromium's error says
        # less, so the session names the failure after this.
        self.failure: tuple[float, RelayError] | None = None
        # The same for each (host, port) it was to: requests to several sites fail at once.
        self.failures: dict[tuple[str, int], tuple[float, RelayError]] = {}
        self._server: asyncio.AbstractServer | None = None
        self._port = 0
        self._connections: set[asyncio.Task] = set()
        self._ahead: dict[tuple[str, int], asyncio.Task] = {}

    async def start(self) -> str:
        """Listen, and return the address to give Chromium: "socks5://127.0.0.1:port"."""
        # Known before it listens: cancelled from here on, close() still finds it.
        self._server = await asyncio.start_server(
            self._accepted, "127.0.0.1", 0, limit=_HEAD_LIMIT, start_serving=False
        )
        self._port = self._server.sockets[0].getsockname()[1]
        _ours.add(self._port)
        await self._server.start_serving()
        self.address = f"socks5://127.0.0.1:{self._port}"
        return self.address

    @property
    def http_address(self) -> str:
        """The same server as an HTTP proxy, for Chromium in front of an HTTP proxy."""
        return self.address.replace("socks5://", "http://", 1)

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
            _ours.discard(self._port)
        for task in tuple(self._connections):
            task.cancel()
        for task in self._ahead.values():
            task.cancel()
            _drop(task)
        self._ahead.clear()
        await asyncio.gather(*self._connections, return_exceptions=True)

    def ahead(self, host: str, port: int) -> asyncio.Task:
        """Open the tunnel to host:port through the proxy now, for the first connection
        Chromium makes there: a page's first request then waits for neither the proxy's
        connection nor its answer. Its result, a failure included, is that connection's;
        a tunnel nothing takes is closed after a few seconds."""
        where = key(host, port)
        task = self._ahead.get(where)
        if task is None:
            task = asyncio.ensure_future(self._open_ahead(where))
            task.add_done_callback(functools.partial(self._opened_ahead, where))
            self._ahead[where] = task
        return task

    async def _open_ahead(self, where: tuple[str, int]):
        try:
            return await self._open(*where)
        except RelayError as error:
            self._failed(error, where)
            raise

    def _opened_ahead(self, where: tuple[str, int], task: asyncio.Task) -> None:
        if not task.cancelled():
            task.exception()  # Retrieved: whoever takes it reads it again.
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().call_later(_AHEAD_KEPT, self._expire, where, task)

    def _expire(self, where: tuple[str, int], task: asyncio.Task) -> None:
        if self._ahead.get(where) is task:
            del self._ahead[where]
            _drop(task)

    def discard(self, task: asyncio.Future) -> None:
        """Forget a tunnel opened ahead, so that the next try asks the proxy again. `task`
        is one ahead() gave, or a future that waited for one and failed with its error."""
        failure = _failure(task)
        for where, held in tuple(self._ahead.items()):
            if held is task or (failure is not None and _failure(held) is failure):
                del self._ahead[where]
                held.cancel()
                _drop(held)

    async def _claim(self, host: str, port: int):
        """The tunnel opened ahead to host:port, taken once; None if there is none or the
        far side has closed it since. Its failure is raised: the proxy said so just now."""
        task = self._ahead.pop(key(host, port), None)
        if task is None:
            return None
        try:
            streams = await task
        except asyncio.CancelledError:
            _drop(task)  # It may have opened just as this connection was cut.
            raise
        if streams[0].at_eof() or streams[1].is_closing():
            streams[1].close()
            return None
        return streams

    def _failed(self, error: "RelayError", where: tuple[str, int] | None = None) -> "RelayError":
        if where is not None and error.target is None:
            error.target = key(*where)
        self.failure = (time.monotonic(), error)
        if error.target is not None:
            self.failures.pop(error.target, None)
            self.failures[error.target] = self.failure
            while len(self.failures) > 256:
                del self.failures[next(iter(self.failures))]
        return error

    @contextlib.asynccontextmanager
    async def _in_time(self, where: tuple[str, int] | None):
        """What the next hop does for a connection to `where`, in the time it has for that;
        RelayError when it is over, or the next hop closed the connection."""
        seconds = PROXY_TIMEOUT
        if self.limit is not None:
            seconds = self.limit(key(*where) if where else None)
        try:
            async with compat.timeout(seconds):
                yield
        except (*_TIMEOUTS, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as error:
            label = self.upstream.label if self.upstream else "the site"
            over = isinstance(error, TimeoutError) and not error.args  # Not the system's own.
            why = f" within {seconds:g} s" if over else f": {error!r}"
            raise RelayError(f"{label} did not answer{why}", reached=False) from None

    async def _accepted(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            await self._serve(reader, writer)
        except (*_TIMEOUTS, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve(self, reader, writer) -> None:
        # Chromium cannot log in to a SOCKS proxy, so this one takes no login. Where the
        # system says whose a connection is (Linux), another user's is turned away.
        peer, ours = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        owner = await _owner_uid(peer, ours) if hasattr(os, "getuid") else None
        if owner == _NOBODY:
            return  # Closed already by the program that opened it: there is no one to serve.
        if owner is not None and owner != os.getuid():
            log.warning("Relay refused a connection from another user (uid %d)", owner)
            return
        async with compat.timeout(_HANDSHAKE):  # A client that says nothing is let go.
            first = await _read(reader, 1)
            if first != b"\x05":
                head = first + await _head(reader)
        if first != b"\x05":
            if self.upstream is not None and self.upstream.scheme == "http":
                await self._serve_http(head, reader, writer)
            return
        async with compat.timeout(_HANDSHAKE):
            count = (await _read(reader, 1))[0]
            await _read(reader, count)
            writer.write(b"\x05\x00")
            version, command, _, kind = await _read(reader, 4)
            if kind == 1:
                host = socket.inet_ntop(socket.AF_INET, await _read(reader, 4))
            elif kind == 4:
                host = socket.inet_ntop(socket.AF_INET6, await _read(reader, 16))
            else:
                size = (await _read(reader, 1))[0]
                host = (await _read(reader, size)).decode("ascii", "replace")
            port = struct.unpack(">H", await _read(reader, 2))[0]
        if command != 1:  # Chromium only ever asks to CONNECT.
            writer.write(bytes([5, 7, 0, 1, 0, 0, 0, 0, 0, 0]))
            return
        try:
            remote = await self._claim(host, port)
            if remote is None:
                remote = await self._open(host, port)
        except RelayError as error:
            log.info("Relay could not reach %s:%s: %s", host, port, error)
            self._failed(error, (host, port))
            if error.streams:
                error.streams[1].close()
            writer.write(bytes([5, error.reply, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()
            return
        try:
            writer.write(bytes([5, 0, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()
            await _tunnel((reader, writer), remote)
        finally:
            remote[1].close()

    async def _serve_http(self, head: bytes, reader, writer) -> None:
        """Chromium's requests to an HTTP proxy, on to the real one with the login in each.

        A tunnel (CONNECT) is tried again on the same connection to the proxy after a
        refusal: a proxy that wants another way to log in than Basic asks Chromium, whose
        answer goes on unchanged. Requests for http:// pages go on in absolute form."""
        held: list = []  # The connection to the proxy, kept from one try to the next. Closed
        try:  # here, whatever ends this: the session may close before the proxy has answered.
            while head.endswith(b"\r\n\r\n"):
                method, target, lines = _request(head)
                if method != "CONNECT":
                    await self._plain(head, reader, writer, held)
                    return
                if await self._through(*_target(target), lines, held, writer):
                    await _tunnel((reader, writer), held[0])
                    return
                async with compat.timeout(_HANDSHAKE):  # Chromium tries again at once, if at all.
                    head = await _head(reader)
        finally:
            for streams in held:
                streams[1].close()

    async def _through(self, host: str, port: int, lines, held: list, writer) -> bool:
        """A tunnel to host:port for Chromium, over the connection to the proxy in `held` if
        there is one: True once it stands, in `held`. False after the proxy's refusal, which
        Chromium is given to read, with the connection for the next try in `held`, if any."""
        try:
            claimed = None if held else await self._claim(host, port)
            if claimed is not None:
                held.append(claimed)
            else:
                async with self._in_time((host, port)):
                    if not held:
                        held.append(await self._reach())
                    await self._http(*held[0], host, port, lines)
        except RelayError as error:
            log.info("Relay could not reach %s:%s: %s", host, port, error)
            self._failed(error, (host, port))
            # A refused login would only be refused again: Chromium learns at once.
            kept = None if error.login else error.streams
            for streams in (*held, error.streams):
                if streams is not None and (kept is None or streams[1] is not kept[1]):
                    streams[1].close()
            held[:] = [kept] if kept is not None else []
            writer.write(_BAD_GATEWAY if error.login else (error.answer or _BAD_GATEWAY))
            await writer.drain()
            return False
        writer.write(_ESTABLISHED)
        await writer.drain()
        return True

    async def _plain(self, head: bytes, reader, writer, held: list) -> None:
        """Requests for http:// pages, each with the login in it, until either side closes,
        over the connection to the proxy in `held` if there is one. A proxy that cannot be
        reached, or closes the connection in place of an answer, leaves Chromium's unanswered,
        as no proxy there would."""
        where = _site_of_request(_request(head)[1])
        try:
            if not held:
                async with self._in_time(where):
                    held.append(await self._reach())
        except RelayError as error:
            self._failed(error, where)
            return
        remote_reader, remote_writer = held[0]
        begun: list[bool] = []  # That something of an answer has come.

        def unanswered() -> None:  # Noted before Chromium can say so.
            left = reader.at_eof() or reader.exception() is not None
            if not begun and not left:  # Chromium's going first is no fault of the proxy's.
                closed = f"the proxy {self.upstream.label} closed the connection unanswered"
                self._failed(RelayError(closed, reached=False), where)

        async def answers() -> None:
            try:
                await _pipe(remote_reader, writer, begun)
            except OSError:
                unanswered()
                raise
            unanswered()

        back = asyncio.ensure_future(answers())
        try:
            while head.endswith(b"\r\n\r\n"):
                method, target, lines = _request(head)
                remote_writer.write(_head_bytes(method, target, self._signed(lines, request=True)))
                chunked, size = _body(lines)
                if chunked:  # The rest as it comes: the proxy asks Chromium if it must.
                    await _pipe(reader, remote_writer)
                    break
                while size > 0:
                    data = await reader.read(min(size, _CHUNK))
                    if not data:
                        return
                    remote_writer.write(data)
                    size -= len(data)
                    await remote_writer.drain()
                await remote_writer.drain()
                head = await _head(reader)
            with contextlib.suppress(OSError, RuntimeError):
                if remote_writer.can_write_eof():
                    remote_writer.write_eof()
            await back
        except OSError:  # It closed the connection before it had the request.
            unanswered()
            raise
        finally:
            back.cancel()
            remote_writer.close()

    async def _reach(self):
        """A connection to the proxy itself."""
        upstream = self.upstream
        try:
            streams = await asyncio.open_connection(upstream.host, upstream.port, limit=_HEAD_LIMIT)
        except OSError as error:
            message = f"cannot connect to the proxy {upstream.label}: {error}"
            local = error.errno in _PASSING
            raise RelayError(message, reached=False, dead=not local, local=local) from None
        there = streams[1].get_extra_info("peername")
        if there and there[0] == "127.0.0.1" and there[1] in _ours:
            # A proxy on this machine that is down, its port given to a relay since: another
            # session's, or this one, which would call itself until no file is left.
            streams[1].close()
            message = f"cannot connect to the proxy {upstream.label}: it does not listen"
            raise RelayError(message, reached=False, dead=True)
        return streams

    def _signed(self, lines: list, request: bool = False) -> list:
        """Header lines with the proxy's login, unless Chromium put one there (its answer
        to a proxy that asked for another kind). Where Chromium puts it: last in a CONNECT,
        after Host and Proxy-Connection in a request for an http:// page."""
        upstream = self.upstream
        if upstream.username is None or any(
            name.lower() == "proxy-authorization" for name, _ in lines
        ):
            return lines
        login = f"{upstream.username}:{upstream.password or ''}".encode()
        line = ("Proxy-Authorization", f"Basic {base64.b64encode(login).decode()}")
        if not request:
            return [*lines, line]
        place = 0
        for n, (name, _) in enumerate(lines):
            if name.lower() in ("host", "proxy-connection"):
                place = n + 1
        return [*lines[:place], line, *lines[place:]]

    async def _addresses(self, host: str) -> list[str]:
        try:
            if self.resolver is not None:
                return await self.resolver.resolve(host)
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, None, type=socket.SOCK_STREAM
            )
            return list(dict.fromkeys(info[4][0] for info in infos))
        except OSError as error:
            self.unresolved[host] = time.monotonic()
            while len(self.unresolved) > 256:
                del self.unresolved[next(iter(self.unresolved))]
            raise RelayError(f"cannot look up {host}: {error}", _UNREACHABLE) from None

    async def _open(self, host: str, port: int):
        """A connection to host:port, through the proxy if there is one, in the time it has."""
        if self.resolver is not None and self.upstream and self.upstream.scheme != "http":
            await self._addresses(host)  # The caller's DNS servers have a time of their own.
        async with self._in_time((host, port)):
            return await self._connect(host, port)

    async def _connect(self, host: str, port: int):
        upstream = self.upstream
        if upstream is None:
            problem: OSError | None = None
            for address in await self._addresses(host):
                try:
                    return await asyncio.open_connection(address, port)
                except OSError as error:
                    problem = error
            raise RelayError(f"cannot connect to {host}:{port}: {problem}", _REFUSED)
        reader, writer = await self._reach()
        try:
            if upstream.scheme.startswith("socks4"):
                await self._socks4(reader, writer, host, port)
            elif upstream.scheme == "http":
                await self._http(reader, writer, host, port)
            else:
                await self._socks5(reader, writer, host, port)
        except RelayError as error:
            if error.streams is None:
                writer.close()
            raise
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _socks5(self, reader, writer, host: str, port: int) -> None:
        upstream = self.upstream
        login = upstream.username is not None
        writer.write(b"\x05\x02\x00\x02" if login else b"\x05\x01\x00")
        version, method = await _read(reader, 2)
        if version != 5 or method not in ((0, 2) if login else (0,)):
            raise RelayError(f"the proxy {upstream.label} wants another way to log in")
        if method == 2:
            user = upstream.username.encode()
            password = (upstream.password or "").encode()
            writer.write(bytes([1, len(user)]) + user + bytes([len(password)]) + password)
            _, status = await _read(reader, 2)
            if status != 0:
                message = f"the proxy {upstream.label} refused the login"
                raise RelayError(message, _NOT_ALLOWED, login=True)
        if self.resolver is not None:  # The caller's DNS decides, not the proxy's.
            address = ipaddress.ip_address((await self._addresses(host))[0])
            target = bytes([1 if address.version == 4 else 4]) + address.packed
        else:
            try:
                address = ipaddress.ip_address(host)
                target = bytes([1 if address.version == 4 else 4]) + address.packed
            except ValueError:
                name = _ascii(host)
                target = bytes([3, len(name)]) + name  # The proxy looks it up.
        writer.write(b"\x05\x01\x00" + target + struct.pack(">H", port))
        version, reply, _, kind = await _read(reader, 4)
        if kind == 1:
            await _read(reader, 4 + 2)
        elif kind == 4:
            await _read(reader, 16 + 2)
        else:
            await _read(reader, (await _read(reader, 1))[0] + 2)
        if reply != 0:
            raise RelayError(f"the proxy {upstream.label} could not connect (code {reply})", reply)

    async def _http(self, reader, writer, host: str, port: int, lines=None) -> None:
        """A tunnel through an HTTP proxy (CONNECT), its login sent at once: the proxy never
        has to ask for it, which would cost a round trip to it for every new context.

        `lines` are the header lines of Chromium's own CONNECT, which go on in their order;
        without them the request is the one Chromium sends."""
        upstream = self.upstream
        target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        if lines is None:
            lines = [("Host", target), ("Proxy-Connection", "keep-alive")]
            if self.agent:
                lines.append(("User-Agent", self.agent))
        elif self.agent:  # Chromium's own is the browser's, "HeadlessChrome" in it.
            lines = [
                (name, self.agent if name.lower() == "user-agent" else value)
                for name, value in lines
            ]
        signed = self._signed(lines)
        ours = signed is not lines  # Chromium's own answer to the proxy is not ours.
        writer.write(_head_bytes("CONNECT", target, signed))
        head = await _head(reader)
        code, headers = _answer(head)
        if code == 200:
            return
        # Read to its end, so that Chromium may try again on the same connection.
        chunked, size = _body(headers)
        body = b""
        if not chunked and 0 < size <= _HEAD_LIMIT:
            body = await reader.readexactly(size)
        closing = (
            chunked
            or size > _HEAD_LIMIT
            or any(
                name.lower() in ("connection", "proxy-connection") and value.lower() == "close"
                for name, value in headers
            )
        )
        kept = [
            (name, value)
            for name, value in headers
            if name.lower() not in ("content-length", "transfer-encoding")
        ]
        kept.append(("Content-Length", str(len(body))))
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
        lines_out = "".join(f"{name}: {value}\r\n" for name, value in kept)
        answer = (status_line + "\r\n" + lines_out).encode("latin-1") + b"\r\n" + body
        # Refused, and the proxy takes Basic alone: Chromium would send the same again.
        schemes = [value for name, value in headers if name.lower() == "proxy-authenticate"]
        refused = code == 407 and ours and all(s.lower().startswith("basic") for s in schemes)
        if code == 407:
            message, reply = f"the proxy {upstream.label} refused the login", _NOT_ALLOWED
        elif code:
            message, reply = f"the proxy {upstream.label} could not connect ({code})", _REFUSED
        else:
            message, reply = f"the proxy {upstream.label} gave no answer to CONNECT", _FAILED
        raise RelayError(
            message,
            reply,
            reached=bool(code),
            login=refused,
            status=code,
            answer=answer if code else b"",
            streams=None if closing or not code else (reader, writer),
        )

    async def _socks4(self, reader, writer, host: str, port: int) -> None:
        upstream = self.upstream
        user = (upstream.username or "").encode()
        try:
            address = ipaddress.IPv4Address(host)
            name = b""
        except ValueError:
            if upstream.scheme == "socks4a" and self.resolver is None:
                address, name = ipaddress.IPv4Address("0.0.0.1"), _ascii(host) + b"\0"
            else:
                found = [item for item in await self._addresses(host) if ":" not in item]
                if not found:
                    message = f"{host} has no IPv4 address for SOCKS4"
                    raise RelayError(message, _UNREACHABLE) from None
                address, name = ipaddress.IPv4Address(found[0]), b""
        request = b"\x04\x01" + struct.pack(">H", port) + address.packed
        writer.write(request + user + b"\0" + name)
        _, reply = struct.unpack(">BB", (await _read(reader, 8))[:2])
        if reply != 90:
            raise RelayError(f"the proxy {upstream.label} refused (code {reply})", _NOT_ALLOWED)


def key(host: str, port: int) -> tuple[str, int]:
    """A tunnel's destination as Chromium names it: lower case, punycode, no brackets."""
    name = host.strip("[]").lower()
    with contextlib.suppress(UnicodeError):
        name = _ascii(name).decode("ascii")
    return name, port


def _failure(task: asyncio.Future) -> BaseException | None:
    """What a finished task failed with; None while it runs, once cancelled or when it worked."""
    if not task.done() or task.cancelled():
        return None
    return task.exception()


def _drop(task: asyncio.Task) -> None:
    """Close the connection a tunnel opened ahead holds, if it holds one."""
    if not task.done() or task.cancelled():
        return
    error = task.exception()
    streams = getattr(error, "streams", None) if error is not None else task.result()
    if streams:
        streams[1].close()


async def _head(reader: asyncio.StreamReader) -> bytes:
    """One HTTP head, its blank line included; b"" when the other side has closed."""
    try:
        return await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as error:
        if error.partial.strip():
            raise
        return b""


def _lines(head: bytes) -> tuple[str, list[tuple[str, str]]]:
    first, *rest = head.decode("latin-1").split("\r\n")
    lines = []
    for raw in rest:
        if raw:
            name, _, value = raw.partition(":")
            lines.append((name.strip(), value.strip()))
    return first, lines


def _request(head: bytes) -> tuple[str, str, list[tuple[str, str]]]:
    first, lines = _lines(head)
    method, target, _ = (first.split(" ", 2) + ["", ""])[:3]
    return method, target, lines


def _answer(head: bytes) -> tuple[int, list[tuple[str, str]]]:
    first, lines = _lines(head)
    parts = first.split()
    return (int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0), lines


def _target(target: str) -> tuple[str, int]:
    host, _, port = target.rpartition(":")
    return host.strip("[]"), int(port) if port.isdigit() else 443


def _site_of_request(target: str) -> tuple[str, int] | None:
    """(host, port) of an absolute-form request for an http:// page; None for another."""
    parts = urlsplit(target)
    try:
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    return parts.hostname, port or (443 if parts.scheme == "https" else 80)


def _head_bytes(method: str, target: str, lines: list[tuple[str, str]]) -> bytes:
    text = f"{method} {target} HTTP/1.1\r\n" + "".join(
        f"{name}: {value}\r\n" for name, value in lines
    )
    return text.encode("latin-1") + b"\r\n"


def _body(lines: list[tuple[str, str]]) -> tuple[bool, int]:
    """(chunked, length) of the body after a head."""
    chunked, size = False, 0
    for name, value in lines:
        if name.lower() == "transfer-encoding" and "chunked" in value.lower():
            chunked = True
        elif name.lower() == "content-length" and value.strip().isdigit():
            size = int(value)
    return chunked, size


async def _tunnel(one, other) -> None:
    """Bytes both ways between two connections, (reader, writer) each, until both have
    ended: at the transports, as they arrive, with no task switch for each piece."""
    if not all(
        isinstance(getattr(reader, "_buffer", None), bytearray) for reader, _ in (one, other)
    ):
        # A stream that does not keep its bytes where CPython does: read it as a stream.
        await asyncio.gather(
            _pipe(one[0], other[1]), _pipe(other[0], one[1]), return_exceptions=True
        )
        return
    loop = asyncio.get_running_loop()
    ends = [loop.create_future(), loop.create_future()]
    first, second = one[1].transport, other[1].transport
    # Each side's protocol writes to the other side; the other side's protocol slows it down.
    sides = ((one[0], first, _Splice(second, ends[0])), (other[0], second, _Splice(first, ends[1])))
    for reader, transport, splice in sides:
        held = bytes(reader._buffer)  # What the stream had read already goes first.
        reader._buffer.clear()
        transport.set_protocol(splice)
        if held:
            splice.peer.write(held)
        if reader.at_eof() or getattr(reader, "_eof", False):
            splice.eof_received()
        elif transport.is_closing() or reader.exception() is not None:
            splice.connection_lost(None)  # Gone already: its stream heard it, not this.
        elif not transport.is_reading():
            transport.resume_reading()
    await asyncio.gather(*ends)


class _Splice(asyncio.Protocol):
    """One way of a tunnel: what one connection receives, written to the other at once."""

    def __init__(self, peer: asyncio.Transport, ended: asyncio.Future):
        self.peer = peer
        self.ended = ended

    def data_received(self, data: bytes) -> None:
        self.peer.write(data)

    def eof_received(self) -> bool:
        with contextlib.suppress(OSError, RuntimeError):
            if self.peer.can_write_eof():
                self.peer.write_eof()
            else:
                self.peer.close()
        self._end()
        return True  # The other way may still be under way.

    def connection_lost(self, error) -> None:
        self.peer.close()
        self._end()

    def pause_writing(self) -> None:  # The peer sends faster than this side takes.
        with contextlib.suppress(OSError, RuntimeError):
            self.peer.pause_reading()

    def resume_writing(self) -> None:
        with contextlib.suppress(OSError, RuntimeError):
            self.peer.resume_reading()

    def _end(self) -> None:
        if not self.ended.done():
            self.ended.set_result(None)


async def _pipe(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, begun: list | None = None
) -> None:
    """One way of a connection passed on until it ends; `begun` gets an item once anything
    has come."""
    try:
        while data := await reader.read(_CHUNK):
            if begun is not None and not begun:
                begun.append(True)
            writer.write(data)
            await writer.drain()
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            if writer.can_write_eof():
                writer.write_eof()
