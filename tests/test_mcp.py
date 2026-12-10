"""leanpage mcp: the Model Context Protocol over stdio, its tools, and its safety defaults."""

import asyncio
import base64
import importlib.util
import json
import os
import queue
import subprocess
import sys
import threading

import pytest

from helpers import TEMP, Served, child_path, run
from leanpage import AsyncSession
from leanpage.mcp import LEGACY_VERSIONS, MODERN_VERSIONS, Server, checked_address, fence
from leanpage.response import Response

MODERN = {
    "io.modelcontextprotocol/protocolVersion": MODERN_VERSIONS[0],
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}


def test_the_protocol_without_a_browser():
    async def scenario():
        server = Server()
        hello = await server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
        )
        assert hello["result"]["protocolVersion"] == "2025-06-18"
        assert hello["result"]["capabilities"] == {"tools": {"listChanged": False}}
        assert hello["result"]["serverInfo"]["name"] == "leanpage"
        old = await server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize",
             "params": {"protocolVersion": "2020-01-01"}}
        )  # fmt: skip
        assert old["result"]["protocolVersion"] == LEGACY_VERSIONS[0], "our latest, to decline"
        assert (
            await server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
        )
        assert (await server.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"}))["result"] == {}
        tools = await server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        names = [tool["name"] for tool in tools["result"]["tools"]]
        assert names == [
            "fetch", "extract", "links", "site_urls", "screenshot",
            "page_open", "page_outline", "page_act", "page_read", "page_close",
        ]  # fmt: skip
        assert all(tool["inputSchema"]["type"] == "object" for tool in tools["result"]["tools"])
        missing = await server.handle({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})
        assert missing["error"]["code"] == -32601
        unknown = await server.handle(
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "nope"}}
        )
        assert unknown["error"]["code"] == -32602

        # Requests of the stateless revision carry their version in _meta.
        found = await server.handle(
            {"jsonrpc": "2.0", "id": 8, "method": "server/discover", "params": {"_meta": MODERN}}
        )
        assert found["result"]["resultType"] == "complete"
        assert set(found["result"]["supportedVersions"]) == {*MODERN_VERSIONS, *LEGACY_VERSIONS}
        assert found["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "leanpage"
        listed = await server.handle(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {"_meta": MODERN}}
        )
        assert listed["result"]["resultType"] == "complete" and listed["result"]["tools"]
        wrong = await server.handle(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list",
             "params": {"_meta": MODERN | {"io.modelcontextprotocol/protocolVersion": "1900-01-01"}}}
        )  # fmt: skip
        assert wrong["error"]["code"] == -32022
        assert wrong["error"]["data"]["requested"] == "1900-01-01"
        assert MODERN_VERSIONS[0] in wrong["error"]["data"]["supported"]
        batch = await server.handle([{"jsonrpc": "2.0", "id": 11, "method": "ping"}])
        assert batch == [{"jsonrpc": "2.0", "id": 11, "result": {}}]
        garbage = await server.handle({"jsonrpc": "2.0", "id": 12})
        assert garbage["error"]["code"] == -32600
        await server.close()

    asyncio.run(scenario())


def test_private_addresses_are_refused_unless_allowed():
    async def scenario():
        for url in (
            "http://127.0.0.1:8000/",
            "http://localhost/admin",
            "http://app.localhost/",
            "http://10.1.2.3/",
            "http://192.168.0.1/",
            "http://172.20.0.5/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://100.64.0.1/",
            "http://0.0.0.0/",
            "file:///etc/passwd",
            "ftp://example.com/",
            "http:///nohost",
        ):
            with pytest.raises(ValueError):
                await checked_address(url)
        assert await checked_address("https://93.184.215.14/x") == "https://93.184.215.14/x"
        assert await checked_address("http://127.0.0.1/", allow_private=True)

        server = Server()  # The refusal comes before any browser starts.
        refused = await server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "fetch", "arguments": {"url": "http://127.0.0.1:9/"}}}
        )  # fmt: skip
        assert refused["result"]["isError"] is True
        assert "private" in refused["result"]["content"][0]["text"]
        assert server._session is None
        await server.close()

    asyncio.run(scenario())


def test_pages_can_be_fenced_off_from_addresses():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open() as page:
                await fence(page, ["*/pixel.png"])
                await page.goto(origin.url("/picture"), wait_until="load")
                assert await page.title() == "no image"

    run(scenario)


