"""The Wikipedia scene: leanpage searches Wikipedia like a person and reads the article.

    python scripts/demo/wiki.py        # -> docs/assets/wiki.gif

The page is Wikipedia itself, driven by leanpage with humanize=True: real mouse and key events
with a person's paths and timing. Its own screencast is filmed; each frame is then set in a
browser window showing the page's real address, beside the script with the line that runs
lit, and the script's real output once it is printed. Wikipedia allows automated reading at a
person's pace; this is two page loads.
"""

import asyncio
import io
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from record import ASSETS, ROOT, Film, serve

HERE = Path(__file__).resolve().parent
VIEW = (800, 760)  # the page as filmed
PAGE = (720, 684)  # the page as shown
CANVAS = (1280, 790)
BAR = 34
BROWSER_AT = (40, 48)
PANEL_AT = (800, 48)
PANEL = (440, BAR + 684)
FPS = 15

# A headless browser draws no pointer: this one follows the real input events.
POINTER = r"""(() => {
  if (window.top !== window) return;
  const arrow = '<svg xmlns="http://www.w3.org/2000/svg" width="22" height="26" viewBox="0 0 22 26">'
    + '<path d="M2 2 L2 21 L7 16.5 L10.5 24 L14 22.4 L10.6 15 L17 15 Z" fill="#fff" stroke="#111"'
    + ' stroke-width="1.6" stroke-linejoin="round"/></svg>';
  const setUp = () => {
    const pointer = document.createElement("div");
    pointer.innerHTML = arrow;
    Object.assign(pointer.style, {position: "fixed", left: "0", top: "0", zIndex: 2147483647,
      pointerEvents: "none", transform: "translate(-60px, -60px)",
      filter: "drop-shadow(0 1px 2px rgba(0,0,0,.45))"});
    document.documentElement.append(pointer);
    const place = (event) => {
      pointer.style.transform = `translate(${event.clientX - 2}px, ${event.clientY - 2}px)`;
    };
    for (const kind of ["mousemove", "wheel", "mousedown"]) addEventListener(kind, place, true);
    addEventListener("mousedown", (event) => {
      const ring = document.createElement("div");
      Object.assign(ring.style, {position: "fixed", left: `${event.clientX - 15}px`,
        top: `${event.clientY - 15}px`, width: "30px", height: "30px", borderRadius: "50%",
        border: "2px solid #1FA37C", background: "rgba(31,163,124,.22)", zIndex: 2147483646,
        pointerEvents: "none", transition: "transform .45s ease-out, opacity .45s ease-out"});
      document.documentElement.append(ring);
      requestAnimationFrame(() => { ring.style.transform = "scale(1.8)"; ring.style.opacity = "0"; });
      setTimeout(() => ring.remove(), 600);
    }, true);
  };
  if (document.readyState === "loading") addEventListener("DOMContentLoaded", setUp);
  else setUp();
})()"""


async def film_wikipedia(session):
    """Run the script on Wikipedia, filming the page: (film, marks, addresses, output)."""
    page = await session.open(None, block_resources=())
    width, height = VIEW
    await page.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False},
    )
    await page.send("Emulation.setScrollbarsHidden", {"hidden": True})
    await page.add_init_script(POINTER)
    addresses = []

    def navigated(params):
        frame = params.get("frame", {})
        if not frame.get("parentId"):
            addresses.append((time.time(), frame.get("url", "")))

    page._on("Page.frameNavigated", navigated)
    marks, output = [], ""
    try:
        await page.goto("https://www.wikipedia.org/")
        film = Film(page)
        await film.start()
        await asyncio.sleep(0.9)
        page.humanize = True

        async def step(index, action=None, rest=0.4):
            marks.append((time.time(), index))
            if action is not None:
                await action()
            await asyncio.sleep(rest)

        await step(1, rest=0.7)
        await step(2, lambda: page.type("#searchInput", "Python programming"), rest=0.6)
        await step(3, lambda: page.click(".suggestion-link"))
        await step(4, lambda: page.wait_for("#firstHeading", timeout=20), rest=0.6)
        await step(5, lambda: page.scroll(dy=600), rest=0.3)
        marks.append((time.time(), 6))
        title = await page.title()
        marks.append((time.time(), 7))
        intro = "#mw-content-text p:not(.mw-empty-elt)"
        marks.append((time.time(), 8))
        paragraph = await page.text(intro)
        output = f"{title}\n{paragraph.strip()}"
        print(output)
        marks.append((time.time(), "output"))
        await asyncio.sleep(4.5)
        await film.stop()
    finally:
        await page.close()
    return film, marks, addresses, output


async def panels(session, port: int, output: str) -> dict:
    """The script's window for each step, as transparent PNGs: {state: Image}."""
    page = await session.open(None, block_resources=())
    try:
        await page.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": 470, "height": 740, "deviceScaleFactor": 1, "mobile": False},
        )
        await page.send(
            "Emulation.setDefaultBackgroundColorOverride",
            {"color": {"r": 0, "g": 0, "b": 0, "a": 0}},
        )
        await page.goto(f"http://127.0.0.1:{port}/panel.html")
        images = {}
        for state in [*range(9), "output"]:
            text = output if state == "output" else ""
            index = 8 if state == "output" else state
            await page.call("(index, text) => show(index, text)", index, text)
            shot = await page.screenshot(selector="#panel")
            images[state] = Image.open(io.BytesIO(shot)).convert("RGBA")
        return images
    finally:
        await page.close()


