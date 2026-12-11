# Reading the page: links, metadata, tables, Markdown, specs

A response carries the page's HTML in `response.text`. These helpers turn it into plain
Python values:

```python
response = session.get("https://example.com/article")

response.links()            # ["https://example.com/", "https://example.com/shop", ...]
response.meta               # {"title": ..., "description": ..., "og": {...}, ...}
response.json_ld()          # [{"@type": "Product", ...}, ...]
response.tables()           # [[["Fruit", "Price"], ["Pear", "1.20"]], ...]
response.markdown()         # "# Pears & apples\n\nFruit is **good** for you. ..."
response.page_data()        # {"__NEXT_DATA__": {"props": ...}, "__INITIAL_STATE__": {...}}
```

They read `text` and `url`, so they work the same in every mode that returns a body: in
fast and full mode on the document after its scripts ran, in raw mode on the HTML the server
sent. A response that is not HTML (JSON, plain text, an image) or has no body (status mode)
gives empty results: `[]`, `""`, and a `meta` with nothing in it. They never raise for that.
The one exception is `markdown()` of a PDF, which reads the PDF's text: see [PDFs](#pdfs).

`Document`, which `page.snapshot()` and the plain-HTTP mode of `Browser` return, has the
same methods. Each helper is also a function in `leanpage.extract` that takes an HTML
string, for HTML you got elsewhere:

```python
from leanpage.extract import links, markdown

markdown(html, "https://example.com/article")
```

The helpers use only the standard library. `extract_html`, below, needs `selectolax`:
`pip install "leanpage[parse]"`.

## links(internal=None)

The page's `<a href>` links, as absolute http(s) addresses, in document order:

- Relative links are resolved against `<base href>` if the page has one, else against the
  page's address.
- The fragment (`#...`) is removed, and each address is listed once.
- `mailto:`, `javascript:`, `tel:` and empty links are left out, as are other schemes
  (`ftp:`, `data:`) and links inside `<template>`, comments and scripts.
- Addresses are normalised the way a browser's `a.href` is: lower-case host, no default
  port, `/` for an empty path, spaces and non-ASCII characters percent-encoded.

`internal=True` keeps the links to the page's own host; `internal=False` keeps the others.
The host is compared exactly: `www.example.com` and `example.com` are different hosts.

```python
response.links(internal=True)     # crawl within the site
response.links(internal=False)    # where the site points to
```

## meta

A dict with these keys:

| Key | From |
| --- | --- |
| `title` | `<title>`, entities decoded, whitespace collapsed |
| `description` | `<meta name="description">` |
| `canonical` | `<link rel="canonical">`, absolute |
| `lang` | `<html lang>` |
| `robots` | `<meta name="robots">` |
| `og` | `<meta property="og:...">`, without the prefix: `{"title": ..., "image": ...}` |
| `twitter` | `<meta name="twitter:...">`, without the prefix: `{"card": ...}` |

A value the page does not have, or has empty, is `None`; `og` and `twitter` are then empty
dicts. When a property appears twice, the first one counts. Addresses (`canonical`,
`og["image"]`, `og["url"]`, `twitter["image"]` and the like) are absolute. The title is the
first `<title>` outside an SVG, so `meta["title"]` is usually `response.title`; for an
empty title it is `None` where `response.title` is `""`.

## json_ld()

Every `<script type="application/ld+json">`, parsed, in document order. A script that holds
a JSON array contributes its items, so the result is a flat list. A script that is not valid
JSON is skipped. Raw line breaks inside JSON strings, which some sites emit, are accepted.

```python
products = [item for item in response.json_ld() if item.get("@type") == "Product"]
```

## page_data()

The JSON a page carries for its own scripts, as a dict keyed by where it came from. Sites
built with Next.js, Nuxt, Redux or Apollo put their data there before any script runs, so a
raw-mode response often has all of it, without rendering and without the site's API:

```python
response = session.get("https://shop.example/product/42", mode="raw")
data = response.page_data()
data["__NEXT_DATA__"]["props"]["pageProps"]["product"]["price"]
```