def test_tools_read_pages_without_their_hidden_text():
    async def scenario(origin):
        server = Server(allow_private=True)

        async def use(name, **arguments):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            message["params"] = {"name": name, "arguments": arguments}
            reply = await server.handle(message)
            assert "result" in reply, reply
            return reply["result"]

        try:
            seen = await use("fetch", url=origin.url("/sneaky"))
            text = seen["content"][0]["text"]
            assert not seen.get("isError") and "# Visible title" in text, text
            assert "Visible text with [a link]" in text and "IGNORE" not in text
            assert text.startswith(f"URL: {origin.url('/sneaky')}\nTitle: Sneaky\n")
            raw = (await use("fetch", url=origin.url("/sneaky"), render=False))["content"][0]
            # Without rendering, what the HTML itself hides is left out; CSS rules are unknown.
            for gone in ("one", "three", "four", "six", "eight"):
                assert f"IGNORE {gone}" not in raw["text"]
            plain = (await use("fetch", url=origin.url("/sneaky"), format="text"))["content"][0]
            assert "Visible text with a link." in plain["text"] and "IGNORE" not in plain["text"]
            short = await use("fetch", url=origin.url("/article"), max_chars=300)
            assert "[Cut at 300 characters" in short["content"][0]["text"]
            asked = await use("fetch", url=origin.url("/article"), query="price table")
            assert "| Pear | 1.20 |" in asked["content"][0]["text"]

            data = await use("extract", url=origin.url("/article"), spec={"title": "h1"})
            assert data["structuredContent"] == {"title": "Pears & apples"}
            assert json.loads(data["content"][0]["text"]) == {"title": "Pears & apples"}
            wrong = await use("extract", url=origin.url("/article"), spec={"title": 5})
            assert wrong["isError"] and "spec" in wrong["content"][0]["text"]
            links = await use("links", url=origin.url("/article"), internal=True)
            assert origin.url("/shop?x=1") in links["content"][0]["text"].splitlines()
            urls = await use("site_urls", url=origin.url("/site/"), links=False)
            assert len(urls["content"][0]["text"].splitlines()) == 6

            shot = await use("screenshot", url=origin.url("/tall"))
            image = shot["content"][0]
            assert image["type"] == "image" and image["mimeType"] == "image/png"
            assert base64.b64decode(image["data"])[:4] == b"\x89PNG"

            opened = await use("page_open", url=origin.url("/locators"))
            body = opened["content"][0]["text"]
            page = opened["structuredContent"]["page"]
            assert '@e3 button "Close dialog"' in body and "Decor" not in body
            acted = await use("page_act", page=page, action="click", target="@e3")
            assert not acted.get("isError") and "@e1 link" in acted["content"][0]["text"]
            filled = await use("page_act", page=page, action="fill", target="e4", text="me@x.org")
            assert 'value="me@x.org"' in filled["content"][0]["text"], "a ref without @ works"
            read = await use("page_read", page=page, max_chars=2000)
            assert "closed" in read["content"][0]["text"]
            pressed = await use("page_act", page=page, action="press", key="Tab")
            assert not pressed.get("isError")
            bad = await use("page_act", page=page, action="click", target="@e99")
            assert bad["isError"] and "outline" in bad["content"][0]["text"]
            outline = await use("page_outline", page=page)
            assert outline["content"][0]["text"].count("@e") >= 8
            snap = await use("screenshot", page=page)
            assert snap["content"][0]["type"] == "image"
            closed = await use("page_close", page=page)
            assert not closed.get("isError")
            gone = await use("page_read", page=page)
            assert gone["isError"] and "page_open" in gone["content"][0]["text"]
        finally:
            await server.close()

    run(scenario)


def test_a_page_a_click_led_to_is_read_with_its_late_stylesheet():
    async def scenario(origin):
        server = Server(allow_private=True)

        async def use(name, **arguments):
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            message["params"] = {"name": name, "arguments": arguments}
            reply = await server.handle(message)
            assert "result" in reply and not reply["result"].get("isError"), reply
            return reply["result"]

        try:
            opened = await use("page_open", url=origin.url("/to-hidden"))
            page = opened["structuredContent"]["page"]
            await use("page_act", page=page, action="click", target="#go")
            # The stylesheet that hides one paragraph is still on its way (1.5 s).
            text = (await use("page_read", page=page))["content"][0]["text"]
            assert "Shown paragraph for every visitor." in text, text
            for hidden in ("Gone by", "Hidden from readers", "Transparent", "Not displayed"):
                assert hidden not in text, text
        finally:
            await server.close()

    run(scenario)


class FakeSession:
    """Answers every address with the same HTML, without a browser."""

    def __init__(self, html: str, content_type: str = "text/html", body=None):
        self.html, self.content_type, self.body = html, content_type, body

    async def get(self, url, **options):
        headers = {"content-type": self.content_type}
        return Response(url, 200, headers, self.html, 0.0, mode="raw", body=self.body)

    async def close(self):
        pass


def fake_server(monkeypatch, html: str, **response) -> Server:
    server = Server(allow_private=True)
    session = FakeSession(html, **response)

    async def made():
        return session

    monkeypatch.setattr(server, "session", made)
    return server


