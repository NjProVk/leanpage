"""Parsing helpers: links, metadata, JSON-LD, tables, Markdown, and specs in two worlds."""

import json
import sys
import time

import pytest

from helpers import run
from leanpage import AsyncSession, JavaScriptError
from leanpage.document import Document
from leanpage.extract import (
    compile_spec,
    extract_html,
    json_ld,
    links,
    markdown,
    meta,
    page_data,
    tables,
)
from leanpage.response import Response

PAGE = "http://example.com/dir/page.html"


def md(body: str, main: bool = True) -> str:
    return markdown(f"<html><head><title>T</title></head><body>{body}</body></html>", PAGE, main)


# --- links ---------------------------------------------------------------------------------------


def test_links_are_absolute_unique_and_in_document_order():
    html = """<a href="/b">b</a> <a href="a.html#top">a</a> <a href="/b#again">b again</a>
    <a href="//cdn.example.net/x">cdn</a> <a href="HTTPS://Other.ORG:443/y z">other</a>
    <a href="../up">up</a> <a href="?q=1&amp;r=2">query</a> <a href="#frag">here</a>
    <a href="mailto:me@example.com">mail</a> <a href="javascript:void(0)">js</a>
    <a href="  tel:+123 ">tel</a> <a href="">empty</a> <a>none</a> <a href="data:text/plain,x">data</a>
    <a href="ftp://example.com/f">ftp</a> <a href="http://example.com:80/c">port</a>"""
    assert links(html, PAGE) == [
        "http://example.com/b",
        "http://example.com/dir/a.html",
        "http://cdn.example.net/x",
        "https://other.org/y%20z",
        "http://example.com/up",
        "http://example.com/dir/page.html?q=1&r=2",
        "http://example.com/dir/page.html",
        "http://example.com/c",
    ]


def test_links_follow_base_href_wherever_it_stands():
    html = '<a href="one">1</a><base href="/sub/"><a href="two">2</a><base href="/ignored/">'
    assert links(html, PAGE) == ["http://example.com/sub/one", "http://example.com/sub/two"]
    # A <base> without href does not count; the first one with it does.
    html = '<base target="_blank"><base href="https://cdn.example.net/"><a href="x">x</a>'
    assert links(html, PAGE) == ["https://cdn.example.net/x"]


def test_links_by_host():
    html = """<a href="/in">in</a><a href="https://example.com/secure">same host</a>
    <a href="https://www.example.com/www">www</a><a href="http://elsewhere.org/">out</a>"""
    assert links(html, PAGE, internal=True) == [
        "http://example.com/in",
        "https://example.com/secure",
    ]
    assert links(html, PAGE, internal=False) == [
        "https://www.example.com/www",
        "http://elsewhere.org/",
    ]
    # The host is the page's, not the one <base> points at.
    based = '<base href="http://cdn.example.net/"><a href="x">x</a>'
    assert links(based, PAGE, internal=True) == []


def test_links_skip_what_a_browser_does_not_treat_as_links():
    html = """<!-- <a href="/commented">c</a> --><script>let s = '<a href="/scripted">';</script>
    <template><a href="/inert">t</a></template><textarea><a href="/typed">x</a></textarea>
    <a href="/real">real</a><a HREF='/upper' class=x>upper</a><a href=/bare>bare</a>
    <a href="http://[::1:broken/">broken</a>"""
    assert links(html, PAGE) == [
        "http://example.com/real",
        "http://example.com/upper",
        "http://example.com/bare",
    ]


def test_link_addresses_are_decoded_as_a_browser_decodes_attributes():
    html = """<a href="/a?x=1&amp;y=2">1</a><a href="/b?x=1&copy=2">2</a>
    <a href="/c?&copy;">3</a><a href="/caf&#233;">4</a><a href="/d?q=a&notit">5</a>"""
    assert links(html, PAGE) == [
        "http://example.com/a?x=1&y=2",
        "http://example.com/b?x=1&copy=2",  # Not "©=2": an attribute is not text.
        "http://example.com/c?%C2%A9",
        "http://example.com/caf%C3%A9",
        "http://example.com/d?q=a&notit",
    ]


# --- meta ----------------------------------------------------------------------------------------

ARTICLE_HEAD = """<!doctype html><html lang=" en-GB "><head><meta charset="utf-8">
<title> Pears &amp;
  apples </title>
<meta name="Description" content=" Everything
 about fruit. ">
<meta name="robots" content="noindex">
<link rel="Canonical stylesheet" href="/article?id=1">
<meta property="og:title" content="Pears and apples">
<meta property="og:image" content="/img/fruit.png">
<meta property="og:image:width" content="1200">
<meta property="og:title" content="A second title loses">
<meta name="og:type" content="article">
<meta name="twitter:card" content="summary">
<meta name="twitter:image" content="img/card.png">
<meta property="og:description">
</head><body><svg><title>An icon</title></svg></body></html>"""


def test_meta_reads_head_tags():
    assert meta(ARTICLE_HEAD, PAGE) == {
        "title": "Pears & apples",
        "description": "Everything about fruit.",
        "canonical": "http://example.com/article?id=1",
        "lang": "en-GB",
        "robots": "noindex",
        "og": {
            "title": "Pears and apples",
            "image": "http://example.com/img/fruit.png",
            "image:width": "1200",
            "type": "article",
        },
        "twitter": {"card": "summary", "image": "http://example.com/dir/img/card.png"},
    }


