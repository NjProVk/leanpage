"""The default tab count inside containers: cgroup limits read from made-up cgroup trees."""

from pathlib import Path

import leanpage.limits as limits
from leanpage.engine import Options

GIB = 1 << 30
UNLIMITED_V1 = "9223372036854771712"  # What cgroup v1 reports when no limit is set.


def tree(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content + "\n")
    return root


def test_cgroup_v2_quota_and_memory(tmp_path):
    root = tree(
        tmp_path,
        {
            "cgroup.controllers": "cpu memory pids",
            "cpu.max": "150000 100000",
            "memory.max": str(GIB),
        },
    )
    assert limits.cgroup_limits(root, "0::/\n") == (1.5, GIB)


def test_cgroup_v2_without_limits(tmp_path):
    root = tree(
        tmp_path, {"cgroup.controllers": "cpu", "cpu.max": "max 100000", "memory.max": "max"}
    )
    assert limits.cgroup_limits(root, "0::/\n") == (None, None)


def test_cgroup_v2_the_tightest_limit_on_the_path_counts(tmp_path):
    # A pod limits memory, its container limits CPU; the root cgroup has neither file.
    root = tree(
        tmp_path,
        {
            "cgroup.controllers": "cpu memory",
            "kubepods/pod1/memory.max": str(2 * GIB),
            "kubepods/pod1/cpu.max": "max 100000",
            "kubepods/pod1/app/memory.max": "max",
            "kubepods/pod1/app/cpu.max": "100000 100000",
        },
    )
    assert limits.cgroup_limits(root, "0::/kubepods/pod1/app\n") == (1.0, 2 * GIB)
    # A path this mount does not show (no cgroup namespace): the mount's own files count.
    assert limits.cgroup_limits(root, "0::/elsewhere/entirely\n") == (None, None)


def test_cgroup_v1_quota_and_memory(tmp_path):
    root = tree(
        tmp_path,
        {
            "cpu,cpuacct/cpu.cfs_quota_us": "50000",
            "cpu,cpuacct/cpu.cfs_period_us": "100000",
            "memory/memory.limit_in_bytes": str(GIB // 2),
        },
    )
    own = "12:memory:/docker/abc\n4:cpu,cpuacct:/docker/abc\n1:name=systemd:/docker/abc\n"
    assert limits.cgroup_limits(root, own) == (0.5, GIB // 2)


def test_cgroup_v1_without_limits(tmp_path):
    root = tree(
        tmp_path,
        {
            "cpu/cpu.cfs_quota_us": "-1",
            "cpu/cpu.cfs_period_us": "100000",
            "memory/memory.limit_in_bytes": UNLIMITED_V1,
        },
    )
    assert limits.cgroup_limits(root, "3:cpu:/\n2:memory:/\n") == (None, None)


def test_no_cgroups_at_all(tmp_path):
    assert limits.cgroup_limits(tmp_path / "missing", "") == (None, None)
    assert limits.cgroup_limits(tmp_path, "garbage without colons\n") == (None, None)


def test_tabs_follow_cpus_and_memory():
    assert limits.pages_for(cpus=16, memory=None) == 8
    assert limits.pages_for(cpus=4, memory=None) == 4
    assert limits.pages_for(cpus=0.5, memory=None) == 2
    # A 1-CPU, 1 GiB pod: two tabs; 512 MiB leaves room for one.
    assert limits.pages_for(cpus=1, memory=GIB) == 2
    assert limits.pages_for(cpus=1, memory=GIB // 2) == 1
    assert limits.pages_for(cpus=8, memory=2 * GIB) == 6
    assert limits.pages_for(cpus=8, memory=64 * 1024 * 1024) == 1, "never fewer than one"


def test_the_default_reads_the_container(monkeypatch):
    monkeypatch.delenv("LEANPAGE_MAX_PAGES", raising=False)
    monkeypatch.setattr(limits, "cgroup_limits", lambda *_: (1.0, GIB))
    monkeypatch.setattr(limits, "host_cpus", lambda: 32)
    assert Options().max_pages == 2
    monkeypatch.setattr(limits, "cgroup_limits", lambda *_: (None, None))
    assert Options().max_pages == 8
    monkeypatch.setenv("LEANPAGE_MAX_PAGES", "5")
    assert Options().max_pages == 5, "the environment still decides when it is set"
