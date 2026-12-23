"""Names and options other HTTP clients use: code written for them should mostly just work."""

from decimal import Decimal

import pytest

from helpers import Served, run
from leanpage import AsyncSession, Response, Retry, Session


def test_response_names_from_other_clients():
    page = Response(
        "https://example.com/",
        200,
        {"content-type": "application/json; charset=utf-8"},
        '{"price": 1.10}',
        0.1,
    )
    assert page.status == page.status_code == 200  # aiohttp's name
    assert page.reason == page.reason_phrase == "OK"  # requests and httpx
    assert page.ok and page.is_success and not page.is_error and not page.is_redirect
    assert page.content_type == "application/json"
    assert page.encoding == "utf-8", "rendered text is handed out as UTF-8"
    assert page.json(parse_float=Decimal) == {"price": Decimal("1.10")}
    assert page.history == []

    moved = Response("u", 301, {"location": "/new"}, "", 0.0, body=b"", reason="Moved")
    assert moved.is_redirect and moved.ok and not moved.is_success and moved.reason == "Moved"
    assert not Response("u", 304, {}, "", 0.0).is_redirect, "a redirect names where to go"
    missing = Response("u", 404, {}, "", 0.0)
    assert missing.is_error and not missing.ok and missing.reason == "Not Found"
    assert Response("u", 299, {}, "", 0.0).reason == "", "no standard phrase for 299"

    latin = Response("u", 200, {"content-type": "text/html; charset=ISO-8859-1"}, "", 0.0, body=b"")
    assert latin.encoding == "cp1252", "as browsers read Latin-1"


def test_redirect_history_and_the_servers_reason():
    async def scenario(origin):
        async with AsyncSession() as session:
            for mode in ("fast", "full", "raw", "status"):
                end = await session.get(origin.url("/chain/3"), mode=mode)
                assert end.status_code == 200 and end.url == origin.url("/chain/0"), mode
                assert end.reason == "X", "the phrase the server sent"
                assert [hop.status for hop in end.history] == [301, 307, 302], mode
                assert [hop.url for hop in end.history] == [
                    origin.url(f"/chain/{left}") for left in (3, 2, 1)
                ]
                assert [hop.headers["location"] for hop in end.history] == [
                    f"/chain/{left}" for left in (2, 1, 0)
                ]
                assert all(hop.is_redirect and hop.content == b"" for hop in end.history)

            first = await session.get(origin.url("/chain/3"), allow_redirects=False)
            assert first.status_code == 301 and first.history == [] and first.is_redirect
            assert (await session.get(origin.url("/status/404"))).history == []

    run(scenario)


def test_chromiums_own_redirects_are_not_the_servers():
    """A 307 "Internal Redirect" (HSTS) comes from the browser: followed, and not in history."""

    async def scenario(origin):
        async with AsyncSession(allow_redirects=False) as session:
            for mode in ("status", "raw", "fast"):
                page = await session.get(origin.url("/internal"), mode=mode)
                assert page.status_code == 200 and page.url == origin.url("/"), mode
                assert page.history == [], mode
            assert (await session.get(origin.url("/redirect"), mode="status")).status == 302

    run(scenario)


def test_redirects_can_be_switched_off_for_a_whole_session():
    async def scenario(origin):
        async with AsyncSession(follow_redirects=False) as session:  # httpx's name
            assert (await session.get(origin.url("/redirect"))).status_code == 302
            followed = await session.get(origin.url("/redirect"), allow_redirects=True)
            assert followed.status_code == 200 and followed.url == origin.url("/")
            with pytest.raises(TypeError, match="same option"):
                await session.get(origin.url("/"), allow_redirects=True, follow_redirects=False)
        async with AsyncSession(allow_redirects=False) as session:
            assert (await session.get(origin.url("/redirect"), mode="status")).status == 302

    run(scenario)
    with pytest.raises(TypeError, match="same option"):
        AsyncSession(allow_redirects=True, follow_redirects=False)


def test_retries_under_either_name():
    async def scenario(origin):
        async with AsyncSession() as plain:
            once = await plain.get(origin.url("/flaky/none/1"))
            assert once.status_code == 503 and once.attempts == 1, "no retries by default"
        async with AsyncSession(retries=Retry(2, backoff=0)) as session:
            again = await session.get(origin.url("/flaky/session/2"))
            assert again.status_code == 200 and again.attempts == 3
            single = await session.get(origin.url("/flaky/request/1"), retries=0)
            assert single.status_code == 503 and single.attempts == 1
            counted = await session.get(origin.url("/flaky/number/1"), retries=1)
            assert counted.status_code == 200 and counted.attempts == 2
            with pytest.raises(TypeError, match="same option"):
                await session.get(origin.url("/"), retry=1, retries=2)

    run(scenario)
    with pytest.raises(TypeError, match="same option"):
        AsyncSession(retry=1, retries=2)


def test_cookies_for_a_session_and_for_a_request():
    async def scenario(origin):
        async with AsyncSession(cookies={"token": "abc", "lang": "en"}) as session:
            echo = (await session.get(origin.url("/headers"))).json()["headers"]
            assert sorted(echo["cookie"].split("; ")) == ["lang=en", "token=abc"]
            # Every site the session visits gets them: here, the same server under another name.
            other = (await session.get(origin.url("/headers", host="localhost"))).json()
            assert "token=abc" in other["headers"]["cookie"]

            mine = await session.get(origin.url("/headers"), cookies={"lang": "de", "x": "1"})
            sent = sorted(mine.json()["headers"]["cookie"].split("; "))
            assert sent == ["lang=de", "token=abc", "x=1"], "the request's own cookies win"

            # A login carried from one session to another, as get_cookies() returned it.
            await session.get(origin.url("/cookie"))
            records = await session.get_cookies()
            sid = next(record["value"] for record in records if record["name"] == "sid")
        async with AsyncSession(cookies=records) as heir:
            echo = (await heir.get(origin.url("/headers"))).json()["headers"]
            assert f"sid={sid}" in echo["cookie"]

    run(scenario)
    with pytest.raises(ValueError, match="needs a domain or a url"):
        AsyncSession(cookies=[{"name": "a", "value": "1"}])
    with pytest.raises(TypeError):
        AsyncSession(cookies=["a=1"])


def test_base_url():
    async def scenario(origin):
        async with AsyncSession(base_url=origin.url("/")) as session:
            relative = await session.get("headers", mode="raw")
            assert relative.url == origin.url("/headers") and relative.json()["method"] == "GET"
            assert (await session.get("/status/404", mode="status")).status == 404
            absolute = await session.get(origin.url("/status/200"), mode="status")
            assert absolute.url == origin.url("/status/200")

    run(scenario)
    with pytest.raises(ValueError, match="base_url"):
        AsyncSession(base_url="example.com")


def test_blocking_session_takes_the_same_names():
    with Served() as origin:
        options = {"retries": 1, "follow_redirects": False, "cookies": {"k": "v"}}
        with Session(base_url=origin.url("/"), **options) as session:
            assert session.get("redirect", mode="status").status == 302
            echo = session.get("headers", mode="raw").json()["headers"]
            assert echo["cookie"] == "k=v"