def test_meta_of_a_bare_page():
    empty = {
        "title": None,
        "description": None,
        "canonical": None,
        "lang": None,
        "robots": None,
        "og": {},
        "twitter": {},
    }
    assert meta("", PAGE) == empty
    assert meta("<p>just text</p>", PAGE) == empty
    # An SVG title is not the page's; an empty one counts as none.
    assert meta("<svg><title>Icon</title></svg><p>x</p>", PAGE)["title"] is None
    assert meta("<title></title>", PAGE)["title"] is None
    assert meta('<html lang=""><title>A</title><title>B</title>', PAGE)["title"] == "A"
    assert meta('<html lang="">', PAGE)["lang"] is None


def test_meta_addresses_follow_base_href():
    html = '<base href="https://cdn.example.net/assets/"><meta property="og:image" content="a.png">'
    assert meta(html, PAGE)["og"] == {"image": "https://cdn.example.net/assets/a.png"}


# --- json_ld -------------------------------------------------------------------------------------


def test_json_ld_blocks_arrays_and_broken_ones():
    html = """<script type="application/ld+json">{"@type": "Product", "name": "Pear"}</script>
    <script type="application/ld+json">[{"@type": "A"}, {"@type": "B"}]</script>
    <script type="application/ld+json">{"broken": </script>
    <script type="application/ld+json"></script>
    <script type=" Application/LD+JSON; charset=utf-8 ">{"@type": "Loud",
    "text": "a line
    break"}</script>
    <script type="application/json">{"@type": "NotLd"}</script>
    <script>var ld = '<script type="application/ld+json">';</script>"""
    assert json_ld(html) == [
        {"@type": "Product", "name": "Pear"},
        {"@type": "A"},
        {"@type": "B"},
        {"@type": "Loud", "text": "a line\n    break"},
    ]
    assert json_ld("<p>nothing here</p>") == []
    assert json_ld('<script type="application/ld+json">"just a string"</script>') == [
        "just a string"
    ]


# --- tables --------------------------------------------------------------------------------------


def test_tables_rows_and_cells():
    html = """<table><caption>Prices</caption>
    <tfoot><tr><td>foot</td></tr></tfoot>
    <thead><tr><th> Fruit </th><th>Price&nbsp;(&euro;)</th></tr></thead>
    <tbody><tr><td>Pear</td><td>1.20<br>each</td></tr>
    <tr><td><p>Apple</p><p>green</p></td><td>0.80<script>x()</script></td></tr></tbody></table>
    <p>between</p>
    <table><tr><td>a<td>b<tr><td>c</table>"""
    assert tables(html) == [
        [["Fruit", "Price (€)"], ["Pear", "1.20 each"], ["Apple green", "0.80"], ["foot"]],
        [["a", "b"], ["c"]],
    ]
    assert tables("<p>no tables</p>") == []


def test_nested_tables_are_entries_of_their_own():
    html = """<table><tr><td>outer <table><tr><th>inner</th><td>1</td></tr></table> cell</td>
    <td>next</td></tr><tr><td>last</td></tr></table>"""
    assert tables(html) == [
        [["outer cell", "next"], ["last"]],
        [["inner", "1"]],
    ]


# --- markdown ------------------------------------------------------------------------------------


def test_markdown_inline_formatting():
    assert md(
        "<h1>Title</h1><p>a <b>bold</b> <i>it</i> <em> spaced </em>end <strong></strong></p>"
    ) == ("# Title\n\na **bold** *it* *spaced* end")
    assert md("<p><b>x <b>nested</b></b> <del>gone</del> <s>old</s></p>") == (
        "**x nested** ~~gone~~ ~~old~~"
    )
    assert md("<p>Use <code>a`b</code>, <code> x  y </code> and <kbd>Ctrl</kbd>.</p>") == (
        "Use ``a`b``, `x y` and `Ctrl`."
    )


def test_markdown_links_and_images():
    assert md(
        '<p><a href="/x">to x</a> <a href="y.html" title="t">y</a> <a href="#top">top</a> '
        '<a href="javascript:go()">go</a> <a href="/empty"></a> <a>plain</a> '
        '<a href="https://example.org/a b(c)">odd</a></p>'
    ) == (
        "[to x](http://example.com/x) [y](http://example.com/dir/y.html) top go plain "
        "[odd](https://example.org/a%20b%28c%29)"
    )
    assert md('<a href="/home"><img src="/logo.png" alt="Logo [big]"></a>') == (
        "[![Logo \\[big\\]](http://example.com/logo.png)](http://example.com/home)"
    )
    assert md('<img src="data:image/gif;base64,R0lG" data-src="/lazy.png" alt="lazy">') == (
        "![lazy](http://example.com/lazy.png)"
    )
    assert md('<img src="data:image/gif;base64,R0lG"><img alt="no source">') == ""
    # A link around blocks, as cards are built: one link with the words of the blocks.
    assert md('<a href="/card"><div><h3>Card</h3><p>Its text</p></div></a>') == (
        "[Card Its text](http://example.com/card)"
    )
    assert md('<base href="https://cdn.example.net/"><p><a href="x">x</a></p>') == (
        "[x](https://cdn.example.net/x)"
    )


def test_markdown_lists():
    html = """<ol start="3"><li>One<ul><li>A</li><li>B<ul><li>deep</li></ul></li></ul></li>
    <li>Two<p>more about two</p></li><li value="9">Nine</li><li>Ten</li></ol>
    <ul><li></li><li hidden>secret</li><li><a href="/x">linked</a></li></ul>"""
    assert md(html) == (
        "3. One\n"
        "   - A\n"
        "   - B\n"
        "     - deep\n"
        "4. Two\n"
        "\n"
        "   more about two\n"
        "9. Nine\n"
        "10. Ten\n"
        "\n"
        "- [linked](http://example.com/x)"
    )
    # Implied end tags: an <li> ends the one before, a block ends a <p>.
    assert md("<p>one<p>two<ul><li>a<li>b</ul>") == "one\n\ntwo\n\n- a\n- b"


