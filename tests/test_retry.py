"""Retry and RateLimit: the rules on their own, then through a session."""

import time

import pytest

from helpers import run
from leanpage import (
    AsyncSession,
    NavigationError,
    ProxyError,
    RateLimit,
    RequestTimeout,
    Retry,
)


def test_retry_rules():
    assert Retry.of(None).total == 0 and Retry.of(0).total == 0 and Retry.of(False).total == 0
    assert Retry.of(3).total == 3 and Retry.of(True).total == Retry().total
    custom = Retry(5, statuses={403}, methods={"get", "post"})
    assert Retry.of(custom) is custom
    assert custom.statuses == {403} and custom.methods == {"GET", "POST"}
    with pytest.raises(ValueError):
        Retry(total=-1)

    policy = Retry()
    assert policy.covers_error(RequestTimeout("x"))
    assert policy.covers_error(ProxyError("net::ERR_PROXY_CONNECTION_FAILED"))
    assert policy.covers_error(NavigationError("net::ERR_CONNECTION_RESET"))
    assert not policy.covers_error(NavigationError("net::ERR_CERT_AUTHORITY_INVALID"))
    assert not policy.covers_error(NavigationError("net::ERR_NAME_NOT_RESOLVED"))
    assert not policy.covers_error(ValueError("x"))
    assert not Retry(timeouts=False).covers_error(RequestTimeout("x"))
    assert not Retry(errors=False).covers_error(ProxyError("x"))


def test_pauses_grow_and_respect_the_server():
    policy = Retry(backoff=1.0, max_backoff=10.0)
    for attempt, ceiling in ((1, 1.0), (2, 2.0), (3, 4.0), (6, 10.0)):
        for _ in range(20):
            assert ceiling / 2 <= policy.pause(attempt) <= ceiling
    assert policy.pause(1, "7") == 7.0
    assert policy.pause(1, "999") == 10.0, "Retry-After is capped by max_backoff"
    assert policy.pause(1, "Wed, 21 Oct 2026 07:28:00 GMT") <= 1.0, "dates fall back to backoff"
    assert Retry(backoff=0).pause(3) == 0


def test_rate_limit_arithmetic():
    limit = RateLimit(10)  # One every 0.1 s.
    waits = [limit.reserve("a", 100.0) for _ in range(4)]
    assert waits == pytest.approx([0, 0.1, 0.2, 0.3])
    assert limit.reserve("b", 100.0) == 0, "hosts are paced separately"
    assert limit.reserve("a", 200.0) == 0, "an idle host starts fresh"

    bursty = RateLimit(10, burst=3)
    assert [bursty.reserve("a", 0.0) for _ in range(5)] == pytest.approx([0, 0, 0, 0.1, 0.2])
    assert RateLimit.of(None) is None and RateLimit.of(limit) is limit
    assert RateLimit.of(4).interval == 0.25
    with pytest.raises(ValueError):
        RateLimit(0)


def test_a_flaky_page_is_loaded_in_the_end():
    async def scenario(origin):
        fast = Retry(3, backoff=0.05)
        async with AsyncSession(retry=fast) as session:
            response = await session.get(origin.url("/flaky/first/2"))
            assert response.status_code == 200 and response.attempts == 3
            assert "ok after 2" in response.text

            # Attempts run out: the last answer comes back, nothing is raised.
            stubborn = await session.get(origin.url("/flaky/second/9"), retry=Retry(1, backoff=0))
            assert stubborn.status_code == 503 and stubborn.attempts == 2

            # A POST may have been delivered, so it is not repeated.
            posted = await session.post(origin.url("/flaky/third/1"), data={"a": "b"})
            assert posted.status_code == 503 and posted.attempts == 1
            assert origin.paths().count("/flaky/third/1") == 1

            # Unless you say so.
            allowed = Retry(2, backoff=0, methods={"GET", "POST"})
            again = await session.post(origin.url("/flaky/fourth/1"), json={}, retry=allowed)
            assert again.status_code == 200 and again.attempts == 2

            # 404 is an answer, not a failure.
            assert (await session.get(origin.url("/status/404"))).attempts == 1

        async with AsyncSession() as plain:
            once = await plain.get(origin.url("/flaky/fifth/1"))
            assert once.status_code == 503 and once.attempts == 1, "no retries unless asked"

    run(scenario)


def test_timeouts_are_retried_and_reported():
    async def scenario(origin):
        # Long enough for each attempt to open a new tab and reach the server, even on a slow
        # CI machine: the attempt that timed out does not leave its tab for the next one.
        async with AsyncSession(retry=Retry(1, backoff=0), timeout=2.5) as session:
            with pytest.raises(RequestTimeout) as raised:
                await session.get(origin.url("/hang"))
            assert "gave up after 2 attempts" in "".join(raised.value.__notes__)
            assert origin.paths().count("/hang") == 2
            with pytest.raises(RequestTimeout):
                await session.get(origin.url("/hang-once"), retry=Retry(1, timeouts=False))
            assert origin.paths().count("/hang-once") == 1

    run(scenario)


def test_retry_after_and_rate_limit_are_honoured():
    async def scenario(origin):
        async with AsyncSession(retry=Retry(2, backoff=0)) as session:
            started = time.perf_counter()
            response = await session.get(origin.url("/slow-down/a"))
            assert response.status_code == 200 and response.attempts == 2
            assert time.perf_counter() - started >= 1.0, "Retry-After: 1 was ignored"

        async with AsyncSession(rate_limit=10) as paced:
            await paced.get(origin.url("/status/200"))  # Start Chromium outside the timing.
            started = time.perf_counter()
            for _ in range(5):
                await paced.get(origin.url("/status/200"))
            assert time.perf_counter() - started >= 0.38, "five loads at 10/s span four intervals"

        shared = RateLimit(10)
        async with AsyncSession(rate_limit=shared) as one, AsyncSession(rate_limit=shared) as two:
            await one.get(origin.url("/status/200"))
            started = time.perf_counter()
            for session in (one, two, one, two):
                await session.get(origin.url("/status/200"))
            assert time.perf_counter() - started >= 0.28, "a shared limit is one budget"

    run(scenario)
