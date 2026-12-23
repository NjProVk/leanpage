"""Nothing stays behind: tabs, processes, profile directories, whatever happens to us."""

import asyncio
import logging
import os
import random
import shutil
import signal
import sys
import time
from pathlib import Path

import pytest

import leanpage.session as session_module
from helpers import (
    TEMP,
    Served,
    assert_gone,
    closed_port,
    profiles,
    python,
    run,
    running,
    settle,
    tree_alive,
)
from leanpage import (
    AsyncSession,
    BrowserClosedError,
    ProtocolError,
    RequestTimeout,
    Retry,
    storage,
)
from leanpage import engine as engine_module
from servers import AuthProxy


async def unaccounted_tabs(engine) -> None:
    """Every tab Chromium has must be one the engine keeps for reuse, within its limit."""
    for _ in range(60):  # Chromium closes a tab a moment after confirming the request.
        targets = (await engine.cdp.send("Target.getTargets"))["targetInfos"]
        pages = {target["targetId"] for target in targets if target["type"] == "page"}
        kept = {tab.target for tabs in engine.parked.values() for tab in tabs}
        if pages == kept:
            break
        await asyncio.sleep(0.05)
    assert pages == kept, f"tabs nobody accounts for: {pages - kept}"
    assert len(kept) == engine.tabs <= engine.options.max_pages


def test_cancelled_requests_leave_no_tabs():
    async def scenario(origin):
        async with AsyncSession(timeout=30) as session:
            await session.get(origin.url("/status/200"))
            engine = session._engine
            for delay in (0.0, 0.01, 0.05, 0.3):  # Before, during and after tab creation.
                tasks = [asyncio.ensure_future(session.get(origin.url("/hang"))) for _ in range(12)]
                await asyncio.sleep(delay)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            await settle(engine)
            assert engine.slots._value == engine.options.max_pages, "a tab slot leaked"
            await unaccounted_tabs(engine)
            assert (await session.get(origin.url("/status/200"))).status_code == 200

    run(scenario)


def test_tabs_outside_any_window_go_with_their_session():
    # Disposing a context closes its tabs, but not one outside any window: a status or raw
    # read's tab would keep its renderer process running after its session closed.
    import psutil

    def renderers(browser) -> list:
        found = []
        for process in browser.children(recursive=True):
            try:
                if "--type=renderer" in " ".join(process.cmdline()):
                    found.append(process)
            except psutil.Error:
                pass
        return found

    async def scenario(origin):
        async with AsyncSession() as keeper:
            await keeper.start()
            browser = psutil.Process(keeper._engine.chromium.process.pid)
            for mode in ("raw", "status", "raw"):
                async with AsyncSession() as session:
                    assert (await session.get(origin.url("/"), mode=mode)).ok
            await settle(keeper._engine)
            for _ in range(100):
                left = renderers(browser)
                if not left:
                    break
                await asyncio.sleep(0.05)
            assert not left, f"{len(left)} renderer(s) outlived their sessions"

    run(scenario)


def test_a_request_left_behind_by_its_session_starts_no_browser():
    # gather() raises what failed first and leaves the rest running, and `async with` closes
    # the session under them: one that waits to try again must not start a browser anew,
    # which nobody would stop.
    async def scenario(origin):
        session = AsyncSession(retry=Retry(2, backoff=0.5))
        await session.start()
        engine = session._engine
        trying = asyncio.ensure_future(session.get(f"http://127.0.0.1:{closed_port()}/"))
        for _ in range(200):
            await asyncio.sleep(0.02)
            if engine.pages and not engine.in_use:
                break  # Its first attempt has failed: it waits for the second.
        await session.close()
        with pytest.raises(BrowserClosedError):
            await trying
        with pytest.raises(BrowserClosedError):
            await engine.connect()
        assert not engine.alive and not profiles()

    run(scenario)


