"""Every exception leanpage raises on purpose derives from `LeanpageError`."""


class LeanpageError(Exception):
    """Base exception for lifecycle, navigation, and protocol failures."""


class BrowserNotFoundError(LeanpageError):
    """No Chrome, Chromium or Edge was found. Install one or point `executable` at it."""


class BrowserClosedError(LeanpageError):
    """The session, the page or Chromium itself is gone."""


class NavigationError(LeanpageError):
    """The page could not be loaded: DNS, TLS, connection, or a refused navigation."""


class ProxyError(NavigationError):
    """The proxy refused the connection or the credentials, or did not answer in time; the
    site itself was not reached."""


class HTTPError(NavigationError):
    """Raised by `raise_for_status()` for a 4xx or 5xx answer. `response` holds it."""

    def __init__(self, message: str, response=None):
        super().__init__(message)
        self.response = response


class RequestTimeout(LeanpageError, TimeoutError):
    """No document arrived within the timeout. Also caught by `except TimeoutError`."""


class TrafficLimitExceeded(LeanpageError):
    """The session has received its `max_bytes`; it starts no more requests."""


class JavaScriptError(LeanpageError):
    """A script given to `evaluate` threw, or could not be compiled."""


class ProtocolError(LeanpageError):
    """Chromium rejected a DevTools command."""

    def __init__(self, method: str, error: dict):
        self.method = method
        self.code = error.get("code")
        super().__init__(f"{method}: {error.get('message', 'protocol error')} ({self.code})")