def test_markdown_blocks():
    assert md("<blockquote><p>a</p><p>b <i>c</i></p></blockquote>") == "> a\n>\n> b *c*"
    assert md("<p>a<br>b<br><br>c</p><hr><p>d</p>") == "a  \nb\n\nc\n\n---\n\nd"
    assert md('<pre class="language-python">\ndef f():\n    return "```"\n</pre>') == (
        '````python\ndef f():\n    return "```"\n````'
    )
    assert md("<pre><code class='lang-js'>let a = 1;\n\n\nlet b = 2;</code></pre>") == (
        "```js\nlet a = 1;\n\n\nlet b = 2;\n```"
    )
    assert md("<div>a <span>b</span></div><section><div><p>c</p></div></section>") == "a b\n\nc"


def test_markdown_tables():
    html = """<table><thead><tr><th>Fruit</th><th>Note</th></tr></thead>
    <tbody><tr><td><b>Pear</b></td><td>a | b<br>c</td></tr><tr><td colspan="2">wide</td></tr>
    <tr><td>short</td></tr></tbody></table>"""
    assert md(html).split("\n") == [
        "| Fruit | Note |",
        "| --- | --- |",
        "| **Pear** | a \\| b c |",
        "| wide |  |",
        "| short |  |",
    ]
    # Without <th> the first row is the header all the same.
    assert md("<table><tr><td>a</td><td>b</td></tr><tr><td>1</td><td>2</td></tr></table>") == (
        "| a | b |\n| --- | --- |\n| 1 | 2 |"
    )
    # A table of tables is a layout: its cells are read as content.
    layout = (
        "<table><tr><td><h2>Side</h2></td><td><table><tr><td>x</td></tr></table></td></tr></table>"
    )
    assert md(layout) == "## Side\n\n| x |\n| --- |"


def test_markdown_leaves_out_what_is_not_shown():
    html = """<script>alert(1)</script><style>p {}</style><noscript>enable js</noscript>
    <template><p>later</p></template><svg><text>icon</text><title>t</title></svg><svg/>
    <p hidden>hidden</p><div style="color: red; display : none">none</div>
    <select><option>Pick</option></select><textarea>typed</textarea><iframe>frame</iframe>
    <p>shown <input value="x"> text</p><title>stray</title>"""
    assert md(html) == "shown text"
    # A <head> that is never closed ends where the body content begins.
    assert markdown("<html><head><title>T</title><p>body text", PAGE) == "body text"
    # Self-closed, an element that is left out has no end tag to wait for.
    assert markdown("<head><noscript/><template/></head><svg/><p>after</p>", PAGE) == "after"


def test_markdown_main_content():
    page = """<header><h1>Site</h1></header><nav><a href="/">Home</a></nav>
    <main><h1>Story</h1><p>Words.</p><aside>kept inside main</aside></main>
    <aside>Related</aside><footer>Footer</footer>"""
    assert md(page) == "# Story\n\nWords.\n\nkept inside main"
    assert md(page, main=False) == (
        "# Site\n\n[Home](http://example.com/)\n\n# Story\n\nWords.\n\nkept inside main"
        "\n\nRelated\n\nFooter"
    )
    articles = """<article><h2>One</h2></article><aside><article>Teaser</article></aside>
    <article><h2>Two</h2><article>comment</article></article><p>outside</p>"""
    assert md(articles) == "## One\n\n## Two\n\ncomment"
    plain = """<header>Banner</header><nav>Menu</nav><div><p>Body</p>
    <section><header><h2>Section head</h2></header><p>text</p><footer>by me</footer></section>
    </div><aside>Ads</aside><footer>Copyright</footer>"""
    assert md(plain) == "Body\n\n## Section head\n\ntext\n\nby me"
    role = '<div>Menu</div><div role="main"><p>Role main</p></div>'
    assert md(role) == "Role main"


CLUTTERED = """<div class="top"><a href="/">Home</a> <a href="/shop">Shop</a></div>
<div id="cookie-notice"><p>We use cookies to make this site work, and to count our visits.</p>
<button>Accept</button></div>
<div class="wrap">
 <div class="sidebar-left"><p>Popular: <a href="/1">Plums and how to dry them</a>,
  <a href="/2">Figs for beginners</a>.</p></div>
 <div class="story"><h1>Pears in winter</h1>
  <p>Pears keep well in a cool cellar, wrapped in paper, for many weeks of the winter.</p>
  <p>Check them often, and eat the ones that ripen first, before they turn soft.</p>
  <div class="shareBar"><a href="/share">Share this page with your friends, by mail or chat</a></div>
 </div>
 <div class="related"><p>Read next: <a href="/apples">Apples in spring, and their trees</a>.</p></div>
</div>
<div class="newsletter-box"><p>Our weekly newsletter about fruit comes every Friday, for free.</p>
</div>"""
STORY = (
    "# Pears in winter\n\nPears keep well in a cool cellar, wrapped in paper, for many weeks of "
    "the winter.\n\nCheck them often, and eat the ones that ripen first, before they turn soft."
)


def test_main_content_without_main_is_found_by_text_and_link_density():
    assert md(CLUTTERED) == STORY
    assert "cookies" in md(CLUTTERED, main=False), "main=False still renders everything"
    # A wrapper whose class names a sidebar, but which holds the page, is not left out.
    wrapped = f'<div class="layout has-sidebar">{CLUTTERED}</div>'
    assert md(wrapped) == STORY
    # A page without long paragraphs keeps the old rule: all but nav, aside, header, footer.
    short = '<header>Site</header><div class="box"><p>Short.</p><p>Also short.</p></div>'
    assert md(short) == "Short.\n\nAlso short."
    # Siblings that read as text join the chosen block; link lists do not.
    split = """<div class="part"><p>The first part of the story, long enough to count,
    with commas, and more words.</p></div><div class="part"><p>The second part of the story,
    which follows on, with commas, and more.</p></div><div><a href="/x">Link one here</a>,
    <a href="/y">and link two here as well</a></div>"""
    found = md(split)
    assert "first part" in found and "second part" in found and "Link one" not in found


