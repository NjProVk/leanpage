"""Firecrawl's v2 scrape, crawl and map calls on `leanpage serve`, and Firecrawl's SDK on it."""

import asyncio
import base64
import importlib.util
import json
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


async def until_done(client, job: str, patience: float = 60.0, kind: str = "crawl") -> dict:
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline:
        status = (await client.call("GET", f"/v2/{kind}/{job}")).json()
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
        {"timeout": 5.0, "block_consent": True},
        {"timeout": 5.0, "mode": "raw"},  # Raw mode loads no banner anyway.
    ], "the bytes fetched again, without rendering"


PICTURES = """<html><head><meta property="og:image" content="/og.png">
<meta name="twitter:image" content="https://cdn.example.com/card.jpg"></head><body>
<nav><a href="/">Home</a></nav><main><h1>Fruit</h1>
<img src="/a.png" srcset="/a-2x.png 2x, /a-3x.png 3x"><img data-src="/lazy.png" src="data:,">
<picture><source srcset="/b.webp"><img src="/b.png"></picture><img src="/a.png#again">
<template><img src="/hidden.png"></template><p class="note">Keep this.</p>
<div class="ad">Buy now.</div></main></body></html>"""


def test_scrape_options_become_leanpage_options():
    wanted = firecrawl.Scrape(
        {"mobile": True, "location": {"country": "de"}, "includeTags": ["main"], "maxAge": 9e12}
    )
    assert wanted.session_options == {
        "mobile": True,
        "timezone": "Europe/Berlin",
        "locale": "de-DE",
    }
    assert wanted.include == ["main"] and wanted.exclude is None
    assert wanted.max_age == firecrawl.MAX_AGE, "a week at most, as Firecrawl"
    japan = firecrawl.Scrape({"location": {"country": "JP", "languages": ["en-US", "ja-JP"]}})
    assert japan.session_options == {"timezone": "Asia/Tokyo", "locale": "en-US"}
    assert firecrawl.Scrape({"location": {"country": "ZZ"}}).session_options == {}
    for wrong in (
        {"location": {"country": "Germany"}},
        {"location": "DE"},
        {"includeTags": ["div > p"]},
        {"excludeTags": "nav"},
        {"mobile": "yes"},
        {"maxAge": -1},
        {"actions": [{"type": "wait"}]},
        {"actions": [{"type": "wait", "milliseconds": 10, "selector": "p"}]},
        {"actions": [{"type": "fly"}]},
        {"actions": [{"type": "pdf", "format": "B5"}]},
        {"actions": [{"type": "scroll", "direction": "left"}]},
        {"actions": [{"type": "click", "selector": "a"}], "leanpage": {"mode": "raw"}},
        {"actions": [{"type": "write", "text": "x"}] * 51},
    ):
        with pytest.raises(firecrawl.Failure) as refused:
            firecrawl.Scrape(wrong)
        assert refused.value.status == 400, wrong
    with pytest.raises(firecrawl.Failure, match="crawls"):
        firecrawl.Scrape({"actions": [{"type": "scrape"}]}, actions=False)

    body = {
        "url": "https://example.com/fruit/",
        "formats": ["markdown", "images"],
        "excludeTags": [".ad", "img"],
    }
    page = asyncio.run(firecrawl.scrape(FakeSession(PICTURES), body))["data"]
    assert page["markdown"] == "# Fruit\n\nKeep this."
    assert page["images"] == [
        "https://example.com/og.png",
        "https://cdn.example.com/card.jpg",
        "https://example.com/a.png",
        "https://example.com/a-2x.png",
        "https://example.com/a-3x.png",
        "https://example.com/lazy.png",
        "https://example.com/b.webp",
        "https://example.com/b.png",
    ], "absolute, each once, without data: addresses and templates"
    only = asyncio.run(
        firecrawl.scrape(FakeSession(PICTURES), {"url": body["url"], "includeTags": [".note"]})
    )
    assert only["data"]["markdown"] == "Keep this."


def test_max_age_serves_scrapes_from_a_bounded_cache(monkeypatch):
    cache, session = firecrawl.Cache(), FakeSession()
    url = "https://example.com/fruit"

    def scraped(**body):
        return asyncio.run(firecrawl.scrape(session, {"url": url, **body}, cache=cache))["data"]

    first = scraped(maxAge=60_000)
    assert first["metadata"]["cacheState"] == "miss" and len(session.asked) == 1
    again = scraped(maxAge=60_000)
    assert again["metadata"]["cacheState"] == "hit" and again["metadata"]["cachedAt"]
    assert again["markdown"] == first["markdown"] and len(session.asked) == 1
    assert "cacheState" not in scraped()["metadata"] and len(session.asked) == 2, "no maxAge"
    scraped(maxAge=60_000, formats=["links"])
    assert len(session.asked) == 3, "other formats are another entry"
    later = time.time() + 120
    monkeypatch.setattr(firecrawl.time, "time", lambda: later)
    assert scraped(maxAge=60_000)["metadata"]["cacheState"] == "miss", "older than maxAge"
    assert scraped(maxAge=600_000)["metadata"]["cacheState"] == "hit"

    small = firecrawl.Cache(entries=2, size=10_000)
    for name in "abc":
        small.put(name, {"markdown": name * 100, "metadata": {}})
    assert len(small) == 2 and small.get("a", 60) is None and small.get("c", 60)
    small.put("big", {"markdown": "x" * 5000, "metadata": {}})
    assert small.get("big", 60) is None, "a page of more than a quarter is not kept"
    sized = firecrawl.Cache(entries=100, size=10_000)
    for name in "defgh":
        sized.put(name, {"markdown": name * 2000, "metadata": {}})
    assert len(sized) == 4 and sized._bytes <= 10_000 and sized.get("d", 60) is None


