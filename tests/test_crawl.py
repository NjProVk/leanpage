"""session.crawl(): a site's links followed once each, within limits, robots.txt on request."""

import pytest

from helpers import Served, run
from leanpage import AsyncSession, Session

SITE = {
    "/site/",
    "/site/a",
    "/site/b",
    "/site/a/deep",
    "/site/private/secret",
    "/site/quiet",
    "/site/hidden",
}


def paths(items) -> list[str]:
    return ["/" + url.split("/", 3)[3] for url, _ in items]


async def crawled(origin, **options) -> list:
    async with AsyncSession() as session:
        return [item async for item in session.crawl(origin.url("/site/"), mode="raw", **options)]


def test_a_crawl_follows_the_sites_links_once():
    async def scenario(origin):
        items = await crawled(origin)
        assert sorted(paths(items)) == sorted(SITE)  # Not the PNG, mailto or the other host.
        assert all(response.status_code == 200 for _, response in items)
        assert "/robots.txt" not in origin.paths()  # Not read unless asked for.
        assert sorted(origin.paths()) == sorted(SITE)

    run(scenario)


def test_robots_txt_is_kept_only_when_asked_for():
    async def scenario(origin):
        items = await crawled(origin, robots=True)
        assert sorted(paths(items)) == sorted(SITE - {"/site/private/secret", "/site/hidden"})
        assert origin.paths().count("/robots.txt") == 1

    run(scenario)


def test_a_crawl_stays_within_its_limits():
    async def scenario(origin):
        assert len(await crawled(origin, max_pages=2)) == 2
        shallow = await crawled(origin, max_depth=1)
        assert sorted(paths(shallow)) == ["/site/", "/site/a", "/site/b"]
        fenced = await crawled(origin, deny="*/private/*", allow=["*/site/", "*/site/a*"])
        assert sorted(paths(fenced)) == ["/site/", "/site/a", "/site/a/deep"]
        wide = await crawled(origin, scope="all", max_depth=1)
        assert any("localhost" in url for url, _ in wide)
        with pytest.raises(ValueError, match="scope must be one of"):
            await crawled(origin, scope="planet")

    run(scenario)


def test_a_blocking_session_crawls_too():
    with Served() as origin:
        with Session() as session:
            items = list(session.crawl(origin.url("/site/"), mode="raw", max_pages=3))
    assert len(items) == 3 and paths(items)[0] == "/site/"


def test_site_urls_come_from_the_sitemaps_and_the_start_page():
    async def scenario(origin):
        async with AsyncSession() as session:
            found = await session.site_urls(origin.url("/site/"))
            assert ["/" + url.split("/", 3)[3] for url in found] == [
                "/site/",
                "/site/orphan?x=1&y=2",  # Entities decoded, spaces trimmed.
                "/site/a",  # Not the image the entry names.
                "/site/b",  # From CDATA.
                "/site/also-orphan",  # From a gzip file.
                "/site/report.pdf",  # Listed, though a crawl would not load it.
                "/site/logo.png",  # The start page's links that the sitemaps lack.
            ]
            assert origin.paths().count("/maps/index.xml") == 1, "an index naming itself"
            assert "/maps/gone.xml" in origin.paths(), "a missing sitemap is skipped"

            assert len(await session.site_urls(origin.url("/site/"), limit=3)) == 3
            only = await session.site_urls(origin.url("/site/"), links=False, scope="all")
            assert any("localhost" in url for url in only) and len(only) == 7

            origin.sitemap_in_robots = False  # Then /sitemap.xml is where it is looked for.
            assert await session.site_urls(origin.url("/"), links=False) == [
                origin.url("/site/quiet")
            ]

    run(scenario)


def test_a_crawl_can_start_from_the_sitemaps():
    async def scenario(origin):
        items = await crawled(origin, sitemaps=True)
        assert sorted(paths(items)) == sorted(SITE | {"/site/orphan?x=1&y=2", "/site/also-orphan"})
        seeded = await crawled(origin, sitemaps=True, max_depth=0)
        assert sorted(paths(seeded)) == sorted(
            ["/site/", "/site/orphan?x=1&y=2", "/site/a", "/site/b", "/site/also-orphan"]
        )

    run(scenario)