def test_a_context_made_as_its_session_closes_goes_too(monkeypatch):
    # The session closes while Chromium makes the context for its request: close() has
    # nothing to dispose of yet, so the request does it.
    create = session_module.create
    asked, answer = asyncio.Event(), asyncio.Event()

    async def slowly(cdp, method, params, undo):
        made = await create(cdp, method, params, undo)
        asked.set()
        await answer.wait()
        return made

    async def scenario(origin):
        proxy = await AuthProxy({"ann": "pw"}).start()
        async with AsyncSession() as keeper:
            await keeper.start()
            engine = keeper._engine
            monkeypatch.setattr(session_module, "create", slowly)
            session = AsyncSession(proxy=proxy.url("ann"))
            loading = asyncio.ensure_future(session.get(origin.url("/")))
            await asked.wait()
            await session.close()
            answer.set()
            with pytest.raises(BrowserClosedError):
                await loading
            await settle(engine)
            assert not session._relays and not session._contexts
            contexts = await engine.cdp.send("Target.getBrowserContexts")
            assert len(contexts["browserContextIds"]) == 1, "the keeper's own, and no other"
            assert engine.slots._value == engine.options.max_pages
        await proxy.close()

    run(scenario)


def test_a_page_is_not_asked_for_once_its_session_has_closed():
    # Closed while the request waits, its tab ready, for its proxy's place.
    async def scenario(origin):
        looking, found = asyncio.Event(), asyncio.Event()

        async def place(_proxy):
            looking.set()
            await found.wait()
            return {"timezone": "Europe/Paris"}

        async with AsyncSession() as keeper:
            await keeper.start()
            keeper._engine.http_templates = {}  # Known: a tab is taken during the lookup.
            session = AsyncSession(geo=place)
            loading = asyncio.ensure_future(session.get(origin.url("/status/200")))
            await looking.wait()
            for _ in range(200):
                await asyncio.sleep(0.02)
                if session._tabs:
                    break
            await session.close()
            found.set()
            with pytest.raises(BrowserClosedError):
                await loading
            await settle(keeper._engine)
        assert "/status/200" not in origin.paths()

    run(scenario)


def test_recovers_after_chromium_dies(caplog):
    seen = {}

    async def scenario(origin):
        async with AsyncSession(timeout=20) as session:
            await session.get(origin.url("/cookie"))
            first = running(session)
            if sys.platform == "win32":  # As if the kernel OOM-killed the browser.
                session._engine.chromium.process.kill()
            else:
                os.killpg(first[0], signal.SIGKILL)
            response = await session.get(origin.url("/"))  # A GET is retried on a new browser.
            assert response.status_code == 200
            seen["chromium"] = running(session)
            assert seen["chromium"][0] != first[0]
            assert session._engine.generation == 2
            assert_gone(*first)
            assert await session.get_cookies() == [], "a new browser has a new, empty context"

    with caplog.at_level(logging.WARNING, logger="leanpage"):
        run(scenario)
    assert_gone(*seen["chromium"])
    assert "Chromium exited by itself" in caplog.text, "the crash leaves a trace in the log"


def test_a_get_is_repeated_though_another_one_noticed_the_crash_first():
    # It waits, its tab ready, for its proxy's place while Chromium dies and another request
    # starts the next one.
    async def scenario(origin):
        looking, found = asyncio.Event(), asyncio.Event()

        async def place(_proxy):
            looking.set()
            await found.wait()
            return {"timezone": "Europe/Paris"}

        async with AsyncSession() as keeper, AsyncSession(geo=place, retry=0) as session:
            await keeper.start()
            engine = keeper._engine
            engine.http_templates = {}  # Known: a tab is taken during the lookup.
            loading = asyncio.ensure_future(session.get(origin.url("/status/200")))
            await looking.wait()
            for _ in range(200):
                await asyncio.sleep(0.02)
                if session._tabs:
                    break
            if sys.platform == "win32":
                engine.chromium.process.kill()
            else:
                os.killpg(engine.chromium.process.pid, signal.SIGKILL)
            assert (await keeper.get(origin.url("/"))).status_code == 200
            assert engine.generation == 2
            found.set()
            assert (await loading).status_code == 200

    run(scenario)


