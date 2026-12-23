"""Where a proxy sends from: kept for a while, asked once at a time by all sessions."""

import asyncio
import time

import pytest

import leanpage.persona as persona
import leanpage.session as session_module
from helpers import run
from leanpage import AsyncSession
from test_httpmode import needs_curl

ZONE = "Intl.DateTimeFormat().resolvedOptions().timeZone"


def kept(service: str) -> tuple[float, dict]:
    """(seconds left, place) of the entry asked of `service`."""
    ((expires, place),) = [
        held for key, held in session_module._PLACES.items() if service in key[1]
    ]
    return expires - time.monotonic(), place


def test_a_place_is_kept_for_minutes_and_asked_again_after(monkeypatch):
    monkeypatch.delenv("LEANPAGE_PLACE_TTL", raising=False)

    async def scenario(origin):
        service = origin.url("/geo")
        monkeypatch.setenv("LEANPAGE_GEO_URL", service)
        for _ in range(2):
            async with AsyncSession(timezone="auto") as session:
                seen = await session.get(origin.url("/"), mode="fast", evaluate=ZONE)
                assert seen.result == "Asia/Tokyo"
        assert origin.paths().count("/geo") == 1
        left, place = kept(service)
        assert 250 < left <= 300 and place["timezone"] == "Asia/Tokyo"
        # A rotating gateway's next address is asked about once the place has expired.
        for key, (_, known) in tuple(session_module._PLACES.items()):
            if service in key[1]:
                session_module._PLACES[key] = (time.monotonic() - 1, known)
        async with AsyncSession(timezone="auto") as session:
            await session.get(origin.url("/"), mode="fast", evaluate=ZONE)
        assert origin.paths().count("/geo") == 2

    run(scenario)


def test_the_wait_for_the_place_is_in_the_timings(monkeypatch):
    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/delay/600/geo"))
        async with AsyncSession() as keeper:
            await keeper.start()  # The browser is up: the lookup is what takes the time.
            waited = []
            for _ in range(2):
                async with AsyncSession(timezone="auto") as session:
                    seen = await session.get(origin.url("/"), mode="fast", evaluate=ZONE)
                    assert seen.result == "Asia/Tokyo"
                    waited.append(seen.timings["place"])
        assert waited[0] >= 0.4, "the page waited for the answer"
        assert waited[1] < 0.05, "the second session knew the place"

    run(scenario)


def test_a_lookup_longer_than_the_request_s_timeout_does_not_use_it_up():
    def far(_proxy):
        time.sleep(1.2)
        return {"timezone": "Europe/Paris"}

    async def scenario(origin):
        async with AsyncSession() as keeper:
            await keeper.start()
            keeper._engine.http_templates = {}  # Known: a tab is taken during the lookup.
            async with AsyncSession(geo=far, timeout=1.0) as session:
                seen = await session.get(origin.url("/"), evaluate=ZONE)
        assert seen.result == "Europe/Paris"

    run(scenario)


def test_a_lookup_that_found_nothing_is_asked_again_sooner(monkeypatch):
    monkeypatch.setattr(persona, "GEO_SERVICES", ())  # Only the stand-in: nothing outside.

    async def scenario(origin):
        service = origin.url("/headers")  # It answers, without a place.
        monkeypatch.setenv("LEANPAGE_GEO_URL", service)
        async with AsyncSession(timezone="auto") as session:
            assert (await session.get(origin.url("/"), mode="fast")).status_code == 200
        left, place = kept(service)
        assert place == {} and 50 < left <= 60

    run(scenario)


def test_sessions_asking_at_once_share_one_lookup_that_a_cancel_does_not_stop(monkeypatch):
    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/delay/1500/geo"))
        async with AsyncSession() as keeper:
            await keeper.start()  # The browser is up: the lookup is what takes the time.
            sessions = [AsyncSession(timezone="auto") for _ in range(3)]
            try:
                first = asyncio.ensure_future(
                    sessions[0].get(origin.url("/"), mode="fast", evaluate=ZONE)
                )
                for _ in range(300):
                    if session_module._LOOKUPS:
                        break
                    await asyncio.sleep(0.01)
                assert session_module._LOOKUPS, "the first session's lookup is under way"
                others = [
                    asyncio.ensure_future(s.get(origin.url("/"), mode="fast", evaluate=ZONE))
                    for s in sessions[1:]
                ]
                await asyncio.sleep(0.2)
                first.cancel()  # The session that started the lookup gives up.
                seen = await asyncio.gather(*others)
                assert [response.result for response in seen] == ["Asia/Tokyo"] * 2
                with pytest.raises(asyncio.CancelledError):
                    await first
            finally:
                for session in sessions:
                    await session.close()
        assert origin.paths().count("/delay/1500/geo") == 1

    run(scenario)


def test_a_function_gives_the_place_without_asking_a_service(monkeypatch):
    given: list = []

    def nearby(proxy):  # A local database, read in a thread.
        given.append(proxy)
        return {"timezone": "Europe/Berlin", "country": "DE", "latitude": 52.5, "longitude": 13.4}

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        for _ in range(2):
            async with AsyncSession(geo=nearby) as session:
                seen = await session.get(origin.url("/"), mode="fast", evaluate=ZONE)
                assert seen.result == "Europe/Berlin"
                echo = (await session.get(origin.url("/headers"))).json()
                assert echo["headers"]["accept-language"].startswith("de-DE")
        assert given == [None], "asked once for the direct connection, then known"
        assert origin.paths().count("/geo") == 0

    run(scenario)


def test_a_function_that_gives_nothing_or_fails_leaves_it_to_the_services(monkeypatch):
    async def unknown(proxy):  # A coroutine function is awaited.
        return None

    def broken(proxy):
        raise OSError("no database")

    async def scenario(origin):
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        for lookup in (unknown, broken):
            async with AsyncSession(geo=lookup) as session:
                seen = await session.get(origin.url("/"), mode="fast", evaluate=ZONE)
                assert seen.result == "Asia/Tokyo"
        assert origin.paths().count("/geo") == 2, "once for each function: places are its own"

    run(scenario)
    with pytest.raises(ValueError, match="geo takes"):
        AsyncSession(geo="Europe/Berlin")


@needs_curl
def test_a_geo_function_that_never_answers_holds_no_request(monkeypatch):
    # The request has its tab already, and its time stands still while the place is waited for.
    monkeypatch.setattr(session_module, "_PLACE_TIMEOUT", 0.5)

    async def scenario(origin) -> None:
        monkeypatch.setenv("LEANPAGE_GEO_URL", origin.url("/geo"))
        over = asyncio.Event()

        async def never(proxy):
            await over.wait()

        async with AsyncSession() as keeper, AsyncSession(geo=never, timeout=2) as session:
            await keeper.get(origin.url("/headers"), mode="http")  # Its headers are known.
            request = asyncio.ensure_future(session.get(origin.url("/")))
            done, _ = await asyncio.wait({request}, timeout=6)
            ended = bool(done)
            if not ended:  # Nor does it end with its session.
                await session.close()
                done, _ = await asyncio.wait({request}, timeout=2)
                over.set()
                await asyncio.wait({request}, timeout=5)
                pytest.fail(f"timeout=2, and no end after 6 s; after close(): {bool(done)}")
            assert request.result().status_code == 200

    run(scenario)
