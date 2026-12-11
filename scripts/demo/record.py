"""Record the README's terminal GIF, with leanpage itself filming the page.

    python scripts/demo/capture.py scripts/demo/terminal.json   # the real runs, on Linux
    python scripts/demo/record.py                               # -> docs/assets/terminal.gif

capture.py runs the scene's commands for real and keeps each line of their output with the
moment it came. terminal.html replays that in a terminal window at the same moments, and this
script films it: the page's own screencast gives a frame whenever it repaints, with the time
it did, and ffmpeg turns the frames into a GIF with one palette for the whole clip. Needs
ffmpeg on PATH. wiki.py records the other GIF.
"""

import asyncio
import base64
import functools
import http.server
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ASSETS = ROOT / "docs" / "assets"
SIZE = (1000, 640)


def serve(folder: Path) -> tuple[http.server.ThreadingHTTPServer, int]:
    """This folder on a loopback port, for the scene pages and their data."""

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *_):
            pass

    handler = functools.partial(Quiet, directory=str(folder))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


class Film:
    """Frames of a page's screencast, each with the moment it was painted."""

    def __init__(self, page):
        self.page = page
        self.frames: list[tuple[float, bytes]] = []
        self.until = 0.0

    def _frame(self, params: dict) -> None:
        asyncio.ensure_future(
            self.page.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        )
        stamp = params["metadata"].get("timestamp") or time.time()
        self.frames.append((stamp, base64.b64decode(params["data"])))

    async def start(self) -> None:
        self.page._on("Page.screencastFrame", self._frame)
        width, height = SIZE
        await self.page.send(
            "Page.startScreencast",
            {"format": "png", "maxWidth": width, "maxHeight": height, "everyNthFrame": 1},
        )

    async def stop(self) -> None:
        await self.page.send("Page.stopScreencast")
        self.until = time.time()

    def gif(self, target: Path, fps: int = 15, width: int = 1000) -> Path:
        """The frames as a GIF, each shown until the next was painted."""
        if not self.frames:
            raise RuntimeError("No frames were recorded")
        with tempfile.TemporaryDirectory() as scratch:
            folder = Path(scratch)
            lines = []
            for index, (stamp, data) in enumerate(self.frames):
                path = folder / f"{index:05d}.png"
                path.write_bytes(data)
                ends = self.frames[index + 1][0] if index + 1 < len(self.frames) else self.until
                lines += [f"file '{path.as_posix()}'", f"duration {max(ends - stamp, 0.01):.3f}"]
            lines.append(f"file '{(folder / f'{len(self.frames) - 1:05d}.png').as_posix()}'")
            listing = folder / "frames.txt"
            listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
            # One palette for the clip keeps it small; ordered dithering does not crawl
            # between frames as error diffusion does.
            graph = (
                f"fps={fps},scale={width}:-1:flags=lanczos,split[a][b];"
                "[a]palettegen=max_colors=128:stats_mode=full[p];"
                "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"
            )
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(listing),
                    "-vf",
                    graph,
                    "-loop",
                    "0",
                    str(target),
                ],
                check=True,
            )
        return target


async def terminal(session, port: int) -> Film:
    page = await session.open(None, block_resources=())
    try:
        width, height = SIZE
        await page.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
        )
        await page.goto(f"http://127.0.0.1:{port}/terminal.html")
        film = Film(page)
        await film.start()
        # After each command: time to read the script, the results, then the end.
        await page.evaluate("play([3200, 2600, 0])", timeout=120)
        await film.stop()
    finally:
        await page.close()
    return film


async def main() -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from leanpage import AsyncSession

    server, port = serve(HERE)
    try:
        async with AsyncSession() as session:
            film = await terminal(session, port)
    finally:
        server.shutdown()
    target = film.gif(ASSETS / "terminal.gif")
    seconds = film.until - film.frames[0][0]
    print(
        f"{target}: {len(film.frames)} frames, {seconds:.1f} s, "
        f"{target.stat().st_size / 1e6:.2f} MB"
    )


if __name__ == "__main__":
    asyncio.run(main())