def test_job_pages_wait_in_a_file_and_come_a_page_at_a_time(monkeypatch):
    jobs = firecrawl.Jobs()
    job = firecrawl._Job("crawl", "https://example.com/")
    jobs._jobs[job.id] = job
    for number in range(5):
        job.add({"markdown": f"page {number} " + "x" * 100, "metadata": {"n": number}})
    assert job.completed == 5 and not hasattr(job, "pages"), "not held in memory"
    monkeypatch.setattr(firecrawl, "PAGE_BYTES", 300)  # About two pages in an answer.
    base = "http://127.0.0.1:8000"

    def status(query: str = "") -> dict:
        return json.loads(asyncio.run(jobs.status("crawl", job.id, base, query)))

    first = status()
    assert [page["metadata"]["n"] for page in first["data"]] == [0, 1]
    assert first["next"] == f"{base}/v2/crawl/{job.id}?skip=2", "while it runs, always a next"
    job.status = "completed"
    seen, address = [], f"{base}/v2/crawl/{job.id}?limit=1"
    while address:
        answer = status(address.partition("?")[2])
        seen += [page["metadata"]["n"] for page in answer["data"]]
        address = answer["next"]
    assert seen == [0, 1, 2, 3, 4] and answer["completed"] == answer["total"] == 5
    assert status("skip=5") == status("skip=5") and status("skip=5")["next"] is None
    with pytest.raises(firecrawl.Failure):
        status("skip=-1")
    with pytest.raises(firecrawl.Failure) as other:
        jobs.errors("batch/scrape", job.id)
    assert other.value.status == 404, "a crawl is not a batch scrape"
    job.finished = time.time() - firecrawl.KEEP - 1
    with pytest.raises(firecrawl.Failure):
        jobs.errors("crawl", job.id)
    assert job._file is None and job.read(0, None) == [], "the file went with the job"
    job.add({"late": True})
    assert job.completed == 5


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


def test_actions_work_the_page_before_it_is_read():
    async def scenario(origin):
        async with serving() as client:
            script = (
                "[navigator.userAgent.includes('Android'),"
                " Intl.DateTimeFormat().resolvedOptions().timeZone, navigator.language]"
            )
            body = {
                "url": origin.url("/locators"),
                "formats": ["markdown", "screenshot"],
                "mobile": True,
                "location": {"country": "DE"},
                "actions": [
                    {"type": "click", "selector": "#email"},
                    {"type": "write", "text": "me@example.org"},
                    {"type": "press", "key": "Tab"},
                    {"type": "click", "selector": "#save"},
                    {"type": "wait", "selector": "#later a"},
                    {"type": "wait", "milliseconds": 50},
                    {"type": "scroll", "direction": "down"},
                    {
                        "type": "executeJavascript",
                        "script": "document.querySelector('#email').value",
                    },
                    {"type": "executeJavascript", "script": script},
                    {"type": "executeJavascript", "script": "null"},
                    {"type": "scrape"},
                    {"type": "screenshot", "fullPage": True},
                    {"type": "pdf", "format": "A4", "landscape": True},
                ],
            }
            reply = await client.call("POST", "/v2/scrape", body)
            assert reply.status == 200, reply.body
            page = reply.json()["data"]
            done = page["actions"]
            assert done["javascriptReturns"] == [
                {"type": "string", "value": "me@example.org"},
                {"type": "object", "value": [True, "Europe/Berlin", "de-DE"]},
                {"type": "object", "value": None},
            ], "mobile and location reach the page"
            assert done["scrapes"][0]["url"] == origin.url("/locators")
            assert '<div id="out">saved</div>' in done["scrapes"][0]["html"]
            assert done["screenshots"][0].startswith("data:image/png;base64,")
            assert base64.b64decode(done["pdfs"][0].split(",", 1)[1])[:5] == b"%PDF-"
            assert "saved" in page["markdown"] and "Arrived later" in page["markdown"]
            assert page["screenshot"].startswith("data:image/png;base64,")
            assert page["metadata"]["statusCode"] == 200

            for action in (
                {"type": "click", "selector": "#nothing"},
                {"type": "executeJavascript", "script": "no.such.thing"},
                {"type": "press", "key": "NoSuchKey"},
            ):
                failed = await client.call(
                    "POST",
                    "/v2/scrape",
                    {"url": origin.url("/locators"), "actions": [action], "timeout": 2000},
                )
                assert failed.status == 400 and failed.json()["code"] == "ACTION_FAILED", action

    run(scenario)


