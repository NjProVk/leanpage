"""Several browsers per process, and browsers replaced before they grow too large."""

import asyncio
import sys
import time
from pathlib import Path

import pytest

import leanpage
from helpers import Served, assert_gone, python, run, running, settle
from leanpage import AsyncSession, Session
from leanpage import engine as engine_module


@pytest.fixture
def configure():
    """`leanpage.configure` for one test; the engine options are restored afterwards."""
    saved = engine_module.options()
    yield leanpage.configure
    engine_module._options = saved


async def replaced(engine, times: int = 1) -> None:
    """Wait until `engine` has replaced its browser `times` times."""
    for _ in range(200):
        if engine.recycles >= times:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"Chromium was replaced {engine.recycles} times, not {times}")


def test_options_from_the_environment(monkeypatch):
    names = ("BROWSERS", "RECYCLE_AFTER", "MAX_MEMORY_MB", "RECYCLE_WAIT")
    for name, value in zip(names, ("3", "500", "1500", "15"), strict=True):
        monkeypatch.setenv(f"LEANPAGE_{name}", value)
    chosen = engine_module.Options()
    assert (chosen.browsers, chosen.recycle_after, chosen.max_memory_mb) == (3, 500, 1500.0)
    assert chosen.recycle_wait == 15.0
    for name in names:
        monkeypatch.setenv(f"LEANPAGE_{name}", "0")
    chosen = engine_module.Options()
    assert (chosen.browsers, chosen.recycle_after, chosen.max_memory_mb) == (1, None, None)
    assert chosen.recycle_wait == 0.0
    for name in names:
        monkeypatch.delenv(f"LEANPAGE_{name}")
    chosen = engine_module.Options()
    assert (chosen.browsers, chosen.recycle_after, chosen.max_memory_mb) == (1, None, None)
    assert chosen.recycle_wait == 60.0


def test_the_experimental_spread_switch(monkeypatch, configure):
    # One switch to try browsers="auto" and linger on a server; anything given wins.
    for name in ("LEANPAGE_BROWSERS", "LEANPAGE_LINGER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEANPAGE_EXPERIMENTAL_SPREAD", "1")
    chosen = engine_module.Options()
    assert chosen.spread and chosen.linger == 5.0 and chosen.imageless
    assert chosen.browsers == engine_module._auto_browsers()
    monkeypatch.setenv("LEANPAGE_BROWSERS", "2")
    monkeypatch.setenv("LEANPAGE_LINGER", "1")
    chosen = engine_module.Options()
    assert (chosen.browsers, chosen.spread, chosen.linger) == (2, False, 1.0)
    monkeypatch.delenv("LEANPAGE_EXPERIMENTAL_SPREAD")
    configure(experimental_spread=True, linger=2)
    chosen = engine_module.options()
    assert chosen.spread and chosen.linger == 2.0
    configure(experimental_spread=False)
    chosen = engine_module.options()
    assert (chosen.browsers, chosen.spread, chosen.linger, chosen.imageless) == (
        1,
        False,
        0.0,
        False,
    )


def test_invalid_options_are_refused(configure):
    for wrong in ({"browsers": 0}, {"recycle_after": -1}, {"max_memory_mb": -5}, {"linger": -1}):
        with pytest.raises(ValueError):
            configure(**wrong)
    with pytest.raises(ValueError):
        configure(recycle_wait=-1)
    configure(recycle_after=0, max_memory_mb=0)  # 0 is off, as in the environment.
    chosen = engine_module.options()
    assert chosen.recycle_after is None and chosen.max_memory_mb is None


def test_sessions_spread_over_browsers(configure):
    configure(browsers=2, max_pages=1)
    seen = {}

    async def scenario(origin):
        first, second, third = AsyncSession(), AsyncSession(), AsyncSession()
        try:
            for session in (first, second, third):
                assert (await session.get(origin.url("/status/200"))).status_code == 200
            seen["first"], seen["second"] = running(first), running(second)
            assert seen["first"][0] != seen["second"][0], "two sessions, two browsers"
            assert seen["first"][1] != seen["second"][1], "each browser has its own profile"
            assert third._engine is first._engine, "the third joins the first with fewest"
            states = leanpage.stats()
            assert len(states) == 2
            assert sorted(state["sessions"] for state in states) == [1, 2]
            assert {state["pid"] for state in states} == {seen["first"][0], seen["second"][0]}
            # max_pages=1 is per browser: one slow load in each runs at once, nothing queues.
            slow = origin.url("/delay/1500/status/200")
            loads = [asyncio.ensure_future(s.get(slow)) for s in (first, second)]
            await asyncio.sleep(0.5)
            states = leanpage.stats()
            assert [state["open_tabs"] for state in states] == [1, 1]
            assert [state["queued"] for state in states] == [0, 0]
            assert [r.status_code for r in await asyncio.gather(*loads)] == [200, 200]
            await second.close()
            assert len(leanpage.stats()) == 1, "a browser without sessions is stopped"
            assert_gone(*seen["second"])
        finally:
            await asyncio.gather(first.close(), second.close(), third.close())

    run(scenario)
    assert_gone(*seen["first"])


