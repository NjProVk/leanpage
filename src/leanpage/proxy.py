from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit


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
            if parts.scheme not in {"http", "https", "socks5", "socks5h"}:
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
                "Proxy must be http(s)://[user:password@]host:port or socks5(h)://..."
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
        host = f"[{self.host}]" if ":" in self.host else self.host
        scheme = "socks5" if self.scheme == "socks5h" else self.scheme
        return f"{scheme}://{host}:{self.port}"

    @property
    def label(self) -> str:
        """Safe to print and log: the address and the user name, never the password."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        address = f"{host}:{self.port}"
        return f"{self.username}@{address}" if self.username else address

    def validate_browser(self) -> None:
        if self.scheme.startswith("socks") and self.username is not None:
            raise ValueError(
                "Chromium does not support authenticated SOCKS proxies. "
                "Use HTTP(S) proxy auth for rendering; HTTP mode supports SOCKS5 auth."
            )
