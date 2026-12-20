"""Recognising the pages that bot protections and rate limits answer with. Experimental.

    detect(403, response.headers, response.text, response.url)  # -> "cloudflare"

The answer names what answered instead of the site: "cloudflare", "akamai", "datadome",
"perimeterx", "imperva", "aws-waf", "kasada", "vercel", "sucuri", "google" (its "unusual
traffic" page), "captcha" (a page that is mostly a captcha) or "rate-limit" (429). None when
the page looks like the site's own.

Each mark is one the protection puts only on the pages it answers with, or on them together
with a refusing status: sites behind DataDome or Imperva carry their scripts on every page,
and a login form may show a captcha, so neither counts alone. It looks at the status, the
headers and the start of the text; it can miss a block, and a site can look like one.
"""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

# Statuses protections answer with: refusal, rate limit, a challenge to solve first.
_REFUSING = frozenset({202, 403, 405, 429, 503})
_READ = 200_000  # A block page is small; the start of a large page is enough.
_CAPTCHAS = (
    "g-recaptcha",
    "h-captcha",
    "hcaptcha.com/1/api.js",
    "recaptcha/api.js",
    "cf-turnstile",
)
_CAPTCHA_TITLES = ("captcha", "robot", "verify", "human", "security check", "are you")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title", re.IGNORECASE | re.DOTALL)
# Every mark detect() looks for in the start of a page. A page read without its HTML
# (html=False) looks for these in itself and reports the ones it holds (see Seen).
MARKS = (
    "_cf_chl_opt",
    "challenge-platform",
    "cf-error-details",
    "just a moment",
    "| cloudflare",
    "awswaf",
    "aws-waf-token",
    "captcha-delivery.com",
    "px-captcha",
    "_pxappid",
    "incapsula incident id",
    "_incapsula_resource",
    "vercel security checkpoint",
    "sucuri website firewall",
    "errors.edgesuite.net",
    "/_sec/cp_challenge/",
    "detected unusual traffic from your computer network",
    *_CAPTCHAS,
)
_MARK_SET = frozenset(MARKS)


class Seen:
    """What a page found of MARKS in the start of its own HTML, lower-cased, as detect()
    reads a text: the marks it holds, its first <title> there and the HTML's length."""

    def __init__(self, found, title: str = "", size: int = 0):
        self.found = frozenset(found)
        self.title = title
        self.size = size

    def __contains__(self, mark: str) -> bool:
        if mark not in _MARK_SET:
            raise KeyError(f"{mark!r} is not one of blocks.MARKS")
        return mark in self.found


def detect(
    status: int,
    headers: Mapping[str, str],
    text: str = "",
    url: str = "",
    seen: Seen | None = None,
) -> str | None:
    """What answered instead of the site, or None. See the module's description. `seen`
    stands for the text: what a page found in itself."""
    names = {str(key).lower(): str(value).lower() for key, value in headers.items()}
    page = seen if seen is not None else text[:_READ].lower()
    refused = status in _REFUSING
    server = names.get("server", "")
    if names.get("cf-mitigated") == "challenge" or "_cf_chl_opt" in page:
        return "cloudflare"
    if (
        refused
        and "cloudflare" in server
        and any(
            mark in page
            for mark in ("challenge-platform", "cf-error-details", "just a moment", "| cloudflare")
        )
    ):
        return "cloudflare"
    if "x-amzn-waf-action" in names or (refused and ("awswaf" in page or "aws-waf-token" in page)):
        return "aws-waf"
    if refused and any(key.startswith("x-kpsdk") for key in names):
        return "kasada"
    if "captcha-delivery.com" in page or (refused and ("x-datadome" in names or "x-dd-b" in names)):
        return "datadome"
    if "px-captcha" in page or (refused and "_pxappid" in page):
        return "perimeterx"
    if "incapsula incident id" in page or (refused and "_incapsula_resource" in page):
        return "imperva"
    if names.get("x-vercel-mitigated") == "challenge" or "vercel security checkpoint" in page:
        return "vercel"
    if "x-sucuri-block" in names or "sucuri website firewall" in page:
        return "sucuri"
    if refused and (
        "akamaighost" in server or "errors.edgesuite.net" in page or "/_sec/cp_challenge/" in page
    ):
        return "akamai"
    address = urlsplit(url)
    if ("google." in (address.hostname or "") and address.path.startswith("/sorry")) or (
        "detected unusual traffic from your computer network" in page
    ):
        return "google"
    if any(mark in page for mark in _CAPTCHAS):
        if seen is not None:
            title, small = seen.title, seen.size < 20_000
        else:
            found = _TITLE.search(page)
            title = found.group(1) if found else ""
            small = len(text) < 20_000
        if refused or (small and any(word in title for word in _CAPTCHA_TITLES)):
            return "captcha"
    if status == 429:
        return "rate-limit"
    return None
