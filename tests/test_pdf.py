"""PDF responses as text: markdown() on a PDF, with pypdfium2 (leanpage[pdf])."""

import importlib.util
import sys

import pytest

from leanpage.document import Document
from leanpage.response import Response
from pdfs import pdf_of

needs_pdfium = pytest.mark.skipif(
    importlib.util.find_spec("pypdfium2") is None, reason='needs pypdfium2: "leanpage[pdf]"'
)
URL = "https://example.com/files/report.pdf"
PDF = pdf_of(
    "Pears in winter.\nThey keep well in a cool cellar.",
    "",  # A page without text, as a scan has: left out.
    "Apples in spring.",
)


def as_response(body: bytes, content_type: str = "application/pdf") -> Response:
    return Response(URL, 200, {"content-type": content_type}, "", 0.0, mode="raw", body=body)


@needs_pdfium
def test_a_pdf_reads_as_its_text_page_by_page():
    text = as_response(PDF).markdown()
    assert text == (
        "Pears in winter.\nThey keep well in a cool cellar.\n\n---\n\nApples in spring."
    )
    assert as_response(PDF, "application/octet-stream").markdown() == text, "by its first bytes"
    document = Document(URL, 200, {"content-type": "application/pdf"}, PDF, "", 0.0)
    assert document.markdown() == text
    assert as_response(PDF).markdown(max_chars=20) == "Pears in winter."
    assert as_response(PDF).markdown(chunks=40)[0] == "Pears in winter."
    assert "Apples" in as_response(PDF).markdown(query="apples")
    assert as_response(PDF).markdown(query="bananas") == ""
    assert as_response(b"").markdown() == ""
    rendered = Response(URL, 200, {"content-type": "application/pdf"}, "\n  ", 0.0, mode="fast")
    assert rendered.markdown() == "" and rendered.markdown(chunks=100) == [], (
        "a browser mode keeps no PDF bytes: nothing to read, and no error"
    )


@needs_pdfium
def test_pdf_limits_keep_a_hostile_file_small():
    first = as_response(PDF).markdown(pdf_pages=1)
    assert first == "Pears in winter.\nThey keep well in a cool cellar."
    with pytest.raises(ValueError, match="pdf_bytes"):
        as_response(PDF).markdown(pdf_bytes=100)
    with pytest.raises(ValueError, match="PDF"):
        as_response(b"%PDF-1.4 but nothing else").markdown()


def test_without_pypdfium2_the_error_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdfium2", None)
    with pytest.raises(ImportError, match=r'pip install "leanpage\[pdf\]"'):
        as_response(PDF).markdown()
    html = Response(URL, 200, {"content-type": "text/html"}, "<p>Not a PDF.</p>", 0.0)
    assert html.markdown() == "Not a PDF.", "HTML never needs it"
