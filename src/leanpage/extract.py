"""Reading a page's HTML: links, metadata, structured data, tables, Markdown, and specs.

Every function takes an HTML string and returns plain Python values. All but `extract_html`
use only the standard library; `extract_html` needs selectolax (`leanpage[parse]`).

A spec describes what to pick from a page, as a dict of field name -> rule:

    {"title": "h1", "links": ["a@href"], "products": [{"_": ".product", "name": "h2"}]}

`compile_spec` turns it into JavaScript that runs inside the page; `extract_html` applies it
to HTML in Python. On the same document both give the same result.
"""

import dataclasses
import functools
import json
import math
import re
from html import unescape
from html.entities import html5 as _ENTITIES
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

__all__ = [
    "compile_spec",
    "extract_html",
    "json_ld",
    "links",
    "markdown",
    "meta",
    "page_data",
    "selector",
    "skeleton",
    "suggest_spec",
    "tables",
    "typed",
]


# --- Tokens --------------------------------------------------------------------------------------
#
# A tokenizer on regular expressions rather than html.parser: it follows the same HTML rules
# for tags, attributes, comments and raw text, and is about four times faster, which is what
# lets a 2 MB page become Markdown in a fraction of a second.

_SPACE_CHARS = "\t\n\f\r "
_ATTRIBUTES = r"""((?:[^>"']+|"[^"]*"|'[^']*'|["'])*)(?:>|\Z)"""  # Never backtracks: see below.
_COMMENT = r"!--(?:-?>|.*?(?:--!?>|\Z))"
_ANY_NAME = r"[A-Za-z][^\t\n\f\r />]*"
# Every alternative can end at the end of the input, so a search never fails after it has
# started a match, and the nested repetition in _ATTRIBUTES never has to backtrack.
_EVERY_TAG = re.compile(
    rf"<(?:({_ANY_NAME}){_ATTRIBUTES}|/({_ANY_NAME})[^>]*(?:>|\Z)|{_COMMENT}|[!?/][^>]*(?:>|\Z))",
    re.DOTALL,
)
# Their content is text up to their own end tag, whatever it looks like.
_RAW_TEXT = frozenset({"script", "style", "xmp", "iframe", "noembed", "noframes"})
_RCDATA = frozenset({"title", "textarea"})  # The same, with character references decoded.
_ATTRIBUTE = re.compile(
    r"""([^\t\n\f\r />][^\t\n\f\r />=]*)(?:[\t\n\f\r ]*=[\t\n\f\r ]*("[^"]*"|'[^']*'|[^\t\n\f\r >]*))?"""
)
_REFERENCE = re.compile(r"&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]*;?)")


@functools.cache
def _some_tags(names: frozenset) -> re.Pattern:
    """A tag pattern that sees only `names` (and comments, and raw text to step over)."""
    alternatives = "|".join(sorted(names | _RAW_TEXT | _RCDATA))
    name = rf"(?i:{alternatives})(?=[\t\n\f\r />])"
    return re.compile(rf"<(?:({name}){_ATTRIBUTES}|/({name})[^>]*(?:>|\Z)|{_COMMENT})", re.DOTALL)


@functools.cache
def _end_of(name: str) -> re.Pattern:
    return re.compile(rf"</{name}(?=[\t\n\f\r />])[^>]*(?:>|\Z)", re.IGNORECASE)


def _tokens(html: str, pattern: re.Pattern = _EVERY_TAG, text: bool = True):
    """(name, attributes, is_end) for each tag, and (None, text, False) for text between them.

    `attributes` is the raw attribute source; see `_attributes`. The content of script,
    style and similar elements comes as one text token, raw, even when `text` is false.
    """
    position, size = 0, len(html)
    search = pattern.search
    while position < size:
        found = search(html, position)
        start = size if found is None else found.start()
        if text and start > position:
            chunk = html[position:start]
            yield None, unescape(chunk) if "&" in chunk else chunk, False
        if found is None:
            return
        position = found.end()
        name = found.group(1)
        if name is None:
            name = found.group(3)
            if name is not None:
                yield name.lower(), "", True
            continue  # A comment, a doctype or the like.
        name = name.lower()
        yield name, found.group(2) or "", False
        if name in _RAW_TEXT or name in _RCDATA:
            end = _end_of(name).search(html, position)
            stop = size if end is None else end.start()
            if stop > position:
                chunk = html[position:stop]
                yield None, unescape(chunk) if name in _RCDATA and "&" in chunk else chunk, False
            yield name, "", True
            position = size if end is None else end.end()


def _decode_attribute(value: str) -> str:
    """Character references in an attribute value, decoded the way a browser decodes them.

    Unlike in text, `&copy=2` in a URL stays as written: a reference without a semicolon
    followed by '=' or a letter is not one.
    """

    def replace(found: re.Match) -> str:
        reference = found.group(1)
        if reference[-1] == ";" or reference[0] == "#":
            return unescape(found.group(0))
        if reference in _ENTITIES and value[found.end() : found.end() + 1] != "=":
            return _ENTITIES[reference]
        return found.group(0)

    return _REFERENCE.sub(replace, value)


def _attributes(source: str) -> dict[str, str]:
    """Attribute source -> {name: value}. Names in lower case, the first of a repeated one
    wins, and a bare attribute (`<input disabled>`) has the value ""."""
    found: dict[str, str] = {}
    for name, value in _ATTRIBUTE.findall(source):
        name = name.lower()
        if name in found:
            continue
        if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        found[name] = _decode_attribute(value) if "&" in value else value
    return found


def _self_closed(source: str) -> bool:
    return source.rstrip(_SPACE_CHARS).endswith("/")


# --- URLs ------------------------------------------------------------------------------------

_URL_EDGES = "".join(map(chr, range(0x21)))  # What the URL parser strips: C0 controls, space.
_URL_TABS = re.compile(r"[\t\n\r]")  # ...and removes anywhere inside.
_URL_UNSAFE = re.compile(r'[^\x21-\x7e]|["<>`]')  # What it percent-encodes in every part.
_DEFAULT_PORT = {"http": ":80", "https": ":443"}
# A URL already in the form `_absolute` gives: lower-case host, a path, nothing to encode.
_NORMAL_URL = re.compile(r"https?://[a-z0-9.-]+(:[0-9]+)?/[^\x00-\x20\"<>`\\\x7f-\U0010ffff]*")


def _percent(match: re.Match) -> str:
    return quote(match.group(0), safe="")


def _absolute(base: str, ref: str) -> str:
    """`ref` made absolute against `base`, normalised as a browser's `a.href` would be.

    Covers what ordinary pages contain: relative paths, case and default ports in the
    host, an empty path, spaces and non-ASCII characters. Other schemes come back as given.
    """
    ref = _URL_TABS.sub("", ref.strip(_URL_EDGES))
    try:
        url = urljoin(base, ref) if ref else base.partition("#")[0]
        parts = urlsplit(url)
    except ValueError:  # An unclosed IPv6 bracket and the like: not a URL a browser follows.
        return ref
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORT:
        return url
    user, at, host = parts.netloc.rpartition("@")
    host = host.lower()
    if host.endswith(_DEFAULT_PORT[scheme]):
        host = host[: -len(_DEFAULT_PORT[scheme])]
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    url = urlunsplit((scheme, user + at + host, parts.path or "/", parts.query, parts.fragment))
    return _URL_UNSAFE.sub(_percent, url) if _URL_UNSAFE.search(url) else url


class _Resolver:
    """`_absolute` against one base, with shortcuts for the common shapes of links."""

    def __init__(self, base: str):
        self.base = base
        self.known: dict[str, str] = {}
        normal = _NORMAL_URL.match(base)
        # Root-relative links ("/shop?x=1") are the origin plus the link, if the base is clean.
        self.origin = base[: base.index("/", base.index("//") + 2)] if normal else None
        if normal and normal.group(1) and _DEFAULT_PORT[base[: base.index(":")]] == normal.group(1):
            self.origin = None

    def __call__(self, ref: str) -> str:
        found = self.known.get(ref)
        if found is None:
            found = self.known[ref] = self._resolve(ref)
        return found

    def _resolve(self, ref: str) -> str:
        if (
            self.origin is not None
            and ref[:1] == "/"
            and ref[1:2] != "/"
            and "/." not in ref
            and _NORMAL_URL.fullmatch(self.origin + ref)
        ):
            return self.origin + ref
        found = _NORMAL_URL.fullmatch(ref)
        if found and "/." not in ref:
            port = found.group(1)
            if port is None or port != _DEFAULT_PORT[ref[: ref.index(":")]]:
                return ref
        return _absolute(self.base, ref)


def _base_of(base_url: str, href: str | None) -> str:
    """The URL relative links resolve against: the page's own, or its <base href>."""
    if href is None:
        return base_url
    resolved = _absolute(base_url, href)
    # A browser ignores a <base> that points at data: or javascript:.
    return resolved if urlsplit(resolved).scheme in _DEFAULT_PORT else base_url


# --- Links, metadata, JSON-LD --------------------------------------------------------------------

_LINK_TAGS = _some_tags(frozenset({"a", "base", "template"}))
_SKIPPED_SCHEMES = ("mailto:", "javascript:", "tel:")


def links(html: str, base_url: str, internal: bool | None = None) -> list[str]:
    """Absolute http(s) addresses of the page's <a href> links, in document order.

    Relative links resolve against <base href> if the page has one, else `base_url`.
    Fragments are removed and each address is listed once. `mailto:`, `javascript:` and
    `tel:` links are left out. `internal=True` keeps links to the host of `base_url`,
    `internal=False` links to other hosts.
    """
    hrefs: list[str] = []
    base_href = None
    inert = 0  # Inside <template>: content that is not part of the page.
    for name, source, is_end in _tokens(html, _LINK_TAGS, text=False):
        if name == "a":
            if not is_end and not inert and "href" in source.lower():
                href = _attributes(source).get("href")
                if href:
                    hrefs.append(href)
        elif name == "template":
            if is_end:
                inert = max(inert - 1, 0)
            elif not _self_closed(source):
                inert += 1
        elif name == "base" and base_href is None and not is_end:
            base_href = _attributes(source).get("href")
    resolve = _Resolver(_base_of(base_url, base_href))
    host = (urlsplit(base_url).hostname or "").lower()
    found: dict[str, None] = {}
    for href in dict.fromkeys(hrefs):
        stripped = href.strip(_URL_EDGES)
        if not stripped or stripped[:11].lower().startswith(_SKIPPED_SCHEMES):
            continue
        url = resolve(stripped).partition("#")[0]
        if not url.startswith(("http://", "https://")):
            continue
        try:
            to = urlsplit(url).hostname
        except ValueError:  # An address no browser would follow.
            continue
        if to and (internal is None or (to == host) is internal):
            found[url] = None
    return list(found)


