"""Screenshots and PDFs: the options a caller gives, as Page.captureScreenshot and
Page.printToPDF take them.

    screenshot=True                       the visible part, PNG
    screenshot="full"                     the whole page
    screenshot="#chart"                   one element
    screenshot={"area": "full", "format": "jpeg", "quality": 80, "scale": 2}

    pdf=True
    pdf={"format": "A4", "landscape": True, "margin": "1cm", "footer": "<span ...>"}
"""

import base64
import json
import re

from .errors import LeanpageError

FORMATS = ("png", "jpeg", "webp")
# Paper sizes in inches, as print dialogs name them.
_PAPER = {
    "letter": (8.5, 11),
    "legal": (8.5, 14),
    "tabloid": (11, 17),
    "ledger": (17, 11),
    "a0": (33.1, 46.8),
    "a1": (23.4, 33.1),
    "a2": (16.54, 23.4),
    "a3": (11.7, 16.54),
    "a4": (8.27, 11.7),
    "a5": (5.83, 8.27),
    "a6": (4.13, 5.83),
}
_INCHES = {"in": 1.0, "cm": 1 / 2.54, "mm": 1 / 25.4, "px": 1 / 96, "pt": 1 / 72}
_LENGTH = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(in|cm|mm|px|pt)?\s*$", re.IGNORECASE)
# Where an element is on the page, scrolled or not.
BOX = """(element => {
  if (!element) return null;
  const r = element.getBoundingClientRect();
  return {x: r.left + scrollX, y: r.top + scrollY, width: r.width, height: r.height};
})"""


def shot(value) -> dict | None:
    """screenshot=: True or "viewport", "full", a CSS selector, or a dict with `area` (one
    of those), `format` ("png", "jpeg", "webp"), `quality` (0 to 100, for jpeg and webp)
    and `scale` (device pixels per CSS pixel, up to 4). None when no screenshot is asked."""
    if value is None or value is False:
        return None
    options = dict(value) if isinstance(value, dict) else {"area": value}
    unknown = set(options) - {"area", "format", "quality", "scale"}
    if unknown:
        raise ValueError(f"screenshot takes area, format, quality and scale, not {sorted(unknown)}")
    area = options.get("area", True)
    if area is True:
        area = "viewport"
    if not isinstance(area, str) or not area.strip():
        raise ValueError(
            'screenshot must be True, "viewport", "full", a CSS selector or a dict of options'
        )
    kind = str(options.get("format", "png")).lower().replace("jpg", "jpeg")
    if kind not in FORMATS:
        raise ValueError(f"screenshot format must be one of {list(FORMATS)}")
    quality = options.get("quality")
    if quality is not None:
        if kind == "png":
            raise ValueError("a PNG has no quality: it is lossless; ask for jpeg or webp")
        if isinstance(quality, bool) or not isinstance(quality, int) or not 0 <= quality <= 100:
            raise ValueError("screenshot quality is a whole number from 0 to 100")
    scale = options.get("scale")
    if scale is not None and (
        isinstance(scale, bool) or not isinstance(scale, (int, float)) or not 0 < scale <= 4
    ):
        raise ValueError("screenshot scale is a number above 0 and at most 4")
    return {"area": area.strip(), "format": kind, "quality": quality, "scale": scale}


async def capture(send, options: dict | None, locate=None) -> bytes:
    """A screenshot as `options` (from `shot`) ask for it. `send(method, params, timeout)`
    talks to the page; `locate(selector)` gives an element's box, by default the first
    match of document.querySelector."""
    options = options or shot(True)
    area, clip = options["area"], None
    if area == "full":
        size = (await send("Page.getLayoutMetrics", None, 15))["cssContentSize"]
        clip = {"x": 0, "y": 0, "width": size["width"], "height": size["height"]}
    elif area != "viewport":
        box = await (locate or _locator(send))(area)
        if not box or not box.get("width") or not box.get("height"):
            raise LeanpageError(f"screenshot: no visible element matches {area!r}")
        clip = box
    elif options["scale"]:
        view = (await send("Page.getLayoutMetrics", None, 15))["cssVisualViewport"]
        clip = {
            "x": view["pageX"],
            "y": view["pageY"],
            "width": view["clientWidth"],
            "height": view["clientHeight"],
        }
    params: dict = {"format": options["format"]}
    if options["quality"] is not None:
        params["quality"] = options["quality"]
    if clip is not None:
        params["clip"] = clip | {"scale": options["scale"] or 1}
        params["captureBeyondViewport"] = True
    reply = await send("Page.captureScreenshot", params, 60)
    return base64.b64decode(reply["data"])


