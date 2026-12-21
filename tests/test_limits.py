"""The default tab count inside containers: cgroup limits read from made-up cgroup trees."""

from pathlib import Path

import pytest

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


def test_memory_left_reads_the_cgroup_or_the_machine(tmp_path):
    from leanpage.limits import memory_left

    cgroup = tmp_path / "sys" / "fs" / "cgroup"
    (cgroup / "app").mkdir(parents=True)
    (cgroup / "app" / "memory.max").write_text("2147483648\n")
    (cgroup / "app" / "memory.current").write_text("1610612736\n")
    assert memory_left(cgroup, "0::/app\n") == (536870912, 2147483648)
    (cgroup / "app" / "memory.max").write_text("max\n")
    (tmp_path / "proc").mkdir()
    (tmp_path / "proc" / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 600 kB\n")
    assert memory_left(cgroup, "0::/app\n") == (600 * 1024, 1000 * 1024)


def test_an_adaptive_limit_follows_the_memory_left():
    import asyncio
    from dataclasses import replace

    from leanpage import engine as engine_module

    async def scenario():
        async def settle():  # The slot taken away, and the task that took it done.
            for _ in range(3):
                await asyncio.sleep(0)

        engine = engine_module.Engine(asyncio.get_running_loop())
        engine.options = replace(engine.options, max_pages=2, adaptive=True)
        engine._capacity = 2
        engine.slots = engine_module._Slots(2, engine._returned)
        await engine.slots.acquire()
        await engine.slots.acquire()
        plenty, short = (8 << 30, 16 << 30), (100 << 20, 16 << 30)
        engine.waiting = 3
        for _ in range(5):
            engine._adjust(plenty)
        assert engine.max_pages == 4, "up to twice max_pages while requests wait"
        engine._adjust(short)
        await settle()
        assert engine.max_pages == 3 and engine.in_use == 2, "a free slot taken away"
        engine.waiting = 0
        engine._adjust(short)
        await settle()
        assert engine.max_pages == 2
        engine._adjust(short)  # Both slots busy: the next one that comes back goes.
        assert engine.max_pages == 2
        engine.slots.release()
        await settle()
        assert engine.max_pages == 1 and engine.in_use == 1
        engine._adjust(None)  # The system does not say: nothing changes.
        assert engine.max_pages == 1

    asyncio.run(scenario())

    saved = engine_module._options
    try:
        engine_module.configure(max_pages="auto")
        assert engine_module.options().adaptive and engine_module.options().max_pages >= 1
        engine_module.configure(max_pages=3)
        assert not engine_module.options().adaptive
    finally:
        engine_module._options = saved


def test_an_adaptive_limit_follows_the_cpu():
    import asyncio
    from dataclasses import replace

    from leanpage import engine as engine_module

    async def scenario():
        async def settle():
            for _ in range(3):
                await asyncio.sleep(0)

        engine = engine_module.Engine(asyncio.get_running_loop())
        engine.options = replace(engine.options, max_pages=4, adaptive=True)
        engine._capacity = 4
        engine.slots = engine_module._Slots(4, engine._returned)
        plenty = (8 << 30, 16 << 30)
        engine.waiting = 3
        engine._adjust(plenty, busy=0.9)
        assert engine.max_pages == 4, "no tab added while the CPU is nearly full"
        engine._adjust(plenty, busy=0.5, browser=0.95)
        assert engine.max_pages == 4, "nor while the browser process is the busy one"
        for _ in range(engine_module._BROWSER_CALM_LOOKS - 1):
            engine._adjust(plenty, busy=0.5, browser=0.3)
        assert engine.max_pages == 4, "nor for a few looks after it was"
        engine._adjust(plenty, busy=0.5, browser=0.3)
        assert engine.max_pages == 5
        for _ in range(2):
            engine._adjust(plenty, busy=0.99)
        await settle()
        assert engine.max_pages == 5, "a moment of full CPU is not enough"
        engine._adjust(plenty, busy=0.99)
        await settle()
        assert engine.max_pages == 4, "three looks in a row are"
        for _ in range(12):
            engine._adjust(plenty, busy=1.0)
            await settle()
        assert engine.max_pages == 2, "down to half the start, not below"
        engine._adjust(plenty, busy=0.2)
        assert engine.max_pages == 3, "and up again once the CPU is free"

    asyncio.run(scenario())


def test_the_cpu_in_use_counts_only_the_cores_this_process_may_use():
    # taskset or a container's cpuset: the other cores may be idle while these are full.
    stat = (
        "cpu  400 0 400 200 0 0 0 0\ncpu0 300 0 300 0 0 0 0 0\ncpu1 100 0 100 200 0 0 0 0\nintr 1\n"
    )
    busy, every = limits._machine_cpu(stat, allowed={0})
    assert busy == every, "its one core is busy all the time"
    busy, every = limits._machine_cpu(stat, allowed={0, 1})
    assert busy / every == pytest.approx(0.8)


def test_a_tab_taken_away_as_the_last_busy_one_lets_a_replacement_begin():
    import asyncio

    from leanpage import engine as engine_module

    async def scenario():
        engine = engine_module.Engine(asyncio.get_running_loop())
        engine._capacity = 2
        engine.slots = engine_module._Slots(2, engine._returned)
        await engine.slots.acquire()
        await engine.slots.acquire()
        engine.slots.release()
        engine._shrink()
        await asyncio.sleep(0)  # The free one goes.
        engine._shrink()  # And the busy one, once it is back.
        engine._drained = asyncio.Event()  # A replacement waits for it as well.
        for _ in range(3):
            await asyncio.sleep(0)
        engine._shrink()
        await asyncio.sleep(0)
        engine.slots.release()
        await asyncio.wait_for(engine._drained.wait(), 1)
        assert engine.in_use == 0

    asyncio.run(scenario())
