"""Firecrawl's v2 scrape, crawl and map calls on `leanpage serve`, and Firecrawl's SDK on it."""

import asyncio
import base64
import importlib.util
import threading
import time

import pytest

from helpers import run
from leanpage import firecrawl
from leanpage.response import Response
from pdfs import pdf_of
from servers import PIXEL
from test_server import serving

ARTICLE = """<html><head><title>Fruit</title></head><body><nav><a href="/">Home</a></nav>
<main><h1>Pears</h1><p>Pears are <a href="/sweet">sweet</a>.</p><img src="/pear.png"></main>
</body></html>"""


class FakeSession:
    """Answers every address with the same page, without a browser."""

    def __init__(self, html: str = ARTICLE, content_type: str = "text/html", body=None):
        self.html, self.content_type, self.body = html, content_type, body
        self.asked: list[tuple[str, dict]] = []

    async def get(self, url, **options):
        self.asked.append((url, options))
        headers = {"content-type": self.content_type}
        return Response(url, 200, headers, self.html, 0.0, mode="raw", body=self.body)


async def until_done(client, job: str, patience: float = 60.0) -> dict:
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline:
        status = (await client.call("GET", f"/v2/crawl/{job}")).json()
        if status["status"] != "scraping":
            return status
        await asyncio.sleep(0.2)
    raise AssertionError("the crawl did not finish")


def test_pages_become_documents_off_the_event_loop(monkeypatch):
    threads = []
    convert = firecrawl.Scrape.document

    def spy(self, response, url):
        threads.append(threading.current_thread())
        return convert(self, response, url)

    monkeypatch.setattr(firecrawl.Scrape, "document", spy)
    body = {"url": "https://example.com/fruit", "formats": ["markdown", "links"]}
    answer = asyncio.run(firecrawl.scrape(FakeSession(), body))
    assert answer["data"]["markdown"].startswith("# Pears")
    assert answer["data"]["links"] == ["https://example.com/", "https://example.com/sweet"]
    assert threads and threading.main_thread() not in threads, "converted on the event loop"


@pytest.mark.skipif(importlib.util.find_spec("pypdfium2") is None, reason="needs pypdfium2")
def test_scrape_reads_a_pdf_as_text():
    class Rendered(FakeSession):
        async def get(self, url, **options):  # As a browser mode answers: no PDF bytes.
            self.asked.append((url, options))
            raw = options.get("mode") == "raw"
            headers = {"content-type": "application/pdf"}
            body = pdf_of("Pears in winter.", "Apples in spring.") if raw else None
            return Response(url, 200, headers, "", 0.0, mode="raw" if raw else "fast", body=body)

    session = Rendered()
    body = {"url": "https://example.com/a.pdf", "timeout": 5000, "formats": ["markdown"]}
    answer = asyncio.run(firecrawl.scrape(session, body))
    assert answer["data"]["markdown"] == "Pears in winter.\n\n---\n\nApples in spring."
    assert answer["data"]["metadata"]["contentType"] == "application/pdf"
    assert [options for _, options in session.asked] == [
        {"timeout": 5.0},
        {"timeout": 5.0, "mode": "raw"},
    ], "the bytes fetched again, without rendering"


def test_scrape_answers_like_firecrawl():
    async def scenario(origin):
        async with serving() as client:
            article = origin.url("/article")
            reply = await client.call(
                "POST",
                "/v2/scrape",
                {
                    "url": article,
                    "formats": ["markdown", "html", "rawHtml", "links", {"type": "screenshot"}],
                    "origin": "python-sdk@4",  # What Firecrawl's SDK adds: ignored.
                },
            )
            assert reply.status == 200, reply.body
            answer = reply.json()
            assert answer["success"] is True
            page = answer["data"]
            assert (
                page["markdown"].startswith("# Pears & apples") and "Home" not in page["markdown"]
            )
            assert "<table>" in page["html"] and "<table>" in page["rawHtml"]
            assert origin.url("/shop?x=1") in page["links"]
            assert "https://example.org/pears" in page["links"]
            prefix = "data:image/png;base64,"
            assert page["screenshot"].startswith(prefix)
            assert base64.b64decode(page["screenshot"][len(prefix) :])[:8] == PIXEL[:8]
            assert page["metadata"] == {
                "title": "Pears & apples",
                "description": "Everything about fruit.",
                "language": "en",
                "robots": "index, follow",
                "ogTitle": "Pears and apples",
                "ogImage": origin.url("/img/fruit.png"),
                "twitter:card": "summary",
                "sourceURL": article,
                "url": article,
                "statusCode": 200,
                "contentType": "text/html",
            }

            plain = (await client.call("POST", "/v2/scrape", {"url": article})).json()["data"]
            assert set(plain) == {"markdown", "metadata"}
            whole = await client.call(
                "POST", "/v2/scrape", {"url": article, "onlyMainContent": False}
            )
            assert "Home" in whole.json()["data"]["markdown"]
            waited = await client.call(
                "POST", "/v2/scrape", {"url": origin.url("/"), "waitFor": 400}
            )
            assert "rendered false" in waited.json()["data"]["markdown"]
            missing = await client.call("POST", "/v2/scrape", {"url": origin.url("/nowhere")})
            assert missing.json()["data"]["metadata"]["statusCode"] == 404

    run(scenario)