def test_pages_are_read_off_the_event_loop_and_converted_once(monkeypatch):
    import leanpage.extract
    import leanpage.mcp

    page = "<main><h1>Long</h1>" + "<p>A sentence about pears. Another one.</p>" * 400 + "</main>"
    server = fake_server(monkeypatch, page)
    threads, trees = [], []
    read, tree = leanpage.mcp._from_response, leanpage.extract._Tree

    def spy(response, arguments):
        threads.append(threading.current_thread())
        return read(response, arguments)

    def counted(html):
        trees.append(html)
        return tree(html)

    monkeypatch.setattr(leanpage.mcp, "_from_response", spy)
    monkeypatch.setattr(leanpage.extract, "_Tree", counted)

    async def scenario():
        arguments = {"url": "https://example.com/", "render": False, "max_chars": 500}
        result = await server.call("fetch", arguments)
        await server.close()
        return result["content"][0]["text"]

    text = asyncio.run(scenario())
    assert threads and threading.main_thread() not in threads, "converted on the event loop"
    assert len(trees) == 1, "the page was converted twice"
    body = text.split("\n\n", 1)[1]
    shown = body.split("\n\n[Cut at", 1)[0]
    assert len(shown) <= 500 and shown.endswith("Another one."), "cut between sentences"
    assert "[Cut at 500 characters of " in body


@pytest.mark.skipif(importlib.util.find_spec("pypdfium2") is None, reason="needs pypdfium2")
def test_fetch_reads_a_pdf_as_text():
    async def scenario(origin):
        server = Server(allow_private=True)
        try:
            for render in (True, False):
                arguments = {"url": origin.url("/report.pdf"), "render": render}
                result = await server.call("fetch", arguments)
                text = result["content"][0]["text"]
                assert not result.get("isError"), text
                assert text == (
                    f"URL: {origin.url('/report.pdf')}\nContent-Type: application/pdf\n\n"
                    "Pears in winter.\nThey keep well in a cellar.\n\n---\n\nApples in spring."
                )
            arguments = {"url": origin.url("/report.pdf"), "render": False, "max_chars": 100}
            short = await server.call("fetch", arguments | {"query": "apples"})
            assert "Apples in spring." in short["content"][0]["text"]
        finally:
            await server.close()

    run(scenario)


@pytest.mark.child
def test_the_server_speaks_json_lines_on_stdio():
    with Served() as origin:
        environment = os.environ | {
            "PYTHONPATH": child_path(),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LEANPAGE_TEMP_DIR": str(TEMP),
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "leanpage", "mcp", "--allow-private"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )
        lines: queue.Queue = queue.Queue()
        threading.Thread(
            target=lambda: [lines.put(line) for line in process.stdout], daemon=True
        ).start()

        def send(message: dict) -> None:
            process.stdin.write(json.dumps(message).encode() + b"\n")
            process.stdin.flush()

        def answer() -> dict:
            return json.loads(lines.get(timeout=60))

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                         "clientInfo": {"name": "t", "version": "1"}}})  # fmt: skip
        assert answer()["result"]["protocolVersion"] == "2025-11-25"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "fetch", "arguments": {"url": origin.url("/article")}}})  # fmt: skip
        send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        replies = {reply["id"]: reply for reply in (answer(), answer())}
        assert replies[3]["result"] == {}
        assert "# Pears & apples" in replies[2]["result"]["content"][0]["text"]
        process.stdin.write(b"this is not json\n")
        process.stdin.flush()
        assert answer()["error"]["code"] == -32700
        process.stdin.close()
        assert process.wait(timeout=30) == 0
        assert lines.empty(), "nothing but replies on stdout"
        process.stderr.close()


def test_redirects_are_checked_before_they_are_followed(monkeypatch):
    import leanpage.mcp

    async def only_numbers(url, allow_private=False):  # 127.0.0.1 plays a public address.
        if "localhost" in url:
            raise ValueError("localhost is a private or local address")
        return url

    monkeypatch.setattr(leanpage.mcp, "checked_address", only_numbers)

    async def scenario(origin):
        server = Server()
        try:
            for render in (False, True):
                message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
                arguments = {"url": origin.url("/away"), "render": render}
                message["params"] = {"name": "fetch", "arguments": arguments}
                result = (await server.handle(message))["result"]
                assert result["isError"] and "localhost" in result["content"][0]["text"]
            assert "/article" not in origin.paths(), "the target was never asked for"
        finally:
            await server.close()

    run(scenario)


def test_a_page_that_never_finishes_loading_is_read_as_it_is():
    async def scenario(origin):
        server = Server(allow_private=True, timeout=2)
        try:
            message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            message["params"] = {"name": "fetch", "arguments": {"url": origin.url("/never-loads")}}
            result = (await server.handle(message))["result"]
            assert not result.get("isError") and "early" in result["content"][0]["text"]
        finally:
            await server.close()

    run(scenario)
