"""A LangChain document loader that reads pages through leanpage.

    pip install "leanpage[langchain]"

    from leanpage.integrations.langchain import LeanpageLoader

    loader = LeanpageLoader(["https://example.com/a", "https://example.com/b"])
    documents = loader.load()                       # or lazy_load(), alazy_load(), aload()
    documents[0].page_content                       # the page as Markdown
    documents[0].metadata                           # source, url, status_code, title, ...

One session loads every page of a call, `concurrency` at a time. Options: see `Pages`
in leanpage.integrations._documents and docs/integrations.md.
"""

from collections.abc import AsyncIterator, Iterator

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document

from ._documents import Pages

__all__ = ["LeanpageLoader"]


class LeanpageLoader(BaseLoader):
    """Load web pages as LangChain documents: Markdown (default), visible text or HTML.

    LeanpageLoader(urls, content="markdown", main_content=True, raise_for_status=False,
                   continue_on_failure=False, concurrency=None, session_options=None,
                   **request_options)
    """

    def __init__(self, urls, **options):
        self.pages = Pages(urls, **options)

    def lazy_load(self) -> Iterator[Document]:
        for content, metadata in self.pages:
            yield Document(page_content=content, metadata=metadata)

    async def alazy_load(self) -> AsyncIterator[Document]:
        async for content, metadata in self.pages:
            yield Document(page_content=content, metadata=metadata)
