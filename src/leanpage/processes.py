"""Own one Chromium process tree without touching other browser instances."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


class ProcessTree:
    def __init__(self):
        self._job = None
        self.pid = None
        self._group = None
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class BasicLimits(ctypes.Structure):
                _fields_ = [
                    ("process_time", ctypes.c_longlong),
                    ("job_time", ctypes.c_longlong),
                    ("flags", wintypes.DWORD),
                    ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t),
                    ("active_processes", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t),
                    ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD),
                ]

            class ExtendedLimits(ctypes.Structure):
                _fields_ = [
                    ("basic", BasicLimits),
                    ("io_counters", ctypes.c_ulonglong * 6),
                    ("process_memory", ctypes.c_size_t),
                    ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t),
                    ("peak_job_memory", ctypes.c_size_t),
                ]

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel.SetInformationJobObject.restype = wintypes.BOOL
            kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel.AssignProcessToJobObject.restype = wintypes.BOOL
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle.restype = wintypes.BOOL
            self._kernel = kernel
            job = kernel.CreateJobObjectW(None, None)  # Non-inheritable, unnamed handle.
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            limits = ExtendedLimits()
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(
                job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                error = ctypes.get_last_error()
                kernel.CloseHandle(job)
                raise ctypes.WinError(error)
            self._job = job

    def attach(self, process: subprocess.Popen) -> None:
        self.pid = process.pid
        if sys.platform != "win32":
            self._group = process.pid
        if self._job:
            import ctypes

            if not self._kernel.AssignProcessToJobObject(self._job, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())

    def kill(self) -> None:
        if self._job:
            self._kernel.CloseHandle(self._job)
            self._job = None
        elif sys.platform != "win32" and self.pid is not None:
            # Popen uses start_new_session, so this group belongs only to us.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
        self.pid = None

    def reap(self, patience: float = 1.0) -> None:
        """Collect killed descendants that were re-parented to us. Call after waiting the root.

        That only happens when we are their reaper: PID 1 in a container started without an
        init. Nobody else would wait for them, and they would stay defunct until we exit.
        Waiting by process group never touches the host application's other children.
        """
        group, self._group = self._group, None
        if group is not None:
            _wait(-group, patience)


def _wait(target: int, patience: float) -> None:
    deadline = time.monotonic() + patience
    while True:
        try:
            pid, _ = os.waitpid(target, os.WNOHANG)
        except OSError:
            return  # ECHILD: none of ours (left), which is the normal case.
        if pid == target and target > 0:
            return
        if pid == 0:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.01)


def _of_profile(profile: Path):
    """Linux: (pid, parent pid) of live processes started with this profile's unique path."""
    if not sys.platform.startswith("linux"):
        return
    path = os.fsencode(str(profile))
    # Only Chromium's own switches: never whoever happens to be reading the profile.
    needles = (b"--user-data-dir=" + path + b"\0", b"--database=" + path + b"/")
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/cmdline", "rb") as handle:
                command = handle.read()
            if not any(needle in command for needle in needles):
                continue
            with open(f"/proc/{entry.name}/stat", "rb") as handle:
                yield int(entry.name), int(handle.read().rsplit(b")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue


def adopted_helpers(profile: Path, root: int) -> list[int]:
    """Helpers of this Chromium that are our direct children although we never started them.

    Chromium's crash handler detaches into a session of its own. Its parent becomes the
    reaper, and that is us when we run as PID 1. Found now, while they have a command line:
    after exiting they are anonymous defunct entries that only their pid identifies.
    """
    me = os.getpid()
    return [pid for pid, parent in _of_profile(profile) if parent == me and pid != root]


def kill_strays(profile: Path, adopted: list[int]) -> None:
    """End what a group kill missed (the detached crash handler) and collect what is ours."""
    for pid, _ in tuple(_of_profile(profile)):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    for pid in adopted:
        # Still unreaped children, so the pid cannot have been reused by anything else.
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        _wait(pid, 1.0)


# Runs in its own session and ignores stop signals, so it is still there after we are gone.
# Line 1 on stdin is the Chromium pid, line 2 is "done" on an orderly shutdown. End of file
# instead means our process died, however it died, and the kernel closed the pipe.
# dash's builtin kill rejects "--" after a signal number, hence the two spellings.
_WATCHDOG = r"""
trap '' TERM HUP INT
IFS= read -r pid || pid=
IFS= read -r word || word=
[ "$word" = done ] && exit 0
case "$pid" in
  ''|*[!0-9]*) ;;
  *) case "$(tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null)" in
       *"$1"*) kill -9 "-$pid" 2>/dev/null || kill -s KILL -- "-$pid" 2>/dev/null ;;
     esac ;;
esac
[ "$2" = remove ] || exit 0
[ -f "$1/.leanpage-owner" ] || exit 0
for _ in 1 2 3 4 5; do
  rm -rf -- "$1" 2>/dev/null
  [ -e "$1" ] || exit 0
  sleep 1
done
"""


class Watchdog:
    """Linux: a sleeping `sh` that kills Chromium and removes its profile if we die uncleanly.

    Python runs no cleanup after SIGKILL, an OOM kill or a default SIGTERM. The kernel closing
    our end of a pipe is the one notification that still arrives, so a tiny shell waits on it.
    The pid is only trusted while that process still has this profile on its command line.
    """

    def __init__(self, profile: Path, *, remove: bool):
        self._process = None
        shell = shutil.which("sh") if sys.platform.startswith("linux") else None
        if not shell:
            return
        command = [shell, "-c", _WATCHDOG, "leanpage-watchdog", str(profile)]
        with contextlib.suppress(OSError):
            self._process = subprocess.Popen(
                [*command, "remove" if remove else "keep"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                cwd="/",
            )

    def _say(self, word: str) -> None:
        if self._process and self._process.stdin:
            with contextlib.suppress(OSError, ValueError):
                self._process.stdin.write(word.encode("ascii") + b"\n")
                self._process.stdin.flush()

    def guard(self, pid: int) -> None:
        self._say(str(pid))

    def release(self) -> None:
        """Orderly shutdown: we cleaned up ourselves, the watchdog must do nothing."""
        self._say("done")
        process, self._process = self._process, None
        if not process:
            return
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2)