def test_a_closed_session_leaves_no_profile_of_its_workers():
    async def scenario(origin):
        async with AsyncSession() as keeper:
            await keeper.start()
            for _ in range(3):
                async with AsyncSession(privacy=True) as session:
                    await session.get(origin.url("/status/200"))
            await settle(keeper._engine)
            workers = keeper._engine.chromium.workers
            assert not workers._profiles and not workers._pages

    run(scenario)


def test_a_browser_being_stopped_is_gone_for_everyone_else():
    # What ends while its last tab is closed must not be kept for it: a spare context would
    # leave its relay listening for good.
    class Browser:
        _closed = False

        async def send(self, method, params=None, session=None, timeout=None):
            asked.set()
            await go_on.wait()
            return {}

    asked, go_on = asyncio.Event(), asyncio.Event()

    async def scenario():
        engine = engine_module.Engine(asyncio.get_running_loop())
        engine.cdp, engine._anchor = Browser(), "anchor"
        stopping = asyncio.ensure_future(engine._stop())
        await asked.wait()
        assert engine.cdp is None and not engine.alive
        go_on.set()
        await stopping

    asyncio.run(scenario())


def test_a_tab_that_could_not_be_attached_to_leaves_no_target_behind(monkeypatch):
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.start()
            cdp = session._engine.cdp
            send, refused = cdp.send, []

            async def once(method, params=None, session=None, timeout=None):
                if method == "Target.attachToTarget" and not refused:
                    refused.append(params["targetId"])
                    raise ProtocolError(method, {"code": -32000, "message": "refused"})
                return await send(method, params, session, timeout=timeout)

            monkeypatch.setattr(cdp, "send", once)
            assert (await session.get(origin.url("/status/200"), mode="status")).ok
            await settle(session._engine)
            targets = (await send("Target.getTargets"))["targetInfos"]
            assert refused and refused[0] not in {target["targetId"] for target in targets}

    run(scenario)


def test_what_a_browser_makes_too_late_is_undone():
    class Browser:
        timeout, _closed = 0.05, False
        sent: list = []

        async def send(self, method, params=None, session=None, timeout=None):
            self.sent.append((method, params))
            await asyncio.sleep(0.2 if method == "Target.createTarget" else 0)
            return {"targetId": "late"}

    async def scenario():
        browser = Browser()
        with pytest.raises(TimeoutError):
            await engine_module.create(
                browser,
                "Target.createTarget",
                {},
                lambda made: ("Target.closeTarget", {"targetId": made["targetId"]}),
            )
        await asyncio.sleep(0.3)
        assert browser.sent[-1] == ("Target.closeTarget", {"targetId": "late"})

    asyncio.run(scenario())


def test_a_long_running_browser_s_log_is_kept_short():
    async def scenario(_origin):
        async with AsyncSession() as session:
            await session.start()
            chromium = session._engine.chromium
            log = chromium.profile_path / "browser.log"
            chromium._stderr.write(b"handshake failed\n" * 100_000)
            chromium._stderr.flush()
            assert log.stat().st_size > 1 << 20
            await asyncio.to_thread(chromium.memory)
            assert log.stat().st_size < 10_000

    run(scenario)


def test_stopping_right_after_the_start_is_quiet(caplog):
    """The browser's identity is read in the background; stopping must not turn that into noise."""

    async def scenario(origin):
        for _ in range(3):
            session = AsyncSession()
            await session._attach().connect()  # Started, identity still being read.
            await session.close()

    with caplog.at_level(logging.WARNING, logger="leanpage"):
        run(scenario)
    assert not caplog.records, [record.getMessage() for record in caplog.records]


