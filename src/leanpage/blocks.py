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


def detect(status: int, headers: Mapping[str, str], text: str = "", url: str = "") -> str | None:
    """What answered instead of the site, or None. See the module's description."""
    names = {str(key).lower(): str(value).lower() for key, value in headers.items()}
    page = text[:_READ].lower()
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
        found = _TITLE.search(page)
        title = found.group(1) if found else ""
        small = len(text) < 20_000
        if refused or (small and any(word in title for word in _CAPTCHA_TITLES)):
            return "captcha"
    if status == 429:
        return "rate-limit"
    return None
