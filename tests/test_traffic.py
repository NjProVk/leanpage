"""What responses bring over the network: per response, per session, per proxy, a budget."""

import pytest

import leanpage.cdp as cdp_module
from helpers import Served, run
from leanpage import AsyncSession, ProxyPool, Session, TrafficLimitExceeded
from test_httpmode import needs_curl


def test_each_response_counts_the_bytes_it_brought():
    async def scenario(origin):
        async with AsyncSession() as session:
            fast = await session.get(origin.url("/"))
            raw = await session.get(origin.url("/?raw"), mode="raw")
            status = await session.get(origin.url("/?status"), mode="status")
        # The page, its script from the other host; headers included.
        assert fast.transferred > len(raw.content) + 100
        assert len(raw.content) < raw.transferred < len(raw.content) + 400
        assert 0 < status.transferred < 400

    run(scenario)


@needs_curl
def test_http_mode_counts_bytes_as_they_came():
    async def scenario(origin):
        async with AsyncSession() as session:
            response = await session.get(origin.url("/?http"), mode="http")
        assert len(response.content) < response.transferred < len(response.content) + 400

    run(scenario)


def test_stats_add_up_per_mode_and_the_budget_stops_new_requests():
    async def scenario(origin):
        async with AsyncSession(max_bytes=1) as session:
            first = await session.get(origin.url("/"), mode="raw")
            with pytest.raises(TrafficLimitExceeded, match="max_bytes is 1"):
                await session.get(origin.url("/again"))
            spent = session.stats()
        assert spent == {
            "requests": 1,
            "received": first.transferred,
            "max_bytes": 1,
            "left": 0,
            "modes": {"raw": first.transferred},
            "proxies": {"direct": {"requests": 1, "received": first.transferred}},
            "static_cache": None,
        }

    run(scenario)


def test_a_proxy_pool_records_what_each_proxy_carried():
    with Served(users={"user": "secret"}) as (origin, proxy):
        pool = ProxyPool([proxy.url("user")])
        with Session(proxy=pool) as session:
            response = session.get(origin.url("/"), mode="raw")
            spent = session.stats()
    [entry] = pool.stats()
    assert entry.received == response.transferred > 0
    assert spent["proxies"] == {entry.proxy: {"requests": 1, "received": entry.received}}
    assert "received" in pool.report().splitlines()[1]


def test_counting_bytes_parses_no_response_headers(monkeypatch):
    # responseReceived carries every header and the TLS details of every request; the
    # count comes from the small dataReceived and loadingFinished events instead.
    parsed = []
    real_loads = cdp_module.json.loads

    def loads(raw, *args, **kwargs):
        message = real_loads(raw, *args, **kwargs)
        parsed.append(message.get("method"))
        return message

    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/"))  # The browser is up before counting starts.
            monkeypatch.setattr(cdp_module.json, "loads", loads)
            page = await session.get(
                origin.url("/shop"), block_resources=(), block_urls=(), wait_until="load"
            )
        assert page.transferred > 1000
        assert "Network.loadingFinished" in parsed
        assert "Network.responseReceived" not in parsed

    run(scenario)
