"""Shared test plumbing: a private temp dir, process inspection, loopback servers on threads."""

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import leanpage
from leanpage import engine as engine_module
from servers import AuthProxy, Origin

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

# A private parent directory: the stale-profile sweep must never look at the real temp dir.
TEMP = Path(tempfile.mkdtemp(prefix="leanpage-tests-"))
leanpage.configure(temp_dir=str(TEMP))


def remove_temp() -> None:
    if not profiles():
        shutil.rmtree(TEMP, ignore_errors=True)


def profiles() -> list[Path]:
    return sorted(TEMP.glob("leanpage-*"))


def worker_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("leanpage")]


def assert_idle() -> None:
    assert not engine_module._engines, "an engine outlived its sessions"
    assert not worker_threads(), "the background thread outlived its sessions"
    left = profiles()
    if left:
        report = "\n".join(_left_behind(profile) for profile in left)
        for profile in left:  # One leak fails one test, not every test after it.
            shutil.rmtree(profile, ignore_errors=True)
        raise AssertionError(f"profile directories were left behind:\n{report}")


def _left_behind(profile: Path) -> str:
    """What a leftover profile holds and who still uses it, to tell what wrote it."""
    now = time.time()
    lines = [str(profile)]
    try:
        entries = sorted(profile.rglob("*"))[:40]
    except OSError:
        entries = []
    for path in entries:
        try:
            age = f"written {now - path.stat().st_mtime:.2f}s ago"
        except OSError:
            age = "gone"
        lines.append(f"  {path.relative_to(profile)}  {age}")
    if sys.platform != "win32":
        import psutil

        for process in psutil.process_iter(["pid", "ppid", "cmdline"]):
            command = " ".join(process.info["cmdline"] or ())
            if str(profile) in command:
                lines.append(f"  process {process.info['pid']} ({process.info['ppid']}): {command}")
                with contextlib.suppress(psutil.Error):
                    process.kill()
    return "\n".join(lines)


def _stat(entry: Path) -> list[str] | None:
    try:
        return (entry / "stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None


def group_members(group: int) -> list[int]:
    """Linux: live processes of a Chromium process group (its whole tree)."""
    members = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and (fields := _stat(entry)):
            if int(fields[2]) == group and fields[0] != "Z":
                members.append(int(entry.name))
    return members


def defunct_children() -> list[int]:
    """Linux: our own children that exited and were never waited for."""
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and (fields := _stat(entry)):
            if fields[0] == "Z" and int(fields[1]) == os.getpid():
                found.append(int(entry.name))
    return found


def tree_alive(pid: int, profile: Path) -> bool:
    if sys.platform.startswith("linux"):
        return bool(group_members(pid))
    import psutil

    for process in psutil.process_iter(["cmdline"]):
        if str(profile) in " ".join(process.info["cmdline"] or ()):
            return True
    return False


def assert_gone(pid: int, profile: Path, patience: float = 5.0) -> None:
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline and (tree_alive(pid, profile) or profile.exists()):
        time.sleep(0.1)
    assert not tree_alive(pid, profile), "Chromium processes are still running"
    assert not profile.exists(), f"profile directory was left behind: {profile}"
    if sys.platform.startswith("linux"):
        assert not defunct_children(), "defunct (zombie) child processes were left behind"


def running(session) -> tuple[int, Path]:
    """(pid, profile directory) of the Chromium behind an AsyncSession or a Session."""
    chromium = getattr(session, "_async", session)._engine.chromium
    return chromium.process.pid, chromium.profile_path


async def settle(engine) -> None:
    """Wait until every tab that was dismissed in the background is really closed."""
    for _ in range(200):
        if not engine.closing and engine_module.settled():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("background cleanup did not finish")


def run(scenario) -> None:
    """Run `async def scenario(origin)` on a fresh event loop with a fresh origin."""

    async def wrapped():
        origin = await Origin().start()
        try:
            await scenario(origin)
        finally:
            await origin.close()

    asyncio.run(wrapped())


def background(*servers):
    """Run loopback servers on a thread of their own, for callers that block this one."""
    ready, stop = threading.Event(), threading.Event()

    def serve():
        async def main():
            for server in servers:
                await server.start()
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.05)
            for server in servers:
                await server.close()

        asyncio.run(main())

    thread = threading.Thread(target=serve, name="test-servers", daemon=True)
    thread.start()
    ready.wait(10)
    return lambda: (stop.set(), thread.join(5))


class Served:
    """`with Served() as origin:` or `with Served(users={...}) as (origin, proxy):`"""

    def __init__(self, users: dict[str, str] | None = None):
        self.origin = Origin()
        self.proxy = AuthProxy(users) if users is not None else None

    def __enter__(self):
        servers = [self.origin] + ([self.proxy] if self.proxy else [])
        self._shutdown = background(*servers)
        return (self.origin, self.proxy) if self.proxy else self.origin

    def __exit__(self, *_):
        self._shutdown()


_held = []


def closed_port() -> int:
    """A loopback port where nothing listens: a proxy that is down.

    It stays bound for as long as the tests run. A free one could be given to somebody else,
    or to the very connection made to it: that socket is then connected to itself, and an
    http:// request to a proxy, read back as its answer, never ends.
    """
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    _held.append(probe)
    return probe.getsockname()[1]


def child_path() -> str:
    """This checkout first, then whatever the parent already had on PYTHONPATH."""
    inherited = os.environ.get("PYTHONPATH")
    return os.pathsep.join([str(SRC), inherited] if inherited else [str(SRC)])


def python(code: str, **popen) -> subprocess.Popen:
    """Start a child interpreter that can import leanpage from this checkout."""
    environment = os.environ | {
        "PYTHONPATH": child_path(),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LEANPAGE_TEMP_DIR": str(TEMP),  # Also exercises configuration by environment.
    }
    return subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=environment, **popen
    )
