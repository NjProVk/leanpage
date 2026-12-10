"""Explicit snapshots of a live Chromium context, without navigation or page hooks."""

import asyncio
import json
import math
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

_COOKIE_FIELDS = {
    "name",
    "value",
    "domain",
    "path",
    "secure",
    "httpOnly",
    "sameSite",
    "expires",
    "priority",
    "sourceScheme",
    "sourcePort",
}


def _is_origin(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not parsed.path
            and not parsed.query
            and not parsed.fragment
            and (parsed.port is None or 0 < parsed.port < 65536)
        )
    except ValueError:
        return False


def _validate_cookie(cookie) -> dict:
    if not isinstance(cookie, dict) or set(cookie) - _COOKIE_FIELDS:
        raise ValueError("Invalid storage-state cookie fields")
    for key in ("name", "value", "domain", "path"):
        if not isinstance(cookie.get(key), str):
            raise ValueError(f"Storage-state cookie {key} must be a string")
    if not cookie["domain"] or not cookie["path"].startswith("/"):
        raise ValueError("Storage-state cookies require a domain and an absolute path")
    for key in ("secure", "httpOnly"):
        if key in cookie and not isinstance(cookie[key], bool):
            raise ValueError(f"Storage-state cookie {key} must be boolean")
    for key, choices in (
        ("sameSite", {"Strict", "Lax", "None"}),
        ("priority", {"Low", "Medium", "High"}),
        ("sourceScheme", {"Unset", "NonSecure", "Secure"}),
    ):
        if key in cookie and (not isinstance(cookie[key], str) or cookie[key] not in choices):
            raise ValueError(f"Invalid storage-state cookie {key}")
    if "expires" in cookie:
        expires = cookie["expires"]
        if type(expires) not in {int, float} or not math.isfinite(expires):
            raise ValueError("Storage-state cookie expires must be finite")
    if "sourcePort" in cookie and (
        type(cookie["sourcePort"]) is not int or not -1 <= cookie["sourcePort"] <= 65535
    ):
        raise ValueError("Invalid storage-state cookie sourcePort")
    return cookie


def _validate_state(state) -> dict:
    if isinstance(state, dict) and state.get("leanpage") == 1 and "version" not in state:
        # A Session's state= file: its cookies, and the localStorage of origins it read.
        cookies = state.get("cookies")
        origins = state.get("origins")
        state = {
            "version": 1,
            "cookies": cookies if isinstance(cookies, list) else None,
            "origins": [
                {
                    "origin": item.get("origin"),
                    "localStorage": item.get("localStorage"),
                    "sessionStorage": [],
                }
                for item in (origins if isinstance(origins, list) else [])
                if isinstance(item, dict)
            ],
            "omitted_partitioned_cookies": 0,
        }
    if (
        not isinstance(state, dict)
        or type(state.get("version")) is not int
        or state["version"] != 1
        or set(state) != {"version", "cookies", "origins", "omitted_partitioned_cookies"}
        or not isinstance(state["cookies"], list)
        or not isinstance(state["origins"], list)
        or type(state["omitted_partitioned_cookies"]) is not int
        or state["omitted_partitioned_cookies"] < 0
    ):
        raise ValueError("Invalid or unsupported storage-state format")
    for cookie in state["cookies"]:
        _validate_cookie(cookie)
    seen = set()
    for item in state["origins"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"origin", "localStorage", "sessionStorage"}
            or not _is_origin(item["origin"])
            or item["origin"] in seen
        ):
            raise ValueError("Invalid or duplicate storage-state origin")
        seen.add(item["origin"])
        for storage in ("localStorage", "sessionStorage"):
            entries = item[storage]
            if not isinstance(entries, list):
                raise ValueError(f"Storage-state {storage} must be a list")
            keys = set()
            for entry in entries:
                if (
                    not isinstance(entry, list)
                    or len(entry) != 2
                    or not all(isinstance(value, str) for value in entry)
                    or entry[0] in keys
                ):
                    raise ValueError(f"Invalid or duplicate storage-state {storage} entry")
                keys.add(entry[0])
    return state


