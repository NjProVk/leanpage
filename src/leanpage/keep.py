"""What a session keeps on disk when asked to: login state, a development cache, evidence.

None of it is on by default, and none of it touches the request path unless enabled.
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from . import compat
from .errors import LeanpageError
from .response import Response

log = logging.getLogger(__name__)

_COOKIE_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite")


def _write_atomically(path: Path, text: str) -> None:
    """Replace `path` in one step: a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def load_state(path: Path) -> list[dict]:
    """Cookies saved by `save_state`; none when the file does not exist yet."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError(f"{path} is not a leanpage state file: {exc}") from None
    cookies = saved.get("cookies") if isinstance(saved, dict) else None
    if not isinstance(cookies, list):
        raise ValueError(f"{path} is not a leanpage state file")
    now = time.time()
    # A session cookie (no expiry) is kept: keeping a login is what the file is for.
    return [
        cookie
        for cookie in cookies
        if isinstance(cookie, dict) and not (0 < cookie.get("expires", -1) < now)
    ]


def load_local(path: Path) -> dict[str, list]:
    """The localStorage of each origin a state file keeps: {origin: [[key, value], ...]}."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    kept = {}
    for item in saved.get("origins", ()) if isinstance(saved, dict) else ():
        if not isinstance(item, dict) or not isinstance(item.get("origin"), str):
            continue
        entries = [
            list(entry)
            for entry in item.get("localStorage", ())
            if isinstance(entry, list)
            and len(entry) == 2
            and all(isinstance(v, str) for v in entry)
        ]
        if entries:
            kept[item["origin"]] = entries
    return kept


def save_state(path: Path, cookies: list[dict], local: dict | None = None) -> None:
    unique: dict[tuple, dict] = {}
    for cookie in cookies:
        record = {key: cookie[key] for key in _COOKIE_FIELDS if cookie.get(key) is not None}
        unique[(record.get("name"), record.get("domain"), record.get("path"))] = record
    state = {"leanpage": 1, "saved": int(time.time()), "cookies": list(unique.values())}
    if local:
        state["origins"] = [
            {"origin": origin, "localStorage": entries} for origin, entries in local.items()
        ]
    _write_atomically(path, json.dumps(state, ensure_ascii=False, indent=1))


class DevCache:
    """Responses kept on disk while a parser is being written: the site is asked once.

    Not for production: a cached answer can be stale, and nothing is ever revalidated.
    """

    def __init__(self, folder, ttl: float | None = None):
        self.folder = Path(folder)
        self.ttl = ttl

    def key(self, method: str, url: str, options: dict) -> str:
        described = json.dumps([method, url, options], sort_keys=True, default=repr)
        return hashlib.sha256(described.encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        return self.folder / key[:2] / f"{key}.json"

    def load(self, key: str) -> Response | None:
        path = self._path(key)
        try:
            age = time.time() - path.stat().st_mtime
            if self.ttl is not None and age > self.ttl:
                return None
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return _from_dict(saved)

    def store(self, key: str, response: Response) -> None:
        with contextlib.suppress(OSError):
            _write_atomically(self._path(key), json.dumps(_to_dict(response), ensure_ascii=False))


def _bytes(value: bytes | None) -> str | None:
    return None if value is None else base64.b64encode(value).decode("ascii")


def _to_dict(response: Response) -> dict:
    return {
        "url": response.url,
        "status": response.status_code,
        "reason": response._reason,
        "headers": response.headers,
        "text": response.text,
        "body": _bytes(response._body),
        "elapsed": response.elapsed,
        "complete": response.complete,
        "mode": response.mode,
        "result": response.result,
        "data": response.data,
        "captured": response.captured,
        "screenshot": _bytes(response.screenshot),
        "pdf": _bytes(response.pdf),
        "visible_html": response.visible_html,
        "visible": response._visible,
        "history": [
            [hop.url, hop.status_code, hop._reason, hop.headers] for hop in response.history
        ],
    }


def _from_dict(saved: dict) -> Response:
    body = saved.get("body")
    response = Response(
        saved["url"],
        saved["status"],
        saved["headers"],
        saved["text"],
        saved["elapsed"],
        saved["complete"],
        mode=saved["mode"],
        body=None if body is None else base64.b64decode(body),
        reason=saved.get("reason", ""),
    )
    response.result = saved.get("result")
    response.data = saved.get("data")
    response.captured = saved.get("captured") or []
    response.visible_html = saved.get("visible_html")
    response._visible = bool(saved.get("visible"))
    for name in ("screenshot", "pdf"):
        if saved.get(name):
            setattr(response, name, base64.b64decode(saved[name]))
    response.history = [
        Response(url, status, headers, "", 0.0, mode=saved["mode"], body=b"", reason=reason)
        for url, status, reason, headers in saved.get("history", ())
    ]
    return response


async def keep_evidence(folder, url: str, mode: str, tab=None, error=None, response=None) -> None:
    """Save what is known about a failed or doubtful page load into its own folder.

    info.json always; the page's HTML and a screenshot when there is a page to take them
    from. It never raises: evidence must not turn a result into a different error.
    """
    try:
        host = re.sub(r"[^\w.-]", "_", urlsplit(url).hostname or "page")[:60]
        reason = type(error).__name__ if error else f"status-{response.status_code}"
        if response is not None and error is None and not response.complete:
            reason = "incomplete"
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{host}-{reason}-{uuid.uuid4().hex[:6]}"
        target = Path(folder) / name
        info: dict = {"url": url, "mode": mode, "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if error is not None:
            info["error"] = {"type": type(error).__name__, "message": str(error)}
        if response is not None:
            info |= {
                "status": response.status_code,
                "final_url": response.url,
                "headers": response.headers,
                "complete": response.complete,
                "elapsed": response.elapsed,
                "proxy": response.proxy,
            }
        html = response.text if response is not None else None
        picture = None
        if tab is not None and tab.committed and not tab.closed:
            with contextlib.suppress(LeanpageError, TimeoutError, OSError):
                async with compat.timeout(5):
                    if html is None:
                        _final, html = await tab.snapshot()
                    picture = await tab.screenshot()
        await asyncio.to_thread(_save_evidence, target, info, html, picture)
        log.warning("Evidence of %s kept in %s", url, target)
    except Exception as exc:  # Evidence is a courtesy; the real result goes on.
        log.debug("Could not keep evidence of %s: %r", url, exc)


def _save_evidence(target: Path, info: dict, html: str | None, picture: bytes | None) -> None:
    target.mkdir(parents=True, exist_ok=True)
    (target / "info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if html:
        (target / "page.html").write_text(html, encoding="utf-8")
    if picture:
        (target / "page.png").write_bytes(picture)
