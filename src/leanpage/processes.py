"""Own one Chromium process tree without touching other browser instances."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

# Windows: CreateProcess flags for a child that waits until `ProcessTree.attach` lets it run.
SUSPENDED = 0x00000004  # CREATE_SUSPENDED


class ProcessTree:
    def __init__(self):
        self._job = None
        self.pid = None
        self._group = None
        # `memory` runs on a worker thread; the job handle must not be closed under it.
        self._guard = threading.Lock()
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

            class Accounting(ctypes.Structure):
                _fields_ = [
                    ("user_time", ctypes.c_longlong),
                    ("kernel_time", ctypes.c_longlong),
                    ("period_user_time", ctypes.c_longlong),
                    ("period_kernel_time", ctypes.c_longlong),
                    ("page_faults", wintypes.DWORD),
                    ("total_processes", wintypes.DWORD),
                    ("active_processes", wintypes.DWORD),
                    ("terminated_processes", wintypes.DWORD),
                ]

            self._accounting = Accounting

            class ProcessIds(ctypes.Structure):
                _fields_ = [
                    ("assigned", wintypes.DWORD),
                    ("listed", wintypes.DWORD),
                    ("ids", ctypes.c_size_t * 256),
                ]

            self._process_ids = ProcessIds

            class MemoryCounters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX
                _fields_ = [
                    ("size", wintypes.DWORD),
                    ("page_faults", wintypes.DWORD),
                    ("peak_working_set", ctypes.c_size_t),
                    ("working_set", ctypes.c_size_t),
                    ("peak_paged_pool", ctypes.c_size_t),
                    ("paged_pool", ctypes.c_size_t),
                    ("peak_nonpaged_pool", ctypes.c_size_t),
                    ("nonpaged_pool", ctypes.c_size_t),
                    ("pagefile", ctypes.c_size_t),
                    ("peak_pagefile", ctypes.c_size_t),
                    ("private", ctypes.c_size_t),
                ]

            self._memory_counters = MemoryCounters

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
            kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            kernel.TerminateJobObject.restype = wintypes.BOOL
            kernel.QueryInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.c_void_p,
            ]
            kernel.QueryInformationJobObject.restype = wintypes.BOOL
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.WaitForSingleObject.restype = wintypes.DWORD
            kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.SetPriorityClass.restype = wintypes.BOOL
            kernel.K32GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            kernel.K32GetProcessMemoryInfo.restype = wintypes.BOOL
            self._dying: list = []  # Handles of the job's processes, to wait for their end.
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
        """Take `process` into the tree. On Windows it must have been started suspended
        (`SUSPENDED`): it runs only once it is in the job, so every process it starts is
        in the job too. Started running, its first helpers could be out before it is in."""
        self.pid = process.pid
        if sys.platform != "win32":
            self._group = process.pid
        if self._job:
            import ctypes

            handle = int(process._handle)
            if not self._kernel.AssignProcessToJobObject(self._job, handle):
                error = ctypes.get_last_error()
                with contextlib.suppress(OSError):
                    process.kill()  # Suspended: it would wait for ever.
                raise ctypes.WinError(error)
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
            ntdll.NtResumeProcess.restype = ctypes.c_long
            status = ntdll.NtResumeProcess(handle)
            if status != 0:
                with contextlib.suppress(OSError):
                    process.kill()
                raise OSError(f"Could not resume Chromium (NTSTATUS {status & 0xFFFFFFFF:#x})")

    def kill(self) -> None:
        if self._job:
            # Ends every process of the job; `reap` waits for them and closes the handle.
            # A process leaves the job's count before it has closed its files, and on a busy
            # machine that can take seconds: each of its threads must get the CPU once more to
            # exit. Only its own handle says when it is really over, so one is taken for each
            # before they are told to end, and they are moved ahead of the work around them.
            self._dying = [*self._dying, *self._open_members()]
            self._kernel.TerminateJobObject(self._job, 1)
        elif sys.platform != "win32" and self.pid is not None:
            # Popen uses start_new_session, so this group belongs only to us. macOS answers
            # EPERM for a group whose processes have all exited but are not reaped yet:
            # nothing is left to kill then, and `reap` collects them.
            with contextlib.suppress(ProcessLookupError, PermissionError):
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
            if sys.platform == "darwin":
                # A killed helper of the group can still be running a moment, and write into
                # the profile after it was removed: it is removed once none is left. One that
                # was being forked as the group was killed can have missed the signal, so the
                # group is killed again until it is empty.
                _gone(lambda: os.killpg(group, signal.SIGKILL), patience * 2)
        with self._guard:
            job, self._job = self._job, None
        if job:
            try:
                self._await_members(patience=15.0)
                self._drain(job, patience=2.0)
            finally:
                self._kernel.CloseHandle(job)

    def _open_members(self) -> list:
        """Windows: a handle to every process of the job, for waiting on its end. Each is
        raised to high priority on the way: it is about to be ended, and ends sooner so."""
        import ctypes

        listing = self._process_ids()
        asked = self._kernel.QueryInformationJobObject(
            self._job, 3, ctypes.byref(listing), ctypes.sizeof(listing), None
        )  # 3: JobObjectBasicProcessIdList
        if not asked:
            return []
        handles = []
        for index in range(listing.listed):
            # SYNCHRONIZE | PROCESS_SET_INFORMATION
            handle = self._kernel.OpenProcess(0x00100200, False, listing.ids[index])
            if handle:
                self._kernel.SetPriorityClass(handle, 0x00000080)  # HIGH_PRIORITY_CLASS
                handles.append(handle)
        return handles

    def _await_members(self, patience: float) -> None:
        """Windows: wait until every process the job had has ended and let go of its files."""
        dying, self._dying = self._dying, []
        deadline = time.monotonic() + patience
        for handle in dying:
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            self._kernel.WaitForSingleObject(handle, remaining)
            self._kernel.CloseHandle(handle)

    def _drain(self, job, patience: float) -> None:
        """Windows: wait until no process of the job is left running."""
        import ctypes

        accounting = self._accounting()
        deadline = time.monotonic() + patience
        while time.monotonic() < deadline:
            asked = self._kernel.QueryInformationJobObject(
                job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
            )  # 1: JobObjectBasicAccountingInformation
            if not asked or accounting.active_processes == 0:
                return
            time.sleep(0.02)

    def memory(self) -> int | None:
        """Bytes the whole tree uses, or None where that cannot be measured. Blocking.

        Linux: the PSS of every process in the group, which counts a page shared by several
        processes once in all; RSS where PSS cannot be read. Windows: the private bytes of
        every process in the job. Elsewhere None.
        """
        if sys.platform == "win32":
            with self._guard:
                return self._job_memory() if self._job else None
        group = self._group
        if group is None or not sys.platform.startswith("linux"):
            return None
        return _group_memory(group)

    def _job_memory(self) -> int | None:
        import ctypes

        listing = self._process_ids()
        asked = self._kernel.QueryInformationJobObject(
            self._job, 3, ctypes.byref(listing), ctypes.sizeof(listing), None
        )  # 3: JobObjectBasicProcessIdList
        if not asked and not listing.listed:
            return None
        counters = self._memory_counters()
        counters.size = ctypes.sizeof(counters)
        total = 0
        for index in range(listing.listed):
            handle = self._kernel.OpenProcess(0x1000, False, listing.ids[index])
            if not handle:  # PROCESS_QUERY_LIMITED_INFORMATION; it may have just exited.
                continue
            try:
                if self._kernel.K32GetProcessMemoryInfo(
                    handle, ctypes.byref(counters), counters.size
                ):
                    total += counters.private
            finally:
                self._kernel.CloseHandle(handle)
        return total


def _group_memory(group: int) -> int | None:
    """Linux: bytes used by the live processes of a process group, None if it has none."""
    total = 0
    found = False
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", "rb") as handle:
                fields = handle.read().rsplit(b")", 1)[1].split()
            if int(fields[2]) != group or fields[0] == b"Z":
                continue
        except (OSError, ValueError, IndexError):
            continue
        found = True
        total += _process_memory(entry.name)
    return total if found else None


def _process_memory(pid: str) -> int:
    # smaps_rollup needs Linux 4.14 and the right to inspect the process; status needs
    # neither. Its RSS then stands in, counting shared pages in full.
    for name, key in (("smaps_rollup", b"Pss:"), ("status", b"VmRSS:")):
        try:
            with open(f"/proc/{pid}/{name}", "rb") as handle:
                for line in handle:
                    if line.startswith(key):
                        return int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            continue
    return 0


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


def _from_ps():
    """macOS, which has no /proc: (pid, parent pid, command line) of every process."""
    try:
        listing = subprocess.run(
            ["ps", "-axww", "-o", "pid=", "-o", "ppid=", "-o", "command="],
            capture_output=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            yield int(parts[0]), int(parts[1]), parts[2] + b" "


def _of_profile(profile: Path):
    """(pid, parent pid) of live processes started with this profile's unique path; Linux
    and macOS."""
    path = os.fsencode(str(profile))
    if sys.platform == "darwin":
        # Arguments are joined by spaces there: the switch ends where the next one starts.
        needles = (b"--user-data-dir=" + path + b" ", b"--database=" + path + b"/")
        for pid, parent, command in _from_ps():
            if pid != os.getpid() and any(needle in command for needle in needles):
                yield pid, parent
        return
    if not sys.platform.startswith("linux"):
        return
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


def _gone(probe, patience: float) -> None:
    """Wait until `probe()` raises ProcessLookupError: what it asks about has ended."""
    deadline = time.monotonic() + patience
    while time.monotonic() < deadline:
        try:
            probe()
        except ProcessLookupError:
            return
        except OSError:
            return  # Not ours to ask about: nothing to wait for.
        time.sleep(0.01)


def _ended(pid: int) -> None:
    """Raise ProcessLookupError once `pid` has ended; one of our children is collected."""
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)
    os.kill(pid, 0)


def kill_strays(profile: Path, adopted: list[int]) -> None:
    """End what a group kill missed (the detached crash handler) and collect what is ours."""
    # On macOS the crash handler writes into the profile: gone before it is removed. It can
    # start a second one to watch itself, perhaps just as it is killed: looked for again.
    for _ in range(5 if sys.platform == "darwin" else 1):
        strays = [pid for pid, _ in _of_profile(profile)]
        if not strays:
            break
        for pid in strays:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        if sys.platform == "darwin":
            for pid in strays:
                _gone(lambda pid=pid: _ended(pid), 2.0)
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
  *) command=$(tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null) ||
       command=$(ps -o command= -p "$pid" 2>/dev/null)
     case "$command" in
       *"$1"*) kill -9 "-$pid" 2>/dev/null || kill -s KILL -- "-$pid" 2>/dev/null ;;
     esac ;;
esac
# The crash handler leaves the group; on macOS it would write into the profile again.
pkill -9 -f -- "--database=$1/" 2>/dev/null
[ "$2" = remove ] || exit 0
[ -f "$1/.leanpage-owner" ] || exit 0
for _ in 1 2 3 4 5; do
  rm -rf -- "$1" 2>/dev/null
  [ -e "$1" ] || exit 0
  sleep 1
done
"""


class Watchdog:
    """Linux and macOS: a sleeping `sh` that kills Chromium and removes its profile if we die
    uncleanly.

    Python runs no cleanup after SIGKILL, an OOM kill or a default SIGTERM. The kernel closing
    our end of a pipe is the one notification that still arrives, so a tiny shell waits on it.
    The pid is only trusted while that process still has this profile on its command line.
    """

    def __init__(self, profile: Path, *, remove: bool):
        self._process = None
        posix = sys.platform.startswith("linux") or sys.platform == "darwin"
        shell = shutil.which("sh") if posix else None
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