| Key | From |
| --- | --- |
| `__NEXT_DATA__` | Next.js: `<script id="__NEXT_DATA__" type="application/json">` |
| `__NUXT_DATA__` | Nuxt 3: the same script, in devalue's format, decoded to plain values |
| `__INITIAL_STATE__`, `__APOLLO_STATE__`, `__PRELOADED_STATE__`, `__NUXT__` | A script's `window.NAME = {...};` (also `var NAME =`, `window["NAME"] =` and `JSON.parse("...")`) |
| the script's id | Any other `<script type="application/json" id="...">` |
| `script:1`, `script:2`, ... | Such scripts without an id, in page order |

Only JSON is read: an assignment of JavaScript that is not plain JSON, such as Nuxt 2's
`window.__NUXT__=(function(a){...})(...)`, is skipped, as is a script that does not parse. When
a key is found twice, the first value counts. JSON-LD is not repeated here: see `json_ld()`.

Nuxt 3's format refers to values by their place in one flat array; they come back as one
nested value. Dates are ISO strings, sets lists, maps dicts (a list of pairs when a key is not
a string), BigInts `int`, and `undefined`, `NaN` and the infinities `None`, as
`JSON.stringify` would write them. Nuxt's own wrappers (`Ref`, `Reactive`, ...) give the value
inside. A value that refers back to itself has `None` there.

## tables()

Every `<table>` in document order, as a list of rows, each a list of cell texts (`<th>` and
`<td>` alike). Cell text has its whitespace collapsed; line breaks and blocks inside a cell
become spaces. Rows come in the order a browser shows them: `<thead>`, the body, `<tfoot>`.
`colspan` and `rowspan` are not expanded: a row lists the cells it has.

A table inside a cell is an entry of its own, after the table that holds it, and its text is
not part of that cell.

```python
header, *rows = response.tables()[0]
prices = {row[0]: float(row[1]) for row in rows}
```

## markdown(main=True, max_chars=None, chunks=None, query=None, references=False, include=None, exclude=None)

The page as Markdown: headings, paragraphs, bold and italic, links and images with absolute
addresses, ordered and unordered lists (nested lists indented), block quotes, code (`<pre>`
as fenced blocks, with the language from a `language-*` class; inline code in backticks),
tables in GitHub style, rules and line breaks.

Left out: scripts, styles, `<noscript>`, `<template>`, SVG, the `<head>`, frames, form
fields, media elements, and elements a browser would not show (`hidden`,
`style="display: none"`).

With `main=True`, the default, only the main content is kept:

1. If the page has a `<main>` (or an element with `role="main"`), only that.
2. Otherwise, if it has `<article>` elements, those, except articles inside other articles,
   `<nav>`, `<aside>` or the page's header and footer.
3. Otherwise the block that holds the text, found the way Readability finds it: every
   paragraph of 25 characters or more gives points to the blocks around it (more for commas
   and length), a block loses the share of its text that is link text, and class and id
   words such as `article`, `content` or `story` add points. The best block is kept, with
   those of its neighbours that score nearly as well or read as text.
4. When no block stands out (a page of short lines, or one block that is the whole page), the
   whole page.

In 3 and 4, `<nav>`, `<aside>` and the page's own `<header>` and `<footer>` are left out (a
header or footer inside a `<section>` belongs to that section and is kept), and so are blocks
whose class, id or role name what stands around content: cookie, consent, share, social,
related, comments, newsletter, sidebar, footer, nav, menu, toc, dropdown, toolbar,
breadcrumb, banner, promo, ad, sponsor, popup. A block that also names content (`article`,
`content`, `main`, ...) or that holds more than half of the page's text is kept.

In 1 and 2, inside the page's own `<main>` or `<article>`, `<nav>` and the blocks with
those names are left out too: Wikipedia's `<main>`, for one, also holds the table of
contents, a menu of 120 languages and the page's tabs. An `<aside>` there stays, and so does
a block with code in it, such as a documentation page's sidebar with an example.

`main="auto"` always scores the page (steps 3 and 4), also where it has a `<main>` or an
`<article>`: for sites whose `<main>` holds the related links and the rest of the site.
`main=False` renders the whole page.