def font(size: int) -> ImageFont.FreeTypeFont:
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def backdrop() -> Image.Image:
    """The gradient both windows stand on, with their shadows."""
    width, height = CANVAS
    base = Image.new("RGB", CANVAS)
    draw = ImageDraw.Draw(base)
    top, bottom = (0x11, 0x27, 0x1F), (0x05, 0x0E, 0x0A)
    for y in range(height):
        share = y / height
        draw.line(
            [(0, y), (width, y)],
            fill=tuple(round(a + (b - a) * share) for a, b in zip(top, bottom, strict=True)),
        )
    glow = Image.new("L", CANVAS, 0)
    ImageDraw.Draw(glow).ellipse([-300, -420, 760, 420], fill=60)
    glow = glow.filter(ImageFilter.GaussianBlur(160))
    base = Image.composite(Image.new("RGB", CANVAS, (0x55, 0xE3, 0xAA)), base, glow)
    shadow = Image.new("L", CANVAS, 0)
    shade = ImageDraw.Draw(shadow)
    x, y = BROWSER_AT
    shade.rounded_rectangle([x, y + 14, x + PAGE[0], y + BAR + PAGE[1] + 14], 14, fill=150)
    x, y = PANEL_AT
    shade.rounded_rectangle([x, y + 14, x + PANEL[0], y + PANEL[1] + 14], 14, fill=150)
    shadow = shadow.filter(ImageFilter.GaussianBlur(22))
    return Image.composite(Image.new("RGB", CANVAS, (0, 0, 0)), base, shadow)


def browser(frame: Image.Image, address: str) -> Image.Image:
    """A page frame in a window: a title bar with the page's address, rounded corners."""
    width, height = PAGE
    window = Image.new("RGBA", (width, BAR + height))
    draw = ImageDraw.Draw(window)
    draw.rectangle([0, 0, width, BAR], fill=(0x0C, 0x1E, 0x17))
    for index in range(3):
        cx = 20 + index * 20
        draw.ellipse([cx - 6, BAR // 2 - 6, cx + 6, BAR // 2 + 6], fill=(0x23, 0x46, 0x3A))
    field = [110, 7, width - 110, BAR - 7]
    draw.rounded_rectangle(field, 7, fill=(0x07, 0x14, 0x0F))
    shown = address.replace("https://", "")
    text = font(13)
    draw.text(
        ((field[0] + field[2]) / 2, BAR / 2), shown, fill=(0xA6, 0xE8, 0xC9), font=text, anchor="mm"
    )
    window.paste(frame.convert("RGBA").resize(PAGE, Image.LANCZOS), (0, BAR))
    mask = Image.new("L", window.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, width - 1, BAR + height - 1], 12, fill=255)
    window.putalpha(mask)
    return window


def compose(film, marks, addresses, images, folder: Path) -> list[tuple[Path, float]]:
    """The clip at a steady rate: each moment's newest page frame, script state and address.
    Moments that look the same are written once and shown longer."""
    base = backdrop()
    frames = [(stamp, Image.open(io.BytesIO(data))) for stamp, data in film.frames]
    start, end = frames[0][0], film.until
    entries, last_key, count = [], None, 0
    moment = start
    while moment <= end:
        frame_index = max(i for i, (stamp, _) in enumerate(frames) if stamp <= moment)
        state = 1
        for stamp, value in marks:
            if stamp <= moment:
                state = value
        address = "https://www.wikipedia.org/"
        for stamp, value in addresses:
            if stamp <= moment and value.startswith("http"):
                address = value
        key = (frame_index, state, address)
        if key == last_key:
            path, seconds = entries[-1]
            entries[-1] = (path, seconds + 1 / FPS)
        else:
            canvas = base.copy()
            window = browser(frames[frame_index][1], address)
            canvas.paste(window, BROWSER_AT, window)
            panel = images[state]
            canvas.paste(panel, PANEL_AT, panel)
            path = folder / f"{count:05d}.png"
            canvas.save(path)
            count += 1
            entries.append((path, 1 / FPS))
            last_key = key
        moment += 1 / FPS
    return entries


def gif(entries, target: Path, scratch: Path) -> Path:
    listing = scratch / "frames.txt"
    lines = []
    for path, seconds in entries:
        lines += [f"file '{path.as_posix()}'", f"duration {seconds:.3f}"]
    lines.append(f"file '{entries[-1][0].as_posix()}'")
    listing.write_text("\n".join(lines) + "\n", encoding="utf-8")
    graph = (
        f"fps={FPS},split[a][b];[a]palettegen=max_colors=192:stats_mode=full[p];"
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


async def main() -> None:
    sys.path.insert(0, str(ROOT / "src"))
    from leanpage import AsyncSession

    server, port = serve(HERE)
    try:
        async with AsyncSession() as session:
            film, marks, addresses, output = await film_wikipedia(session)
            images = await panels(session, port, output)
    finally:
        server.shutdown()
    with tempfile.TemporaryDirectory() as scratch:
        entries = compose(film, marks, addresses, images, Path(scratch))
        target = gif(entries, ASSETS / "wiki.gif", Path(scratch))
        seconds = sum(duration for _, duration in entries)
    print(f"{target}: {len(entries)} images, {seconds:.1f} s, {target.stat().st_size / 1e6:.2f} MB")


if __name__ == "__main__":
    asyncio.run(main())