def test_a_crawl_with_a_checkpoint_continues_where_it_stopped(tmp_path):
    checkpoint = tmp_path / "crawl.jsonl"

    async def scenario(origin):
        async with AsyncSession() as session:
            start = origin.url("/site/")
            first = []
            pages = session.crawl(start, mode="raw", concurrency=1, checkpoint=checkpoint)
            async for item in pages:
                first.append(item)
                if len(first) == 3:
                    break  # As if the program had been stopped here.
            await pages.aclose()
            with checkpoint.open("a", encoding="utf-8") as file:
                file.write('{"queued": "http://half')  # A line cut short by a kill.

            rest = [
                item
                async for item in session.crawl(
                    start, mode="raw", concurrency=1, checkpoint=checkpoint
                )
            ]
            # The third page was handed out but not finished with: it comes again.
            assert sorted(paths(first[:2]) + paths(rest)) == sorted(SITE)
            assert paths(first)[2] == paths(rest)[0]
            loads = origin.paths()
            assert all(loads.count(path) == 1 for path in paths(first[:2]))

            again = session.crawl(start, mode="raw", checkpoint=checkpoint)
            assert [item async for item in again] == [], "a finished crawl has nothing left"
            with pytest.raises(ValueError, match="checkpoint"):
                async for _ in session.crawl(origin.url("/"), checkpoint=checkpoint):
                    pass

    run(scenario)


def test_blocking_site_urls():
    with Served() as origin:
        with Session() as session:
            found = session.site_urls(origin.url("/site/"), links=False)
    assert len(found) == 6


def test_registrable_domains_and_dropped_parameters():
    from leanpage.crawl import _domain, dropper, normal

    assert _domain("news.bbc.co.uk") == "bbc.co.uk"
    assert _domain("www.gov.uk") == "www.gov.uk", "gov.uk is a suffix, as co.uk is"
    assert _domain("tax.service.gov.uk") == "service.gov.uk"
    assert _domain("me.github.io") != _domain("you.github.io"), "a site per name there"
    assert _domain("127.0.0.1") == "127.0.0.1"
    assert normal("https://a.test/p?id=1&utm_source=x&gclid=2", dropper(True)) == (
        "https://a.test/p?id=1"
    )
    assert normal("https://a.test/p?id=1&b=%20", dropper("*")) == "https://a.test/p"


def test_a_crawl_follows_chosen_links_with_options_per_address():
    async def scenario(origin):
        chosen = await crawled(origin, follow='a[href^="/site/a"]')
        assert sorted(paths(chosen)) == ["/site/", "/site/a", "/site/a/deep"]
        ruled = await crawled(origin, rules={"*/site/a": {"mode": "status"}})
        modes = {
            path: response.mode for path, (_, response) in zip(paths(ruled), ruled, strict=True)
        }
        assert modes["/site/a"] == "status" and modes["/site/b"] == "raw"
        assert "/site/a/deep" not in modes, "a status read has no links to follow"
        tidy = await crawled(origin, sitemaps=True, max_depth=0, ignore_params=["x"])
        assert "/site/orphan?y=2" in paths(tidy)
        filed = await crawled(origin, sitemaps=True, max_depth=0, files=["pdf"])
        assert "/site/report.pdf" in paths(filed)
        with pytest.raises(ValueError, match="simple selectors"):
            await crawled(origin, follow="a > b")
        with pytest.raises(TypeError, match="Unknown request option"):
            await crawled(origin, rules={"*": {"colour": "red"}})

    run(scenario)


def test_sitemaps_since_a_date():
    import datetime

    async def scenario(origin):
        async with AsyncSession() as session:
            recent = await session.site_urls(origin.url("/site/"), since="2026-06-01")
            assert "/site/" not in ["/" + url.split("/", 3)[3] for url in recent]
            assert "/site/b" in ["/" + url.split("/", 3)[3] for url in recent], "no lastmod: kept"
            older = await session.site_urls(origin.url("/site/"), since=datetime.date(2025, 1, 1))
            assert origin.url("/site/") in older
            with pytest.raises(ValueError, match="since takes"):
                await session.site_urls(origin.url("/site/"), since="last week")
            many = await session.map(
                [origin.url("/site/a"), (origin.url("/site/b"), {"mode": "status"})], mode="raw"
            )
            assert [response.mode for response in many] == ["raw", "status"]

    run(scenario)


def test_a_missing_sitemap_is_not_worth_a_log_line(caplog):
    import asyncio
    import logging

    from leanpage import sitemaps
    from leanpage.response import Response

    class Answering:
        def __init__(self, status):
            self.status = status

        async def get(self, url, **options):
            return Response(url, self.status, {}, "", 0.0, mode="raw", body=b"")

    caplog.set_level(logging.DEBUG, logger="leanpage")
    for status in (404, 503):
        asyncio.run(sitemaps._get(Answering(status), "https://example.test/sitemap.xml", {}))
    levels = {record.getMessage()[-3:]: record.levelno for record in caplog.records}
    assert levels == {"404": logging.DEBUG, "503": logging.INFO}