def test_main_auto_always_scores():
    inside = f"<main>{CLUTTERED}</main>"
    kept = md(inside)
    assert "Pears keep well" in kept and "cookies" not in kept, "clutter inside <main> goes"
    assert "[Home]" in kept, "the rest of <main> stays: it is the page's own word"
    assert markdown(f"<body>{inside}</body>", PAGE, "auto") == STORY
    with pytest.raises(ValueError):
        markdown(inside, PAGE, "yes")


def test_markdown_include_and_exclude_simple_selectors():
    page = """<div class="a">A text</div><div id="b" data-x="1">B text</div>
    <p class="a c">C text</p><span title="t">D text</span><div class="a"><p class="a">E</p></div>"""

    def picked(**selectors) -> str:
        return markdown(f"<body>{page}</body>", PAGE, **selectors)

    assert picked(include=["div.a"]) == "A text\n\nE"
    assert picked(include=["#b"]) == picked(include="[data-x=1]") == "B text"
    assert picked(include=["p.a.c"]) == picked(include=['[class="a c"]']) == "C text"
    assert picked(include=[".a"]) == "A text\n\nC text\n\nE", "nested matches once"
    assert picked(include=["[title]", "#b"]) == picked(include="#b, [title]") == "B text\n\nD text"
    assert picked(exclude=[".a", "span"]) == "B text"
    assert picked(include=["div"], exclude=["#b"]) == "A text\n\nE"
    assert picked(include=["DIV.a"]) == "A text\n\nE" and picked(include=["div.A"]) == "", (
        "tags in any case, classes as written"
    )
    for wrong in ("div > p", "a:hover", "", "#", "[x=]]"):
        with pytest.raises(ValueError):
            picked(include=[wrong])


def test_markdown_text_is_collapsed_and_escaped():
    assert md("<p>  a \n\t b&nbsp;&nbsp;c  </p><p>\n</p><p>&lt;div&gt; &amp; x &amp;amp;</p>") == (
        "a b c\n\n\\<div> & x \\&amp;"
    )
    assert md(
        "<p>* star</p><p>1. one</p><p># hash</p><p>- dash</p><p>> quote</p><p>---</p>"
        "<p>a_b _c_ 2*3 `t`</p><p>C:\\dir \\*</p><p>#hashtag 1.5 kg</p>"
    ) == (
        "\\* star\n\n1\\. one\n\n\\# hash\n\n\\- dash\n\n\\> quote\n\n\\---\n\n"
        "a_b \\_c\\_ 2\\*3 \\`t\\`\n\nC:\\dir \\\\\\*\n\n#hashtag 1.5 kg"
    )


def test_markdown_is_bounded_and_deterministic():
    deep = "<div>" * 5000 + "deep" + "</div>" * 5000
    assert md(deep) == "deep"
    unclosed = "<b><i>" * 3000 + "text"
    assert "text" in md(unclosed)
    sloppy = "<p>a</div></span></td></table><p>b</li></ul>c<td>d"
    assert md(sloppy) == md(sloppy) == "a\n\nbc\n\nd"  # Stray end tags change nothing.


FRUIT = """<html><body><nav><a href="/">Home</a></nav><main>
<h1>Fruit</h1><p>Intro about fruit. See <a href="/shop">the shop</a> and <a href="/shop">again</a>.</p>
<h2>Pears</h2><p>Pears are sweet. A pear is green. Pears grow on trees in orchards.</p>
<h2>Apples</h2><p>Apples are crisp and red. <img src="/a.png" alt="An apple"></p>
<h2>Prices</h2><table><tr><th>Fruit</th><th>Price</th></tr><tr><td>Pear</td><td>1.20</td></tr>
</table></main></body></html>"""
BASE = "https://example.com/"


def test_markdown_within_a_length():
    whole = markdown(FRUIT, BASE)
    for size in (5, 40, 100, 200, len(whole), 10_000):
        cut = markdown(FRUIT, BASE, max_chars=size)
        assert 0 < len(cut) <= size
        assert whole.startswith(cut.removesuffix("…"))
    assert markdown(FRUIT, BASE, max_chars=10_000) == whole
    assert markdown(FRUIT, BASE, max_chars=27) == "# Fruit\n\nIntro about fruit."
    assert markdown(FRUIT, BASE, max_chars=5) == "# Fr…", "a first block too long is cut"


def test_markdown_links_as_numbered_references():
    text = markdown(FRUIT, BASE, references=True)
    assert "See [the shop][1] and [again][1]." in text, "one number per address"
    assert "![An apple][2]" in text
    assert text.endswith("\n\n[1]: https://example.com/shop\n[2]: https://example.com/a.png")
    short = markdown(FRUIT, BASE, references=True, max_chars=120)
    assert len(short) <= 120 and short.endswith("[1]: https://example.com/shop")
    assert "[2]" not in short, "only the references the text still has"