_IMAGE_TAGS = _some_tags(frozenset({"img", "source", "meta", "base", "template"}))
_IMAGE_META = frozenset(
    {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"}
)


def _image_urls(html: str, base_url: str) -> list[str]:
    """Absolute http(s) addresses of the page's images, each once, in page order: <img> src,
    data-src and srcset, <source srcset>, and the Open Graph and Twitter images."""
    found: list[str] = []
    base_href = None
    inert = 0
    for name, source, is_end in _tokens(html, _IMAGE_TAGS, text=False):
        if name == "template":
            if is_end:
                inert = max(inert - 1, 0)
            elif not _self_closed(source):
                inert += 1
            continue
        if is_end or inert:
            continue
        if name == "base":
            if base_href is None:
                base_href = _attributes(source).get("href")
            continue
        attributes = _attributes(source)
        if name == "meta":
            key = (attributes.get("property") or attributes.get("name") or "").strip().lower()
            if key in _IMAGE_META and attributes.get("content"):
                found.append(attributes["content"])
            continue
        if name == "img":
            found += [attributes[key] for key in ("src", "data-src") if attributes.get(key)]
        for key in ("srcset", "data-srcset") if name == "img" else ("srcset",):
            for candidate in (attributes.get(key) or "").split(","):
                address = candidate.strip(_SPACE_CHARS).split(maxsplit=1)
                if address:
                    found.append(address[0])
    resolve = _Resolver(_base_of(base_url, base_href))
    images: dict[str, None] = {}
    for ref in found:
        ref = ref.strip(_URL_EDGES)
        if ref and not ref[:5].lower() == "data:":
            url = resolve(ref).partition("#")[0]
            if url.startswith(("http://", "https://")):
                images[url] = None
    return list(images)


_META_TAGS = _some_tags(frozenset({"meta", "link", "title", "html", "base", "svg"}))
# Open Graph and Twitter properties whose value is an address.
_OG_URLS = frozenset(
    {"image", "image:url", "image:secure_url", "url", "video", "video:url", "video:secure_url"}
    | {"audio", "audio:url", "audio:secure_url"}
)
_TWITTER_URLS = frozenset({"image", "image:src", "player", "player:stream"})


def _words(text: str | None) -> str | None:
    """Runs of whitespace as one space, trimmed; None for nothing at all."""
    if text is None:
        return None
    return " ".join(text.split()) or None


def meta(html: str, base_url: str) -> dict:
    """The page's metadata, as a dict:

    title        the <title>, entities decoded, whitespace collapsed
    description  <meta name="description">
    canonical    <link rel="canonical">, as an absolute address
    lang         <html lang>
    robots       <meta name="robots">
    og           Open Graph properties without the prefix: {"title": ..., "image": ...}
    twitter      Twitter card properties without the prefix: {"card": ...}

    A value the page does not have, or has empty, is None; `og` and `twitter` are then
    empty dicts. Addresses (canonical, images, videos) are made absolute.
    """
    title: str | None = None
    lang = base_href = canonical = None
    named: dict[str, str] = {}
    og: dict[str, str] = {}
    twitter: dict[str, str] = {}
    svg = 0  # An SVG has <title> elements of its own.
    seen_html = in_title = False
    for name, source, is_end in _tokens(html, _META_TAGS, text=False):
        if name is None:
            if in_title and title is None:
                title = source
            continue
        if is_end:
            if name == "svg":
                svg = max(svg - 1, 0)
            elif name == "title":
                if in_title and title is None:
                    title = ""
                in_title = False
            continue
        if name == "meta":
            found = _attributes(source)
            content = found.get("content")
            if content is None:
                continue
            for key in (found.get("property"), found.get("name")):
                key = (key or "").strip()
                lower = key.lower()
                if lower.startswith("og:"):
                    og.setdefault(key[3:], content)
                elif lower.startswith("twitter:"):
                    twitter.setdefault(key[8:], content)
                elif lower in ("description", "robots"):
                    named.setdefault(lower, content)
        elif name == "link":
            if canonical is None and "canonical" in source.lower():
                found = _attributes(source)
                if "canonical" in found.get("rel", "").lower().split():
                    canonical = found.get("href")
        elif name == "title":
            in_title = title is None and not svg
        elif name == "svg":
            if not _self_closed(source):
                svg += 1
        elif name == "html":
            if not seen_html:
                seen_html = True
                lang = _attributes(source).get("lang")
        elif name == "base" and base_href is None:
            base_href = _attributes(source).get("href")
    resolve = _Resolver(_base_of(base_url, base_href))

    def properties(found: dict[str, str], addresses: frozenset) -> dict[str, str]:
        result = {}
        for key, value in found.items():
            value = " ".join(value.split())
            result[key] = resolve(value) if value and key.lower() in addresses else value
        return result

    canonical = (canonical or "").strip()
    return {
        "title": _words(title),
        "description": _words(named.get("description")),
        "canonical": resolve(canonical) if canonical else None,
        "lang": _words(lang),
        "robots": _words(named.get("robots")),
        "og": properties(og, _OG_URLS),
        "twitter": properties(twitter, _TWITTER_URLS),
    }


_SCRIPT_TAGS = _some_tags(frozenset({"script"}))
_LD_JSON = re.compile("ld\\+json", re.IGNORECASE)


def json_ld(html: str) -> list:
    """Every <script type="application/ld+json"> parsed, in document order.

    A script holding a JSON array contributes its items. Scripts that are not valid JSON
    are skipped; raw control characters inside strings, which some sites emit, are accepted.
    """
    if not _LD_JSON.search(html):  # Most pages have none: skip the parse.
        return []
    found: list = []
    reading = False
    for name, source, is_end in _tokens(html, _SCRIPT_TAGS, text=False):
        if name == "script":
            kind = "" if is_end else _attributes(source).get("type", "")
            reading = kind.split(";", 1)[0].strip(_SPACE_CHARS).lower() == "application/ld+json"
        elif name is None and reading:
            reading = False
            try:
                value = json.loads(source, strict=False)
            except ValueError:
                continue
            if isinstance(value, list):
                found.extend(value)
            else:
                found.append(value)
    return found


# --- The data a page carries for its scripts ----------------------------------------------------

_STATES = ("__INITIAL_STATE__", "__APOLLO_STATE__", "__PRELOADED_STATE__", "__NUXT__")
_DATA_MARKS = re.compile("application/json|" + "|".join(_STATES), re.IGNORECASE)
_ASSIGNED = re.compile(
    r"""(?:\bwindow\s*\.\s*|\bwindow\s*\[\s*["']|\bself\s*\.\s*|\bglobalThis\s*\.\s*"""
    r"""|\b(?:var|let|const)\s+|(?<![\w$.]))("""
    + "|".join(_STATES)
    + r""")["']?\s*\]?\s*=(?!=)\s*"""
)
_JSON_PARSE = re.compile(r"JSON\s*\.\s*parse\s*\(\s*")
_CLOSING = re.compile(r"\s*\)")
_JS_TYPES = frozenset(
    {"", "text/javascript", "application/javascript", "module", "text/ecmascript"}
)
_DECODER = json.JSONDecoder(strict=False)


def page_data(html: str) -> dict:
    """The JSON a page carries for its own scripts, by where it came from:

    __NEXT_DATA__        Next.js: <script id="__NEXT_DATA__" type="application/json">
    __NUXT_DATA__        Nuxt 3: the same, in devalue's format, decoded
    __INITIAL_STATE__, __APOLLO_STATE__, __PRELOADED_STATE__, __NUXT__
                         a script's `window.NAME = {...}` (or `JSON.parse("...")`), when
                         what is assigned is plain JSON; JavaScript beyond JSON is skipped
    other ids            any other <script type="application/json" id="...">
    script:1, script:2   such scripts without an id, in page order

    JSON-LD is left out: see `json_ld`. A name found twice keeps its first value; what does
    not parse is skipped.
    """
    if not _DATA_MARKS.search(html):  # Most pages have none: skip the parse.
        return {}
    found: dict = {}
    unnamed = 0
    kind = ident = None
    for name, source, is_end in _tokens(html, _SCRIPT_TAGS, text=False):
        if name == "script":
            if is_end:
                kind = None
                continue
            attributes = _attributes(source)
            kind = attributes.get("type", "").split(";", 1)[0].strip(_SPACE_CHARS).lower()
            ident = attributes.get("id")
            if "src" in attributes and kind in _JS_TYPES:
                kind = None  # Its text is not what runs.
            continue
        if kind is None:
            continue
        if kind == "application/json":
            try:
                value = json.loads(source, strict=False)
            except ValueError:
                continue
            if ident == "__NUXT_DATA__":
                value = _devalued(value)
            elif not ident:
                unnamed += 1
                ident = f"script:{unnamed}"
            found.setdefault(ident, value)
        elif kind in _JS_TYPES and "__" in source:
            for assignment in _ASSIGNED.finditer(source):
                value = _assigned(source, assignment.end())
                if value is not _NOTHING:
                    found.setdefault(assignment.group(1), value)
        kind = None
    return found


_NOTHING = object()


def _assigned(source: str, start: int):
    """The JSON value assigned at `start`, or _NOTHING when it is not plain JSON."""
    parse = _JSON_PARSE.match(source, start)
    try:
        if parse is not None:  # JSON.parse("..."): a JSON string that holds JSON.
            text, end = _DECODER.raw_decode(source, parse.end())
            closing = _CLOSING.match(source, end)
            if not isinstance(text, str) or closing is None:
                return _NOTHING
            value, end = json.loads(text, strict=False), closing.end()
        else:
            value, end = _DECODER.raw_decode(source, start)
    except ValueError:
        return _NOTHING
    rest = source[end:]
    after = rest.lstrip(_SPACE_CHARS)
    if after and after[0] not in ";," and "\n" not in rest[: len(rest) - len(after)]:
        return _NOTHING  # More expression follows: `{...}.data`, `{...} || {}`.
    return value


# devalue's markers for values that JSON lacks.
_UNDEFINED, _HOLE, _NAN, _INFINITY, _MINUS_INFINITY, _MINUS_ZERO = -1, -2, -3, -4, -5, -6


def _devalued(values):
    """A payload in devalue's format (Nuxt 3's __NUXT_DATA__) as plain Python values.

    The payload is a flat array: values refer to others by index. Dates come as ISO strings,
    sets as lists, maps as dicts (lists of pairs when a key is not a string), BigInts as
    int, NaN, the infinities and undefined as None. Nuxt's own types (Ref, Reactive, ...)
    are the value inside them. A value that refers back to itself has None there.
    """
    if not isinstance(values, list) or not values:
        return None
    done: dict[int, object] = {}
    building: set[int] = set()

    def hydrate(index, depth: int = 0):
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            return 0 if index == _MINUS_ZERO else None  # As JSON.stringify writes them.
        if index in done:
            return done[index]
        if index in building or index >= len(values) or depth > 400:
            return None  # A cycle, a reference to nowhere, or nesting beyond reason.
        value = values[index]
        if not isinstance(value, (list, dict)):
            done[index] = value
            return value
        building.add(index)
        try:
            if isinstance(value, dict):
                result = {key: hydrate(item, depth + 1) for key, item in value.items()}
            else:
                result = typed(value, depth)
                if result is _NOTHING:
                    result = [None if item == _HOLE else hydrate(item, depth + 1) for item in value]
        finally:
            building.discard(index)
        done[index] = result
        return result

    def typed(value: list, depth: int):
        if not value or not isinstance(value[0], str):
            return _NOTHING
        kind, rest = value[0], value[1:]
        if kind in ("Date", "RegExp"):
            return rest[0] if kind == "Date" and rest else "/".join(["", *map(str, rest)])
        if kind == "BigInt":
            try:
                return int(rest[0])
            except (IndexError, TypeError, ValueError):
                return None
        if kind == "Set":
            return [hydrate(item, depth + 1) for item in rest]
        if kind in ("Map", "null"):
            pairs = [
                (key if kind == "null" else hydrate(key, depth + 1), hydrate(item, depth + 1))
                for key, item in zip(rest[::2], rest[1::2], strict=False)  # An odd one: gone.
            ]
            if all(isinstance(key, str) for key, _ in pairs):
                return dict(pairs)
            return [list(pair) for pair in pairs]
        if kind in ("EmptyRef", "EmptyShallowRef"):
            inner = hydrate(rest[0], depth + 1) if rest else None
            if inner == "_" or not isinstance(inner, str):
                return None
            try:
                return json.loads(inner)
            except ValueError:
                return inner
        if kind == "Object":
            return rest[0] if rest else None
        # Nuxt's revivers (Ref, Reactive, ShallowRef, NuxtError, Island) and an app's own.
        return hydrate(rest[0], depth + 1) if rest else None

    return hydrate(0)


# --- A small document tree, for tables and Markdown --------------------------------------------

_VOID = frozenset(
    "area base basefont bgsound br col embed hr img input keygen link meta param source "
    "track wbr".split()
)
# Never shown by a browser: dropped while parsing, with everything inside.
_DROPPED = frozenset(
    "script style noscript template svg title iframe noembed noframes select datalist "
    "textarea video audio canvas".split()
)
# What may stand in <head>; anything else there means the body has begun.
_HEAD_CONTENT = frozenset(
    "base basefont bgsound link meta title style script noscript template".split()
)
_SPECIAL_START = _DROPPED | _HEAD_CONTENT | {"head", "html", "body"}
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# Elements that start on a line of their own.
_BLOCK = frozenset(
    """address article aside blockquote body caption center dd details dialog dir div dl dt
    fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr html legend li
    main menu nav ol optgroup option p pre search section summary table tbody td tfoot th thead
    tr ul""".split()
)
# Start tags that end an open <p>.
_CLOSES_P = frozenset(
    """address article aside blockquote center details dialog dir div dl dd dt fieldset
    figcaption figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr li listing main menu nav
    ol p plaintext pre search section summary table ul xmp""".split()
)
_SECTIONING = frozenset({"article", "aside", "main", "nav", "section"})
_TABLE_PARTS = frozenset({"table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption"})
# How far an end tag may look for its element: never out of a table cell, for one.
_SCOPE = frozenset({"html", "table", "td", "th", "caption", "template"})
_ROW_SCOPE = frozenset({"html", "table", "tbody", "thead", "tfoot", "tr"})
_IMPLIED = {  # start tag -> (open elements it closes, where the search for them stops)
    "li": (frozenset({"li"}), _SCOPE | {"ul", "ol", "menu"}),
    "dd": (frozenset({"dd", "dt"}), _SCOPE | {"dl"}),
    "dt": (frozenset({"dd", "dt"}), _SCOPE | {"dl"}),
    "td": (frozenset({"td", "th"}), _ROW_SCOPE),
    "th": (frozenset({"td", "th"}), _ROW_SCOPE),
    "tr": (frozenset({"tr"}), _ROW_SCOPE - {"tr"}),
    "tbody": (frozenset({"thead", "tbody", "tfoot"}), frozenset({"html", "table"})),
    "thead": (frozenset({"thead", "tbody", "tfoot"}), frozenset({"html", "table"})),
    "tfoot": (frozenset({"thead", "tbody", "tfoot"}), frozenset({"html", "table"})),
    "a": (frozenset({"a"}), _SCOPE),
}
_P = (frozenset({"p"}), _SCOPE | {"button"})
_END_SCOPE = {
    "li": _SCOPE | {"ul", "ol", "menu"},
    "dd": _SCOPE | {"dl"},
    "dt": _SCOPE | {"dl"},
    **dict.fromkeys(_TABLE_PARTS - {"table"}, frozenset({"html", "table"})),
    "table": frozenset({"html"}),
}
# Deeper nesting is folded into the element at this depth: recursion stays bounded, as
# Chromium's own parser bounds it, whatever a broken page does.
_MAX_DEPTH = 150


class _Node:
    __slots__ = ("_attrs", "blocky", "children", "parent", "source", "tag")

    def __init__(self, tag: str, source: str, parent: "_Node | None"):
        self.tag = tag
        self.source = source  # Attribute source, parsed when first asked.
        self._attrs: dict[str, str] | None = None
        self.parent = parent
        self.children: list = []  # _Node or str
        self.blocky = False  # Has a block-level element somewhere inside.

    def get(self, name: str) -> str | None:
        attrs = self._attrs
        if attrs is None:
            attrs = self._attrs = _attributes(self.source) if self.source else {}
        return attrs.get(name)


class _Tree:
    """A forgiving HTML tree builder, enough of the HTML5 rules for reading text.

    Implied end tags (a <p> ended by a <div>, an <li> by the next <li>, table cells by the
    next cell) are applied, so the tree matches what a browser builds for ordinary pages.
    """

    def __init__(self, html: str):
        self.root = _Node("#document", "", None)
        self.stack = [self.root]
        self.html: _Node | None = None
        self.body: _Node | None = None
        self.base: str | None = None
        self.mains: list[_Node] = []
        self.articles: list[_Node] = []
        self.tables: list[_Node] = []
        self.layout: set[_Node] = set()  # Tables that hold tables.
        self.banners: set[_Node] = set()  # The page's own <header> and <footer>.
        self.dropping: str | None = None
        self.dropped_depth = 0
        self.in_head = False
        self.head_seen = False
        self.folded: dict[str, int] = {}  # Start tags past _MAX_DEPTH, awaiting their end.
        if "\0" in html:  # A browser shows NUL as U+FFFD; "\0" marks line breaks here.
            html = html.replace("\0", "\ufffd")
        start, end, text = self.start, self.end, self.text
        for name, value, is_end in _tokens(html):
            if name is None:
                text(value)
            elif is_end:
                end(name)
            else:
                start(name, value)

    def special(self, tag: str, source: str) -> bool:
        """Start tags of the document's frame and of dropped content; True if handled."""
        if self.dropping is not None:
            if tag == self.dropping and not _self_closed(source):
                self.dropped_depth += 1
            return True
        if tag == "base" and self.base is None:
            self.base = _attributes(source).get("href")
        if self.in_head:
            if tag in _HEAD_CONTENT:
                self.drop(tag, source)
                return True
            self.in_head = False
        if tag in _DROPPED:
            self.drop(tag, source)
            return True
        if tag == "head":
            if not self.head_seen and self.body is None:
                self.head_seen = self.in_head = True
            return True
        if tag == "html":
            if self.html is None and len(self.stack) == 1:
                self.html = self.open(tag, source)
            return True
        if tag == "body":
            if self.body is None:
                self.body = self.open(tag, source)
            return True
        return False

    def drop(self, tag: str, source: str) -> None:
        """Leave out this element and everything in it, up to its end tag."""
        # A void or self-closed element (<meta>, <svg/>) has no end tag to wait for. Raw text
        # elements always get one from the tokenizer, as in a browser, where <script/> still
        # opens a script.
        if tag in _RAW_TEXT or tag in _RCDATA or not (tag in _VOID or _self_closed(source)):
            self.dropping, self.dropped_depth = tag, 1

    def start(self, tag: str, source: str) -> None:
        if self.dropping is not None or self.in_head or tag in _SPECIAL_START:
            if self.special(tag, source):
                return
        if tag in _CLOSES_P:
            self.close(*_P)
        implied = _IMPLIED.get(tag)
        if implied is not None:
            self.close(*implied)
        elif tag in _HEADINGS and self.stack[-1].tag in _HEADINGS:
            self.stack.pop()
        self.open(tag, source)

    def end(self, tag: str) -> None:
        if self.dropping is not None:
            if tag == self.dropping:
                self.dropped_depth -= 1
                if not self.dropped_depth:
                    self.dropping = None
            return
        if tag == "head":
            self.in_head = False
            return
        if self.in_head or tag in ("html", "body") or tag in _VOID:
            return
        if self.folded.get(tag):
            self.folded[tag] -= 1
            return
        stack = self.stack
        scope = _END_SCOPE.get(tag, _SCOPE)
        for index in range(len(stack) - 1, 0, -1):
            name = stack[index].tag
            if name == tag:
                del stack[index:]
                return
            if name in scope:
                return

    def text(self, data: str) -> None:
        if self.dropping is not None:
            return
        if self.in_head:
            if not data.strip(_SPACE_CHARS):
                return
            self.in_head = False  # Text ends the head, as in a browser.
        self.stack[-1].children.append(data)

    def close(self, targets: frozenset, scope: frozenset) -> None:
        stack = self.stack
        for index in range(len(stack) - 1, 0, -1):
            name = stack[index].tag
            if name in targets:
                del stack[index:]
                return
            if name in scope:
                return

    def open(self, tag: str, source: str) -> _Node:
        stack = self.stack
        parent = stack[-1]
        void = tag in _VOID
        if len(stack) > _MAX_DEPTH and not void:
            self.folded[tag] = self.folded.get(tag, 0) + 1
            return parent
        node = _Node(tag, source, parent)
        parent.children.append(node)
        if not void:
            stack.append(node)
        if tag in _BLOCK:
            above = parent
            while above is not None and not above.blocky:
                above.blocky = True
                above = above.parent
            if tag == "table":
                self.tables.append(node)
                for open_element in reversed(stack[:-1]):
                    if open_element.tag == "table":
                        self.layout.add(open_element)
                        break
            elif tag == "main":
                self.mains.append(node)
            elif tag == "article":
                self.articles.append(node)
            elif tag == "header" or tag == "footer":
                if not any(element.tag in _SECTIONING for element in stack[:-1]):
                    self.banners.add(node)
        if "main" in source and tag != "main" and node.get("role") == "main":
            self.mains.append(node)
        return node


def _rows(table: _Node) -> list[list[_Node]]:
    """The table's rows, as a browser orders them (head, body, foot), each a list of cells."""
    head: list[_Node] = []
    body: list[_Node] = []
    foot: list[_Node] = []

    def collect(node: _Node, into: list[_Node]) -> None:
        for child in node.children:
            if child.__class__ is str:
                continue
            tag = child.tag
            if tag == "tr":
                into.append(child)
            elif tag == "thead":
                collect(child, head)
            elif tag == "tfoot":
                collect(child, foot)
            elif tag not in ("table", "caption", "td", "th"):
                collect(child, into)  # <tbody>, or a wrapper a browser would move out.

    collect(table, body)
    rows = []
    for row in head + body + foot:
        cells = [
            cell for cell in row.children if cell.__class__ is not str and cell.tag in ("td", "th")
        ]
        if cells:
            rows.append(cells)
    return rows


def _plain_text(node: _Node, parts: list[str]) -> None:
    for child in node.children:
        if child.__class__ is str:
            parts.append(child)
        elif child.tag == "table":
            continue  # A nested table is an entry of its own.
        elif child.tag in _BLOCK or child.tag == "br":
            parts.append(" ")
            _plain_text(child, parts)
            parts.append(" ")
        else:
            _plain_text(child, parts)


def tables(html: str) -> list[list[list[str]]]:
    """Every <table> in document order, as rows of cell texts (<th> and <td> alike).

    Cell text has its whitespace collapsed. A table inside a cell is listed as a table of its
    own, after the one that holds it, and its text is not part of that cell.
    """
    result = []
    for table in _Tree(html).tables:
        rows = []
        for row in _rows(table):
            cells = []
            for cell in row:
                parts: list[str] = []
                _plain_text(cell, parts)
                cells.append(" ".join("".join(parts).split()))
            rows.append(cells)
        result.append(rows)
    return result


# --- Markdown ----------------------------------------------------------------------------------
#
# Inline content is assembled with "\0" for line breaks (the tree has no NUL characters), and
# whitespace is collapsed once per paragraph rather than once per piece of text.

_SPACE = re.compile(r"[\t\n\f\r \u00a0]+")  # What a browser collapses, plus no-break spaces.
_AROUND_BREAK = re.compile(r" ?\0 ?")
_BREAKS = re.compile(r"\0{2,}")
# Characters that would turn text into markup. "_" only at the edge of a word: inside one,
# as in snake_case, it is plain text in Markdown. "&" where it would start an entity.
_MARKUP_CHARS = (
    r"\\(?=[!-/:-@\[-`{-~])|[*`]|(?<![0-9A-Za-z])_|_(?![0-9A-Za-z])|<(?=[A-Za-z/!?])"
    r"|&(?=#?[0-9A-Za-z]+;)"
)
_ESCAPE = re.compile(_MARKUP_CHARS)
_ESCAPE_LINK = re.compile(_MARKUP_CHARS + r"|[\[\]]")
# A line of text that Markdown would read as a heading, quote, list item, rule or fence.
_LINE_START = re.compile(r"#{1,6}(?:\s|$)|>|[-+](?:\s|$)|(\d{1,9})[.)](?:\s|$)|[-=]+\s*$|~~~")
_DISPLAY_NONE = re.compile(r"display\s*:\s*none", re.IGNORECASE)
_LANGUAGE = re.compile(r"(?:^|\s)lang(?:uage)?-([\w+#.-]+)")
_BACKTICKS = re.compile("`+")
_BOLD = frozenset({"strong", "b"})
_ITALIC = frozenset({"em", "i"})
_STRUCK = frozenset({"del", "s", "strike"})
_CODE = frozenset({"code", "kbd", "samp", "tt"})
_LISTS = frozenset({"ul", "ol", "menu", "dir"})


def _escaped(match: re.Match) -> str:
    return "\\" + match.group(0)


def _guard_line(line: str) -> str:
    found = _LINE_START.match(line)
    if found is None:
        return line
    digits = found.group(1)
    if digits:
        return digits + "\\" + line[len(digits) :]
    return "\\" + line


def _flatten(inline: str) -> str:
    """Inline Markdown on one line, as headings and table cells need it."""
    return _SPACE.sub(" ", inline.replace("\0", " ")).strip(" ")


def _edges(inner: str) -> tuple[str, str, str]:
    """(leading whitespace, the rest, trailing whitespace): emphasis marks go inside."""
    core = inner.strip(_SPACE_CHARS + "\0\u00a0")
    if not core:
        return inner, "", ""
    start = len(inner) - len(inner.lstrip(_SPACE_CHARS + "\0\u00a0"))
    return inner[:start], core, inner[start + len(core) :]


def _code_span(text: str) -> str:
    text = _SPACE.sub(" ", text).strip(" ")
    if not text:
        return ""
    longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text[0] == "`" or text[-1] == "`" else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _destination(url: str) -> str:
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def _invisible(node: _Node) -> bool:
    source = node.source
    if not source:
        return False
    lower = source.lower()
    if "hidden" not in lower and "none" not in lower:
        return False
    if node.get("hidden") is not None:
        return True
    style = node.get("style")
    return bool(style) and _DISPLAY_NONE.search(style) is not None


_CONCEALING = re.compile(
    r"visibility\s*:\s*(?:hidden|collapse)|opacity\s*:\s*0*(?:\.0*)?\s*(?:;|!|$)"
    r"|font-size\s*:\s*0+(?:\.0*)?(?:px|em|rem|pt|%)?\s*(?:;|!|$)",
    re.IGNORECASE,
)


def _concealed(node: _Node) -> bool:
    """`_invisible`, and also hidden from people in other ways a page's HTML says:
    aria-hidden, or an inline style with visibility: hidden, opacity: 0 or font-size: 0.
    For text a language model reads, which hidden text could give orders to."""
    if _invisible(node):
        return True
    if not node.source:
        return False
    if (node.get("aria-hidden") or "").strip().lower() == "true":
        return True
    style = node.get("style")
    return bool(style) and _CONCEALING.search(style) is not None


def _integer(value: str | None, default: int) -> int:
    try:
        return int((value or "").strip())
    except ValueError:
        return default


class _Markdown:
    """Renders a _Tree as Markdown. Blocks are (kind, text) pairs, joined at the end."""

    def __init__(
        self,
        resolve: _Resolver,
        layout: set,
        cut_tags: frozenset,
        cut: set,
        references: dict[str, int] | None = None,
        strict: bool = False,
    ):
        self.url = resolve
        self.layout = layout  # Tables that hold tables: read as content, not as a grid.
        self.cut_tags = cut_tags  # Elements left out wherever they are: nav, aside.
        self.cut = cut  # Particular elements left out: the page's header and footer.
        self.marks: set[str] = set()  # Emphasis already open: <b> inside <b> adds nothing.
        # Addresses as numbered references: address -> number, in the order of first use.
        self.references = references
        self.hidden = _concealed if strict else _invisible

    def target(self, url: str) -> str:
        """`(url)` after a link's text, or a reference to be numbered at the end."""
        if self.references is None:
            return f"({_destination(url)})"
        number = self.references.setdefault(url, len(self.references) + 1)
        return f"[{_REF_MARK}{number}{_REF_MARK}]"

    def skipped(self, node: _Node) -> bool:
        return node.tag in self.cut_tags or node in self.cut or self.hidden(node)

    # Blocks.

    def flow(self, node: _Node, out: list) -> None:
        """The children of `node` as blocks: runs of inline content become paragraphs."""
        run: list[str] = []
        for child in node.children:
            if child.__class__ is str:
                run.append(_ESCAPE.sub(_escaped, child))
                continue
            if self.skipped(child):
                continue
            tag = child.tag
            if tag in _BLOCK or (child.blocky and tag != "a"):
                if run:
                    self.paragraph(run, out)
                    run = []
                self.block(child, out)
            else:
                run.append(self.inline(child, False))
        if run:
            self.paragraph(run, out)

    def paragraph(self, run: list[str], out: list) -> None:
        text = _SPACE.sub(" ", "".join(run))
        if "\0" not in text:
            text = text.strip(" ")
            if text:
                out.append(("p", _guard_line(text)))
            return
        text = _AROUND_BREAK.sub("\0", text).strip(" \0")
        for part in _BREAKS.split(text) if text else ():
            out.append(("p", "  \n".join(_guard_line(line) for line in part.split("\0"))))

    def block(self, node: _Node, out: list) -> None:
        tag = node.tag
        if tag in _HEADINGS:
            text = _flatten(self.inline_children(node, False))
            if text:
                out.append(("h", "#" * int(tag[1]) + " " + text))
        elif tag in _LISTS:
            self.listing(node, out)
        elif tag == "pre":
            self.pre(node, out)
        elif tag == "blockquote":
            inner: list = []
            self.flow(node, inner)
            if inner:
                lines = _join(inner).split("\n")
                out.append(("q", "\n".join("> " + line if line else ">" for line in lines)))
        elif tag == "table":
            self.table(node, out)
        elif tag == "hr":
            out.append(("hr", "---"))
        else:
            self.flow(node, out)

    def listing(self, node: _Node, out: list) -> None:
        ordered = node.tag == "ol"
        number = _integer(node.get("start"), 1) if ordered else 0
        items = []
        for child in node.children:
            inner: list = []
            if child.__class__ is str:
                self.paragraph([_ESCAPE.sub(_escaped, child)], inner)
            elif self.skipped(child):
                continue
            elif child.tag == "li":
                if ordered:
                    number = _integer(child.get("value"), number)
                self.flow(child, inner)
            elif child.tag in _BLOCK or (child.blocky and child.tag != "a"):
                self.block(child, inner)
            else:
                self.paragraph([self.inline(child, False)], inner)
            if inner:
                marker = f"{number}. " if ordered else "- "
                text = inner[0][1]
                for kind, block in inner[1:]:
                    text += ("\n" if kind == "list" else "\n\n") + block
                pad = " " * len(marker)
                lines = text.split("\n")
                rest = "".join("\n" + (pad + line if line else "") for line in lines[1:])
                items.append(marker + lines[0] + rest)
            if ordered and (inner or (child.__class__ is not str and child.tag == "li")):
                number += 1
        if items:
            out.append(("list", "\n".join(items)))

    def pre(self, node: _Node, out: list) -> None:
        parts: list[str] = []
        self.raw_text(node, parts, "\n")
        text = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
        if text.startswith("\n"):  # The line break right after <pre> is not content.
            text = text[1:]
        text = text.rstrip()
        if not text.strip():
            return
        language = ""
        for holder in (node, *(child for child in node.children if child.__class__ is not str)):
            found = _LANGUAGE.search(holder.get("class") or "")
            if found:
                language = found.group(1)
                break
        longest = max((len(run) for run in _BACKTICKS.findall(text)), default=0)
        fence = "`" * max(3, longest + 1)
        out.append(("pre", f"{fence}{language}\n{text}\n{fence}"))

    def table(self, node: _Node, out: list) -> None:
        rows = _rows(node)
        if node in self.layout:
            # A table of tables lays out a page: its cells are read as content, in order.
            for row in rows:
                for cell in row:
                    if not self.skipped(cell):
                        self.flow(cell, out)
            return
        for child in node.children:
            if child.__class__ is not str and child.tag == "caption":
                self.flow(child, out)
        grid = []
        for row in rows:
            cells = []
            for cell in row:
                text = "" if self.skipped(cell) else _flatten(self.inline_children(cell, False))
                cells.append(text.replace("|", "\\|"))
                cells.extend([""] * (min(_integer(cell.get("colspan"), 1), 100) - 1))
            if any(cells):
                grid.append(cells)
        if not grid:
            return
        width = max(len(cells) for cells in grid)
        lines = []
        for cells in grid:
            lines.append("| " + " | ".join(cells + [""] * (width - len(cells))) + " |")
        lines.insert(1, "| " + " | ".join(["---"] * width) + " |")
        out.append(("table", "\n".join(lines)))

    # Inline content.

    def inline_children(self, node: _Node, in_link: bool) -> str:
        escape = _ESCAPE_LINK if in_link else _ESCAPE
        parts = []
        for child in node.children:
            if child.__class__ is str:
                parts.append(escape.sub(_escaped, child))
            elif not self.skipped(child):
                parts.append(self.inline(child, in_link))
        return "".join(parts)

    def inline(self, node: _Node, in_link: bool) -> str:
        tag = node.tag
        if tag == "br":
            return "\0"
        if tag == "img":
            return self.image(node)
        if tag == "a":
            return self.link(node, in_link)
        if tag in _CODE:
            parts: list[str] = []
            self.raw_text(node, parts, " ")
            return _code_span("".join(parts))
        if tag in _BOLD:
            return self.emphasis(node, in_link, "**")
        if tag in _ITALIC:
            return self.emphasis(node, in_link, "*")
        if tag in _STRUCK:
            return self.emphasis(node, in_link, "~~")
        inner = self.inline_children(node, in_link)
        # A block inside a link or a heading still reads as a separate run of words.
        return f" {inner} " if tag in _BLOCK else inner

    def emphasis(self, node: _Node, in_link: bool, mark: str) -> str:
        if mark in self.marks:
            return self.inline_children(node, in_link)
        self.marks.add(mark)
        try:
            lead, core, trail = _edges(self.inline_children(node, in_link))
        finally:
            self.marks.discard(mark)
        return f"{lead}{mark}{core}{mark}{trail}" if core else lead

    def link(self, node: _Node, in_link: bool) -> str:
        inner = self.inline_children(node, True)
        href = node.get("href")
        if in_link or href is None:
            return inner
        href = href.strip(_URL_EDGES)
        if not href or href[0] == "#" or href[:11].lower().startswith("javascript:"):
            return inner
        lead, core, trail = _edges(inner)
        if not core:
            return lead
        return f"{lead}[{core}]{self.target(self.url(href))}{trail}"

    def image(self, node: _Node) -> str:
        source = (node.get("src") or "").strip(_URL_EDGES)
        if not source or source.startswith("data:"):
            # Lazy loading keeps the real address aside until the image scrolls into view.
            source = (node.get("data-src") or "").strip(_URL_EDGES)
            if not source or source.startswith("data:"):
                return ""
        alt = _ESCAPE_LINK.sub(_escaped, _SPACE.sub(" ", node.get("alt") or "").strip(" "))
        return f"![{alt}]{self.target(self.url(source))}"

    def raw_text(self, node: _Node, parts: list[str], line_break: str) -> None:
        for child in node.children:
            if child.__class__ is str:
                parts.append(child)
            elif child.tag == "br":
                parts.append(line_break)
            elif not self.skipped(child):
                self.raw_text(child, parts, line_break)


def _join(blocks: list) -> str:
    return "\n\n".join(text for _, text in blocks)


def _content(tree: _Tree, main, include=None, exclude=None) -> tuple[list[_Node], frozenset, set]:
    """What to render: the nodes, plus the tags and the elements to leave out."""
    if main not in (True, False, "auto"):
        raise ValueError('main is True, False or "auto"')
    whole = [tree.body or tree.root]
    left_out = set(_selected(tree, exclude, outermost=False)) if exclude else set()
    if include:
        chosen = [node for node in _selected(tree, include, True) if node not in left_out]
        return chosen, frozenset(), left_out
    if not main:
        return whole, frozenset(), left_out
    if main is True:
        for node in tree.mains:
            if not _invisible(node):
                return [node], _NAVIGATION, left_out | _clutter_in(node)
        chosen = []
        for node in tree.articles:
            above = node.parent
            while above is not None:
                if above.tag in ("article", "nav", "aside") or above in tree.banners:
                    break
                above = above.parent
            else:
                if not _invisible(node):
                    chosen.append(node)
        if chosen:
            cut = set(left_out)
            for node in chosen:
                cut |= _clutter_in(node)
            return chosen, _NAVIGATION, cut
    chosen, boilerplate = _readable(tree)
    return chosen or whole, frozenset({"nav", "aside"}), tree.banners | boilerplate | left_out


# --- Main content without <main>: scored as Readability scores it ------------------------------

_NAMES = re.compile(r"[a-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
# Class and id words of blocks around the content: left out, and they count against a block.
_CLUTTER_WORDS = frozenset({"nav", "ad", "ads", "menu", "toc"})
_CLUTTER_STEMS = (
    "cookie", "consent", "gdpr", "share", "sharing", "social", "related", "comment",
    "newsletter", "subscribe", "sidebar", "footer", "navbar", "navigation", "breadcrumb",
    "banner", "promo", "advert", "sponsor", "popup", "dropdown", "toolbar",
)  # fmt: skip
_CLUTTER_ROLES = frozenset({"navigation", "complementary", "banner", "contentinfo"})
# Inside a page's own <main> or <article>, navigation still goes; an <aside> stays.
_NAVIGATION = frozenset({"nav"})
# Words that make a block more likely to be the content, and never clutter.
_CONTENT_WORDS = frozenset(
    {"article", "body", "content", "entry", "hentry", "main", "post", "text", "blog", "story"}
)
_TAG_SCORES = {
    "div": 5, "pre": 3, "td": 3, "blockquote": 3, "address": -3, "ol": -3, "ul": -3,
    "dl": -3, "dd": -3, "dt": -3, "li": -3, "form": -3, "th": -5,
    "h1": -5, "h2": -5, "h3": -5, "h4": -5, "h5": -5, "h6": -5,
}  # fmt: skip
_PARAGRAPHS = frozenset({"p", "pre", "td", "blockquote"})
_TEXT_BOXES = frozenset({"div", "section", "article", "main"})  # Paragraphs when not blocky.
_SENTENCE = re.compile(r"\.( |$)")


def _class_words(node: _Node) -> list[str]:
    if not node.source:
        return []
    found = []
    for name in ("class", "id"):
        value = node.get(name)
        if value:
            found += _NAMES.findall(_CAMEL.sub(" ", value).lower())
    return found


def _clutter_word(word: str) -> bool:
    return word in _CLUTTER_WORDS or word.startswith(_CLUTTER_STEMS)


def _cluttered(node: _Node) -> bool:
    """Whether the class, id or role say this block is around the content, not in it."""
    source = node.source.lower()
    if "class" not in source and "id" not in source and "role" not in source:
        return False
    words = _class_words(node)
    if any(word in _CONTENT_WORDS for word in words):
        return False
    return any(map(_clutter_word, words)) or (node.get("role") or "").lower() in _CLUTTER_ROLES


def _chars(text: str) -> int:
    return len(" ".join(text.split()))


def _clutter_in(root: _Node) -> set:
    """Blocks inside a page's <main> or <article> whose class, id or role say they are
    around the content, not in it: a table of contents, a toolbar, a menu of languages,
    share buttons. One that holds most of the text stays, and so does one with code in
    it, as a documentation page's sidebar with an example."""
    sizes: dict[_Node, int] = {}
    code: set = set()

    def measure(node: _Node) -> int:
        total = 0
        for child in node.children:
            if child.__class__ is str:
                total += _chars(child)
            else:
                total += measure(child)
                if child.tag == "pre" or child in code:
                    code.add(node)
        sizes[node] = total
        return total

    whole = measure(root)
    found = set()
    stack = [child for child in root.children if child.__class__ is not str]
    while stack:
        node = stack.pop()
        if _cluttered(node) and sizes[node] * 2 <= whole:
            if node not in code:
                found.add(node)
            continue  # With code: kept whole, its title too.
        stack.extend(child for child in node.children if child.__class__ is not str)
    return found


def _readable(tree: _Tree) -> tuple[list[_Node], set]:
    """The main content of a page as Readability finds it, and the clutter to leave out.

    Paragraphs of 25 characters or more give their ancestors points (more for commas and
    length); a block's points are cut by the share of its text that is link text, and
    class and id words add or take away. The best block is chosen, with those of its
    siblings that score nearly as well or read as text. Blocks whose class, id or role
    names clutter (cookie, share, related, sidebar, ...) are left out, unless they hold
    most of the page. The list is empty when no block stands out."""
    root = tree.body or tree.root
    cut = tree.banners
    full: dict[_Node, int] = {}  # Text of everything visible inside.
    chars: dict[_Node, int] = {}  # Text, links and commas without the clutter inside.
    links: dict[_Node, int] = {}
    commas: dict[_Node, int] = {}
    order: list[_Node] = []  # Elements outside the clutter, in document order.
    suspects: list[_Node] = []

    def measure(node: _Node, in_link: bool, listed: bool, excluded) -> None:
        if listed:
            order.append(node)
        size = linked = marks = every = 0
        for child in node.children:
            if child.__class__ is str:
                length = _chars(child)
                every += length
                size += length
                linked += length if in_link else 0
                marks += child.count(",")
            elif not (child in cut or child.tag in ("nav", "aside") or _invisible(child)):
                out = excluded(child)
                measure(child, in_link or child.tag == "a", listed and not out, excluded)
                every += full[child]
                if not out:
                    size += chars[child]
                    linked += links[child]
                    marks += commas[child]
        full[node], chars[node], links[node], commas[node] = every, size, linked, marks

    def suspected(node: _Node) -> bool:
        if _cluttered(node):
            suspects.append(node)
            return True
        return False

    measure(root, False, True, suspected)
    clutter = {node for node in suspects if full[node] * 2 <= full[root]}
    if len(clutter) < len(suspects):  # One holds most of the page: count it in after all.
        order.clear()
        measure(root, False, True, clutter.__contains__)
    scores: dict[_Node, float] = {}
    for node in order:
        tag = node.tag
        if tag not in _PARAGRAPHS and (tag not in _TEXT_BOXES or node.blocky):
            continue
        if chars[node] < 25:
            continue
        points = 1 + commas[node] + min(chars[node] // 100, 3)
        above, level = node.parent, 0
        while above is not None and above is not tree.root and above.tag != "html" and level < 5:
            if above not in scores:
                words = _class_words(above)
                weight = 25 * any(word in _CONTENT_WORDS for word in words)
                weight -= 25 * any(map(_clutter_word, words))
                scores[above] = _TAG_SCORES.get(above.tag, 0) + weight
            scores[above] += points / (1 if level == 0 else 2 if level == 1 else level * 3)
            above, level = above.parent, level + 1
    for node, score in scores.items():
        if chars[node]:
            scores[node] = score * (1 - links[node] / chars[node])
    if not scores:
        return [], clutter
    best = max(scores, key=scores.__getitem__)  # The first of equals: the same every time.
    if best is root or best.tag in ("html", "body"):
        return [], clutter
    while best.parent is not root and best.parent is not None:
        siblings = [child for child in best.parent.children if child.__class__ is not str]
        if len(siblings) != 1:
            break
        best = best.parent
    parent = best.parent
    if parent is None:
        return [best], clutter
    top = scores.get(best, 0.0)
    floor = max(10.0, top * 0.2)
    style = best.get("class") if best.source else None
    chosen = []
    for sibling in parent.children:
        if sibling.__class__ is str or sibling not in chars:
            continue
        if sibling is best:
            chosen.append(sibling)
            continue
        bonus = top * 0.2 if style and sibling.get("class") == style else 0.0
        if sibling in scores and scores[sibling] + bonus >= floor:
            chosen.append(sibling)
        elif sibling.tag == "p" and chars[sibling]:
            density = links[sibling] / chars[sibling]
            if chars[sibling] > 80 and density < 0.25:
                chosen.append(sibling)
            elif density == 0:
                parts: list[str] = []
                _plain_text(sibling, parts)
                if _SENTENCE.search(" ".join("".join(parts).split())):
                    chosen.append(sibling)
    return chosen, clutter


# --- Simple selectors for include= and exclude= ------------------------------------------------

_SELECTOR_TAG = re.compile(r"[A-Za-z][A-Za-z0-9-]*|\*")
_SELECTOR_PART = re.compile(
    r"""\.(-?[_A-Za-z][-\w]*)|#([-\w]+)"""
    r"""|\[\s*([^\s\]="'~|^$*]+)\s*(?:=\s*("[^"]*"|'[^']*'|[^\]\s"']+)\s*)?\]"""
)


@functools.lru_cache(maxsize=256)
def _compound(text: str) -> tuple:
    """'div.note[data-x=1]' -> (tag, [(attribute, value or None, is_class)])."""
    source = text.strip()
    found = _SELECTOR_TAG.match(source)
    tag = found.group(0).lower() if found else None
    position = found.end() if found else 0
    tests = []
    while position < len(source):
        part = _SELECTOR_PART.match(source, position)
        if part is None:
            raise ValueError(
                f"{text!r} is not a selector this takes: a tag, .class, #id, [attr] or "
                "[attr=value], alone or together as in div.note[data-x=1]"
            )
        name, ident, attribute, value = part.groups()
        if name is not None:
            tests.append(("class", name, True))
        elif ident is not None:
            tests.append(("id", ident, False))
        else:
            if value is not None and value[:1] in "'\"":
                value = value[1:-1]
            tests.append((attribute.lower(), value, False))
        position = part.end()
    if tag is None and not tests:
        raise ValueError(f"{text!r} is not a selector: a tag, .class, #id or [attr] is needed")
    return (None if tag == "*" else tag), tuple(tests)


def _matches(node: _Node, compound: tuple) -> bool:
    tag, tests = compound
    if tag is not None and node.tag != tag:
        return False
    for attribute, value, is_class in tests:
        found = node.get(attribute) if node.source else None
        if found is None:
            return False
        if is_class:
            if value not in found.split():
                return False
        elif value is not None and found != value:
            return False
    return True


def _selected(tree: _Tree, selectors, outermost: bool) -> list[_Node]:
    """Elements matching any of the selectors, in document order; with `outermost`, none
    inside another that matched."""
    if isinstance(selectors, str):
        selectors = [selectors]
    compounds = [_compound(part) for text in selectors for part in str(text).split(",")]
    found: list[_Node] = []

    def walk(node: _Node) -> None:
        for child in node.children:
            if child.__class__ is str:
                continue
            if any(_matches(child, compound) for compound in compounds):
                found.append(child)
                if outermost:
                    continue
            walk(child)

    walk(tree.root)
    return found


def markdown(
    html: str,
    base_url: str,
    main: "bool | str" = True,
    *,
    max_chars: int | None = None,
    chunks: int | None = None,
    query: str | None = None,
    references: bool = False,
    include: "str | list[str] | None" = None,
    exclude: "str | list[str] | None" = None,
    visible: bool = False,
) -> "str | list[str]":
    """The page as readable Markdown.

    Headings, paragraphs, emphasis, links and images (absolute addresses), nested lists,
    block quotes, code (fenced blocks for <pre>), tables (GitHub style), rules and line
    breaks. Scripts, styles, <noscript>, <template>, SVG, the <head>, form fields and hidden
    elements are left out.

    With `main=True` only the main content is kept: the page's <main> if it has one, else
    its <article> elements, else the block that scores best on text and link density, as
    Readability scores it, with blocks whose class or id names clutter (cookie, share,
    related, sidebar, toc, ...) and <nav>, <aside> and the page's own <header> and <footer>
    left out. Inside a <main> or <article>, <nav> and those blocks go as well. `main="auto"`
    always scores, also where there is a <main>. `main=False` renders the whole page.

    include     only the elements matching these selectors, in page order (`main` is then
                not used); exclude: leave out the elements matching these. Simple
                selectors: a tag, .class, #id, [attr], [attr=value], or several together
                as in div.note; a string may list several, separated by commas

    For language models and search indexes:

    max_chars   at most this many characters: whole blocks, then whole sentences, table
                rows or lines of the block that does not fit
    chunks      a size in characters: a list of pieces of at most that size, each starting
                at a heading where one starts, split between blocks, then sentences, rows
                or lines; a table piece repeats the table's header
    query       only the pieces (1000 characters, or `chunks`) most relevant to the query,
                by BM25: as many as fit `max_chars` (4000 by default), in page order with
                "…" where some were left out; with `chunks`, the list of relevant pieces,
                best first
    references  links and images as numbered references, `[text][1]`, with the addresses
                listed at the end (of each piece, with `chunks`)
    visible     leave out as well what the HTML hides from people in other ways:
                `aria-hidden="true"`, and an inline style with `visibility: hidden`,
                `opacity: 0` or `font-size: 0`. Hidden text could give a model orders.
                Rules of a stylesheet are not known here: for those, read a rendered page
                with `get(url, visible=True)` or `page.visible_html()`
    """
    return _markdown(
        html,
        base_url,
        main,
        max_chars,
        chunks,
        query,
        references,
        strict=visible,
        include=include,
        exclude=exclude,
    )


def _markdown(
    html, base_url, main, max_chars, chunks, query, references, strict=False, **selectors
):
    """`markdown`; `strict` leaves out what `_concealed` finds as well."""
    _check_sizes(max_chars, chunks)
    numbers: dict | None = {} if references else None
    blocks = _blocks(html, base_url, main, numbers, strict, **selectors)
    return _finished(blocks, numbers, max_chars, chunks, query)


def _check_sizes(max_chars, chunks) -> None:
    if chunks is not None and (isinstance(chunks, bool) or chunks < 1):
        raise ValueError("chunks is a size in characters, at least 1")
    if max_chars is not None and max_chars < 1:
        raise ValueError("max_chars must be at least 1")


def _finished(blocks: list, numbers: dict | None, max_chars, chunks, query) -> "str | list[str]":
    """Blocks as the text, the pieces or the relevant parts `markdown`'s options ask for."""
    if chunks is None and query is None and max_chars is None and numbers is None:
        return _join(blocks)
    urls = {number: url for url, number in (numbers or {}).items()}
    finish = (lambda text: _referenced(text, urls)) if numbers is not None else (lambda t: t)
    if query is not None:
        pieces = _chunked(blocks, chunks or 1000)
        ranked = _ranked([_join(piece) for piece in pieces], query)
        if chunks is not None:
            return _within([finish(_join(pieces[index])) for index in ranked], max_chars)
        return _best(pieces, ranked, max_chars or 4000, finish)
    if chunks is not None:
        return _within([finish(_join(piece)) for piece in _chunked(blocks, chunks)], max_chars)
    if max_chars is None:
        return finish(_join(blocks))
    budget = max_chars
    while True:  # References at the end take room too: leave it for them.
        text = finish(_join(_fit(blocks, budget)))
        if len(text) <= max_chars or budget <= 1:
            return text[:max_chars]
        budget -= len(text) - max_chars


def _blocks(
    html: str,
    base_url: str,
    main,
    references: dict | None,
    strict: bool = False,
    include=None,
    exclude=None,
) -> list:
    tree = _Tree(html)
    nodes, cut_tags, cut = _content(tree, main, include, exclude)
    resolve = _Resolver(_base_of(base_url, tree.base))
    renderer = _Markdown(resolve, tree.layout, cut_tags, cut, references, strict)
    blocks: list = []
    for node in nodes:
        renderer.flow(node, blocks)
    return blocks


def _plain_page(html: str, main=True, strict: bool = False) -> str:
    """The page's text without markup: a line per block, whitespace collapsed, at most one
    empty line in a row. What `markdown` leaves out is left out here too."""
    tree = _Tree(html)
    nodes, cut_tags, cut = _content(tree, main)
    hidden = _concealed if strict else _invisible
    parts: list[str] = []

    def walk(node: _Node) -> None:
        for child in node.children:
            if child.__class__ is str:
                parts.append(child)
            elif child.tag in cut_tags or child in cut or hidden(child):
                continue
            elif child.tag in _BLOCK or child.tag == "br":
                parts.append("\n")
                walk(child)
                parts.append("\n")
            elif child.tag == "img":
                alt = child.get("alt")
                if alt:
                    parts.append(f" {alt} ")
            else:
                walk(child)

    for node in nodes:
        walk(node)
        parts.append("\n")
    lines = [" ".join(line.split()) for line in "".join(parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# --- Markdown for language models: lengths, pieces, relevance, references -----------------------

_REF_MARK = "\x01"  # Around a reference number until the references are numbered for good.
_REF_PLACE = re.compile("\\[\x01([0-9]+)\x01\\]")
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+(?=\S)")
_FENCE_LINE = re.compile(r"^(`{3,}|~{3,})")


def _clip(text: str, size: int) -> str:
    """At most `size` characters, at a space if one is not too far back, with "…"."""
    if len(text) <= size:
        return text
    cut = text[: max(size - 1, 0)]
    space = cut.rfind(" ")
    if space >= size // 2:
        cut = cut[:space]
    return cut.rstrip() + "…" if size > 1 else cut[:size]


def _atoms(kind: str, text: str) -> tuple[str, list[str], str, str]:
    """(prefix, the smallest parts of a block, how they join, suffix). A prefix and suffix
    go around every piece: a table's header, a code block's fences."""
    if kind == "table":
        lines = text.split("\n")
        return "\n".join(lines[:2]) + "\n", lines[2:], "\n", ""
    if kind == "pre":
        lines = text.split("\n")
        if len(lines) >= 2 and _FENCE_LINE.match(lines[0]):
            return lines[0] + "\n", lines[1:-1], "\n", "\n" + lines[-1]
        return "", lines, "\n", ""
    if kind == "list":
        items: list[str] = []
        for line in text.split("\n"):
            if items and (line[:1] == " " or not line):
                items[-1] += "\n" + line
            else:
                items.append(line)
        return "", items, "\n", ""
    if kind in ("p", "q"):
        parts, start = [], 0
        for found in _SENTENCE_END.finditer(text):
            parts.append(text[start : found.start()])
            start = found.end()
        parts.append(text[start:])
        return "", parts, " ", ""
    return "", [text], " ", ""


def _pieces(kind: str, text: str, size: int, first: int | None = None, words=True) -> list[str]:
    """A block in pieces of at most `size` (the first at most `first`) characters, split
    between its parts. With `words`, also between words, and within one that is too long."""
    prefix, atoms, joint, suffix = _atoms(kind, text)
    pieces: list[str] = []
    current: list[str] = []
    room = (first if first is not None else size) - len(prefix) - len(suffix)
    for atom in atoms:
        if kind in ("p", "q") and words and len(atom) > size:
            atom_parts = atom.split(" ")
        else:
            atom_parts = [atom]
        for part in atom_parts:
            length = len(joint.join([*current, part]))
            if current and length > room:
                pieces.append(prefix + joint.join(current) + suffix)
                current, room = [], size - len(prefix) - len(suffix)
            current.append(part)
    if current:
        pieces.append(prefix + joint.join(current) + suffix)
    if kind == "q":
        pieces = [piece if piece.startswith(">") else "> " + piece for piece in pieces]
    if words:  # A part longer than a whole piece: cut, as nothing else is left.
        pieces = [cut for piece in pieces for cut in _sliced(piece, size)]
    return pieces


def _sliced(text: str, size: int) -> list[str]:
    return [text] if len(text) <= size else [text[i : i + size] for i in range(0, len(text), size)]


def _chunked(blocks: list, size: int) -> list[list]:
    """Blocks grouped into pieces of at most `size` characters; a heading starts a piece
    unless the piece has nothing but headings yet, and keeps the start of its text."""
    chunks: list[list] = []
    current: list = []
    length = 0
    body = False  # Whether `current` has more than headings.

    def close() -> None:
        nonlocal current, length, body
        if current:
            chunks.append(current)
        current, length, body = [], 0, False

    for kind, text in blocks:
        if kind == "h" and body:
            close()
        room = size - (length + 2 if current else 0)
        if len(text) <= room:
            pieces = [text]
        elif current and not body and room >= min(80, size // 2) and kind != "h":
            pieces = _pieces(kind, text, size, first=room)
        else:
            close()
            pieces = _pieces(kind, text, size) if len(text) > size else [text]
        for piece in pieces:
            if current and length + 2 + len(piece) > size:
                close()
            current.append((kind, piece))
            length += len(piece) + (2 if length else 0)
            body = body or kind != "h"
    close()
    return chunks


def _fit(blocks: list, size: int) -> list:
    """The leading blocks that fit in `size` characters, then what fits of the next one: its
    first sentences, rows or lines. A heading is not left at the end without its text."""
    kept: list = []
    length = 0
    for kind, text in blocks:
        room = size - (length + 2 if kept else 0)
        if len(text) <= room:
            kept.append((kind, text))
            length += len(text) + (2 if len(kept) > 1 else 0)
            continue
        if room > 0:
            head = _pieces(kind, text, room, words=False)[0]
            if len(head) <= room and head != text:
                kept.append((kind, head))
            elif not kept:
                kept.append((kind, _clip(text, size)))
        break
    while len(kept) > 1 and kept[-1][0] == "h":
        kept.pop()
    return kept


def _within(pieces: list[str], max_chars: int | None) -> list[str]:
    """The leading pieces whose lengths add up to at most `max_chars`."""
    if max_chars is None:
        return pieces
    kept, total = [], 0
    for piece in pieces:
        if total + len(piece) > max_chars:
            break
        kept.append(piece)
        total += len(piece)
    return kept


_TERM = re.compile(r"\w+")
_DESTINATION = re.compile(r"\]\((?:[^()\s]|\([^()\s]*\))*\)|\[\x01[0-9]+\x01\]")


def _terms(text: str) -> list[str]:
    """Words for relevance, in lower case; a plural "s" is dropped."""
    found = []
    for word in _TERM.findall(text.lower()):
        if len(word) < 2 and not word.isdigit():
            continue
        if len(word) > 3 and word[-1] == "s" and word[-2] != "s":
            word = word[:-1]
        found.append(word)
    return found


def _ranked(texts: list[str], query: str) -> list[int]:
    """Indexes of the texts that share words with the query, best first, by Okapi BM25."""
    wanted = set(_terms(query))
    if not wanted or not texts:
        return []
    documents = [_terms(_DESTINATION.sub("]", text)) for text in texts]
    count = len(documents)
    average = sum(map(len, documents)) / count or 1.0
    frequency = {term: sum(term in set(words) for words in documents) for term in wanted}
    k1, b = 1.5, 0.75
    scores = []
    for index, words in enumerate(documents):
        counts: dict[str, int] = {}
        for word in words:
            if word in wanted:
                counts[word] = counts.get(word, 0) + 1
        score = 0.0
        for term, tf in counts.items():
            idf = math.log(1 + (count - frequency[term] + 0.5) / (frequency[term] + 0.5))
            score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(words) / average))
        if score > 0:
            scores.append((-score, index))
    return [index for _, index in sorted(scores)]


def _best(pieces: list[list], ranked: list[int], max_chars: int, finish) -> str:
    """The best pieces that fit `max_chars`, in page order, "…" where pieces were left out."""
    chosen: list[int] = []
    for index in ranked:
        trial = sorted([*chosen, index])
        if len(_gapped(pieces, trial, finish)) <= max_chars:
            chosen = trial
    return _gapped(pieces, chosen, finish)


def _gapped(pieces: list[list], chosen: list[int], finish) -> str:
    parts: list[str] = []
    for position, index in enumerate(chosen):
        if position and index != chosen[position - 1] + 1:
            parts.append("…")
        parts.append(_join(pieces[index]))
    return finish("\n\n".join(parts))


def _referenced(text: str, urls: dict[int, str]) -> str:
    """Reference marks numbered from 1 in the order they appear, and the list at the end."""
    numbers: dict[str, int] = {}

    def number(found: re.Match) -> str:
        return f"[{numbers.setdefault(found.group(1), len(numbers) + 1)}]"

    text = _REF_PLACE.sub(number, text)
    if not numbers:
        return text
    listing = "\n".join(f"[{new}]: {_destination(urls[int(old)])}" for old, new in numbers.items())
    return f"{text}\n\n{listing}" if text else listing


# --- Specs ---------------------------------------------------------------------------------------

_ATTRIBUTE_NAME = re.compile(r"[^\s\"'>/=@]+")
# What JavaScript's \s matches: the whitespace that text is collapsed on in both worlds.
_JS_SPACE = re.compile(
    "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+"
)


def _split_selector(text: str, where: str) -> tuple[str, str | None]:
    """'css@attr' -> ('css', 'attr'); an '@' inside brackets or quotes belongs to the css."""
    depth, quote_char, at, escaped = 0, "", -1, False
    for index, char in enumerate(text):
        if escaped:  # A backslash makes the next character literal, '@' included.
            escaped = False
        elif char == "\\":
            escaped = True
        elif quote_char:
            if char == quote_char:
                quote_char = ""
        elif char in "\"'":
            quote_char = char
        elif char in "[(":
            depth += 1
        elif char in "])":
            depth -= 1
        elif char == "@" and depth == 0:
            at = index
    if at < 0:
        return text.strip(), None
    css, attribute = text[:at].strip(), text[at + 1 :].strip()
    if not _ATTRIBUTE_NAME.fullmatch(attribute):
        raise ValueError(f"{where}: {text!r} names no valid attribute after '@'")
    return css, None if attribute == "text" else attribute


def _scope_rule(rule: dict, where: str, top: bool = False) -> tuple[str, list]:
    if "_" not in rule and not top:
        raise ValueError(
            f"{where}: a dict rule needs a '_' key with the CSS selector of its scope, "
            'as in {"_": ".product", "name": "h2"}'
        )
    css = rule.get("_", "")
    if not isinstance(css, str):
        raise ValueError(f"{where}['_']: the scope must be a CSS selector string")
    css, attribute = _split_selector(css, f"{where}['_']")
    if attribute is not None:
        raise ValueError(f"{where}['_']: the scope selects elements; it takes no '@{attribute}'")
    fields = []
    for name, sub in rule.items():
        if name == "_":
            continue
        if not isinstance(name, str) or not name:
            raise ValueError(f"{where}: field names must be non-empty strings, not {name!r}")
        fields.append([name, _rule(sub, f"{where}[{name!r}]")])
    return css, fields


def _rule(rule: Any, where: str) -> list:
    if isinstance(rule, str):
        return ["one", *_split_selector(rule, where)]
    if isinstance(rule, dict):
        return ["obj", *_scope_rule(rule, where)]
    if isinstance(rule, list):
        if len(rule) != 1:
            raise ValueError(
                f"{where}: a list rule holds exactly one rule, a selector or a dict; "
                f"this one has {len(rule)}"
            )
        (inner,) = rule
        if isinstance(inner, str):
            return ["all", *_split_selector(inner, f"{where}[0]")]
        if isinstance(inner, dict):
            return ["each", *_scope_rule(inner, f"{where}[0]")]
        raise ValueError(
            f"{where}[0]: a list rule holds a selector string or a dict, not {type(inner).__name__}"
        )
    raise ValueError(
        f"{where}: a rule is a selector string, a one-element list or a dict, "
        f"not {type(rule).__name__}"
    )


def _compile(spec: dict) -> list:
    """The spec checked and put in one canonical form: [kind, css, attribute or fields]."""
    if _is_model(spec):
        spec = model_spec(spec)
    if not isinstance(spec, dict):
        raise ValueError(f"a spec is a dict of field name -> rule, not {type(spec).__name__}")
    return ["obj", *_scope_rule(spec, "spec", top=True)]


_SCRIPT = """((rule) => {
  const clean = (text) => (text || '').replace(/\\s+/g, ' ').trim();
  const value = (element, attribute) => {
    if (attribute === null) return clean(element.textContent);
    if (attribute === 'html') return element.innerHTML;
    const raw = element.getAttribute(attribute);
    const name = attribute.toLowerCase();
    if (raw === null || (name !== 'href' && name !== 'src')) return raw;
    try {
      return new URL(raw, document.baseURI).href;
    } catch (error) {
      return raw;
    }
  };
  const select = (scope, css, all) => {
    if (!css) {
      const self = scope === document ? document.documentElement : scope;
      return all ? (self ? [self] : []) : self;
    }
    try {
      return all ? Array.from(scope.querySelectorAll(css)) : scope.querySelector(css);
    } catch (error) {
      throw new Error('Invalid CSS selector: ' + JSON.stringify(css));
    }
  };
  const fields = (element, list) => {
    const found = {};
    for (const [name, sub] of list) found[name] = run(element, sub);
    return found;
  };
  const run = (scope, [kind, css, argument]) => {
    if (kind === 'one' || kind === 'obj') {
      const element = select(scope, css, false);
      if (!element) return null;
      return kind === 'one' ? value(element, argument) : fields(element, argument);
    }
    const elements = select(scope, css, true);
    return kind === 'all'
      ? elements.map((element) => value(element, argument))
      : elements.map((element) => fields(element, argument));
  };
  return run(document, rule);
})(__RULE__)"""


def compile_spec(spec: dict) -> str:
    """A JavaScript expression that applies `spec` to the page it runs in.

    Evaluate it in the page's main world with `returnByValue` (as `evaluate=` does); its
    value is the extracted data, a dict (`typed()` makes a model's instance of it). Raises
    ValueError for a malformed spec. An invalid CSS selector throws in the page, with the
    message 'Invalid CSS selector: ...'.
    """
    return _SCRIPT.replace("__RULE__", json.dumps(_compile(spec)))


class _Picker:
    """`extract_html` over a selectolax tree; mirrors the JavaScript of `compile_spec`."""

    def __init__(self, tree, base: str, error: type):
        self.tree = tree
        self.resolve = _Resolver(base)
        self.error = error

    def select(self, scope, css: str, every: bool) -> list:
        if not css:
            found = self.tree.root if scope is self.tree else scope
            return [] if found is None else [found]
        try:
            if not every:
                first = scope.css_first(css)
                # querySelector looks below its element; selectolax includes the element.
                if first is None or scope is self.tree or first != scope:
                    return [] if first is None else [first]
            matches = scope.css(css)
        except self.error as exc:
            raise ValueError(f"Invalid CSS selector: {css!r}") from exc
        if scope is not self.tree:
            matches = [match for match in matches if match != scope]
        return matches if every else matches[:1]

    def value(self, element, attribute: str | None):
        if attribute is None:
            return _JS_SPACE.sub(" ", element.text(deep=True)).strip(" ")
        if attribute == "html":
            return element.inner_html or ""
        attributes = element.attributes
        if attribute in attributes:
            raw = attributes[attribute]
        elif attribute.lower() in attributes:
            raw = attributes[attribute.lower()]
        else:
            return None
        raw = "" if raw is None else raw  # A bare attribute, as in <input disabled>.
        return self.resolve(raw) if attribute.lower() in ("href", "src") else raw

    def run(self, scope, rule: list):
        kind, css, argument = rule
        found = self.select(scope, css, kind in ("all", "each"))
        if kind == "one":
            return self.value(found[0], argument) if found else None
        if kind == "obj":
            return self.fields(found[0], argument) if found else None
        if kind == "all":
            return [self.value(element, argument) for element in found]
        return [self.fields(element, argument) for element in found]

    def fields(self, element, fields: list) -> dict:
        return {name: self.run(element, sub) for name, sub in fields}


def extract_html(html: str, spec: dict, base_url: str) -> Any:
    """`spec` applied to `html` in Python, with the same result `compile_spec` gives in a page.

    `base_url` is the page's address, for `@href` and `@src`. Needs selectolax:
    `pip install "leanpage[parse]"`. Raises ValueError for a malformed spec or an invalid
    CSS selector. For a pydantic model, the result is an instance of it.
    """
    rule = _compile(spec)
    try:
        from selectolax.lexbor import LexborHTMLParser, SelectolaxError
    except ImportError as exc:
        raise ImportError('extract_html needs selectolax: pip install "leanpage[parse]"') from exc
    tree = LexborHTMLParser(html)
    found = tree.css_first("base[href]")
    href = None if found is None else found.attributes.get("href") or ""
    return typed(spec, _Picker(tree, _base_of(base_url, href), SelectolaxError).run(tree, rule))


# --- Specs as pydantic models ------------------------------------------------------------------
#
# pydantic is never imported here unless `selector()` is called: a model is recognised by its
# attributes, and its own class does the validation.


def selector(css: str, **field_options) -> Any:
    """A pydantic field read from the page by `css`, a rule as in a spec ("h1", "a@href"):

        class Product(BaseModel):
            title: str = selector("h1")
            price: float = selector(".price")
            tags: list[str] = selector(".tag")
            reviews: list[Review] = selector(".review")     # a model: read inside each match
            sku: str | None = selector(".sku", default=None)

    A list type reads every match, a model type a scope. Other options go to `Field()`.
    Needs pydantic.
    """
    try:
        from pydantic import Field
    except ImportError as exc:
        raise ImportError("selector() makes pydantic fields: pip install pydantic") from exc
    return Field(json_schema_extra={"selector": css}, **field_options)


def _is_model(spec: Any) -> bool:
    return (
        isinstance(spec, type) and hasattr(spec, "model_fields") and hasattr(spec, "model_validate")
    )


def _unwrapped(annotation: Any) -> Any:
    """`X | None` and `Optional[X]` as X."""
    import types
    import typing

    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        inner = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(inner) == 1:
            return inner[0]
    return annotation


def model_spec(model: type) -> dict:
    """The spec a pydantic model describes; ValueError for a field without a selector."""
    import typing

    spec: dict = {}
    for name, field in model.model_fields.items():
        extra = field.json_schema_extra if isinstance(field.json_schema_extra, dict) else {}
        css = extra.get("selector")
        if not isinstance(css, str):
            raise ValueError(
                f"{model.__name__}.{name} has no selector: declare it as "
                f'{name}: ... = selector("css"), or Field(json_schema_extra={{"selector": ...}})'
            )
        annotation = _unwrapped(field.annotation)
        every = typing.get_origin(annotation) in (list, tuple, set, frozenset)
        if every:
            arguments = typing.get_args(annotation)
            annotation = _unwrapped(arguments[0]) if arguments else str
        if _is_model(annotation):
            rule: Any = {"_": css, **model_spec(annotation)}
        else:
            rule = css
        spec[field.alias or name] = [rule] if every else rule
    return spec


def typed(spec: Any, data: Any) -> Any:
    """What a spec found, as an instance when the spec is a pydantic model (which validates
    it, and raises its ValidationError for a value it does not take); else `data` itself."""
    return spec.model_validate(data) if _is_model(spec) else data


# --- Specs written by a language model ---------------------------------------------------------

_KEPT_ATTRIBUTES = ("id", "class", "itemprop", "itemtype", "role", "name", "type", "href", "src")
_KEPT_ALSO = ("alt", "title", "aria-label", "content", "datetime", "rel", "for")


def skeleton(html: str, max_chars: int = 12_000) -> str:
    """The page's structure in few characters, for a language model to write selectors for:
    the body's elements with the attributes selectors use (id, class, itemprop, data-*,
    href, ...), texts shortened, scripts and styles left out, and runs of similar siblings
    (product cards, rows) shown by their first two."""
    tree = _Tree(html)
    lines: list[str] = []
    size = 0
    full = False

    def tag_of(node: _Node) -> str:
        found = _attributes(node.source) if node.source else {}
        parts = [node.tag]
        data = 0
        for name, value in found.items():
            if name in _KEPT_ATTRIBUTES or name in _KEPT_ALSO:
                pass
            elif name.startswith("data-") and data < 3:
                data += 1
            else:
                continue
            value = " ".join(value.split())
            if len(value) > 60:
                value = value[:57] + "..."
            parts.append(f'{name}="{value}"')
        return "<" + " ".join(parts) + ">"

    def text_of(node: _Node) -> str:
        parts: list[str] = []
        _plain_text(node, parts)
        text = " ".join("".join(parts).split())
        return text if len(text) <= 80 else text[:77] + "..."

    def add(line: str, depth: int) -> bool:
        nonlocal size, full
        line = " " * min(depth, 12) + line
        if size + len(line) + 1 > max_chars - 45:
            full = True
            return False
        lines.append(line)
        size += len(line) + 1
        return True

    def signature(node: _Node) -> tuple:
        return node.tag, node.get("class") or ""

    def render(node: _Node, depth: int) -> None:
        if full:
            return
        elements = [child for child in node.children if child.__class__ is not str]
        texts = "".join(child for child in node.children if child.__class__ is str).strip()
        if not elements:
            text = text_of(node)
            void = node.tag in _VOID
            add(tag_of(node) + ("" if void else f"{text}</{node.tag}>"), depth)
            return
        if not add(tag_of(node), depth):
            return
        if texts:
            add(" ".join(texts.split())[:80], depth + 1)
        index = 0
        while index < len(elements) and not full:
            child = elements[index]
            run = index + 1
            while run < len(elements) and signature(elements[run]) == signature(child):
                run += 1
            for shown in elements[index : min(run, index + 2)]:
                render(shown, depth + 1)
            if run - index > 2:
                tag, css = signature(child)
                kind = f'<{tag} class="{css}">' if css else f"<{tag}>"
                add(f"<!-- {run - index - 2} more {kind} like these -->", depth + 1)
            index = run
        add(f"</{node.tag}>", depth)

    root = tree.body or tree.root
    for child in root.children:
        if child.__class__ is not str:
            render(child, 0)
    if full:
        lines.append("<!-- the rest of the page is left out -->")
    return "\n".join(lines)


_SPEC_RULES = """A spec is a JSON object of field name -> rule. Rules:
- "css": the text of the first element the CSS selector matches
- "css@attr": an attribute of the first match ("a@href", "img@src" give absolute addresses)
- ["css"] or ["css@attr"]: a list, one value per match
- {"_": "css", "field": rule, ...}: one object, its fields read inside the first match
- [{"_": "css", "field": rule, ...}]: a list of such objects, one per match
Inside an object, selectors look inside its "_" element; "" or "@attr" means that element.
Use selectors that fit the page below: ids, stable class names, itemprop and data-
attributes rather than positions such as :nth-child."""


@dataclasses.dataclass
class SpecSuggestion:
    """What `suggest_spec` came back with."""

    spec: dict  # The spec, checked: it compiles.
    data: Any  # What it found on the page.
    empty: list[str]  # Fields that found nothing: None, "" or an empty list.
    answer: str  # The model's last answer, as it was.

    @property
    def ok(self) -> bool:
        return not self.empty


def _wanted(fields) -> tuple[str, list[str]]:
    """(the fields as the prompt says them, the names asked for)."""
    if isinstance(fields, str):
        return fields, []
    if isinstance(fields, dict):
        names = [str(name) for name in fields]
        return "\n".join(f"- {name}: {about}" for name, about in fields.items()), names
    names = [str(name) for name in fields]
    return "\n".join(f"- {name}" for name in names), names


def _answer_spec(answer: str) -> dict:
    start, end = answer.find("{"), answer.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the answer holds no JSON object")
    try:
        spec = json.loads(answer[start : end + 1])
    except ValueError as exc:
        raise ValueError(f"the answer is not valid JSON: {exc}") from None
    _compile(spec)  # A malformed spec raises ValueError, naming the field.
    return spec


def _nothing(value: Any) -> bool:
    if value is None or value == "" or value == []:
        return True
    if isinstance(value, dict):
        return all(_nothing(item) for item in value.values())
    return False


def suggest_spec(
    page,
    fields,
    ask,
    *,
    url: str | None = None,
    retries: int = 0,
    max_chars: int = 12_000,
) -> SpecSuggestion:
    """Ask a language model once for an `extract=` spec, and check it against the page.

        def ask(prompt: str) -> str:           # any model, any SDK
            return client.messages.create(...).content[0].text

        found = suggest_spec(response, {"title": "the product name", "price": "its price"}, ask)
        found.spec, found.data, found.empty     # the spec, what it found, fields that found nothing

    `page` is a response, a `Document` or an HTML string (then `url` resolves its links).
    `fields` says what is wanted: a description, a list of names, or names with
    descriptions. The prompt holds the page's `skeleton()` of up to `max_chars` characters.
    The answer's JSON is checked to be a spec and run on the page (with selectolax,
    `leanpage[parse]`). With `retries`, a spec that is not valid or finds nothing for some
    field goes back to the model with what was wrong, up to that many more times; the best
    spec is returned. Raises ValueError when no answer held a valid spec.
    """
    html = page if isinstance(page, str) else page.text
    base = url if url is not None else ("" if isinstance(page, str) else page.url)
    described, names = _wanted(fields)
    prompt = (
        "Write a leanpage extraction spec for this page.\n\n"
        f"{_SPEC_RULES}\n\nFields wanted:\n{described}\n\n"
        f"The page ({base or 'no address'}), simplified: scripts, styles and most attributes "
        f"left out, long texts shortened:\n\n{skeleton(html, max_chars)}\n\n"
        "Answer with the JSON spec only."
    )
    best: SpecSuggestion | None = None
    problem = ""
    for _attempt in range(retries + 1):
        answer = ask(prompt if not problem else f"{prompt}\n\n{problem}")
        if not isinstance(answer, str):
            raise TypeError("ask() must return the model's answer as a string")
        try:
            spec = _answer_spec(answer)
            data = extract_html(html, spec, base)
        except ValueError as error:
            problem = f"Your last answer could not be used: {error}. Answer with a valid spec."
            continue
        empty = [name for name in (names or list(spec)) if _nothing(data.get(name))]
        found = SpecSuggestion(spec, data, empty, answer)
        if best is None or len(found.empty) < len(best.empty):
            best = found
        if found.ok:
            break
        problem = (
            f"Your last spec was {json.dumps(spec)}. These fields found nothing on the page: "
            f"{', '.join(empty)}. Answer with a corrected spec."
        )
    if best is None:
        raise ValueError(f"No valid spec in the model's answers: {problem}")
    return best
