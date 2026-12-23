"""Session: the blocking twin, its background thread, and use from many threads."""

from concurrent.futures import ThreadPoolExecutor

import pytest

import leanpage
from helpers import Served, assert_gone, python, running, worker_threads
from leanpage import AsyncSession, BrowserClosedError, RequestTimeout, Session


def test_blocking_session_basics():
    with Served() as origin:
        with Session(headers={"X-Session": "one"}, timeout=20) as session:
            page = session.get(origin.url("/"), wait_for="#js")
            assert page.status_code == 200 and 'data-app="loaded"' in page.text
            assert "Headless" not in page.text
            chromium = running(session)
            echo = session.get(origin.url("/headers"), params={"q": "1"}).json()
            assert echo["headers"]["x-session"] == "one"
            posted = session.post(origin.url("/headers"), json={"k": 1}).json()
            assert posted["method"] == "POST" and posted["body"] == '{"k":1}'
            session.get(origin.url("/cookie"))
            assert [cookie["name"] for cookie in session.get_cookies()] == ["sid"]
            with pytest.raises(RequestTimeout):
                session.get(origin.url("/hang"), timeout=1)
            partial = session.get(origin.url("/never-loads"), mode="full", timeout=1.5)
            assert not partial.complete and 'id="early"' in partial.text
            assert worker_threads() == ["leanpage-sessions"]
        session.close()  # A second close is harmless.
        with pytest.raises(BrowserClosedError):
            session.get(origin.url("/"))
    assert_gone(*chromium)
    assert not worker_threads(), "the background thread must end with the last session"
    with pytest.raises(ValueError):
        Session(proxy="ftp://user:pw@127.0.0.1:1080")
    assert not worker_threads(), "a rejected session must not start the thread"


def test_blocking_sessions_from_many_threads_share_one_chromium():
    users = {f"user{index}": f"secret{index}" for index in range(20)}
    seen = set()

    with Served(users) as (origin, proxy):

        def job(user: str) -> tuple[str, str]:
            with Session(proxy=proxy.url(user), timeout=30) as session:
                echo = session.get(origin.url("/headers")).json()
                page = session.get(origin.url("/"))
                assert 'data-app="loaded"' in page.text
                seen.add(running(session))
                return user, echo["headers"]["x-proxy-user"]

        with Session() as keeper:  # Keeps the browser up between the threads' sessions.
            keeper.get(origin.url("/status/200"))
            with ThreadPoolExecutor(max_workers=20) as pool:
                results = list(pool.map(job, users))
            assert len(worker_threads()) == 1
    assert all(asked == used for asked, used in results), "a session used another proxy"
    assert len(seen) == 1, f"expected one Chromium, saw {len(seen)}"
    assert_gone(*seen.pop())


def test_one_shot_get_and_post():
    with Served() as origin:
        response = leanpage.get(origin.url("/headers"), headers={"X-One": "shot"}, timeout=20)
        assert response.status_code == 200
        assert response.json()["headers"]["x-one"] == "shot"
        late = leanpage.get(origin.url("/late"), wait_for="#late")
        assert 'id="late"' in late.text
        posted = leanpage.post(origin.url("/headers"), data={"a": "b"}).json()
        assert posted["method"] == "POST" and posted["body"] == "a=b"
    assert leanpage.stats() == []  # Each call stopped the Chromium it started.


def test_one_shot_calls_take_the_options_of_a_session_too():
    from leanpage import RequestOptions, SessionOptions
    from leanpage.session import _SESSION_OPTIONS

    taken = _SESSION_OPTIONS | set(RequestOptions.__annotations__)
    assert set(SessionOptions.__annotations__) <= taken, "each goes to the session or the request"
    with Served() as origin:
        page = leanpage.get(
            origin.url("/headers"),
            mobile=True,
            geo=lambda proxy: {"timezone": "Asia/Tokyo", "country": "JP"},
            evaluate="Intl.DateTimeFormat().resolvedOptions().timeZone",
        )
        assert page.result == "Asia/Tokyo"
        assert "Mobile" in page.json()["headers"]["user-agent"]


BLOCKING_CHILD = """
from leanpage import Session

session = Session()
response = session.get({url!r})
chromium = session._async._engine.chromium
print(response.status_code, chromium.process.pid, chromium.profile_path, flush=True)
"""


@pytest.mark.child
def test_blocking_session_never_closed_cleans_up_at_exit():
    import subprocess
    from pathlib import Path

    with Served() as origin:
        process = python(
            BLOCKING_CHILD.format(url=origin.url("/status/200")), stderr=subprocess.PIPE
        )
        out, err = process.communicate(timeout=60)
        assert process.returncode == 0, err
        status, pid, profile = out.split(maxsplit=2)
        assert status == "200"
        assert_gone(int(pid), Path(profile.strip()))
        assert not err.strip(), f"noise at interpreter exit:\n{err}"


def test_calls_carry_the_callers_context(monkeypatch):
    # Tracing (OpenTelemetry) keeps the current span in a context variable: a call made
    # through a blocking Session must see the caller's, not the worker thread's.
    import contextvars

    tag = contextvars.ContextVar("tag", default="none")

    async def request(self, method, url, **options):
        return tag.get()

    monkeypatch.setattr(AsyncSession, "request", request)
    with Session() as session:
        tag.set("caller")
        assert session.get("http://example.invalid/") == "caller"