def test_session_left_open_when_its_loop_ended():
    seen = {}

    async def forgetful(url):
        session = AsyncSession()  # Never closed, and its event loop is about to end.
        assert (await session.get(url)).status_code == 200
        seen["first"] = running(session)

    async def later(url):
        async with AsyncSession() as session:
            assert (await session.get(url)).status_code == 200
            seen["second"] = running(session)
            assert_gone(*seen["first"])  # The next use notices the dead loop and cleans up.

    with Served() as origin:
        asyncio.run(forgetful(origin.url("/status/200")))
        assert tree_alive(*seen["first"]), "nothing closed it yet"
        asyncio.run(later(origin.url("/status/200")))
    assert seen["first"][0] != seen["second"][0]
    assert_gone(*seen["second"])


def test_many_requests_with_failures_leak_nothing():
    seen = {}

    async def scenario(origin):
        random.seed(7)
        proxy = await AuthProxy({f"u{i}": "pw" for i in range(20)}).start()
        try:
            sessions = [AsyncSession(proxy=proxy.url(f"u{i}"), timeout=10) for i in range(20)]
            sessions += [AsyncSession(timeout=10) for _ in range(20)]
            outcomes = {"ok": 0, "partial": 0, "timeout": 0, "cancelled": 0}

            async def one(index: int):
                session = sessions[index % len(sessions)]
                roll = random.random()
                if roll < 0.70:
                    response = await session.get(origin.url("/"))
                    assert response.status_code == 200
                    outcomes["ok"] += 1
                elif roll < 0.85:
                    try:
                        response = await session.get(
                            origin.url("/never-loads"), mode="full", timeout=0.6
                        )
                    except RequestTimeout:  # A busy machine: not even the document in time.
                        outcomes["timeout"] += 1
                    else:
                        outcomes["partial" if not response.complete else "ok"] += 1
                else:
                    try:
                        await session.get(origin.url("/hang"), timeout=0.3)
                    except RequestTimeout:
                        outcomes["timeout"] += 1

            tasks = [asyncio.ensure_future(one(index)) for index in range(400)]
            for task in random.sample(tasks, 40):
                asyncio.get_running_loop().call_later(random.random() * 3, task.cancel)
            results = await asyncio.gather(*tasks, return_exceptions=True)
            outcomes["cancelled"] = sum(isinstance(r, asyncio.CancelledError) for r in results)
            errors = [r for r in results if isinstance(r, Exception)]
            assert not errors, errors[:3]
            assert sum(outcomes.values()) == 400, outcomes
            assert min(outcomes.values()) > 0, outcomes
            engine = sessions[0]._engine
            seen["chromium"] = running(sessions[0])
            await settle(engine)
            assert engine.slots._value == engine.options.max_pages, "a tab slot leaked"
            await unaccounted_tabs(engine)
            assert engine.generation == 1, "Chromium was restarted during the run"
            assert engine.pages >= 360
            await asyncio.gather(*(session.close() for session in sessions))
        finally:
            await proxy.close()

    run(scenario)
    assert_gone(*seen["chromium"])


CHILD = """
import asyncio
from leanpage import AsyncSession

async def main():
    session = AsyncSession()
    response = await session.get({url!r})
    chromium = session._engine.chromium
    print(response.status_code, chromium.process.pid, chromium.profile_path, flush=True)
    if {linger!r}:
        await asyncio.sleep(120)

asyncio.run(main())
"""


def started_child(origin, *, linger: bool):
    process = python(CHILD.format(url=origin.url("/status/200"), linger=linger))
    status, pid, profile = process.stdout.readline().split(maxsplit=2)
    assert status == "200"
    return process, int(pid), Path(profile.strip())


@pytest.mark.child
def test_exit_without_close_cleans_up():
    with Served() as origin:
        process, pid, profile = started_child(origin, linger=False)
        assert process.wait(30) == 0
        assert_gone(pid, profile)


