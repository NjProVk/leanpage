import asyncio
import contextlib
from dataclasses import dataclass
from urllib.parse import urlsplit

from .cdp import CDP
from .emulation import apply_identity
from .errors import LeanpageError
from .fingerprint import Fingerprint


@dataclass
class _Profile:
    fingerprint: Fingerprint
    identity: dict
    page_sessions: set[str]


class Workers:
    """Initialize workers and OOPIFs before their scripts, without Runtime event subscriptions."""

    def __init__(self, cdp: CDP):
        self.cdp = cdp
        self._profiles: dict[str, _Profile] = {}
        self._sessions: dict[str, tuple[_Profile, list, str | None]] = {}
        self._pages: dict[str, tuple[str, list]] = {}
        self._root_removers: list = []
        self._lock = asyncio.Lock()
        self.errors: list[str] = []

    async def register(
        self, page_session: str, target_id: str, fingerprint, identity: dict
    ) -> None:
        info = await self.cdp.send("Target.getTargetInfo", {"targetId": target_id})
        context = info["targetInfo"].get("browserContextId", "default")
        profile = self._profiles.setdefault(context, _Profile(fingerprint, identity, set()))
        profile.page_sessions.add(page_session)
        removers = self._listen(page_session, profile)
        self._pages[page_session] = (context, removers)
        async with self._lock:
            if not self._root_removers:
                self._root_removers = [
                    self.cdp.on("Target.attachedToTarget", self._root_attached),
                    self.cdp.on("Target.detachedFromTarget", self._detached),
                ]
                await self.cdp.send(
                    "Target.setAutoAttach",
                    {
                        "autoAttach": True,
                        "waitForDebuggerOnStart": True,
                        "flatten": True,
                        "filter": [
                            {"type": "shared_worker"},
                            {"type": "service_worker"},
                            {"exclude": True},
                        ],
                    },
                )
        await self._attach_children(page_session)

    def _listen(self, session: str, profile: _Profile) -> list:
        return [
            self.cdp.on(
                "Target.attachedToTarget", lambda e: self._attached(e, profile, session), session
            ),
            self.cdp.on("Target.detachedFromTarget", self._detached, session),
        ]

    async def _attach_children(self, session: str) -> None:
        await self.cdp.send(
            "Target.setAutoAttach",
            {
                "autoAttach": True,
                "waitForDebuggerOnStart": True,
                "flatten": True,
                "filter": [{"type": "iframe"}, {"type": "worker"}, {"exclude": True}],
            },
            session,
        )

    async def _root_attached(self, event: dict) -> None:
        info = event["targetInfo"]
        if info["type"] not in {"shared_worker", "service_worker"}:
            return
        profile = self._profiles.get(info.get("browserContextId", "default"))
        if profile:
            await self._attached(event, profile)
        elif event.get("waitingForDebugger"):
            with contextlib.suppress(Exception):
                await self.cdp.send("Runtime.runIfWaitingForDebugger", session=event["sessionId"])

    async def _attached(self, event: dict, profile: _Profile, parent: str | None = None) -> None:
        if event["targetInfo"]["type"] not in {
            "iframe",
            "worker",
            "shared_worker",
            "service_worker",
        }:
            return
        session = event["sessionId"]
        if session in self._sessions:
            return
        self._sessions[session] = (profile, self._listen(session, profile), parent)
        stage = "auto-attach"
        try:
            # A worker can create another worker before posting its first message.
            await self._attach_children(session)
            stage = "profile"
            if event["targetInfo"]["type"] == "iframe":
                await self.cdp.send("Page.enable", session=session)
                await self.cdp.send("Network.enable", session=session)
                await apply_identity(
                    self.cdp, session, profile.fingerprint, profile.identity, child_frame=True
                )
                await self.cdp.send(
                    "Page.addScriptToEvaluateOnNewDocument",
                    {"source": profile.fingerprint.init_script(), "runImmediately": True},
                    session,
                )
                return
            url = event["targetInfo"].get("url", "")
            if url.startswith("blob:"):
                url = url[5:]
            parts = urlsplit(url)
            origin = (
                f"{parts.scheme}://{parts.netloc}" if parts.scheme in {"http", "https"} else "null"
            )
            result = await self.cdp.send(
                "Runtime.evaluate",
                {
                    "expression": profile.fingerprint.init_script(
                        worker=True,
                        identity=profile.identity,
                        origin=origin,
                    ),
                    "returnByValue": True,
                },
                session,
            )
            if "exceptionDetails" in result:
                raise LeanpageError("Worker profile script failed")
        except Exception as exc:
            self.errors.append(
                f"{event['targetInfo']['type']} {stage}: {type(exc).__name__}: {exc}"
            )
            if len(self.errors) > 100:
                del self.errors[:-100]
        finally:
            # Never leave a user worker paused when it is unsupported or has exited.
            with contextlib.suppress(Exception):
                await self.cdp.send("Runtime.runIfWaitingForDebugger", session=session)

    def _detached(self, event: dict) -> None:
        session = event["sessionId"]
        for child, state in tuple(self._sessions.items()):
            if state[2] == session:
                self._detached({"sessionId": child})
        state = self._sessions.pop(session, None)
        if state:
            for remove in state[1]:
                remove()

    def remove_page(self, session: str) -> None:
        self._detached({"sessionId": session})
        state = self._pages.pop(session, None)
        if state:
            context, removers = state
            for remove in removers:
                remove()
            if context in self._profiles:
                self._profiles[context].page_sessions.discard(session)

    def remove_context(self, context: str | None) -> None:
        profile = self._profiles.pop(context or "default", None)
        if profile:
            for session in tuple(profile.page_sessions):
                self.remove_page(session)
            for session, state in tuple(self._sessions.items()):
                if state[0] is profile:
                    self._detached({"sessionId": session})

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.cdp.send(
                "Target.setAutoAttach",
                {
                    "autoAttach": False,
                    "waitForDebuggerOnStart": False,
                    "flatten": True,
                },
                timeout=2,
            )
        for session in tuple(self._pages):
            self.remove_page(session)
        for _, removers, _ in self._sessions.values():
            for remove in removers:
                remove()
        for remove in self._root_removers:
            remove()
        self._sessions.clear()
        self._profiles.clear()
        self._root_removers.clear()
