"""A LlamaIndex reader that reads pages through leanpage.

    pip install "leanpage[llamaindex]"

    from leanpage.integrations.llamaindex import LeanpageLoader

    documents = LeanpageLoader().load_data(["https://example.com/a", "https://example.com/b"])
    documents[0].text                               # the page as Markdown
    documents[0].metadata                           # source, url, status_code, title, ...

Addresses can also be given to the constructor; `load_data()` then loads those. Each
document's id is the address it was loaded from. One session loads every page of a call,
`concurrency` at a time. Options: see docs/integrations.md.
"""

from collections.abc import Iterable, Iterator

from llama_index.core.readers.base import BaseReader
from llama_index.core.schema import Document

from ._documents import Pages

__all__ = ["LeanpageLoader", "LeanpageReader"]


class LeanpageLoader(BaseReader):
    """Load web pages as LlamaIndex documents: Markdown (default), visible text or HTML.

    LeanpageLoader(urls=(), content="markdown", main_content=True, raise_for_status=False,
                   continue_on_failure=False, concurrency=None, session_options=None,
                   **request_options)
    """

    def __init__(self, urls: str | Iterable[str] = (), **options):
        self._urls = [urls] if isinstance(urls, str) else list(urls)
        self._options = options
        Pages(self._urls, **options)  # Rejects bad options now, not at the first load.

    def _pages(self, urls) -> Pages:
        chosen = self._urls if urls is None else urls
        return Pages(chosen, **self._options)

    @staticmethod
    def _document(content: str, metadata: dict) -> Document:
        return Document(text=content, metadata=metadata, id_=metadata["source"])

    def lazy_load_data(self, urls: str | Iterable[str] | None = None) -> Iterator[Document]:
        for content, metadata in self._pages(urls):
            yield self._document(content, metadata)

    def load_data(self, urls: str | Iterable[str] | None = None) -> list[Document]:
        return list(self.lazy_load_data(urls))

    async def aload_data(self, urls: str | Iterable[str] | None = None) -> list[Document]:
        return [self._document(content, metadata) async for content, metadata in self._pages(urls)]

    async def alazy_load_data(self, urls: str | Iterable[str] | None = None) -> list[Document]:
        """As LlamaIndex's readers have it: awaited, it gives the documents."""
        return await self.aload_data(urls)


LeanpageReader = LeanpageLoader  # LlamaIndex calls its loaders readers.
