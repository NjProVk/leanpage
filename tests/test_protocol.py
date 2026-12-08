"""The DevTools connection: events nobody listens for are dropped before they are parsed."""

import asyncio
import json

from leanpage import cdp as cdp_module


class FakeSocket:
    def __init__(self, messages):
        self.messages = messages

    def __aiter__(self):
        return self._each()

    async def _each(self):
        for message in self.messages:
            yield message
            await asyncio.sleep(0)

    async def send(self, _data):
        pass

    async def close(self):
        pass


def test_unwanted_events_are_not_parsed(monkeypatch):
    parsed = []
    real_loads = json.loads

    def loads(raw, *args, **kwargs):
        parsed.append(raw)
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(cdp_module.json, "loads", loads)
    wanted = '{"method":"Page.lifecycleEvent","params":{"name":"load"},"sessionId":"S"}'
    unwanted = '{"method":"Network.requestWillBeSent","params":{"requestId":"1"},"sessionId":"S"}'
    reply = '{"id":7,"result":{}}'

    async def scenario():
        seen = []
        connection = cdp_module.CDP(FakeSocket([unwanted, wanted, unwanted, reply]), 5)
        remove = connection.on("Page.lifecycleEvent", seen.append, "S")
        await asyncio.wait_for(asyncio.shield(connection._reader), 5)
        assert seen == [{"name": "load"}]
        assert parsed == [wanted, reply], "the network events must be dropped unparsed"
        remove()
        assert "Page.lifecycleEvent" not in connection._wanted
        await connection.close()

    asyncio.run(scenario())
