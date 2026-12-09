"""Document loaders for LangChain and LlamaIndex, each skipped when its package is missing."""

import pytest

from helpers import Served, closed_port, run
from leanpage import HTTPError


def by_source(documents, metadata=lambda document: document.metadata) -> dict:
    return {metadata(document)["source"]: document for document in documents}


def test_langchain_loads_pages_as_markdown_with_metadata():
    pytest.importorskip("langchain_core")
    from leanpage.integrations.langchain import LeanpageLoader

    with Served() as origin:
        article, missing, data = (
            origin.url("/article"),
            origin.url("/nowhere"),
            origin.url("/data.json"),
        )
        documents = by_source(LeanpageLoader([article, missing, data]).load())
        assert set(documents) == {article, missing, data}
        page = documents[article]
        assert page.page_content.startswith("# Pears & apples")
        assert "| Pear | 1.20 |" in page.page_content and "Home" not in page.page_content
        assert page.metadata == {
            "source": article,
            "url": article,
            "status_code": 200,
            "title": "Pears & apples",
            "description": "Everything about fruit.",
            "language": "en",
            "content_type": "text/html",
            "mode": "fast",
        }
        assert documents[missing].metadata["status_code"] == 404
        assert documents[data].page_content == '{"items": ["first", "second", "third"]}'

        with pytest.raises(HTTPError):
            LeanpageLoader(missing, raise_for_status=True).load()
        whole = LeanpageLoader(article, main_content=False).load()[0].page_content
        assert "Home" in whole and "About" in whole


def test_langchain_text_html_and_failures():
    pytest.importorskip("langchain_core")
    from leanpage.integrations.langchain import LeanpageLoader

    async def scenario(origin):
        rendered = origin.url("/")
        loader = LeanpageLoader(rendered, content="text", wait_for="#js")
        (text,) = [doc async for doc in loader.alazy_load()]
        assert "rendered false" in text.page_content and "<" not in text.page_content
        (html,) = await LeanpageLoader(rendered, content="html", wait_for="#js").aload()
        assert 'id="js"' in html.page_content
        down = f"http://127.0.0.1:{closed_port()}/"
        with pytest.raises(Exception, match="ERR_"):
            await LeanpageLoader([down], timeout=5).aload()
        kept = await LeanpageLoader([down, rendered], continue_on_failure=True, timeout=5).aload()
        assert [doc.metadata["source"] for doc in kept] == [rendered]

    run(scenario)
    with pytest.raises(ValueError):
        LeanpageLoader("https://example.com", content="pdf")
    with pytest.raises(ValueError):
        LeanpageLoader("https://example.com", content="text", evaluate="1")


def test_llamaindex_reads_pages_as_documents():
    pytest.importorskip("llama_index.core")
    from leanpage.integrations.llamaindex import LeanpageLoader, LeanpageReader

    assert LeanpageReader is LeanpageLoader
    with Served() as origin:
        article, other = origin.url("/article"), origin.url("/site/a")
        documents = by_source(LeanpageLoader().load_data([article, other]))
        assert set(documents) == {article, other}
        assert documents[article].text.startswith("# Pears & apples")
        assert documents[article].id_ == article
        assert documents[article].metadata["title"] == "Pears & apples"
        assert [doc.id_ for doc in LeanpageLoader(other, content="html").load_data()] == [other]

    async def scenario(origin):
        reader = LeanpageLoader(origin.url("/article"), mode="raw")
        (document,) = await reader.aload_data()
        assert document.metadata["mode"] == "raw" and "Pears" in document.text
        assert [doc.id_ for doc in await reader.alazy_load_data()] == [origin.url("/article")]

    run(scenario)