```python
response.markdown(main="auto")
response.markdown(include=["article", ".post-body"])         # only these
response.markdown(exclude=[".comments", "#newsletter", "figure"])  # all but these
```

`include` keeps only the elements that match, in the order of the page (an element inside
another that matched comes once, with it); `main` is then not used. `exclude` leaves out the
elements that match, wherever they are. Both take a selector or a list of them, and a string
may list several separated by commas. The selectors are simple ones: a tag (`div`), `.class`,
`#id`, `[attr]`, `[attr=value]` (the value may be quoted), and several of these together as in
`div.note[data-kind=tip]`. Tags match in any case, classes and values as written. Anything
else, such as `div > p` or `a:hover`, raises `ValueError`.

Whitespace is collapsed as a browser collapses it, there is at most one blank line between
blocks, and the same HTML always gives the same text. Characters that Markdown would read
as markup (`*`, a `#` at the start of a line, `1.` that would start a list) are escaped.
A table that holds other tables is page layout: its cells are rendered as content, one after
the other, rather than as a grid. A 2 MB page takes about half a second.

### For language models and search indexes

```python
response.markdown(max_chars=8000)              # fits a model's context
response.markdown(chunks=1500)                 # ["# Title\n\n...", "## Part two\n\n...", ...]
response.markdown(query="return policy")       # only the parts about that
response.markdown(references=True)             # [text][1] ... and the addresses at the end
```

