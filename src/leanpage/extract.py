"""Reading a page's HTML: links, metadata, structured data, tables, Markdown, and specs.

Every function takes an HTML string and returns plain Python values. All but `extract_html`
use only the standard library; `extract_html` needs selectolax (`leanpage[parse]`).

A spec describes what to pick from a page, as a dict of field name -> rule:

    {"title": "h1", "links": ["a@href"], "products": [{"_": ".product", "name": "h2"}]}

`compile_spec` turns it into JavaScript that runs inside the page; `extract_html` applies it
to HTML in Python. On the same document both give the same result.
"""

import functools
import json
import re
from html import unescape
from html.entities import html5 as _ENTITIES
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

__all__ = ["compile_spec", "extract_html", "json_ld", "links", "markdown", "meta", "tables"]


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


def _integer(value: str | None, default: int) -> int:
    try:
        return int((value or "").strip())
    except ValueError:
        return default


class _Markdown:
    """Renders a _Tree as Markdown. Blocks are (kind, text) pairs, joined at the end."""

    def __init__(self, resolve: _Resolver, layout: set, cut_tags: frozenset, cut: set):
        self.url = resolve
        self.layout = layout  # Tables that hold tables: read as content, not as a grid.
        self.cut_tags = cut_tags  # Elements left out wherever they are: nav, aside.
        self.cut = cut  # Particular elements left out: the page's header and footer.
        self.marks: set[str] = set()  # Emphasis already open: <b> inside <b> adds nothing.

    def skipped(self, node: _Node) -> bool:
        return node.tag in self.cut_tags or node in self.cut or _invisible(node)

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
        return f"{lead}[{core}]({_destination(self.url(href))}){trail}"

    def image(self, node: _Node) -> str:
        source = (node.get("src") or "").strip(_URL_EDGES)
        if not source or source.startswith("data:"):
            # Lazy loading keeps the real address aside until the image scrolls into view.
            source = (node.get("data-src") or "").strip(_URL_EDGES)
            if not source or source.startswith("data:"):
                return ""
        alt = _ESCAPE_LINK.sub(_escaped, _SPACE.sub(" ", node.get("alt") or "").strip(" "))
        return f"![{alt}]({_destination(self.url(source))})"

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


def _content(tree: _Tree, main: bool) -> tuple[list[_Node], frozenset, set]:
    """What to render: the nodes, plus the tags and the elements to leave out."""
    whole = [tree.body or tree.root]
    if not main:
        return whole, frozenset(), set()
    for node in tree.mains:
        if not _invisible(node):
            return [node], frozenset(), set()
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
        return chosen, frozenset(), set()
    return whole, frozenset({"nav", "aside"}), tree.banners


def markdown(html: str, base_url: str, main: bool = True) -> str:
    """The page as readable Markdown.

    Headings, paragraphs, emphasis, links and images (absolute addresses), nested lists,
    block quotes, code (fenced blocks for <pre>), tables (GitHub style), rules and line
    breaks. Scripts, styles, <noscript>, <template>, SVG, the <head>, form fields and hidden
    elements are left out.

    With `main=True` only the main content is kept: the page's <main> if it has one, else
    its <article> elements, else the whole page without <nav>, <aside> and the page's own
    <header> and <footer>. `main=False` renders the whole page.
    """
    tree = _Tree(html)
    nodes, cut_tags, cut = _content(tree, main)
    renderer = _Markdown(_Resolver(_base_of(base_url, tree.base)), tree.layout, cut_tags, cut)
    blocks: list = []
    for node in nodes:
        renderer.flow(node, blocks)
    return _join(blocks)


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
    value is the extracted data. Raises ValueError for a malformed spec. An invalid CSS
    selector throws in the page, with the message 'Invalid CSS selector: ...'.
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
    CSS selector.
    """
    rule = _compile(spec)
    try:
        from selectolax.lexbor import LexborHTMLParser, SelectolaxError
    except ImportError as exc:
        raise ImportError('extract_html needs selectolax: pip install "leanpage[parse]"') from exc
    tree = LexborHTMLParser(html)
    found = tree.css_first("base[href]")
    href = None if found is None else found.attributes.get("href") or ""
    return _Picker(tree, _base_of(base_url, href), SelectolaxError).run(tree, rule)
