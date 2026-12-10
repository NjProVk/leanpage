# More than HTML: JavaScript, screenshots, PDF, selectors

These are options on the same `get` call. The page is loaded once, in one tab.

## Run your own JavaScript

```python
response = session.get(
    "https://example.com/catalog",
    wait_for=".product",
    evaluate="[...document.querySelectorAll('.product')].map(p => p.textContent.trim())",
)
response.result        # ["First product", "Second product", ...]
```

- `evaluate` is an expression. Its value must be JSON-serialisable and becomes `response.result`.
- A promise is awaited: `evaluate="fetch('/api/items').then(r => r.json())"` works.
- For several statements, wrap them: `evaluate="(() => { ...; return value; })()"`.
- The script runs after `wait_until` and `wait_for` were reached, and before the HTML is
  read. Changes it makes to the page are in `response.text`.
- A script that throws, or does not compile, raises `JavaScriptError` with the browser's message.

## Screenshots

```python
response = session.get(url, screenshot=True)        # what the viewport shows
response = session.get(url, screenshot="full")      # the whole page, top to bottom
response = session.get(url, screenshot="#chart")    # one element, wherever it is
Path("page.png").write_bytes(response.screenshot)   # PNG bytes

session.get(url, screenshot={"area": "full", "format": "jpeg", "quality": 70, "scale": 2})
```

A string other than `True`, `"viewport"` and `"full"` is a CSS selector: the picture is of
the first element it finds, scrolled to or not; none raises `LeanpageError`. The dict form
takes `area` (one of those), `format` (`"png"`, `"jpeg"` or `"webp"`), `quality` (0 to 100,
for JPEG and WebP: several times smaller and quicker to make than PNG, which suits language
models that look at pages) and `scale` (device pixels per CSS pixel, up to 4, for sharp
pictures). A page from `open()` has the same: `page.screenshot(path, selector="#chart",
format="webp", quality=60, scale=2, full_page=False)`.

Set the page size with `viewport`, on the session or on the request:

```python
session.get(url, screenshot=True, viewport=(1280, 800))
```

## PDF

```python
response = session.get(url, pdf=True)
Path("page.pdf").write_bytes(response.pdf)

session.get(url, pdf={"format": "A4", "landscape": True, "margin": "1cm",
                      "footer": '<span class="pageNumber"></span>', "pages": "1-3"})
page.pdf("page.pdf", format="Letter")      # a page from open()
```

The dict form takes `format` (`"A4"`, `"Letter"`, `"Legal"`, `"A3"`...), or `width` and
`height`; `landscape`; `margin`, one length or `{"top", "right", "bottom", "left"}`; `scale`
(0.1 to 2); `background` (default `True`); `pages`; and `header` and `footer`, HTML templates
in which Chrome fills the elements of class `date`, `title`, `url`, `pageNumber` and
`totalPages`. Lengths are inches as numbers, or texts with a unit: `"2cm"`, `"10mm"`, `"1in"`,
`"96px"`, `"72pt"`. Without a format the page's own `@page` size is used.

The PDF uses the page's own print styles and includes backgrounds. It needs headless mode,
which is the default.

## Pictures load everything

Sessions block images, media and fonts by default, because a page's HTML rarely needs them.
A request with `screenshot` or `pdf` loads them anyway, and hides scrollbars so that they
neither narrow the layout nor show in the picture. To decide yourself, pass `block_resources`
on that request:

```python
session.get(url, screenshot=True, block_resources=("Media",))
```

You still get `status_code`, `headers` and `text` with every picture.

Pictures need a rendered page: in raw and status mode these options raise `ValueError`. In
fast mode, the default, a request with `screenshot` or `pdf` waits for the `load` event like
full mode does, so that the images it now downloads are in the picture.

## CSS selectors on the result

With `pip install "leanpage[parse]"` a response can be queried directly:

```python
response = session.get("https://example.com")
response.css_first("h1").text()
[a.attributes["href"] for a in response.css("a[href]")]
```

`css` returns [selectolax](https://github.com/rushter/selectolax) nodes; `css_first` returns
one node or `None`. Without the extra, the methods raise an `ImportError` that says what to install.
Selecting in the browser with `evaluate` needs no extra and sees the live page, including
values scripts have set.

## From the command line

```bash
leanpage get https://example.com --screenshot page.png --full-page --viewport 1280x800
leanpage get https://example.com --pdf page.pdf
leanpage get https://example.com --eval "document.title"
leanpage get https://example.com --selector "h1"
```
