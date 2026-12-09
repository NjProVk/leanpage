"""OpenTelemetry spans for requests, recorded in memory (needs opentelemetry-sdk)."""

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind, StatusCode  # noqa: E402

import leanpage.integrations.otel as otel  # noqa: E402
from helpers import closed_port, run  # noqa: E402
from leanpage import AsyncSession, RequestTimeout  # noqa: E402
from servers import AuthProxy  # noqa: E402


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otel, "_tracer", lambda: provider.get_tracer("leanpage"))
    yield exporter
    provider.shutdown()


def test_a_span_per_request(spans):
    async def scenario(origin):
        async with AsyncSession() as session:
            await session.get(origin.url("/"))
            await session.get(origin.url("/status/404"), mode="raw")
        loaded, missing = spans.get_finished_spans()
        assert loaded.name == "GET" and loaded.kind == SpanKind.CLIENT
        assert loaded.status.status_code == StatusCode.UNSET
        found = dict(loaded.attributes)
        assert found["http.request.method"] == "GET"
        assert found["url.full"] == origin.url("/")
        assert found["http.response.status_code"] == 200
        assert found["leanpage.mode"] == "fast"
        assert found["leanpage.transferred"] > 0
        assert found["leanpage.retries"] == 0
        assert "leanpage.blocked" not in found and "leanpage.proxy" not in found
        assert missing.attributes["leanpage.mode"] == "raw"
        assert missing.attributes["http.response.status_code"] == 404
        assert missing.status.status_code == StatusCode.ERROR

    run(scenario)


def test_proxies_and_credentials_stay_out_of_spans(spans):
    async def scenario(origin):
        proxy = await AuthProxy({"anna": "secret-pw"}).start()
        try:
            async with AsyncSession(proxy=proxy.url("anna")) as session:
                await session.get(origin.url("/").replace("://", "://user:url-pw@"))
        finally:
            await proxy.close()
        (span,) = spans.get_finished_spans()
        assert span.attributes["leanpage.proxy"] == f"127.0.0.1:{proxy.port}"
        assert "url-pw" not in span.attributes["url.full"]
        everything = repr(dict(span.attributes))
        assert "secret-pw" not in everything and "anna" not in everything

    run(scenario)


def test_failures_end_the_span_with_an_error(spans):
    async def scenario(origin):
        async with AsyncSession(timeout=5) as session:
            with pytest.raises(Exception) as raised:
                await session.get(f"http://127.0.0.1:{closed_port()}/")
        (span,) = spans.get_finished_spans()
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes["error.type"] == type(raised.value).__name__
        assert any(event.name == "exception" for event in span.events)
        assert not isinstance(raised.value, RequestTimeout), "refused, not slow"

    run(scenario)


def test_nothing_changes_without_opentelemetry(monkeypatch):
    async def request(session, method, url, **options):
        return method

    monkeypatch.setattr(otel, "_available", lambda: False)
    assert otel.traced(request) is request
    assert AsyncSession.request.__wrapped__, "installed here: requests are traced"