def test_a_browser_lingers_for_the_next_session(configure):
    # A proxy checker closes a session and opens the next: that one must not wait for a
    # new browser, and the browser must still go once nobody comes.
    configure(linger=0.5)
    seen = {}

    async def scenario(origin):
        async with AsyncSession() as first:
            assert (await first.get(origin.url("/status/200"))).status_code == 200
            seen["first"] = running(first)
        assert len(leanpage.stats()) == 1, "the browser stays for the next session"
        async with AsyncSession() as second:
            assert (await second.get(origin.url("/status/200"))).status_code == 200
            assert running(second) == seen["first"], "the next session found it running"
        await asyncio.sleep(0.3)
        assert len(leanpage.stats()) == 1, "still within linger"
        # After linger, stopping Chromium takes its own time: on a slow Windows runner more
        # than half a second.
        for _ in range(150):
            if not leanpage.stats():
                break
            await asyncio.sleep(0.1)
        assert leanpage.stats() == [], "without sessions, it goes after linger"

    run(scenario)
    assert_gone(*seen["first"])


def test_auto_browsers_start_one_more_while_requests_wait(configure):
    configure(browsers="auto", max_pages=1)
    if engine_module.options().browsers < 2:
        pytest.skip("browsers='auto' allows one browser on a machine with this few cores")
    assert engine_module.options().spread

    async def scenario(origin):
        slow = origin.url("/delay/1500/status/200")
        first, second, third = AsyncSession(), AsyncSession(), AsyncSession()
        try:
            loading = [asyncio.ensure_future(first.get(slow))]
            await asyncio.sleep(0.5)  # It holds the browser's only tab.
            loading.append(asyncio.ensure_future(second.get(slow)))
            await asyncio.sleep(0.2)
            assert second._engine is first._engine, "nothing waited when it came: one browser"
            assert first._engine.waiting == 1
            loading.append(asyncio.ensure_future(third.get(slow)))
            await asyncio.sleep(0.2)
            assert third._engine is not first._engine, "a request waits: one more browser"
            assert len(leanpage.stats()) == 2
            assert [r.status_code for r in await asyncio.gather(*loading)] == [200] * 3
        finally:
            await asyncio.gather(first.close(), second.close(), third.close())

    run(scenario)


def test_blocking_sessions_spread_over_browsers(configure):
    configure(browsers=2)
    with Served() as origin:
        with Session() as first, Session() as second:
            assert first.get(origin.url("/status/200")).status_code == 200
            assert second.get(origin.url("/status/200")).status_code == 200
            chromiums = running(first), running(second)
            assert chromiums[0][0] != chromiums[1][0]
            assert len(leanpage.stats()) == 2
    for chromium in chromiums:
        assert_gone(*chromium)


def test_recycle_after_pages_keeps_cookies(configure):
    configure(recycle_after=3)
    seen = {}

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/cookie"))
            before = (await session.get(origin.url("/headers"))).json()["headers"]
            assert before["cookie"].startswith("sid=")
            seen["old"] = running(session)
            await session.get(origin.url("/status/200"))  # The third and last one.
            after = (await session.get(origin.url("/headers"))).json()["headers"]
            seen["new"] = running(session)
            assert seen["new"][0] != seen["old"][0], "the fourth page needs a new browser"
            assert after.get("cookie") == before["cookie"], "the cookie was carried over"
            (state,) = leanpage.stats()
            assert state["recycles"] == 1 and state["chromium_starts"] == 2
            assert state["pages_loaded"] == 4 and state["pages_since_start"] == 1
            assert_gone(*seen["old"])

    run(scenario)
    assert_gone(*seen["new"])


def test_memory_is_reported():
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/status/200"))
            await settle(session._engine)  # Measured in the background when the load ended.
            (state,) = leanpage.stats()
            if engine_module._MEASURABLE:
                assert state["memory_mb"] > 20, state
            else:
                assert state["memory_mb"] is None
            assert state["recycles"] == 0 and state["pages_since_start"] == 1

    run(scenario)


@pytest.mark.skipif(not engine_module._MEASURABLE, reason="memory is measured on Linux, Windows")
def test_memory_limit_replaces_chromium(configure):
    configure(max_memory_mb=1)
    seen = {}

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/status/200"))
            seen["old"] = running(session)
            await replaced(session._engine)
            (state,) = leanpage.stats()
            assert not state["running"] and state["memory_mb"] is None
            assert_gone(*seen["old"])
            assert (await session.get(origin.url("/status/200"))).status_code == 200
            seen["new"] = running(session)
            assert seen["new"][0] != seen["old"][0]
            (state,) = leanpage.stats()
            assert state["chromium_starts"] == 2 and state["recycles"] == 1

    run(scenario)
    assert_gone(*seen["new"])


