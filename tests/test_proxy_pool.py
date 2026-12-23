"""ProxyPool: who gets picked, who has to rest, and how a session rotates through it."""

import asyncio

import pytest

import leanpage
from helpers import Served, closed_port, run
from leanpage import AsyncSession, ProxyError, ProxyPool, Session
from leanpage import engine as engine_module
from leanpage import session as session_module
from leanpage.proxy import Proxy
from servers import AuthProxy


@pytest.fixture
def configure():
    """`leanpage.configure` for one test; the engine options are restored afterwards."""
    saved = engine_module.options()
    yield leanpage.configure
    engine_module._options = saved


def frozen(pool: ProxyPool) -> list[float]:
    """Give the pool a clock the test controls."""
    now = [1000.0]
    pool._clock = lambda: now[0]
    return now


def picks(pool: ProxyPool, count: int, tried=()) -> list[str]:
    return [pool._pick(tried).host for _ in range(count)]


def test_round_robin_and_formats():
    pool = ProxyPool(["http://u:p@a:1", "b:2:user:pass", "user:pass@c:3", "http://u:p@a:1"])
    assert len(pool) == 3, "the same proxy twice is one proxy"
    assert picks(pool, 7) == ["a", "b", "c", "a", "b", "c", "a"]
    labels = [entry.proxy for entry in pool.stats()]
    assert labels == ["u@a:1", "user@b:2", "user@c:3"]
    assert not any("pass" in label or ":p@" in label for label in labels), "no passwords"
    pool.remove("user@b:2")
    pool.remove("user:pass@c:3")
    assert len(pool) == 1 and picks(pool, 2) == ["a", "a"]
    with pytest.raises(ValueError):
        ProxyPool(["ftp://user:pw@h:1080"])
    with pytest.raises(ValueError):
        ProxyPool(["a:1"], strategy="fastest")
    with pytest.raises(ProxyError):
        ProxyPool()._pick()


def test_a_retry_avoids_proxies_already_tried():
    pool = ProxyPool(["a:1", "b:2", "c:3"])
    first = pool._pick()
    second = pool._pick([first])
    third = pool._pick([first, second])
    assert {first.host, second.host, third.host} == {"a", "b", "c"}
    # Everything was tried: go round again rather than fail.
    assert pool._pick([first, second, third]).host in {"a", "b", "c"}


def test_failing_proxy_rests_then_is_on_probation():
    pool = ProxyPool(["a:1", "b:2"], max_failures=2, cooldown=60)
    now = frozen(pool)
    bad = Proxy.lenient("a:1")
    pool._report(bad, False)
    assert pool.available == 2, "one failure is not enough"
    pool._report(bad, False)
    assert pool.available == 1
    assert picks(pool, 3) == ["b", "b", "b"], "a resting proxy is skipped"
    assert pool.stats()[0].resting == 60 and pool.stats()[0].failed == 2

    now[0] += 61
    assert pool.available == 2 and "a" in picks(pool, 2)
    pool._report(bad, False)  # On probation: a single failure sends it back, for longer.
    assert pool.stats()[0].resting == 120
    now[0] += 121
    pool._report(bad, False)
    assert pool.stats()[0].resting == 240
    for _ in range(5):
        now[0] += 1000
        pool._report(bad, False)
    assert pool.stats()[0].resting == 480, "rests are capped at eight times the cooldown"

    now[0] += 1000
    pool._report(bad, True, 0.5)
    pool._report(bad, False)
    assert pool.available == 2, "a success clears the record"
    assert pool.stats()[0].succeeded == 1 and pool.stats()[0].average_seconds == 0.5


def test_when_all_rest_the_one_due_back_first_is_used():
    pool = ProxyPool(["a:1", "b:2"], max_failures=1, cooldown=60)
    now = frozen(pool)
    pool._report(Proxy.lenient("a:1"), False)
    now[0] += 10
    pool._report(Proxy.lenient("b:2"), False)
    assert pool.available == 0
    assert picks(pool, 2) == ["a", "a"], "never a direct connection, never a deadlock"


def test_random_strategy_and_file(tmp_path):
    listing = tmp_path / "proxies.txt"
    listing.write_text("# my proxies\n\na:1\n  b:2:user:pw  \nhttp://c:3\n", encoding="utf-8")
    pool = ProxyPool.from_file(listing, strategy="random", max_failures=1)
    assert len(pool) == 3
    frozen(pool)
    pool._report(Proxy.lenient("a:1"), False)
    seen = set(picks(pool, 60))
    assert seen == {"b", "c"}, "random picks only among proxies that are not resting"


