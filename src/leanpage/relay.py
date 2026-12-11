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
_TIMEOUT = 15.0  # For one connection to the next hop, its login and its answer.
_HANDSHAKE = 10.0  # For a client to say where it wants to go; Chromium does at once.
_KEPT_NAMES = 10_000  # Names the resolver remembers; the oldest go first.
_A, _AAAA = 1, 28
# SOCKS5 answers to Chromium: Chromium names the failure after them.
_FAILED, _NOT_ALLOWED, _UNREACHABLE, _REFUSED = 1, 2, 4, 5


def needed(proxy: Proxy | None, resolver: "Resolver | None") -> bool:
    """Whether Chromium needs the relay for this proxy and these DNS servers."""
    if proxy is None:
        return resolver is not None
    if not proxy.scheme.startswith("socks"):
        return False  # HTTP(S): Chromium logs in itself, and the proxy looks names up.
    return resolver is not None or proxy.username is not None or proxy.scheme == "socks4a"


class RelayError(Exception):
    """A connection the relay could not make; `reply` is the SOCKS5 code for Chromium."""

    def __init__(self, message: str, reply: int = _FAILED):
        super().__init__(message)
        self.reply = reply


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
    return struct.unpack_from("=I", reply, 80)[0]  # inet_diag_msg.idiag_uid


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
                if len(fields) > 7 and (fields[1], fields[2]) == wanted:
                    return int(fields[7])
    except (OSError, ValueError, TypeError, IndexError):
        return None
    return None


async def _owner_uid(local, remote) -> int | None:
    """The user id of the TCP socket from `local` to `remote` (address, port) on this
    machine; None where the system does not say (not Linux)."""
    owner = _diag_uid(local, remote)  # On the loop: one socket, asked of the kernel.
    # The kernel does not find a socket bound to a device (SO_BINDTODEVICE, which any user
    # may set since Linux 5.7), so where it says nothing the table decides, off the loop: it
    # lists every socket of the machine.
    if owner is None:
        owner = await asyncio.to_thread(_proc_uid, local, remote)
    return owner


class Relay:
    """A SOCKS5 server on 127.0.0.1, without a password, for one proxy and DNS setting.

    `upstream` is the proxy to go through (SOCKS4, SOCKS4a or SOCKS5, with or without a
    login), or None for direct connections; `resolver` looks names up, or None to leave that
    to the proxy (SOCKS5, SOCKS4a) or the system (direct, SOCKS4).
    """

    def __init__(self, upstream: Proxy | None, resolver: Resolver | None = None):
        self.upstream = upstream
        self.resolver = resolver
        self.address = ""
        # Names the resolver did not know, and when: Chromium reports every failed SOCKS
        # connection alike, so the session tells a missing name from a failure by these.
        self.unresolved: dict[str, float] = {}
        self._server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.Task] = set()

    async def start(self) -> str:
        """Listen, and return the address to give Chromium: "socks5://127.0.0.1:port"."""
        self._server = await asyncio.start_server(self._accepted, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.address = f"socks5://127.0.0.1:{port}"
        return self.address

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for task in tuple(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)

    async def _accepted(self, reader, writer) -> None:
        task = asyncio.current_task()
        self._connections.add(task)
        try:
            await self._serve(reader, writer)
        except (*_TIMEOUTS, asyncio.IncompleteReadError):
            pass
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve(self, reader, writer) -> None:
        # Chromium cannot log in to a SOCKS proxy, so this one takes no login. Where the
        # system says whose a connection is (Linux), another user's is turned away.
        peer, ours = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        owner = await _owner_uid(peer, ours) if hasattr(os, "getuid") else None
        if owner is not None and owner != os.getuid():
            log.warning("Relay refused a connection from another user (uid %d)", owner)
            return
        async with compat.timeout(_HANDSHAKE):  # A client that says nothing is let go.
            version, count = await _read(reader, 2)
            if version != 5:
                return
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
            async with compat.timeout(_TIMEOUT):
                remote_reader, remote_writer = await self._connect(host, port)
        except RelayError as error:
            log.info("Relay could not reach %s:%s: %s", host, port, error)
            writer.write(bytes([5, error.reply, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()
            return
        except (*_TIMEOUTS, asyncio.IncompleteReadError) as error:
            log.info("Relay could not reach %s:%s: %r", host, port, error)
            writer.write(bytes([5, _FAILED, 0, 1, 0, 0, 0, 0, 0, 0]))
            await writer.drain()
            return
        writer.write(bytes([5, 0, 0, 1, 0, 0, 0, 0, 0, 0]))
        await writer.drain()
        try:
            await asyncio.gather(
                _pipe(reader, remote_writer), _pipe(remote_reader, writer), return_exceptions=True
            )
        finally:
            remote_writer.close()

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
        reader, writer = await asyncio.open_connection(upstream.host, upstream.port)
        try:
            if upstream.scheme.startswith("socks4"):
                await self._socks4(reader, writer, host, port)
            elif upstream.scheme == "http":
                await self._http(reader, writer, host, port)
            else:
                await self._socks5(reader, writer, host, port)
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
                raise RelayError(f"the proxy {upstream.label} refused the login", _NOT_ALLOWED)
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

    async def _http(self, reader, writer, host: str, port: int) -> None:
        """A tunnel through an HTTP proxy (CONNECT), its login sent at once: the proxy never
        has to ask for it, which would cost a round trip to it for every new context."""
        upstream = self.upstream
        target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        head = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        if upstream.username is not None:
            login = f"{upstream.username}:{upstream.password or ''}".encode()
            head += f"Proxy-Authorization: Basic {base64.b64encode(login).decode()}\r\n"
        writer.write(head.encode("latin-1") + b"\r\n")
        status = await reader.readline()
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass  # The answer's headers: nothing in them matters here.
        parts = status.split()
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        if code == 407:
            raise RelayError(f"the proxy {upstream.label} refused the login", _NOT_ALLOWED)
        if code != 200:
            raise RelayError(f"the proxy {upstream.label} could not connect ({code})", _REFUSED)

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


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            if writer.can_write_eof():
                writer.write_eof()
