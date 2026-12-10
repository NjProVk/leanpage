import contextlib
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path

MARKER = ".leanpage-owner"
LOCK = ".leanpage-lock"
PID = "chromium.pid"
GRACE = 30.0  # Seconds a new profile is left alone: its owner may not hold the lock yet.


def _lock(path: Path):
    """An exclusive lock the OS drops when its process dies, or None while another holds it."""
    handle = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _command_of(pid: int) -> bytes | None:
    """The command line of a live process; None where it is gone or cannot be read."""
    if sys.platform.startswith("linux"):
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return None
    if sys.platform == "darwin":
        import subprocess

        try:
            found = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)], capture_output=True, timeout=5
            ).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        return found or None
    return None


def _kill_orphan(profile: Path) -> None:
    """Linux and macOS: stop a Chromium that outlived its owner, and its crash handler, if
    that pid is still that Chromium."""
    with contextlib.suppress(OSError, ValueError):
        pid = int((profile / PID).read_text())
        command = _command_of(pid)
        if command is None or os.fsencode(str(profile)) not in command:
            return
        os.killpg(pid, signal.SIGKILL)  # Its own session: this group is only that browser.
        for _ in range(50):
            if _command_of(pid) is None:
                break
            time.sleep(0.02)
    from .processes import kill_strays  # The crash handler left the group.

    kill_strays(profile, [])


def _remove(profile: Path) -> None:
    """Delete the contents first, marker and lock last: a failed attempt stays reclaimable."""
    for child in profile.iterdir():
        if child.name in (MARKER, LOCK):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    shutil.rmtree(profile)


def sweep_stale(root: Path) -> int:
    """Remove profiles whose owner died without cleaning up (SIGKILL, OOM kill, power loss).

    Only directories that carry our marker and a lock file nobody holds are touched. A live
    owner holds the lock; a profile kept with cleanup=False has no lock file at all.
    """
    removed = 0
    try:
        candidates = [path for path in root.iterdir() if path.name.startswith("leanpage-")]
    except OSError:
        return 0
    for path in candidates:
        with contextlib.suppress(OSError):
            lock = path / LOCK
            if path.is_symlink() or not (path / MARKER).is_file() or not lock.is_file():
                continue
            if time.time() - lock.stat().st_mtime < GRACE:
                continue  # Another process may be between mkdtemp and taking its lock.
            handle = _lock(lock)
            if handle is None:
                continue
            try:
                _kill_orphan(path)
            finally:
                handle.close()  # Windows cannot delete an open file.
            _remove_patiently(path)
            removed += 1
    return removed


def _remove_patiently(path: Path) -> None:
    """`_remove`, given a few seconds where something still holds a file for a moment.

    On Windows a virus scanner or the search indexer opens files that were just written. A
    file deleted meanwhile only disappears when they let go, and until then its directory
    cannot be removed.
    """
    for pause in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            _remove(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if pause is None:
                raise
            time.sleep(pause)


# When this process last swept each temp folder for profiles that dead processes left.
_SWEPT: dict[Path, float] = {}
_SWEEP_EVERY = 3600.0


class ProfileDirectory:
    """Own exactly one generated child; never remove a caller-supplied parent directory."""

    def __init__(self, parent: str | Path | None = None, *, reclaim: bool = True):
        chosen = parent or os.environ.get("LEANPAGE_TEMP_DIR") or tempfile.gettempdir()
        self.root = Path(chosen).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        # Once an hour per folder: every Chromium start would list a whole temp folder,
        # and a long-running service still clears what processes that died left.
        if reclaim and time.monotonic() - _SWEPT.get(self.root, -_SWEEP_EVERY) >= _SWEEP_EVERY:
            _SWEPT[self.root] = time.monotonic()
            sweep_stale(self.root)
        self.path = Path(tempfile.mkdtemp(prefix="leanpage-", dir=self.root)).resolve()
        self.name = str(self.path)
        self._owner = uuid.uuid4().hex
        (self.path / MARKER).write_text(self._owner, encoding="ascii")
        # Held for our whole life. If we die uncleanly the OS releases it, and the next
        # start (any process using this parent) recognises the profile as abandoned.
        self._lock = _lock(self.path / LOCK) if reclaim else None

    def cleanup(self) -> None:
        if self._lock:
            self._lock.close()
            self._lock = None
        if not self.path.exists():
            return
        resolved = self.path.resolve()
        if self.path.is_symlink() or resolved != self.path or resolved.parent != self.root:
            raise RuntimeError("Refusing to remove a changed browser profile path")
        marker = resolved / MARKER
        if not marker.is_file() or marker.read_text(encoding="ascii") != self._owner:
            raise RuntimeError("Refusing to remove a profile with a changed ownership marker")
        with contextlib.suppress(FileNotFoundError):  # A concurrent sweep got there first.
            _remove(resolved)