@pytest.mark.child
@pytest.mark.parametrize("how", ["kill", "terminate"])
def test_killed_process_leaves_nothing(how):
    """SIGKILL, an OOM kill, `systemctl stop` or a power cut give Python no chance to clean up."""
    with Served() as origin:
        process, pid, profile = started_child(origin, linger=True)
        assert profile.is_dir() and tree_alive(pid, profile)
        getattr(process, how)()  # SIGKILL / SIGTERM on POSIX, TerminateProcess on Windows.
        process.wait(10)
        if sys.platform.startswith("linux") or sys.platform == "darwin":
            assert_gone(pid, profile, patience=8)  # The watchdog does both, unaided.
            return
        # Elsewhere the OS kills the tree (Windows job object); the next start sweeps the profile.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and tree_alive(pid, profile):
            time.sleep(0.1)
        assert not tree_alive(pid, profile)
        assert profile.is_dir(), "expected the profile to wait for the sweep"
        grace, storage.GRACE = storage.GRACE, 0
        try:
            for _ in range(20):  # Files of the killed tree can stay locked for a moment.
                storage.sweep_stale(TEMP)
                if not profile.exists():
                    break
                time.sleep(0.2)
        finally:
            storage.GRACE = grace
        assert not profile.exists()


def test_sweep_spares_live_and_foreign_directories():
    live = storage.ProfileDirectory(TEMP)
    kept = storage.ProfileDirectory(TEMP, reclaim=False)  # cleanup=False: no lock, never swept.
    foreign = TEMP / "leanpage-not-ours"
    foreign.mkdir()
    (foreign / "data").write_text("x")
    dead = storage.ProfileDirectory(TEMP)
    dead._lock.close()  # What the OS does to a killed owner's lock.
    grace, storage.GRACE = storage.GRACE, 0
    try:
        removed = 0
        for _ in range(20):  # On Windows a scanner can hold a file just written for a moment.
            removed += storage.sweep_stale(TEMP)
            if not dead.path.exists():
                break
            time.sleep(0.2)
        assert removed == 1
        assert live.path.is_dir() and kept.path.is_dir() and foreign.is_dir()
        assert not dead.path.exists()
    finally:
        # A failure here must not leave directories that every later test then trips over.
        storage.GRACE = grace
        live.cleanup()
        kept.cleanup()
        shutil.rmtree(foreign, ignore_errors=True)
        shutil.rmtree(dead.path, ignore_errors=True)
    assert not profiles()


def test_a_second_start_repeats_no_probe_and_no_sweep(monkeypatch, tmp_path):
    # The User-Agent probe opens a renderer and loads a page; the sweep lists the whole
    # temp folder; the helper scan reads all of /proc. Once per process is enough, and the
    # scan only matters when we are PID 1 and adopt Chromium's crash handler.
    from leanpage import chromium as chromium_module

    probes, sweeps, scans = [], [], []
    probe, sweep = chromium_module.Chromium._probe_identity, storage.sweep_stale

    async def counted_probe(self):
        probes.append(1)
        return await probe(self)

    def counted_sweep(root):
        sweeps.append(root)
        return sweep(root)

    monkeypatch.setattr(chromium_module, "_IDENTITIES", {})
    monkeypatch.setattr(storage, "_SWEPT", {})
    monkeypatch.setattr(chromium_module.Chromium, "_probe_identity", counted_probe)
    monkeypatch.setattr(storage, "sweep_stale", counted_sweep)
    monkeypatch.setattr(chromium_module, "adopted_helpers", lambda *args: scans.append(1) or [])

    for _ in range(2):  # Two event loops: two engines, two Chromium starts.

        async def scenario(origin):
            async with AsyncSession() as session:
                assert (await session.get(origin.url("/"))).ok

        run(scenario)
    # One a build: a Chrome that updates itself between the two starts is another.
    assert len(probes) == len(chromium_module._IDENTITIES), chromium_module._IDENTITIES.keys()
    assert len(sweeps) == 1
    assert scans == ([1, 1] if os.getpid() == 1 else [])