def test_session_rotates_and_routes_around_bad_proxies():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw", "boris": "pw"}).start()
        try:
            good = {f"anna@127.0.0.1:{proxy.port}", f"boris@127.0.0.1:{proxy.port}"}
            pool = ProxyPool(
                [
                    f"http://127.0.0.1:{closed_port()}",  # Down.
                    f"http://anna:WRONG@127.0.0.1:{proxy.port}",  # Rejected credentials.
                    proxy.url("anna"),
                    proxy.url("boris"),
                ],
                max_failures=2,
                cooldown=300,
            )
            async with AsyncSession(proxy=pool, retry=3, timeout=15) as session:
                responses = [await session.get(origin.url("/headers")) for _ in range(12)]
                assert all(response.status_code == 200 for response in responses)
                assert {response.proxy for response in responses} == good
                used = {response.json()["headers"]["x-proxy-user"] for response in responses}
                assert used == {"anna", "boris"}
                assert max(response.attempts for response in responses) > 1, "bad ones were tried"
                assert all(response.attempts == 1 for response in responses[-4:]), (
                    "resting proxies are no longer tried"
                )
                down, rejected, anna, boris = pool.stats()
                assert down.resting > 0 and down.succeeded == 0 and down.failed == 2
                assert rejected.resting > 0 and rejected.failed == 2
                assert anna.succeeded + boris.succeeded == 12
                assert anna.resting == boris.resting == 0 and anna.average_seconds > 0
                assert pool.available == 2

                # Every proxy is an identity of its own: separate cookie jars.
                await session.get(origin.url("/cookie"))
                await session.get(origin.url("/cookie"))
                cookies = await session.get_cookies()
                assert len({cookie["value"] for cookie in cookies}) == 2
        finally:
            await proxy.close()

    run(scenario)


def test_without_retry_a_bad_proxy_is_an_error_and_is_counted():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw"}).start()
        try:
            listed = [f"http://127.0.0.1:{closed_port()}", proxy.url("anna")]
            pool = ProxyPool(listed, max_failures=1)
            async with AsyncSession(proxy=pool, timeout=15) as session:
                with pytest.raises(ProxyError):
                    await session.get(origin.url("/"))
                assert (await session.get(origin.url("/"))).proxy.startswith("anna@")
                refused = await session.get(origin.url("/status/429"))
                assert refused.status_code == 429 and refused.proxy.startswith("anna@")
            down, anna = pool.stats()
            assert (down.failed, down.succeeded) == (1, 0) and down.resting > 0
            assert (anna.failed, anna.succeeded) == (1, 1), "a 429 counts against its proxy"
        finally:
            await proxy.close()

    run(scenario)


def test_a_proxy_that_wants_a_login_nobody_gave_is_left_for_the_next_one():
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "pw"}).start()
        try:
            pool = ProxyPool([proxy.url(), proxy.url("anna")], max_failures=1)
            async with AsyncSession(proxy=pool, retry=1) as session:
                page = await session.get(origin.url("/headers"))
                assert page.status_code == 200 and page.attempts == 2
            unknown, anna = pool.stats()
            assert unknown.failed == 1 and unknown.resting > 0
            assert unknown.last_error.startswith("ProxyError") and "407" in unknown.last_error
            assert (anna.succeeded, anna.failed) == (1, 0)
            for mode in ("fast", "full", "raw", "status"):  # The same whatever is loaded.
                async with AsyncSession(proxy=proxy.url(), mode=mode) as session:
                    with pytest.raises(ProxyError, match=r"wants a login \(407\)"):
                        await session.get(origin.url("/headers"))
            async with AsyncSession(proxy=proxy.url("anna")) as session:
                page = await session.get(origin.url("/login"))
                assert page.status_code == 401, "a site that wants one is a page all the same"
        finally:
            await proxy.close()

    run(scenario)


def test_large_pool_keeps_a_bounded_number_of_contexts(monkeypatch):
    monkeypatch.setattr(session_module, "_MAX_CONTEXTS", 2)

    async def scenario(origin):
        users = {f"user{index}": "pw" for index in range(5)}
        proxy = await AuthProxy(users).start()
        try:
            async with AsyncSession(proxy=[proxy.url(user) for user in users]) as session:
                for _ in range(10):
                    response = await session.get(origin.url("/headers"))
                    assert response.status_code == 200
                    assert len(session._contexts) <= 2
                served = {user for user, _, _ in proxy.served}
                assert served == set(users), "every proxy was still used"
        finally:
            await proxy.close()

    run(scenario)


def test_blocking_session_with_a_pool():
    with Served({"anna": "pw"}) as (origin, proxy):
        pool = ProxyPool([f"http://127.0.0.1:{closed_port()}", proxy.url("anna")])
        with Session(proxy=pool, retry=2, timeout=15) as session:
            response = session.get(origin.url("/headers"))
            assert response.status_code == 200 and response.proxy.startswith("anna@")


def test_picking_from_a_large_pool_does_not_walk_it_all():
    pool = ProxyPool([f"http://10.0.{n // 250}.{n % 250}:8080" for n in range(5000)])
    looked = 0
    real = pool._states.__class__.__getitem__

    class Counting(list):
        def __getitem__(self, index):
            nonlocal looked
            looked += 1
            return real(self, index)

    pool._states = Counting(pool._states)
    seen = [pool._pick() for _ in range(100)]
    assert len(set(seen)) == 100, "round robin"
    assert looked < 1000, f"{looked} proxies looked at for 100 picks"