def test_markdown_in_chunks_for_retrieval():
    parts = markdown(FRUIT, BASE, chunks=120)
    assert all(0 < len(part) <= 120 for part in parts)
    assert [part.split("\n", 1)[0] for part in parts] == [
        "# Fruit",
        "## Pears",
        "## Apples",
        "## Prices",
    ], "a chunk starts at each heading"
    assert "\n\n".join(parts) == markdown(FRUIT, BASE)
    small = markdown(FRUIT, BASE, chunks=40)
    assert all(len(part) <= 40 for part in small) and len(small) > 4
    assert all("pear is" not in part or "A pear is green." in part for part in small), (
        "split between sentences"
    )
    assert "## Pears" not in small, "a heading keeps its text"
    rows = "<tr><td>cell</td><td>value</td></tr>" * 20
    table = markdown(f"<table>{rows}</table>", BASE, chunks=100)
    assert len(table) > 1
    assert all(part.startswith("| cell | value |\n| --- | --- |") for part in table), (
        "each piece of a table has its header"
    )
    linked = markdown(FRUIT, BASE, chunks=200, references=True)
    assert linked[0].endswith("[1]: https://example.com/shop"), "each chunk its own references"
    assert linked[2].endswith("[1]: https://example.com/a.png")
    with pytest.raises(ValueError):
        markdown(FRUIT, BASE, chunks=0)


def test_markdown_relevant_to_a_query():
    found = markdown(FRUIT, BASE, query="price of a pear")
    assert "## Pears" in found and "## Prices" in found
    assert "Apples" not in found and "Intro" not in found
    assert found.index("## Pears") < found.index("## Prices"), "in the order of the page"
    assert "\n\n…\n\n" in found, "a gap where chunks were left out"
    ranked = markdown(FRUIT, BASE, query="crisp apples", chunks=200)
    assert len(ranked) == 1 and ranked[0].startswith("## Apples")
    assert markdown(FRUIT, BASE, query="bananas") == ""
    assert len(markdown(FRUIT, BASE, query="pear", max_chars=90)) <= 90


def test_markdown_options_on_responses_and_documents():
    response = Response(BASE, 200, {"content-type": "text/html"}, FRUIT, 0.0)
    assert response.markdown(max_chars=27) == "# Fruit\n\nIntro about fruit."
    document = Document(BASE, 200, {}, FRUIT.encode(), FRUIT, 0.0)
    assert document.markdown(query="crisp", chunks=500)[0].startswith("## Apples")


def test_markdown_of_two_megabytes_in_well_under_a_second():
    card = """<div class="card"><h2>Title {n}</h2><p>Some <b>bold</b> and <i>italic</i> text,
    a <a href="/item/{n}?ref=list">link {n}</a> and more words for a realistic paragraph
    &amp; its readers.</p><ul><li>One</li><li>Two <code>x = {n}</code></li></ul>
    <script>var x{n} = "<div>not html</div>";</script><img src="/img/{n}.png" alt="pic {n}">
    <table><tr><td>a</td><td>b</td></tr></table></div>"""
    page = "<html><body><main>" + "".join(card.format(n=n) for n in range(5000)) + "</main>"
    assert len(page) > 2_000_000
    started = time.perf_counter()
    text = markdown(page, PAGE)
    elapsed = time.perf_counter() - started
    assert text.count("## Title") == 5000 and "not html" not in text
    # About 0.45 s on a laptop; the margin is for slow CI machines.
    assert elapsed < 2, f"{elapsed:.2f} s"


# --- page_data -----------------------------------------------------------------------------------

NUXT_PAYLOAD = [
    {"data": 1, "state": 2},
    {"product": 3},
    ["Reactive", 4],  # A reviver of Nuxt's own: the value inside.
    {"name": 5, "tags": 6, "when": 7, "seen": 8, "big": 9, "gone": -1, "odd": -3, "map": 13},
    {"count": 10, "loop": 14},
    "Pear",
    [11, -2, 12],  # -2: a hole in the array.
    ["Date", "2024-01-02T03:04:05.000Z"],
    ["Set", 11],
    ["BigInt", "12345678901234567890"],
    3,
    "fresh",
    "local",
    ["Map", 11, 10],
    {"self": 14},
]
DATA_PAGE = f"""<html><head>
<script id="__NEXT_DATA__" type="application/json">{{"props": {{"pageProps": {{"id": 7}}}}}}</script>
<script type="application/json" id="__NUXT_DATA__" data-ssr="true">{json.dumps(NUXT_PAYLOAD)}</script>
<script>window.__INITIAL_STATE__ = {{"cart": {{"items": 2}}}};</script>
<script>window.__APOLLO_STATE__={{"ROOT_QUERY": {{"x": 1}}}}
window.other = 1</script>
<script>window.__PRELOADED_STATE__ = JSON.parse("{{\\"user\\": null}}");</script>
<script>window.__NUXT__=(function(a){{return {{a:a}}}}(1));</script>
<script>window.__INITIAL_STATE__ = {{broken: 1}};</script>
<script type="application/json" id="config">{{"theme": "dark"}}</script>
<script type="application/json">[1, 2]</script>
<script type="application/json" id="bad">{{not json</script>
<script type="application/ld+json">{{"@type": "Thing"}}</script>
</head><body><p>text</p></body></html>"""


def test_page_data_finds_the_json_a_page_carries():
    found = page_data(DATA_PAGE)
    assert list(found) == [
        "__NEXT_DATA__",
        "__NUXT_DATA__",
        "__INITIAL_STATE__",
        "__APOLLO_STATE__",
        "__PRELOADED_STATE__",
        "config",
        "script:1",
    ]
    assert found["__NEXT_DATA__"] == {"props": {"pageProps": {"id": 7}}}
    assert found["__NUXT_DATA__"] == {
        "data": {
            "product": {
                "name": "Pear",
                "tags": ["fresh", None, "local"],
                "when": "2024-01-02T03:04:05.000Z",
                "seen": ["fresh"],
                "big": 12345678901234567890,
                "gone": None,
                "odd": None,
                "map": {"fresh": 3},
            }
        },
        "state": {"count": 3, "loop": {"self": None}},
    }, "devalue's format, decoded; a cycle is cut"
    assert found["__INITIAL_STATE__"] == {"cart": {"items": 2}}, "the first one counts"
    assert found["__APOLLO_STATE__"] == {"ROOT_QUERY": {"x": 1}}
    assert found["__PRELOADED_STATE__"] == {"user": None}
    assert found["config"] == {"theme": "dark"} and found["script:1"] == [1, 2]
    assert page_data("<p>nothing here</p>") == {}
    response = Response(BASE, 200, {"content-type": "text/html"}, DATA_PAGE, 0.0)
    assert response.page_data() == found
    assert Document(BASE, 200, {}, b"", DATA_PAGE, 0.0).page_data() == found
    as_json = Response(BASE, 200, {"content-type": "application/json"}, DATA_PAGE, 0.0)
    assert as_json.page_data() == {}