def test_batch_scrape_is_a_job_to_poll():
    async def scenario(origin):
        async with serving() as client:
            urls = [
                origin.url("/article"),
                origin.url("/static-list"),
                origin.url("/status/404"),
                "ftp://example.com/x",
            ]
            refused = await client.call("POST", "/v2/batch/scrape", {"urls": urls})
            assert refused.status == 400 and "ftp://" in refused.json()["error"]
            started = await client.call(
                "POST",
                "/v2/batch/scrape",
                {"urls": urls, "ignoreInvalidURLs": True, "maxConcurrency": 2},
            )
            job = started.json()
            assert job["success"] and job["invalidURLs"] == ["ftp://example.com/x"]
            assert job["url"].endswith(f"/v2/batch/scrape/{job['id']}")
            status = await until_done(client, job["id"], kind="batch/scrape")
            assert status["status"] == "completed" and status["next"] is None
            assert status["completed"] == status["total"] == 3
            pages = {page["metadata"]["sourceURL"]: page for page in status["data"]}
            assert pages[origin.url("/article")]["markdown"].startswith("# Pears & apples")
            assert pages[origin.url("/status/404")]["metadata"]["statusCode"] == 404
            first = (await client.call("GET", f"/v2/batch/scrape/{job['id']}?limit=2")).json()
            assert len(first["data"]) == 2 and first["next"].endswith("?skip=2&limit=2")
            rest = (await client.call("GET", first["next"].split(str(client.port), 1)[1])).json()
            assert len(rest["data"]) == 1 and rest["next"] is None
            assert first["data"] + rest["data"] == status["data"]
            errors = (await client.call("GET", f"/v2/batch/scrape/{job['id']}/errors")).json()
            assert errors == {"errors": [], "robotsBlocked": []}
            assert (await client.call("GET", f"/v2/crawl/{job['id']}")).status == 404

            failing = await client.call(
                "POST", "/v2/batch/scrape", {"urls": [origin.url("/hang")], "timeout": 1000}
            )
            done = await until_done(client, failing.json()["id"], kind="batch/scrape")
            assert done["completed"] == 0 and done["total"] == 1 and done["data"] == []
            path = f"/v2/batch/scrape/{failing.json()['id']}/errors"
            (error,) = (await client.call("GET", path)).json()["errors"]
            assert error["url"] == origin.url("/hang") and "RequestTimeout" in error["error"]
            slow = await client.call(
                "POST", "/v2/batch/scrape", {"urls": [origin.url("/hang")], "timeout": 30000}
            )
            cancelled = await client.call("DELETE", f"/v2/batch/scrape/{slow.json()['id']}")
            assert cancelled.json() == {"success": True, "status": "cancelled"}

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
            paged, address = [], f"/v2/crawl/{job['id']}?limit=2"
            while address:
                answer = (await client.call("GET", address)).json()
                assert len(answer["data"]) <= 2
                paged += answer["data"]
                address = answer["next"] and answer["next"].split(str(client.port), 1)[1]
            assert paged == status["data"], "Firecrawl's pages, by next"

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

            pair = [origin.url("/article"), origin.url("/static-list")]
            batched = await asyncio.to_thread(
                app.batch_scrape, pair, formats=["markdown"], poll_interval=1
            )
            assert batched.status == "completed"
            assert {doc.metadata.source_url for doc in batched.data} == set(pair)

            mapped = await asyncio.to_thread(app.map, origin.url("/site/"), limit=3)
            assert len(mapped.links) == 3 and mapped.links[0].url == origin.url("/site/")

            with pytest.raises(Exception, match="format"):
                await asyncio.to_thread(app.scrape, origin.url("/"), formats=["summary"])

    run(scenario)


def test_block_ads_and_screenshot_quality_reach_the_page_load():
    session = FakeSession()
    body = {"url": "https://example.com/fruit", "formats": [{"type": "screenshot", "quality": 60}]}
    asyncio.run(firecrawl.scrape(session, body))
    asked = session.asked[0][1]
    assert asked["block_consent"] is True, "blockAds is on by default, as in Firecrawl"
    assert asked["screenshot"] == {"area": "viewport", "format": "jpeg", "quality": 60}
    session = FakeSession()
    asyncio.run(firecrawl.scrape(session, {"url": "https://example.com/", "blockAds": False}))
    assert "block_consent" not in session.asked[0][1]
    with pytest.raises(firecrawl.Failure):
        firecrawl.Scrape({"formats": [{"type": "screenshot", "quality": "high"}]})
