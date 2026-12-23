"""The Scrapy download handler: called directly, and in a real crawl in a child process."""

import json

import pytest

pytest.importorskip("scrapy")

from scrapy import Request  # noqa: E402
from scrapy.http import HtmlResponse, TextResponse  # noqa: E402
from scrapy.utils.test import get_crawler  # noqa: E402

from helpers import Served, closed_port, python, run  # noqa: E402
from leanpage.integrations.scrapy import LeanpageDownloadHandler  # noqa: E402
from leanpage.session import _has_curl  # noqa: E402

HANDLER = "leanpage.integrations.scrapy.LeanpageDownloadHandler"


def handler_for(**settings) -> LeanpageDownloadHandler:
    return LeanpageDownloadHandler.from_crawler(get_crawler(settings_dict=settings))


def test_requests_come_back_as_scrapy_responses():
    async def scenario(origin):
        handler = handler_for()
        try:
            request = Request(origin.url("/"), meta={"leanpage": {"wait_for": "#js"}})
            response = await handler.download_request(request)
            assert isinstance(response, HtmlResponse) and response.status == 200
            assert response.url == origin.url("/") and response.request is request
            assert response.css("#js::text").get().startswith("rendered false")
            assert response.headers["X-Origin"] == b"yes" and "leanpage" in response.flags
            assert response.meta["leanpage_response"].mode == "fast"
            sent = origin.last["/"]
            assert "Chrome/" in sent["user-agent"], "Chrome's headers, not Scrapy's defaults"
            assert sent.get("accept-language") != "en"

            raw = await handler.download_request(
                Request(origin.url("/latin1"), meta={"leanpage": {"mode": "raw"}})
            )
            assert isinstance(raw, HtmlResponse)
            assert raw.encoding == "cp1252", "as browsers read Latin-1"
            assert raw.body.endswith("über</body></html>".encode("iso-8859-1"))
            assert raw.css("body::text").get() == "café über"

            echo = await handler.download_request(
                Request(
                    origin.url("/headers"),
                    method="POST",
                    body=b"a=1",
                    headers={"X-Mine": "yes", "Cookie": "flavour=plain"},
                    meta={"leanpage": {"mode": "raw"}},
                )
            )
            assert isinstance(echo, TextResponse)
            seen = json.loads(echo.text)
            assert seen["method"] == "POST" and seen["body"] == "a=1"
            assert seen["headers"]["x-mine"] == "yes"
            assert "flavour=plain" in seen["headers"]["cookie"]

            moved = await handler.download_request(Request(origin.url("/redirect")))
            assert moved.status == 200 and moved.url == origin.url("/")
            kept = await handler.download_request(
                Request(origin.url("/redirect"), meta={"dont_redirect": True})
            )
            assert kept.status == 302 and kept.headers["Location"] == b"/"
        finally:
            await handler.close()

    run(scenario)


def test_failures_are_scrapys_download_errors():
    async def scenario(origin):
        handler = handler_for(LEANPAGE_SESSION_OPTIONS={"timeout": 1})
        try:
            with pytest.raises(Exception) as refused:
                await handler.download_request(Request(f"http://127.0.0.1:{closed_port()}/"))
            assert type(refused.value).__module__.split(".")[0] in {"scrapy", "twisted"}
            with pytest.raises(Exception) as slow:
                await handler.download_request(Request(origin.url("/hang")))
            assert "Timeout" in type(slow.value).__name__
        finally:
            await handler.close()

    run(scenario)


SPIDER = """
import json, sys
import scrapy
from scrapy.crawler import CrawlerProcess

class Site(scrapy.Spider):
    name = "site"
    start_urls = [{start!r}]

    def parse(self, response):
        yield {{"url": response.url, "title": response.css("title::text").get(),
               "mode": response.meta["leanpage_response"].mode}}
        yield from response.follow_all(css='a[href="/site/a"]')

found = []
process = CrawlerProcess({{
    "DOWNLOAD_HANDLERS": {{"http": {handler!r}, "https": {handler!r}}},
    "LEANPAGE_SESSION_OPTIONS": {{"mode": "auto"}},
    "LOG_LEVEL": "ERROR",
    "TELNETCONSOLE_ENABLED": False,
}})
crawler = process.create_crawler(Site)

def keep(item):
    found.append(dict(item))

crawler.signals.connect(keep, signal=scrapy.signals.item_scraped)
process.crawl(crawler)
process.start()
print(json.dumps(sorted(found, key=lambda item: item["url"])))
"""


@pytest.mark.child
def test_a_crawl_runs_through_leanpage():
    with Served() as origin:
        child = python(SPIDER.format(start=origin.url("/site/"), handler=HANDLER))
        output, _ = child.communicate(timeout=120)
    assert child.returncode == 0
    plain = "http" if _has_curl() else "raw"  # How auto mode reads a page it need not render.
    assert json.loads(output) == [
        {"url": origin.url("/site/"), "title": "/site/", "mode": plain},
        {"url": origin.url("/site/a"), "title": "/site/a", "mode": plain},
    ]