# --- specs ---------------------------------------------------------------------------------------

SHOP = """<html lang="en"><head><base href="/shop/"><title>Shop</title></head><body>
<h1> Fruit &amp; more </h1>
<div class="product" data-id="1"><h2>Pear</h2><span class="price">1.20</span>
  <a href="pear.html#info">more</a><img src="/img/pear.png"><input disabled></div>
<div class="product" data-id="2"><h2>Apple</h2><a href="https://other.example/apple">x</a>
  <div class="product" data-id="3"><h2>Inner</h2></div></div>
<p id="note">Line&nbsp;one<br>line\u2003two <b>bold</b></p>
<a href="mailto:shop@example.org">mail</a>
</body></html>"""


def test_spec_validation():
    bad = [
        ("not a dict", "a spec is a dict"),
        (["h1"], "a spec is a dict"),
        ({"x": 1}, r"spec\['x'\]: a rule is a selector string"),
        ({"x": None}, "not NoneType"),
        ({"x": ("h1",)}, "not tuple"),
        ({"x": ["a", "b"]}, "exactly one rule"),
        ({"x": []}, "exactly one rule"),
        ({"x": [["a"]]}, r"spec\['x'\]\[0\]: a list rule holds a selector string or a dict"),
        ({"x": {"name": "h2"}}, "needs a '_' key"),
        ({"x": [{"name": "h2"}]}, r"spec\['x'\]\[0\]: a dict rule needs a '_' key"),
        ({"x": {"_": 1}}, "the scope must be a CSS selector string"),
        ({"x": {"_": "a@href"}}, "takes no '@href'"),
        ({"x": "a@"}, "names no valid attribute"),
        ({"x": "a@ b c"}, "names no valid attribute"),
        ({"x": {"_": ".p", "y": {"_": ".q", "z": 5}}}, r"spec\['x'\]\['y'\]\['z'\]"),
        ({1: "h1"}, "field names must be non-empty strings"),
        ({"": "h1"}, "field names must be non-empty strings"),
    ]
    for spec, message in bad:
        with pytest.raises(ValueError, match=message):
            compile_spec(spec)
        with pytest.raises(ValueError, match=message):
            extract_html("<p>x</p>", spec, PAGE)


def test_compile_spec_is_one_expression():
    script = compile_spec({"title": "h1", "items": [{"_": "li", "name": "", "href": "a@href"}]})
    assert script.startswith("((rule) => {") and script.endswith(")")
    assert '["obj", "", [["title", ["one", "h1", null]]' in script
    # '@' inside brackets or quotes is part of the selector.
    assert '["one", "a[href=\'mailto:x@y\']", "href"]' in compile_spec(
        {"m": "a[href='mailto:x@y']@href"}
    )
    assert '["one", "a[title=\\"a@b\\"]", null]' in compile_spec({"m": 'a[title="a@b"]'})
    assert '["one", "#a\\\\@b", null]' in compile_spec({"m": "#a\\@b"})


def test_extract_html():
    pytest.importorskip("selectolax", reason='needs pip install "leanpage[parse]"')
    spec = {
        "heading": "h1",
        "same": "h1@text",
        "lang": "@lang",
        "missing": ".nothing",
        "missing_attribute": "h1@data-x",
        "names": ["h2"],
        "ids": [".product@data-id"],
        "none": [".nothing"],
        "note": "#note",
        "note_html": "#note@html",
        "mail": "a[href='mailto:shop@example.org']",
        "first": {
            "_": ".product",
            "name": "h2",
            "price": ".price",
            "link": "a@href",
            "image": "img@src",
            "disabled": "input@disabled",
            "id": "@data-id",
            "self": "",
            "nested": [".product@data-id"],
        },
        "products": [{"_": ".product", "name": "h2", "link": "a@href", "inner": ".product h2"}],
        "nothing": {"_": ".nothing", "x": "h2"},
    }
    assert extract_html(SHOP, spec, PAGE) == {
        "heading": "Fruit & more",
        "same": "Fruit & more",
        "lang": "en",
        "missing": None,
        "missing_attribute": None,
        "names": ["Pear", "Apple", "Inner"],
        "ids": ["1", "2", "3"],
        "none": [],
        "note": "Line oneline two bold",  # textContent: a <br> adds nothing.
        "note_html": "Line&nbsp;one<br>line\u2003two <b>bold</b>",
        "mail": "mail",
        "first": {
            "name": "Pear",
            "price": "1.20",
            "link": "http://example.com/shop/pear.html#info",
            "image": "http://example.com/img/pear.png",
            "disabled": "",
            "id": "1",
            "self": "Pear1.20 more",
            "nested": [],  # Below the element only: never the element itself.
        },
        "products": [
            # As with querySelector, the selector is matched in the whole document: the
            # scope itself can be the ".product" of ".product h2".
            {"name": "Pear", "link": "http://example.com/shop/pear.html#info", "inner": "Pear"},
            {"name": "Apple", "link": "https://other.example/apple", "inner": "Apple"},
            {"name": "Inner", "link": None, "inner": "Inner"},
        ],
        "nothing": None,
    }
    # A scope at the top: the first match, or None.
    assert extract_html(SHOP, {"_": ".product + .product", "name": "h2"}, PAGE) == {"name": "Apple"}
    assert extract_html(SHOP, {"_": "table", "name": "h2"}, PAGE) is None
    assert extract_html("", {"title": "h1", "all": ["p"]}, PAGE) == {"title": None, "all": []}
    with pytest.raises(ValueError, match="Invalid CSS selector"):
        extract_html(SHOP, {"x": "p[", "y": "h1"}, PAGE)
    with pytest.raises(ValueError, match="Invalid CSS selector"):
        extract_html(SHOP, {"x": [{"_": ".product", "y": ":::"}]}, PAGE)


