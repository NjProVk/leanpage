"""leanpage: load web pages through a real Chromium with the ease of an HTTP client.

    from leanpage import Session

    with Session(proxy="http://user:password@host:8080") as session:
        response = session.get("https://example.com")
        print(response.status_code, response.text)

Names are imported on first use. Sessions need only `websockets`; the interactive browser
API (`Browser`, `AsyncBrowser`, pools) additionally needs `curl_cffi` and `selectolax`,
installed with `pip install "leanpage[full]"`.
"""

from importlib import import_module

__version__ = "0.10.0"

_EXPORTS = {
    # Sessions: one call, one page.
    "AsyncSession": ".session",
    "Session": ".session",
    "get": ".session",
    "post": ".session",
    "Response": ".response",
    "ProxyPool": ".proxypool",
    "ProxyStats": ".proxypool",
    "Retry": ".retry",
    "RequestOptions": ".options",
    "SessionOptions": ".options",
    "ManyOptions": ".options",
    "RateLimit": ".retry",
    "StaticCache": ".staticcache",
    "ChangeWatch": ".watch",
    "Change": ".watch",
    "TRACKERS": ".blocking",
    "configure": ".engine",
    "stats": ".engine",
    # Interactive browser API: pages you click, fill and script.
    "AsyncBrowser": ".browser",
    "AsyncBrowserPool": ".pool",
    "AsyncPage": ".page",
    "AsyncFrame": ".page",
    "Browser": ".sync",
    "BrowserPool": ".sync",
    "Page": ".syncpage",
    "Frame": ".syncpage",
    "Document": ".document",
    "Download": ".downloads",
    "Fingerprint": ".fingerprint",
    "FontPreferences": ".fonts",
    "ChallengeStatus": ".turnstile",
    # Errors.
    "LeanpageError": ".errors",
    "BrowserClosedError": ".errors",
    "BrowserNotFoundError": ".errors",
    "HTTPError": ".errors",
    "JavaScriptError": ".errors",
    "NavigationError": ".errors",
    "ProtocolError": ".errors",
    "ProxyError": ".errors",
    "RequestTimeout": ".errors",
    "TrafficLimitExceeded": ".errors",
}
__all__ = ["__version__", *_EXPORTS]


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted({*globals(), *_EXPORTS})