def test_scrape_refusals_are_firecrawl_errors():
    async def scenario(origin):
        async with serving() as client:
            for body, status in (
                ({}, 400),
                ({"url": origin.url("/"), "formats": ["json"]}, 400),
                ({"url": origin.url("/"), "formats": "markdown"}, 400),
                ({"url": origin.url("/"), "actions": [{"type": "click"}]}, 400),
                ({"url": origin.url("/"), "timeout": "soon"}, 400),
                ({"url": origin.url("/hang"), "timeout": 1000}, 408),
            ):
                reply = await client.call("POST", "/v2/scrape", body)
                answer = reply.json()
                assert reply.status == status and answer["success"] is False, body
                assert answer["error"] and answer["code"], body

    run(scenario)


def test_map_lists_a_sites_links():
    async def scenario(origin):
        async with serving() as client:
            reply = await client.call("POST", "/v2/map", {"url": origin.url("/site/")})
            assert reply.status == 200, reply.body
            answer = reply.json()
            assert answer["success"] is True
            found = [link["url"] for link in answer["links"]]
            assert found[0] == origin.url("/site/")
            assert answer["links"][0]["title"] == "/site/"
            assert origin.url("/site/a") in found and origin.url("/site/b") in found
            assert origin.url("/site/orphan") in found, "from the sitemap robots.txt names"
            assert not [url for url in found if "localhost" in url or "mailto" in url]
            assert len(found) == len(set(found)), "query strings dropped, each once"

            first = await client.call(
                "POST", "/v2/map", {"url": origin.url("/site/"), "search": "orphan", "limit": 2}
            )
            links = first.json()["links"]
            assert len(links) == 2 and all("orphan" in link["url"] for link in links)
            only = await client.call(
                "POST", "/v2/map", {"url": origin.url("/site/"), "sitemap": "only"}
            )
            listed = [link["url"] for link in only.json()["links"]]
            assert origin.url("/site/orphan") in listed and origin.url("/site/a") in listed
            assert origin.url("/site/logo.png") not in listed, "only what the sitemaps list"

    run(scenario)


def test_crawl_is_a_job_to_poll():
    async def scenario(origin):
        async with serving() as client:
            started = await client.call(
                "POST", "/v2/crawl", {"url": origin.url("/site/"), "limit": 20}
            )
            assert started.status == 200, started.body
            job = started.json()
            assert job["success"] is True and job["url"].endswith(f"/v2/crawl/{job['id']}")
            status = await until_done(client, job["id"])
            assert status["success"] is True and status["status"] == "completed"
            assert status["next"] is None and status["expiresAt"]
            pages = {page["metadata"]["sourceURL"]: page for page in status["data"]}
            assert origin.url("/site/a/deep") in pages and origin.url("/site/quiet") in pages
            assert origin.url("/site/private/secret") not in pages, "robots.txt is kept"
            assert status["completed"] == len(pages) and status["total"] >= len(pages)
            assert set(pages[origin.url("/site/a")]) == {"markdown", "metadata"}
            errors = (await client.call("GET", f"/v2/crawl/{job['id']}/errors")).json()
            assert errors == {"errors": [], "robotsBlocked": []}

            # Without crawlEntireDomain only addresses under the start are followed.
            narrow = await client.call(
                "POST",
                "/v2/crawl",
                {"url": origin.url("/site/a"), "scrapeOptions": {"formats": ["links"]}},
            )
            status = await until_done(client, narrow.json()["id"])
            pages = sorted(page["metadata"]["sourceURL"] for page in status["data"])
            assert pages == [origin.url("/site/a"), origin.url("/site/a/deep")]
            assert origin.url("/site/b") in status["data"][0]["links"] + status["data"][1]["links"]

            unknown = await client.call("GET", "/v2/crawl/no-such-job")
            assert unknown.status == 404 and unknown.json()["success"] is False

            slow = await client.call(
                "POST",
                "/v2/crawl",
                {"url": origin.url("/hang"), "scrapeOptions": {"timeout": 30000}},
            )
            cancelled = await client.call("DELETE", f"/v2/crawl/{slow.json()['id']}")
            assert cancelled.json() == {"success": True, "status": "cancelled"}
            assert (await until_done(client, slow.json()["id"]))["status"] == "cancelled"

    run(scenario)


def test_firecrawls_own_sdk_works_against_leanpage():
    firecrawl = pytest.importorskip("firecrawl")

    async def scenario(origin):
        async with serving(token="secret") as client:
            app = firecrawl.Firecrawl(api_key="secret", api_url=f"http://127.0.0.1:{client.port}")
            page = await asyncio.to_thread(
                app.scrape, origin.url("/article"), formats=["markdown", "links"]
            )
            assert page.markdown.startswith("# Pears & apples")
            assert page.metadata.status_code == 200 and page.metadata.title == "Pears & apples"
            assert page.metadata.source_url == origin.url("/article")
            assert origin.url("/shop?x=1") in page.links

            crawled = await asyncio.to_thread(
                app.crawl, origin.url("/site/a"), limit=5, poll_interval=1
            )
            assert crawled.status == "completed"
            assert {doc.metadata.source_url for doc in crawled.data} == {
                origin.url("/site/a"),
                origin.url("/site/a/deep"),
            }

            mapped = await asyncio.to_thread(app.map, origin.url("/site/"), limit=3)
            assert len(mapped.links) == 3 and mapped.links[0].url == origin.url("/site/")

            with pytest.raises(Exception, match="format"):
                await asyncio.to_thread(app.scrape, origin.url("/"), formats=["summary"])

    run(scenario)
