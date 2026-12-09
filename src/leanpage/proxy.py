from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit

SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})


@dataclass(frozen=True)
class Proxy:
    scheme: str
    host: str
    port: int
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    url: str = field(default="", repr=False, compare=False)  # As given; not identity.

    @classmethod
    def parse(cls, value: str) -> "Proxy":
        try:
            parts = urlsplit(value)
            if parts.scheme not in SCHEMES:
                raise ValueError
            if not parts.hostname or parts.port is None:
                raise ValueError
            if parts.path not in {"", "/"} or parts.query or parts.fragment:
                raise ValueError
            return cls(
                parts.scheme,
                parts.hostname,
                parts.port,
                unquote(parts.username) if parts.username is not None else None,
                unquote(parts.password or "") if parts.username is not None else None,
                value,
            )
        except ValueError:
            raise ValueError(
                "Proxy must be http(s)://[user:password@]host:port, socks5(h)://... "
                "or socks4(a)://..."
            ) from None

    @classmethod
    def lenient(cls, value: str) -> "Proxy":
        """Also accept what proxy lists contain: `user:password@host:port` without a scheme
        (http is assumed) and `host:port:user:password`."""
        value = value.strip()
        if "://" not in value:
            parts = value.split(":")
            if "@" not in value and len(parts) == 4:
                host, port, user, password = parts
                value = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
            value = "http://" + value
        return cls.parse(value)

    @property
    def server(self) -> str:
        """The address for Chromium, which resolves names through every SOCKS5 proxy."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "socks5" if self.scheme == "socks5h" else self.scheme
        return f"{scheme}://{host}:{self.port}"

    @property
    def http_login(self) -> bool:
        """Whether Chromium answers this proxy's 407 with the credentials: HTTP(S) ones.
        A SOCKS login goes through leanpage's relay (see relay.py)."""
        return self.username is not None and not self.scheme.startswith("socks")

    @property
    def curl(self) -> str:
        """The address for curl, credentials included: SOCKS5 resolving names on the proxy,
        as Chromium does."""
        credentials = ""
        if self.username is not None:
            user = quote(self.username, safe="")
            credentials = f"{user}:{quote(self.password or '', safe='')}@"
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "socks5h" if self.scheme.startswith("socks5") else self.scheme
        return f"{scheme}://{credentials}{host}:{self.port}"

    @property
    def label(self) -> str:
        """Safe to print and log: the address and the user name, never the password."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        address = f"{host}:{self.port}"
        return f"{self.username}@{address}" if self.username else address