class _Anyone(dict):
    """Every user name logs in with "pw": a gateway takes any session id."""

    def get(self, user, default=None):
        return "pw"


def test_a_sticky_pool_replaces_identities_that_are_turned_away():
    pool = ProxyPool.sticky("http://user-session-{id}:pw@gw.test:7777", 3)
    first, second, third = (pool._pick() for _ in range(3))
    assert len({first.username, second.username, third.username}) == 3
    pool._report(first, False, status=403)
    seen, gone = pool.retired_since(0)
    assert gone == [first] and seen == 1 and len(pool) == 3
    assert first not in [state.proxy for state in pool._states], "a new id took its place"
    pool._report(second, True, status=200)
    assert pool.retired_since(seen) == (1, [])
    with pytest.raises(ValueError, match="needs \\{id\\}"):
        ProxyPool.sticky("http://gw.test:7777", 2)


def test_sessions_drop_the_cookies_of_replaced_identities():
    async def scenario(origin):
        proxy = await AuthProxy(_Anyone()).start()
        try:
            gateway = f"http://flagged{{id}}:pw@127.0.0.1:{proxy.port}"
            pool = ProxyPool.sticky(gateway, 2)
            judged = []

            def turned_away(response):
                judged.append(response.url)
                return "own-rule" if "denied" in response.text else None

            async with AsyncSession(proxy=pool, detect_blocks=turned_away) as session:
                await session.get(origin.url("/headers"))
                await session.get(origin.url("/headers"))
                assert len(session._contexts) == 2
                answer = await session.get(origin.url("/denied-page"))
                assert answer.blocked == "own-rule" and judged
                assert len(session._contexts) == 1, "the refused identity's context is gone"
                assert pool.retired_since(0)[0] == 1
            with pytest.raises(ValueError, match="detect_blocks"):
                AsyncSession(detect_blocks="yes")
        finally:
            await proxy.close()

    run(scenario)


def test_a_session_keeps_nothing_of_the_proxies_of_a_browser_that_was_replaced(
    configure, monkeypatch
):
    monkeypatch.setattr(session_module, "_MAX_CONTEXTS", 4)
    configure(proxy_relay=True, recycle_after=3)  # Each relay listens on a port of its own.
    users = {f"u{n}": "pw" for n in range(12)}

    async def scenario(origin):
        proxy = await AuthProxy(users).start()
        try:
            async with AsyncSession(proxy=[proxy.url(user) for user in users]) as session:
                for _ in users:
                    await session.get(origin.url("/cookie"))
                assert session._engine.generation >= 3
                assert set(session._relays) == set(session._contexts)
                assert session._used == set(session._contexts.values())
                assert len(session._carried) <= 4, "cookies of more proxies than it keeps"
                assert not session._busy and not session._going
        finally:
            await proxy.close()

    run(scenario)


def test_a_request_cancelled_in_the_queue_leaves_no_relay(configure):
    configure(proxy_relay=True, max_pages=1)
    users = {"first": "pw", "second": "pw"}

    async def scenario(origin):
        proxy = await AuthProxy(users).start()
        try:
            async with AsyncSession(proxy=[proxy.url(user) for user in users]) as session:
                slow = asyncio.ensure_future(session.get(origin.url("/delay/1500/headers")))
                while not session._contexts:
                    await asyncio.sleep(0.02)
                queued = asyncio.ensure_future(session.get(origin.url("/headers")))
                await asyncio.sleep(0.3)
                assert len(session._relays) == 2, "made ahead of its turn"
                queued.cancel()
                await asyncio.gather(queued, return_exceptions=True)
                assert len(session._relays) == 1
                assert (await slow).status_code == 200
        finally:
            await proxy.close()

    run(scenario)


def test_a_session_keeps_no_relay_of_a_proxy_it_is_through_with(monkeypatch):
    # An HTTP proxy with a login goes through a relay, which listens on a port of its own.
    monkeypatch.setattr(session_module, "_MAX_CONTEXTS", 2)
    saved = engine_module.options()
    leanpage.configure(proxy_relay=True)
    users = {f"u{n}": "pw" for n in range(6)}

    async def scenario(origin):
        proxy = await AuthProxy(users).start()
        try:
            async with AsyncSession(proxy=[proxy.url(user) for user in users]) as session:
                for _ in range(8):
                    await session.get(origin.url("/status/200"), mode="status")
                assert len(session._contexts) == len(session._relays) == 2
            proxy.users = _Anyone()  # A gateway takes every identity.
            gateway = f"http://user-{{id}}:pw@127.0.0.1:{proxy.port}"
            async with AsyncSession(proxy=ProxyPool.sticky(gateway, size=2)) as session:
                for _ in range(6):  # Turned away each time: a new identity takes over.
                    await session.get(origin.url("/status/403"), mode="status")
                assert len(session._relays) <= 2
        finally:
            await proxy.close()

    try:
        run(scenario)
    finally:
        engine_module._options = saved