| Option | Gives |
| --- | --- |
| `max_chars=N` | At most N characters: whole blocks, and of the block that does not fit whole, its first sentences, table rows, list items or lines (a code block keeps its fences). A heading is not left at the end without its text. A first block longer than N is cut at a word and ends with "…" |
| `chunks=N` | A list of strings of at most N characters, for a retrieval index. A heading starts a new piece, and keeps the start of its text with it; blocks that do not fit are split between sentences, rows, items or lines, and words only when a sentence is longer than a piece. A piece of a table repeats the table's header row, a piece of code its fences. Joined with blank lines, the pieces give the whole text |
| `query="..."` | Only what is relevant to the query: the text in pieces (1000 characters, or the `chunks` size), ranked by BM25 on their words (lower case, a plural "s" dropped, link addresses not counted). As many of the best as fit `max_chars` (4000 by default), in the order of the page, with a line `…` where pieces were left out; `""` when nothing matches. With `chunks` as well: the list of matching pieces, best first |
| `references=True` | Links and images as numbered references, `[the shop][1]` and `![A pear][2]`, with `[1]: https://...` lines at the end; an address used twice has one number. Only the references the text still holds are listed, numbered from 1. With `chunks`, each piece has its own list. `max_chars` counts the list too |
| `visible=True` | Only what a visitor sees. Of a page rendered with `get(url, visible=True)`: from its real styles. Otherwise what the HTML hides itself is left out as well: `aria-hidden="true"`, and inline styles with `visibility: hidden`, `opacity: 0` or `font-size: 0`. See [sessions.md](sessions.md#what-a-visitor-sees) |

The options combine, and take the same `main=`, `include=` and `exclude=`. Without them
nothing changes: `markdown()` returns the same text, as quickly.

### PDFs

`markdown()` of a response that is a PDF gives its text, page by page, with a `---` line
between pages. Paragraphs are where the PDF has an empty line; pages without text, such as
scans, are left out. `max_chars`, `chunks` and `query` work as for a page; `main`, `include`,
`exclude` and `references` change nothing.

```bash
pip install "leanpage[pdf]"        # pypdfium2, imported only when a PDF is read
```

```python
response = session.get("https://example.com/report.pdf", mode="raw")
response.markdown()                       # "Annual report\n...\n\n---\n\nPage two ..."
response.markdown(query="revenue")        # the parts about revenue
response.markdown(pdf_pages=20)           # only the first 20 pages
```

A response is a PDF when its `Content-Type` is `application/pdf`, or when it has no type or a
generic one (`application/octet-stream`) and starts with `%PDF-`. Its bytes are needed: raw and
http mode keep them, fast and full mode show the PDF in the browser and keep none, so there
`markdown()` gives `""`. Load PDFs with `mode="raw"`.

So that a hostile file cannot take the machine, at most `pdf_pages=500` pages are read (the
rest is left out) and a PDF larger than `pdf_bytes=50 MiB` raises `ValueError`, as does a file
that is not a readable PDF (also one with a password). Without pypdfium2, `ImportError` says
what to install. `Document.markdown()` does the same. The MCP `fetch` tool and Firecrawl's
`/v2/scrape` read PDFs this way too, loading the bytes again in raw mode when a browser showed
the PDF. The functions in `leanpage.extract` take the same options:
`markdown(html, url, max_chars=4000, query="pears")`.

## Specs: pick fields from a page

A spec describes the data you want as a dict of field name to rule. The result has the same
shape:

```python
spec = {
    "title": "h1",
    "image": "img.hero@src",
    "tags": [".tag"],
    "products": [{"_": ".product", "name": "h2", "price": ".price", "url": "a@href"}],
}
```

```python
{
    "title": "Fruit",
    "image": "https://example.com/img/hero.png",
    "tags": ["fresh", "local"],
    "products": [
        {"name": "Pear", "price": "1.20", "url": "https://example.com/pear"},
        {"name": "Apple", "price": "0.80", "url": "https://example.com/apple"},
    ],
}
```

### Rules

| Rule | Gives |
| --- | --- |
| `"css"` | The text of the first match, or `None` |
| `"css@text"` | The same |
| `"css@attr"` | The attribute of the first match, or `None` if it has none |
| `"css@href"`, `"css@src"` | The attribute as an absolute address |
| `"css@html"` | The inner HTML of the first match |
| `["css"]`, `["css@attr"]` | A list, one value per match; `[]` when nothing matches |
| `{"_": "css", "field": rule, ...}` | One dict for the first match, its fields read inside it; `None` when nothing matches |
| `[{"_": "css", "field": rule, ...}]` | A list of such dicts, one per match |

- Text is the element's `textContent` with runs of whitespace made one space and the ends
  trimmed. As with `textContent`, `<br>` adds no space and the text of scripts inside the
  element counts.
- An empty selector means the scope element itself: `{"_": ".product", "id": "@data-id"}`
  reads the `data-id` of each product, and `""` its text. At the top, the scope is the
  `<html>` element, so `"@lang"` is the page's language.
- A bare attribute (`<input disabled>`) has the value `""`.
- An `@` inside brackets or quotes is part of the selector: `"a[href^='mailto:x@y']@href"`.
- The rules nest to any depth. A spec with a `"_"` key at the top is a scope too: the result
  is the dict for its first match, or `None`.
- Selectors inside a scope work like `element.querySelector`: they find elements below the
  scope, never the scope itself, but the selector is matched against the whole document.
  So in `{"_": ".product", "name": ".product h2"}` the scope itself can be the `.product`.

Anything else (a number, a list of two rules, a dict without `"_"` inside a spec, `"a@"`)
raises `ValueError` naming the field, as in `spec['products'][0]['price']: ...`.

### With a request

```python
response = session.get(url, extract=spec)
response.data          # the result, shaped like the spec
```

In fast and full mode the spec runs in the page, on the live DOM, in one call. In raw mode it
runs in Python on the HTML as sent, which needs `selectolax` (`pip install "leanpage[parse]"`);
in auto mode a page read raw is extracted that way too, and without selectolax auto mode renders
the page instead. Status mode has no HTML and rejects `extract`. A wrong spec raises
`ValueError` before anything is sent. From the command line: `leanpage get URL --extract
spec.json`, or `leanpage fetch urls.txt --extract '{"title": "h1"}'` for a field `data` on
every line.

### In the page or in Python

The same spec runs in two places, with the same result on the same document:

```python
from leanpage.extract import compile_spec, extract_html

# In the page: JavaScript, evaluated in the browser (what extract= does when rendering).
response = session.get(url, evaluate=compile_spec(spec))
response.result

# In Python: on HTML you already have (what extract= does in raw mode).
extract_html(response.text, spec, response.url)
```

`compile_spec(spec)` returns a JavaScript expression. Evaluated in the page (in its main
world, by value, as `evaluate=` does), it reads the live DOM, so it sees what scripts have
changed and needs no extra package. An invalid selector raises `JavaScriptError` with the
message `Invalid CSS selector: ...`.

`extract_html(html, spec, base_url)` does the same in Python with selectolax. It works on
any HTML string: a raw-mode response, a saved page, a `Document`, HTML from another client.
`base_url` is the page's address, for `@href` and `@src` (a `<base href>` in the HTML is
followed). An invalid selector raises `ValueError`.