def _write_state(path: Path, state: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary = Path(file.name)
            json.dump(state, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _check_browser(browser) -> None:
    browser._check()
    if not browser.browser_started:
        raise RuntimeError("Open a browser page before saving or loading storage state")


async def _frame(page) -> dict:
    tree = await page.send("Page.getFrameTree")
    return tree["frameTree"]["frame"]


async def _open_origins(browser, required: set[str] | None = None, every: bool = True) -> dict:
    pages = {}
    for page in sorted(tuple(browser._pages), key=lambda item: item.target_id):
        if page._closed:
            continue
        frame = await _frame(page)
        origin = frame.get("securityOrigin")
        if not _is_origin(origin) or (required is not None and origin not in required):
            continue
        if origin in pages:
            raise ValueError(
                "Storage state requires one open top-level page per origin; "
                "sessionStorage belongs to a tab"
            )
        pages[origin] = (page, frame)
    if every and required is not None and required - pages.keys():
        raise ValueError(
            "Open one matching top-level page for every saved storage-state origin, "
            'or load with missing="skip"'
        )
    return pages


async def _unchanged(page, expected: dict) -> None:
    actual = await _frame(page)
    if any(actual.get(key) != expected.get(key) for key in ("id", "loaderId", "securityOrigin")):
        raise RuntimeError("Page navigated during storage-state operation; retry after navigation")


async def save_storage_state(browser, path: str | Path) -> dict:
    """Save Chromium cookies and storage of unique, currently open HTTP(S) origins.

    Does not start Chromium, visit origins, modify page APIs, or copy the HTTP jar.
    Multiple tabs for an origin are rejected because sessionStorage is tab-scoped.
    Returns the saved state. Cancellation waits for an active atomic file write;
    the destination may already have been replaced when cancellation is reported.
    """
    _check_browser(browser)
    pages = await _open_origins(browser)
    state = {"version": 1, "cookies": [], "origins": [], "omitted_partitioned_cookies": 0}
    context = {"browserContextId": browser._context_id} if browser._context_id else {}
    result = await browser._cdp.send("Storage.getCookies", context)
    for cookie in result["cookies"]:
        if "partitionKey" in cookie or cookie.get("partitionKeyOpaque"):
            state["omitted_partitioned_cookies"] += 1
            continue
        state["cookies"].append({key: cookie[key] for key in _COOKIE_FIELDS if key in cookie})
    for origin, (page, frame) in pages.items():
        item = {"origin": origin}
        for key, is_local in (("localStorage", True), ("sessionStorage", False)):
            result = await page.send(
                "DOMStorage.getDOMStorageItems",
                {"storageId": {"securityOrigin": origin, "isLocalStorage": is_local}},
            )
            item[key] = result["entries"]
        await _unchanged(page, frame)
        state["origins"].append(item)
    _validate_state(state)
    write = asyncio.create_task(
        asyncio.to_thread(_write_state, Path(path), state), name="leanpage-state-save"
    )
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await asyncio.shield(write)
        raise
    return state


async def load_storage_state(browser, path: str | Path, missing: str = "error") -> dict:
    """Merge saved browser state into an initialized context and matching open tabs.

    Ambiguous origins and invalid data fail before the first mutation. So does a saved
    origin without an open page, unless `missing="skip"`: then cookies are set all the
    same, storage only for the origins that are open, and `skipped_origins` lists the
    others.
    Does not navigate, clear storage, reload pages, or alter the HTTP cookie jar.
    Native storage events may be observed by other pages during explicit restore.
    Returns applied counts. A later protocol failure can leave a partial merge.
    """
    _check_browser(browser)
    if missing not in ("error", "skip"):
        raise ValueError('missing takes "error" or "skip"')
    source = await asyncio.to_thread(Path(path).read_text, encoding="utf-8")
    state = _validate_state(json.loads(source))
    wanted = {item["origin"] for item in state["origins"]}
    pages = await _open_origins(browser, wanted, every=missing == "error")
    for page, frame in pages.values():
        await _unchanged(page, frame)
    context = {"browserContextId": browser._context_id} if browser._context_id else {}
    cookies = []
    for saved in state["cookies"]:
        cookie = saved.copy()
        if cookie.get("expires", 0) <= 0:
            cookie.pop("expires", None)
        cookies.append(cookie)
    if cookies:
        await browser._cdp.send("Storage.setCookies", {"cookies": cookies, **context})
    entries = 0
    skipped = []
    for item in state["origins"]:
        origin = item["origin"]
        if origin not in pages:
            skipped.append(origin)
            continue
        page, frame = pages[origin]
        await _unchanged(page, frame)
        for storage, is_local in (("localStorage", True), ("sessionStorage", False)):
            for key, value in item[storage]:
                await page.send(
                    "DOMStorage.setDOMStorageItem",
                    {
                        "storageId": {"securityOrigin": origin, "isLocalStorage": is_local},
                        "key": key,
                        "value": value,
                    },
                )
                entries += 1
    return {
        "cookies": len(cookies),
        "origins": len(state["origins"]) - len(skipped),
        "storage_entries": entries,
        "omitted_partitioned_cookies": state["omitted_partitioned_cookies"],
        "skipped_origins": skipped,
    }