def test_open_page_delays_the_replacement(configure):
    configure(recycle_after=2)
    seen = {}

    async def scenario(origin):
        async with AsyncSession() as session:
            page = await session.open(origin.url("/status/200"))  # Holds a slot until closed.
            await session.get(origin.url("/status/200"))
            seen["old"] = running(session)
            waiting = asyncio.ensure_future(session.get(origin.url("/status/200")))
            await asyncio.sleep(1)
            assert not waiting.done(), "a new request waits for the replacement"
            assert await page.evaluate("1 + 1") == 2, "the open page still works"
            (state,) = leanpage.stats()
            assert state["recycles"] == 0 and state["pid"] == seen["old"][0]
            assert state["queued"] == 1
            await page.close()
            assert (await waiting).status_code == 200
            seen["new"] = running(session)
            assert seen["new"][0] != seen["old"][0]
            assert leanpage.stats()[0]["recycles"] == 1
            assert_gone(*seen["old"])

    run(scenario)
    assert_gone(*seen["new"])


def test_replacement_is_put_off_while_a_page_stays_open(configure):
    configure(recycle_after=1, recycle_wait=0.5)
    seen = {}

    async def scenario(origin):
        async with AsyncSession() as session:
            page = await session.open(origin.url("/status/200"))  # Due from now on.
            seen["old"] = running(session)
            started = time.perf_counter()
            assert (await session.get(origin.url("/status/200"))).status_code == 200
            assert time.perf_counter() - started > 0.45, "it waited recycle_wait for the page"
            assert running(session)[0] == seen["old"][0], "requests went on in the old browser"
            assert await page.evaluate("document.readyState") == "complete"
            assert leanpage.stats()[0]["recycles"] == 0
            await page.close()  # The first moment with no slot in use replaces it.
            await replaced(session._engine)
            assert_gone(*seen["old"])
            assert (await session.get(origin.url("/status/200"))).status_code == 200

    run(scenario)


def test_replacements_under_load(configure):
    configure(browsers=2, max_pages=2, recycle_after=5)
    chromiums = set()

    async def scenario(origin):
        sessions = [AsyncSession(timeout=20) for _ in range(6)]

        async def one(index: int) -> int:
            session = sessions[index % len(sessions)]
            response = await session.get(origin.url("/headers"))
            chromium = session._engine.chromium
            if chromium and chromium.process:
                chromiums.add((chromium.process.pid, chromium.profile_path))
            return response.status_code

        try:
            tasks = [asyncio.ensure_future(one(index)) for index in range(48)]
            for task in tasks[::6]:
                asyncio.get_running_loop().call_later(0.3, task.cancel)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            codes = [result for result in results if not isinstance(result, BaseException)]
            errors = [r for r in results if isinstance(r, BaseException)]
            assert all(isinstance(error, asyncio.CancelledError) for error in errors), errors
            assert len(codes) >= 40 and set(codes) == {200}
            engines = {session._engine for session in sessions}
            assert len(engines) == 2
            for engine in engines:
                await settle(engine)
                assert engine.recycles >= 2, "each browser served about 20 pages"
                assert engine.in_use == 0 and engine._open.is_set(), "a slot leaked"
                assert engine.tabs <= engine.options.max_pages
        finally:
            await asyncio.gather(*(session.close() for session in sessions))

    run(scenario)
    assert len(chromiums) >= 4, "each browser was replaced at least twice"
    for chromium in chromiums:
        assert_gone(*chromium)


SEVERAL = """
import asyncio, os
os.environ["LEANPAGE_BROWSERS"] = "2"
from leanpage import AsyncSession

async def main():
    sessions = [AsyncSession(), AsyncSession()]
    for session in sessions:
        assert (await session.get({url!r})).status_code == 200
    for session in sessions:
        chromium = session._engine.chromium
        print(chromium.process.pid, chromium.profile_path, flush=True)
    if {linger!r}:
        await asyncio.sleep(120)

asyncio.run(main())
"""


def started_child(origin, *, linger: bool):
    process = python(SEVERAL.format(url=origin.url("/status/200"), linger=linger))
    chromiums = []
    for _ in range(2):
        pid, profile = process.stdout.readline().split(maxsplit=1)
        chromiums.append((int(pid), Path(profile.strip())))
    assert chromiums[0][0] != chromiums[1][0]
    return process, chromiums


@pytest.mark.child
def test_several_browsers_are_cleaned_up_at_exit():
    with Served() as origin:
        process, chromiums = started_child(origin, linger=False)
        assert process.wait(30) == 0
    for chromium in chromiums:
        assert_gone(*chromium)


@pytest.mark.child
@pytest.mark.skipif(
    sys.platform == "win32",
    reason="a job object ends the tree on Windows (test_cleanup)",
)
def test_several_browsers_of_a_killed_process_are_cleaned_up():
    with Served() as origin:
        process, chromiums = started_child(origin, linger=True)
        process.kill()
        process.wait(10)
    for chromium in chromiums:
        assert_gone(*chromium, patience=8)
