"""ChangeWatch: which pages changed since the last look, asked for with conditional requests."""

import json

import pytest

from helpers import Served, run
from leanpage import AsyncSession, ChangeWatch, Session


def test_a_watch_tells_new_unchanged_and_changed_with_a_diff(tmp_path):
    state = tmp_path / "watch.json"

    async def scenario(origin):
        async with AsyncSession() as session:
            watch = ChangeWatch(state)
            url = origin.url("/watched/etag")
            first = await watch.acheck(session, url)
            assert first.status == "new" and first.diff == "" and first.response.status_code == 200
            again = await watch.acheck(session, url)
            assert again.status == "unchanged" and again.response.status_code == 304
            assert origin.counts["304"] == 1, "the page was not sent again"

            origin.watched = "first line\nthe second line, edited\nthird line"
            changed = await watch.acheck(session, url)
            assert changed.status == "changed"
            assert "-second line" in changed.diff and "+the second line, edited" in changed.diff
            assert "+third line" in changed.diff and "first line" not in changed.diff.split("\n")
            watch.save()

            # Kept in the file: a new watch knows the page.
            later = ChangeWatch(state)
            assert (await later.acheck(session, url)).status == "unchanged"
            saved = json.loads(state.read_text(encoding="utf-8"))
            assert saved[url]["etag"] and saved[url]["hash"]

            # Last-Modified, and a server that knows neither: the content decides.
            dated = origin.url("/watched/date")
            assert (await watch.acheck(session, dated)).status == "new"
            assert (await watch.acheck(session, dated)).response.status_code == 304
            plain = origin.url("/watched/plain")
            assert (await watch.acheck(session, plain)).status == "new"
            assert (await watch.acheck(session, plain)).status == "unchanged"
            # A rendered page sends no conditions; its content is compared all the same.
            assert (await watch.acheck(session, plain, mode="fast")).status == "unchanged"

    run(scenario)


def test_conditional_requests_in_http_mode(tmp_path):
    pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[http]"')

    async def scenario(origin):
        async with AsyncSession() as session:
            watch = ChangeWatch(tmp_path / "watch.json")
            url = origin.url("/watched/etag")
            assert (await watch.acheck(session, url, mode="http")).status == "new"
            unchanged = await watch.acheck(session, url, mode="http")
            assert unchanged.status == "unchanged" and unchanged.response.status_code == 304

    run(scenario)


def test_a_blocking_watch(tmp_path):
    with Served() as origin, Session() as session:
        with ChangeWatch(tmp_path / "watch.json") as watch:
            assert watch.check(session, origin.url("/watched/etag")).status == "new"
        assert ChangeWatch(tmp_path / "watch.json").known() == [origin.url("/watched/etag")]


def test_a_page_is_turned_into_text_off_the_event_loop(tmp_path):
    import threading

    threads = []

    def content(response):
        threads.append(threading.current_thread())
        return response.text

    async def scenario(origin):
        watch = ChangeWatch(tmp_path / "watch.json", content=content)
        async with AsyncSession() as session:
            assert (await watch.acheck(session, origin.url("/article"))).status == "new"

    run(scenario)
    assert threads and threading.main_thread() not in threads, "the loop runs on the main thread"