Use `compile_spec` when you load the page anyway and want the data with it: nothing is
parsed twice. Use `extract_html` when you have HTML without a browser, when you want to try
several specs on one response without loading the page again, or for HTML that is kept for
later. In `extract_html`, `:scope` is not supported.

Both read text the same way; addresses agree for ordinary URLs. The browser's URL parser
handles rare forms (backslashes, unusual characters in a host) that Python resolves
differently.

### A pydantic model as the spec

A model whose fields carry their selectors is a spec as well, and the result is an instance
of it, validated and converted by pydantic:

```python
from pydantic import BaseModel
from leanpage.extract import selector

class Review(BaseModel):
    author: str = selector(".name")
    stars: int = selector("@data-stars")          # the scope element's own attribute

class Product(BaseModel):
    title: str = selector("h1")
    price: float = selector(".price")             # "1.20" becomes 1.2
    images: list[str] = selector("img.gallery@src")
    reviews: list[Review] = selector(".review")
    sku: str | None = selector(".sku", default=None)

response = session.get(url, extract=Product)
response.data                                   # Product(title=..., price=1.2, ...)
response.data.reviews[0].stars
```

`selector(rule, **options)` is pydantic's `Field(json_schema_extra={"selector": rule},
**options)`; a field declared that way by hand works too. The rule is a string as in a spec.
The type says the rest: a `list[...]` reads every match, a model (or a list of models) reads
its fields inside each match, `X | None` is X. Every field needs a selector, else
`ValueError` names it. A value the type does not take, such as `None` for a `str` field
because nothing matched, raises pydantic's `ValidationError`; give such fields a default.
`compile_spec(Product)` and `extract_html(html, Product, url)` take models too, and
`typed(Product, data)` makes an instance of what `compile_spec` found. pydantic is not a
dependency of leanpage: it is needed only where models are used.

### A spec written by a language model

`suggest_spec` asks a language model once for a spec, given the page and what you want from
it, and checks the answer on the page. Any model works: you pass a function that takes the
prompt and returns the answer's text, so no SDK is a dependency.

```python
from leanpage.extract import suggest_spec

def ask(prompt: str) -> str:
    return client.messages.create(
        model=..., max_tokens=2000, messages=[{"role": "user", "content": prompt}]
    ).content[0].text

response = session.get("https://shop.example/product/42")
found = suggest_spec(response, {"title": "the product name", "price": "its price"}, ask)
found.spec       # {"title": "h1.product-name", "price": ".price .amount"}
found.data       # {"title": "Pear", "price": "1.20"}: what it found here
found.empty      # fields that found nothing, [] when found.ok
```

Then use `found.spec` with `extract=` for every page of that kind, without asking again.

| Argument | Meaning |
| --- | --- |
| `page` | A response, a `Document`, or an HTML string (with `url=` for its links) |
| `fields` | What is wanted: a description (`"the title and all prices"`), a list of names, or a dict of names to descriptions |
| `ask` | `ask(prompt) -> str` |
| `retries=0` | How many more times to ask when the answer is not a valid spec or some field finds nothing; the model is told what was wrong. The spec that found most is returned |
| `max_chars=12000` | The size of the page's outline in the prompt |

The prompt has the rules of a spec, the fields, and the page's `skeleton()`: its elements
with the attributes selectors use (`id`, `class`, `itemprop`, `data-*`, `href`), texts cut to
80 characters, scripts and styles left out, and of a run of similar siblings, such as
product cards or table rows, only the first two. The answer may wrap its JSON in prose or a
code fence. Checking needs selectolax (`leanpage[parse]`). `ValueError` means that no answer
held a valid spec.
