"""mode="auto": read a page's HTML as the server sent it, and render only when that is not enough.

A raw request costs a few milliseconds; rendering costs tens to hundreds. Most pages that a
script does not build can be read raw. The test is deliberately simple and errs towards
rendering: a page that might need it gets it.
"""

import re

_CHALLENGE_MARKERS = (
    "cf-chl",
    "challenge-platform",
    "_cf_chl_opt",
    "just a moment...",
    "checking your browser",
    "ddos-guard",
    "enable javascript and cookies to continue",
)
_NEEDS_SCRIPT = re.compile(
    r"<noscript\b[^>]*>[^<]{0,300}(?:enable|turn on|requires?|need)[^<]{0,40}javascript",
    re.IGNORECASE,
)
_EMPTY_ROOT = re.compile(
    r"<(?:div|main|section)\b[^>]*\bid=[\"']?(?:root|app|__next|__nuxt|svelte|main-app)\b"
    r"[^>]*>\s*</(?:div|main|section)>",
    re.IGNORECASE,
)
_INVISIBLE = re.compile(
    r"<(script|style|noscript|template|svg|head)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_TAG = re.compile(r"<[^>]+>")
_SCRIPT_TAG = re.compile(r"<script\b([^>]*)>", re.IGNORECASE)
_SCRIPT_TYPE = re.compile(r"\btype\s*=\s*[\"']?([^\"'\s>]+)", re.IGNORECASE)
_RUNNABLE = {"", "module", "text/javascript", "application/javascript", "text/ecmascript"}

# Less readable text than this, and at least one script: the page is probably built by it.
MIN_TEXT = 200


def visible_text_length(html: str) -> int:
    """About how many characters of text a person would see; tags and scripts left out."""
    stripped = _TAG.sub(" ", _INVISIBLE.sub(" ", html))
    return len(" ".join(stripped.split()))


def runs_scripts(html: str) -> bool:
    """Whether the page has a script that runs; JSON-LD and templates are only data."""
    for match in _SCRIPT_TAG.finditer(html):
        kind = _SCRIPT_TYPE.search(match.group(1))
        if (kind.group(1).lower() if kind else "") in _RUNNABLE:
            return True
    return False


def needs_rendering(status: int, content_type: str, html: str) -> bool:
    """Whether a page read raw probably differs from what a browser would show."""
    if content_type and "html" not in content_type:
        return False  # JSON, text, images: what came is what there is.
    lowered = html[:200_000].lower()
    if status in (401, 403, 429, 503) and any(mark in lowered for mark in _CHALLENGE_MARKERS):
        return True  # A check that only a browser running its script passes.
    if _NEEDS_SCRIPT.search(lowered) or _EMPTY_ROOT.search(lowered):
        return True
    return visible_text_length(html) < MIN_TEXT and runs_scripts(html)
