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
