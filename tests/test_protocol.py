"""The DevTools connection: events nobody listens for are dropped before they are parsed."""

import asyncio
import json
import os
import subprocess
import sys

from helpers import child_path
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


def test_events_of_tabs_nobody_listens_to_are_not_parsed(monkeypatch):
    parsed = []
    real_loads = json.loads

    def loads(raw, *args, **kwargs):
        parsed.append(raw)
        return real_loads(raw, *args, **kwargs)

    monkeypatch.setattr(cdp_module.json, "loads", loads)
    mine = '{"method":"Network.responseReceived","params":{"requestId":"1"},"sessionId":"A"}'
    other = '{"method":"Network.responseReceived","params":{"requestId":"2"},"sessionId":"B"}'
    # Not in the form Chromium writes: parsed, to be safe.
    odd = '{"method":"Network.responseReceived","sessionId":"B","params":{"requestId":"3"}}'

    async def scenario():
        seen = []
        connection = cdp_module.CDP(FakeSocket([other, mine, odd]), 5)
        connection.on("Network.responseReceived", seen.append, "A")
        await asyncio.wait_for(asyncio.shield(connection._reader), 5)
        assert seen == [{"requestId": "1"}]
        assert parsed == [mine, odd], "another tab's event is dropped unparsed"
        await connection.close()

    asyncio.run(scenario())


def test_importing_leaves_heavy_modules_until_they_are_used():
    # websockets alone took about 120 ms to import, with urllib.request, http.client and
    # email behind it; a session needs it only when its browser starts.
    code = (
        "import sys, leanpage; leanpage.Session; leanpage.AsyncSession; "
        "print(sorted(m for m in ('websockets', 'urllib.request', 'http.client', 'email') "
        "if m in sys.modules))"
    )
    env = os.environ | {"PYTHONPATH": child_path()}
    done = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True
    )
    assert done.stdout.strip() == "[]", done.stdout