def _locator(send):
    async def locate(selector: str):
        expression = f"{BOX}(document.querySelector({json.dumps(selector)}))"
        reply = await send(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}, 15
        )
        if "exceptionDetails" in reply:
            raise ValueError(f"screenshot: {selector!r} is not a valid CSS selector")
        return reply.get("result", {}).get("value")

    return locate


def _inches(value, name: str) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    found = _LENGTH.match(str(value))
    if found is None:
        raise ValueError(f'pdf {name} takes inches as a number, or "2cm", "10mm", "1in", "96px"')
    return float(found[1]) * _INCHES[(found[2] or "in").lower()]


def pdf(value) -> dict | None:
    """pdf=: True, or a dict of `format` ("A4", "Letter", ...), `width` and `height`,
    `landscape`, `margin` (one length, or a dict of top, right, bottom and left), `scale`
    (0.1 to 2), `background` (True), `pages` ("1-3, 5"), and `header` and `footer` (HTML
    templates, as Chrome's print takes them). Lengths are inches as numbers, or texts with
    a unit: "2cm", "10mm", "1in", "96px", "72pt". None when no PDF is asked."""
    if value is None or value is False:
        return None
    params: dict = {"printBackground": True, "preferCSSPageSize": True}
    if value is True:
        return params
    if not isinstance(value, dict):
        raise ValueError("pdf must be True or a dict of options")
    known = {"format", "width", "height", "landscape", "margin", "scale", "background", "pages"}
    unknown = set(value) - known - {"header", "footer"}
    if unknown:
        raise ValueError(f"pdf does not take {sorted(unknown)}")
    if "format" in value:
        size = _PAPER.get(str(value["format"]).lower())
        if size is None:
            raise ValueError(f"pdf format must be one of {sorted(_PAPER)}")
        params["paperWidth"], params["paperHeight"] = size
        params["preferCSSPageSize"] = False
    for name, field in (("width", "paperWidth"), ("height", "paperHeight")):
        if name in value:
            params[field] = _inches(value[name], name)
            params["preferCSSPageSize"] = False
    if value.get("landscape"):
        params["landscape"] = True
    margin = value.get("margin")
    if margin is not None:
        sides = (
            margin
            if isinstance(margin, dict)
            else dict.fromkeys(("top", "right", "bottom", "left"), margin)
        )
        for side, length in sides.items():
            if side not in ("top", "right", "bottom", "left"):
                raise ValueError("pdf margin sides are top, right, bottom and left")
            params[f"margin{side.title()}"] = _inches(length, "margin")
    if "scale" in value:
        scale = value["scale"]
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not 0.1 <= scale <= 2:
            raise ValueError("pdf scale is a number from 0.1 to 2")
        params["scale"] = float(scale)
    if "background" in value:
        params["printBackground"] = bool(value["background"])
    if value.get("pages"):
        params["pageRanges"] = str(value["pages"])
    if value.get("header") is not None or value.get("footer") is not None:
        params["displayHeaderFooter"] = True
        # Chrome prints its own date and title in a template left empty: an empty span.
        params["headerTemplate"] = value.get("header") or "<span></span>"
        params["footerTemplate"] = value.get("footer") or "<span></span>"
    return params


async def print_pdf(send, params: dict | None) -> bytes:
    reply = await send("Page.printToPDF", params or pdf(True), 60)
    return base64.b64decode(reply["data"])