def test_extract_html_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "selectolax.lexbor", None)
    with pytest.raises(ImportError, match=r'pip install "leanpage\[parse\]"'):
        extract_html("<p>x</p>", {"p": "p"}, PAGE)
    with pytest.raises(ValueError):  # A bad spec is reported first, even so.
        extract_html("<p>x</p>", {"p": 1}, PAGE)


# --- On responses and documents ------------------------------------------------------------------

LITTLE = """<html lang="de"><head><title>Klein</title>
<script type="application/ld+json">{"@type": "Thing"}</script></head>
<body><p><a href="/x">x</a> <a href="https://elsewhere.org/">y</a></p>
<table><tr><th>k</th></tr><tr><td>v</td></tr></table></body></html>"""


def check_helpers(page) -> None:
    assert page.links() == ["https://example.com/x", "https://elsewhere.org/"]
    assert page.links(internal=True) == ["https://example.com/x"]
    assert page.links(internal=False) == ["https://elsewhere.org/"]
    assert page.meta["title"] == "Klein" and page.meta["lang"] == "de"
    assert page.json_ld() == [{"@type": "Thing"}]
    assert page.tables() == [[["k"], ["v"]]]
    assert page.markdown() == (
        "[x](https://example.com/x) [y](https://elsewhere.org/)\n\n| k |\n| --- |\n| v |"
    )
    assert page.markdown(main=False) == page.markdown()


def check_nothing(page) -> None:
    assert page.links() == [] and page.json_ld() == [] and page.tables() == []
    assert page.markdown() == "" and page.meta["title"] is None and page.meta["og"] == {}


def test_helpers_on_responses_and_documents():
    url = "https://example.com/page"
    html = {"content-type": "text/html; charset=utf-8"}
    check_helpers(Response(url, 200, html, LITTLE, 0.1))
    check_helpers(Response(url, 200, {}, LITTLE, 0.1))  # No type: taken for HTML.
    check_helpers(Response(url, 200, {"content-type": "application/xhtml+xml"}, LITTLE, 0.1))
    check_helpers(Document(url, 200, html, LITTLE.encode(), LITTLE, 0.1))
    check_nothing(Response(url, 200, {"content-type": "application/json"}, LITTLE, 0.1))
    check_nothing(Response(url, 200, {"content-type": "text/plain"}, LITTLE, 0.1))
    check_nothing(Response(url, 200, html, "", 0.1, mode="status"))
    check_nothing(Document(url, 200, {"content-type": "image/png"}, b"", LITTLE, 0.1))


# --- In a browser ----------------------------------------------------------------------------------

ARTICLE_SPEC = {
    "title": "title",
    "heading": "h1",
    "lang": "@lang",
    "description": "meta[name=description]@content",
    "canonical": "link[rel=canonical]@href",
    "nav": ["nav a@href"],
    "links": ["article a@href"],
    "image": "img@src",
    "alt": "img@alt",
    "mail": "a[href='mailto:shop@example.org']",
    "code": "pre@html",
    "table": "table@html",
    "data": ["script[type='application/ld+json']"],
    "rows": [{"_": "tbody tr", "fruit": "td", "price": "td + td", "row": ""}],
    "article": {"_": "article", "headings": ["h1, h2"], "strong": "p strong", "list": ["ul li"]},
    "missing": "#missing",
    "none": ["#missing"],
}


def test_helpers_on_a_loaded_page():
    async def scenario(origin):
        base = origin.url("")
        async with AsyncSession() as session:
            page = await session.get(origin.url("/article"))
            assert page.links() == [
                base + "/",
                base + "/shop",
                base + "/shop?x=1",
                "https://example.org/pears",
                base + "/about",
            ]
            assert page.links(internal=False) == ["https://example.org/pears"]
            assert page.meta == {
                "title": "Pears & apples",
                "description": "Everything about fruit.",
                "canonical": base + "/article",
                "lang": "en",
                "robots": "index, follow",
                "og": {"title": "Pears and apples", "image": base + "/img/fruit.png"},
                "twitter": {"card": "summary"},
            }
            assert [item["@type"] for item in page.json_ld()] == ["Product", "BreadcrumbList"]
            assert page.json_ld()[0]["offers"]["price"] == "1.20"
            assert page.tables() == [[["Fruit", "Price"], ["Pear", "1.20"], ["Apple", "0.80"]]]
            text = page.markdown()
            assert text == (
                "# Pears & apples\n\n"
                f"Fruit is **good** for you. See [the shop]({base}/shop?x=1#top) or "
                "[a pear site](https://example.org/pears).\n\n"
                "## Prices\n\n"
                "| Fruit | Price |\n| --- | --- |\n| Pear | 1.20 |\n| Apple | 0.80 |\n\n"
                "- Fresh\n- Local\n\n"
                "```\nprice = 1.20\n```\n\n"
                f"![A pear]({base}/img/pear.png) [mail](mailto:shop@example.org) nothing"
            )
            whole = page.markdown(main=False)
            assert whole.startswith(f"[Home]({base}/) [Shop]({base}/shop)\n\n# Pears & apples")
            assert whole.endswith(f"\n\n[About]({base}/about)") and text in whole
            assert "\n\n\n" not in whole and "color: grey" not in whole
            # The source as the server sent it reads the same as the page Chromium built.
            raw = await session.get(origin.url("/article"), mode="raw")
            assert raw.markdown() == text and raw.links() == page.links()
            assert raw.meta == page.meta and raw.tables() == page.tables()

            for path, mode in (("/data.json", "fast"), ("/article", "status")):
                empty = await session.get(origin.url(path), mode=mode)
                check_nothing(empty)

            # A page opened for work gives a Document with the same helpers.
            async with await session.open(origin.url("/article")) as opened:
                document = await opened.snapshot()
            assert document.markdown() == text and document.meta == page.meta
            assert document.links() == page.links() and document.tables() == page.tables()

    run(scenario)


