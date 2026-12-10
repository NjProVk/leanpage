"""The text of PDF documents, for `markdown()` on a response that is a PDF.

Needs pypdfium2, imported only when a PDF is read: pip install "leanpage[pdf]".
"""

import re
import threading

MAX_PAGES = 500  # Pages read of one document; the rest is left out.
MAX_BYTES = 50 * 1024 * 1024  # Larger documents are refused before they are opened.
_PARAGRAPHS = re.compile(r"\n[ \t\f\v]*\n\s*")
# PDFium is not safe to use from two threads at once, and pages are converted in threads.
_LOCK = threading.Lock()


def pdf_pages(data: bytes, max_pages: int = MAX_PAGES, max_bytes: int = MAX_BYTES) -> list[str]:
    """The text of each page, at most `max_pages` of them. A document larger than
    `max_bytes`, or one PDFium cannot read, raises ValueError; without pypdfium2,
    ImportError says what to install."""
    if not data:
        return []
    if len(data) > max_bytes:
        raise ValueError(f"The PDF has {len(data)} bytes, more than pdf_bytes={max_bytes} allows")
    try:
        import pypdfium2
    except ImportError as exc:
        raise ImportError('Text of PDFs needs pypdfium2: pip install "leanpage[pdf]"') from exc
    texts = []
    with _LOCK:
        try:
            document = pypdfium2.PdfDocument(data)
        except pypdfium2.PdfiumError as error:
            raise ValueError(f"Not a PDF that can be read: {error}") from None
        try:
            for index in range(min(len(document), max(0, max_pages))):
                page = document[index]
                try:
                    text = page.get_textpage()
                    try:
                        texts.append(text.get_text_bounded())
                    finally:
                        text.close()
                finally:
                    page.close()
        finally:
            document.close()
    return [text.replace("\r\n", "\n").replace("\r", "\n") for text in texts]


def pdf_blocks(data: bytes, max_pages: int = MAX_PAGES, max_bytes: int = MAX_BYTES) -> list:
    """The pages as Markdown blocks: paragraphs, and a rule between pages. Pages without
    text (scans) are left out."""
    blocks: list = []
    for text in pdf_pages(data, max_pages, max_bytes):
        paragraphs = [part.strip() for part in _PARAGRAPHS.split(text.strip())]
        paragraphs = [part for part in paragraphs if part]
        if not paragraphs:
            continue
        if blocks:
            blocks.append(("hr", "---"))
        blocks += [("p", part) for part in paragraphs]
    return blocks


def pdf_markdown(
    data: bytes,
    *,
    pdf_pages: int = MAX_PAGES,
    pdf_bytes: int = MAX_BYTES,
    max_chars: int | None = None,
    chunks: int | None = None,
    query: str | None = None,
    **ignored,
) -> "str | list[str]":
    """A PDF's text page by page, `---` between pages, with `markdown()`'s options for
    language models. Options about HTML (`main`, `include`, `references`) change nothing."""
    from .extract import _check_sizes, _finished

    _check_sizes(max_chars, chunks)
    return _finished(pdf_blocks(data, pdf_pages, pdf_bytes), None, max_chars, chunks, query)
