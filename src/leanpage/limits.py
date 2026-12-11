"""What this process may use: CPUs and memory as a container's cgroup limits them.

Inside a container `os.cpu_count()` is the host's count: a pod limited to one CPU and 1 GiB
on a 32-core node would otherwise open eight tabs and be killed for its memory. The default
`max_pages` comes from here; LEANPAGE_MAX_PAGES and `configure(max_pages=...)` still win.

cgroup v2 (current Docker, Kubernetes, systemd) and v1 are both read. Elsewhere, and on
Linux without limits, the answer is the CPUs this process may run on.
"""

import contextlib
import math
import os
import sys
import time
from pathlib import Path

ROOT = Path("/sys/fs/cgroup")
BROWSER_MB = 300  # Chromium's own processes before any tab: see docs/server.md.
TAB_MB = 250  # A typical tab; real pages take 50 to 300 MB.
_UNLIMITED = 1 << 62  # cgroup v1 writes a number near 2**63 when nothing is set.


def host_cpus() -> int:
    """The CPUs this process may run on: its affinity mask, else the machine's count."""
    try:
        return len(os.sched_getaffinity(0)) or 1
    except (AttributeError, OSError):  # Not Linux.
        return os.cpu_count() or 1


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return None


def _chain(mount: Path, path: str) -> list[Path]:
    """The cgroup directory of `path` under `mount` and its parents up to the mount.

    A path the mount does not show (a container without its own cgroup namespace sees the
    host's path but has only its own cgroup mounted) leaves just the mount itself.
    """
    current = mount.joinpath(*[part for part in path.split("/") if part not in ("", ".", "..")])
    if not current.is_dir():
        return [mount]
    found = [current]
    while current != mount:
        current = current.parent
        found.append(current)
    return found


def _v2(root: Path, path: str) -> tuple[float | None, int | None]:
    cpus = memory = None
    for folder in _chain(root, path):
        quota = (_read(folder / "cpu.max") or "max").split()
        if quota[0] != "max" and len(quota) == 2:
            with_quota = int(quota[0]) / int(quota[1])
            cpus = with_quota if cpus is None else min(cpus, with_quota)
        most = _read(folder / "memory.max") or "max"
        if most.isdigit():
            memory = int(most) if memory is None else min(memory, int(most))
    return cpus, memory


def _v1(root: Path, paths: dict[str, str]) -> tuple[float | None, int | None]:
    cpus = memory = None
    for name in ("cpu,cpuacct", "cpuacct,cpu", "cpu"):
        mount = root / name
        if (mount / "cpu.cfs_quota_us").is_file():
            for folder in _chain(mount, paths.get("cpu", "/")):
                quota = _read(folder / "cpu.cfs_quota_us") or "-1"
                period = _read(folder / "cpu.cfs_period_us") or "0"
                if quota.isdigit() and period.isdigit() and int(quota) > 0 and int(period) > 0:
                    with_quota = int(quota) / int(period)
                    cpus = with_quota if cpus is None else min(cpus, with_quota)
            break
    mount = root / "memory"
    if mount.is_dir():
        for folder in _chain(mount, paths.get("memory", "/")):
            most = _read(folder / "memory.limit_in_bytes") or ""
            if most.isdigit() and int(most) < _UNLIMITED:
                memory = int(most) if memory is None else min(memory, int(most))
    return cpus, memory


def cgroup_limits(
    root: Path | None = None, own: str | None = None
) -> tuple[float | None, int | None]:
    """(CPUs, memory in bytes) the cgroup of this process allows; None where it sets none.

    `root` is where cgroups are mounted and `own` the text of /proc/self/cgroup; both are
    read from the system when not given.
    """
    if root is None:
        if not sys.platform.startswith("linux"):
            return None, None
        root = ROOT
    if own is None:
        own = _read(Path("/proc/self/cgroup")) or ""
    paths: dict[str, str] = {}
    for line in own.splitlines():
        parts = line.split(":", 2)
        if len(parts) == 3:
            for controller in parts[1].split(",") if parts[1] else [""]:
                paths[controller] = parts[2]
    try:
        if (root / "cgroup.controllers").is_file():  # The unified hierarchy: cgroup v2.
            return _v2(root, paths.get("", "/"))
        return _v1(root, paths)
    except (OSError, ValueError, ZeroDivisionError):
        return None, None