def test_specs_agree_in_the_page_and_in_python():
    pytest.importorskip("selectolax", reason='needs pip install "leanpage[parse]"')

    async def scenario(origin):
        base = origin.url("")
        async with AsyncSession() as session:

            async def both(path: str, spec: dict, **options):
                page = await session.get(origin.url(path), evaluate=compile_spec(spec), **options)
                assert page.result == extract_html(page.text, spec, page.url), path
                return page.result

            article = await both("/article", ARTICLE_SPEC)
            assert article["title"] == article["heading"] == "Pears & apples"
            assert article["canonical"] == base + "/article" and article["lang"] == "en"
            assert article["links"] == [
                base + "/shop?x=1#top",
                "https://example.org/pears",
                "mailto:shop@example.org",
                "javascript:void(0)",
            ]
            assert article["image"] == base + "/img/pear.png" and article["mail"] == "mail"
            assert article["code"] == "<code>price = 1.20</code>"
            assert article["rows"] == [
                {"fruit": "Pear", "price": "1.20", "row": "Pear1.20"},
                {"fruit": "Apple", "price": "0.80", "row": "Apple0.80"},
            ]
            assert article["article"]["headings"] == ["Pears & apples", "Prices"]
            assert article["article"]["list"] == ["Fresh", "Local"]
            assert article["missing"] is None and article["none"] == []

            listed = await both(
                "/static-list",
                {"items": ["li.item"], "first": "li.item", "classes": ["#app > li@class"]},
            )
            assert listed == {
                "items": ["Apple EUR", "Pear EUR"],
                "first": "Apple EUR",
                "classes": ["item", "item"],
            }

            # A list of objects with lists inside, on content a script rendered.
            nested = {
                "_": "body",
                "ready": "@data-ready",
                "app": {"_": "#app", "items": [{"_": "li.item", "name": "", "class": "@class"}]},
                "names": ["#app li"],
            }
            rendered = await both("/spa", nested, wait_for=".item")
            assert rendered == {
                "ready": "yes",
                "app": {
                    "items": [
                        {"name": "Apple EUR", "class": "item"},
                        {"name": "Pear EUR", "class": "item"},
                    ]
                },
                "names": ["Apple EUR", "Pear EUR"],
            }

            form = await both(
                "/form",
                {
                    "title": "title",
                    "ids": ["input@id"],
                    "checked": "#r1@checked",
                    "unchecked": "#r2@checked",
                    "values": ["#one option@value"],
                    "labels": ["#many option"],
                    "style": "#hidden@style",
                    "options": "#one@html",
                    "frames": ["iframe@src"],
                    "button": {"_": "#go", "text": "", "handler": "@onclick"},
                },
            )
            assert form["title"] == "Form & Co"
            assert form["checked"] == "" and form["unchecked"] is None
            assert form["frames"][0] == base + "/inner?same"
            assert form["frames"][1].startswith("http://localhost:")
            assert form["button"]["text"] == "Go"

            with pytest.raises(JavaScriptError, match="Invalid CSS selector"):
                await session.get(origin.url("/article"), evaluate=compile_spec({"x": "p["}))

    run(scenario)


def test_markdown_can_leave_out_what_the_html_hides():
    html = (
        '<main><p>Shown</p><p aria-hidden="true">Read aloud never</p>'
        '<p style="opacity: 0">Clear text</p><p style="font-size:0px">Tiny text</p>'
        '<p style="visibility: hidden">Invisible text</p></main>'
    )
    plain = markdown(html, "https://example.test/")
    assert "Read aloud never" in plain and "Clear text" in plain
    assert markdown(html, "https://example.test/", visible=True).strip() == "Shown"


def test_main_leaves_out_what_is_around_the_content_inside_it():
    # As on Wikipedia: its <main> holds the article and also the contents, a menu of
    # languages, the page's tabs and its appearance settings.
    page = """<main>
    <div class="vector-page-titlebar"><div class="vector-page-titlebar-toc">
    <label>Toggle the table of contents</label></div><h1>Pear</h1>
    <div id="p-lang-btn" class="vector-dropdown"><ul><li><a href="/de">Deutsch</a></li></ul></div>
    </div>
    <div class="vector-page-toolbar"><a href="/talk">Talk</a></div>
    <nav aria-label="Appearance">Text size</nav>
    <div id="toc">Contents 1 History</div>
    <p>The pear is a fruit tree of the genus Pyrus, eaten fresh or cooked.</p>
    <div class="sidebar"><p class="sidebar-title">Example</p><pre>eat(pear)</pre></div>
    <aside>A pull quote stays.</aside>
    </main>"""
    written = md(page)
    for gone in ("Toggle", "Deutsch", "Talk", "Text size", "Contents"):
        assert gone not in written, gone
    for kept in ("# Pear", "genus Pyrus", "Example", "eat(pear)", "A pull quote stays."):
        assert kept in written, kept
