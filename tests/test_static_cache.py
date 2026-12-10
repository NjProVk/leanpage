"""A static cache shared by sessions: only files that never change, per proxy, per site."""

import pytest

from helpers import Served, run
from leanpage import AsyncSession, Session, StaticCache
from leanpage.staticcache import keepable

RAN = "Object.assign({}, document.documentElement.dataset)"


def test_only_files_that_never_change_are_kept():
    year = "public, max-age=31536000"
    assert keepable(200, {"cache-control": year}) == 31536000.0
    assert keepable(200, {"cache-control": "max-age=60, immutable"}) == 60.0
    assert keepable(200, {"cache-control": "max-age=3600"}) is None
    assert keepable(200, {"cache-control": year + ", private"}) is None
    assert keepable(200, {"cache-control": "no-store, immutable"}) is None
    assert keepable(200, {"cache-control": year, "set-cookie": "a=1"}) is None
    assert keepable(200, {"cache-control": year, "vary": "Accept-Encoding"}) == 31536000.0
    assert keepable(200, {"cache-control": year, "vary": "Cookie"}) is None
    assert keepable(206, {"cache-control": year}) is None


def test_sessions_share_files_that_never_change():
    async def scenario(origin):
        cache = StaticCache(max_mb=8)
        async with AsyncSession(static_cache=cache) as first:
            cold = await first.get(origin.url("/static/page"), mode="full", evaluate=RAN)
        async with AsyncSession(static_cache=cache) as second:
            warm = await second.get(origin.url("/static/page"), mode="full", evaluate=RAN)
            spent = second.stats()["static_cache"]
        assert cold.result == warm.result == {"app": "ran", "live": "ran", "mine": "ran"}
        assert origin.paths().count("/static/app.js") == 1  # The second came from memory.
        assert origin.paths().count("/static/style.css") == 1
        assert origin.paths().count("/static/live.js") == 2  # no-cache: always asked for.
        assert origin.paths().count("/static/mine.js") == 2  # private: never shared.
        assert warm.transferred < cold.transferred
        assert spent["hits"] == 2 and spent["files"] == 2 and spent["saved"] > 0

    run(scenario)


def test_files_are_not_shared_across_proxies():
    with Served(users={"user": "secret"}) as (origin, proxy):
        cache = StaticCache()
        with Session(static_cache=cache) as direct:
            direct.get(origin.url("/static/page"), mode="full")
        with Session(static_cache=cache, proxy=proxy.url("user")) as proxied:
            proxied.get(origin.url("/static/page"), mode="full")
    assert origin.paths().count("/static/app.js") == 2
    assert cache.stats()["files"] == 4  # style and app, once per proxy.


def test_static_cache_takes_true_or_a_cache():
    with pytest.raises(TypeError, match="static_cache takes True or a StaticCache"):
        AsyncSession(static_cache="yes")
    with pytest.raises(ValueError):
        StaticCache(max_mb=0)


def test_the_cache_holds_what_max_mb_says_in_memory():
    # Bodies are kept as base64, a third larger than the files: that is what counts.
    cache = StaticCache(max_mb=1)
    for name in ("a", "b", "c"):
        cache.put(("direct", "site", name), {}, b"x" * 400_000, 3600)
    held = sum(len(entry.body) for entry in cache._entries.values())
    assert held <= 1_000_000, held