def pages_for(cpus: float, memory: int | None) -> int:
    """Tabs at once for this many CPUs and this much memory (None: no limit).

    One tab per CPU, between 2 and 8, and no more than fit in the memory next to the
    browser itself; at least one.
    """
    by_cpu = max(2, min(8, math.ceil(cpus)))
    if memory is None:
        return by_cpu
    by_memory = (memory // (1 << 20) - BROWSER_MB) // TAB_MB
    return max(1, min(by_cpu, by_memory))


def default_pages() -> int:
    """The default `max_pages` for this machine, or this container."""
    quota, memory = cgroup_limits()
    cpus = host_cpus()
    return pages_for(cpus if quota is None else min(cpus, quota), memory)


def memory_left(root: Path | None = None, own: str | None = None) -> tuple[int, int] | None:
    """(bytes still free, bytes in all) for this process: its cgroup's limit and use on
    Linux when one is set, else the machine's; None where the system does not say."""
    if sys.platform.startswith("linux") or root is not None:
        root = ROOT if root is None else root
        if own is None:
            own = _read(Path("/proc/self/cgroup")) or ""
        path = next(
            (line.split(":", 2)[2] for line in own.splitlines() if line.startswith("0::")), None
        )
        if path is not None:
            folder = root / path.lstrip("/")
            limit, used = _read(folder / "memory.max"), _read(folder / "memory.current")
            if limit and used and limit.strip().isdigit() and used.strip().isdigit():
                total = int(limit)
                if total < _UNLIMITED:
                    return max(total - int(used), 0), total
        info = _read(root.parents[2] / "proc" / "meminfo") or ""  # /sys/fs/cgroup: /proc
        fields = dict(
            (line.split(":")[0], int(line.split()[1]) * 1024)
            for line in info.splitlines()
            if line.count(":") == 1 and line.split()[1:2] and line.split()[1].isdigit()
        )
        if "MemAvailable" in fields and "MemTotal" in fields:
            return fields["MemAvailable"], fields["MemTotal"]
        return None
    if sys.platform == "win32":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_ulong),
                ("load", ctypes.c_ulong),
                ("total", ctypes.c_ulonglong),
                ("available", ctypes.c_ulonglong),
                ("page_total", ctypes.c_ulonglong),
                ("page_available", ctypes.c_ulonglong),
                ("virtual_total", ctypes.c_ulonglong),
                ("virtual_available", ctypes.c_ulonglong),
                ("extended", ctypes.c_ulonglong),
            ]

        status = Status()
        status.length = ctypes.sizeof(Status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.available), int(status.total)
    return None


def _machine_cpu(
    stat: str | None = None, allowed: set[int] | None = None
) -> tuple[float, float] | None:
    """(busy CPU seconds, all CPU seconds) since boot, summed over the CPUs this process may
    run on (its affinity); None if unknown. `stat` and `allowed` stand in for /proc/stat
    and the affinity in tests."""
    if sys.platform.startswith("linux") or stat is not None:
        if stat is None:
            stat = _read(Path("/proc/stat")) or ""
        if allowed is None:
            with contextlib.suppress(AttributeError, OSError):
                allowed = os.sched_getaffinity(0)
        busy = every = 0
        for line in stat.splitlines():
            name, _, rest = line.partition(" ")
            if not (name.startswith("cpu") and name[3:].isdigit()):
                continue
            if allowed is not None and int(name[3:]) not in allowed:
                continue  # Another process's core: how busy it is does not matter here.
            ticks = [int(value) for value in rest.split()[:8] if value.isdigit()]
            if len(ticks) < 5:
                continue
            every += sum(ticks)
            busy += sum(ticks) - ticks[3] - ticks[4]  # Not idle, not waiting for the disk.
        if not every:
            return None
        hertz = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        return busy / hertz, every / hertz
    if sys.platform == "win32":
        import ctypes

        idle, kernel, user = (ctypes.c_ulonglong() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return None
        every = (kernel.value + user.value) / 1e7  # Kernel time includes the idle time.
        return every - idle.value / 1e7, every
    return None


def _cgroup_cpu() -> tuple[float, float] | None:
    """(CPU seconds this cgroup used, CPUs its quota allows), on Linux with cgroup v2 and a
    quota; None otherwise."""
    if not sys.platform.startswith("linux"):
        return None
    own = _read(Path("/proc/self/cgroup")) or ""
    path = next(
        (line.split(":", 2)[2] for line in own.splitlines() if line.startswith("0::")), None
    )
    if path is None:
        return None
    quota, _memory = cgroup_limits()
    if quota is None:
        return None
    stat = _read(ROOT / path.lstrip("/") / "cpu.stat") or ""
    for line in stat.splitlines():
        name, _, value = line.partition(" ")
        if name == "usage_usec" and value.strip().isdigit():
            return int(value) / 1e6, quota
    return None


def process_cpu(pid: int) -> float | None:
    """CPU seconds a process has used, user and system; None where it cannot be read.

    On Linux only its main thread counts: the browser process has more, and it is the main
    one that runs out of a core first."""
    if sys.platform.startswith("linux"):
        text = _read(Path(f"/proc/{pid}/task/{pid}/stat")) or ""
        fields = text.rsplit(")", 1)[-1].split()
        if len(fields) < 13:
            return None
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
        if not handle:
            return None
        try:
            times = [ctypes.c_ulonglong() for _ in range(4)]
            if not ctypes.windll.kernel32.GetProcessTimes(
                handle, *(ctypes.byref(value) for value in times)
            ):
                return None
            return (times[2].value + times[3].value) / 1e7  # kernel + user, 100 ns units
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    return None


class CpuMeter:
    """How busy the CPU was since the last look: the machine's, or a container's against
    its quota, and one process's (the browser's) in cores. None where the system does not
    say."""

    def __init__(self, pid: int | None = None):
        self.pid = pid
        self._clock = time.monotonic()
        self._machine = _cgroup_cpu() or _machine_cpu()
        self._process = process_cpu(pid) if pid else None

    def look(self) -> tuple[float | None, float | None]:
        """(share of the CPU in use, 0 to 1; cores the process used) since the last look."""
        now = time.monotonic()
        wall, self._clock = now - self._clock, now
        machine = None
        container = _cgroup_cpu()
        current = container or _machine_cpu()
        if current and self._machine and wall > 0:
            if container:  # Seconds used against the seconds the quota allows.
                machine = (current[0] - self._machine[0]) / (wall * current[1])
            elif current[1] > self._machine[1]:
                machine = (current[0] - self._machine[0]) / (current[1] - self._machine[1])
        self._machine = current
        process = None
        if self.pid:
            used = process_cpu(self.pid)
            if used is not None and self._process is not None and wall > 0:
                process = (used - self._process) / wall
            self._process = used
        clamp = None if machine is None else min(max(machine, 0.0), 1.0)
        return clamp, process
