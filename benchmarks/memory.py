"""How much does the shared Chromium cost? Processes, memory and speed for N proxied sessions.

    python benchmarks/memory.py              # 40 sessions, each through its own proxy account
    python benchmarks/memory.py --sessions 100 --pages 4

Everything runs on loopback: a tiny local site and a local authenticated proxy. Memory is PSS
on Linux (shared pages counted once) and USS elsewhere (needs `pip install psutil`). Real pages
are far heavier than the test page, so read these numbers as the engine's own overhead.
"""

import argparse
import asyncio
import collections
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

import leanpage  # noqa: E402
from leanpage import AsyncSession  # noqa: E402
from leanpage.engine import options as engine_options  # noqa: E402
from servers import AuthProxy, Origin  # noqa: E402


def kind(command: str) -> str:
    if "leanpage-watchdog" in command:
        return "watchdog"
    if "chrome_crashpad_handler" in command:
        return "crash handler"
    if "--type=" not in command:
        return "browser"
    kind = command.split("--type=")[1].split()[0]
    if kind == "utility" and "--utility-sub-type=" in command:
        return command.split("--utility-sub-type=")[1].split()[0].split(".")[0] + " service"
    return kind


def census(profile: str) -> tuple[dict, int]:
    """Processes that belong to this Chromium, by type, and their memory in MB."""
    counts: collections.Counter = collections.Counter()
    memory = 0
    if sys.platform.startswith("linux"):
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                command = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode()
                if profile not in command:
                    continue
                rollup = (entry / "smaps_rollup").read_text()
            except (OSError, UnicodeDecodeError):
                continue
            memory += next(int(line.split()[1]) for line in rollup.splitlines() if "Pss:" in line)
            counts[kind(command)] += 1
        return dict(sorted(counts.items())), memory // 1024
    import psutil

    for process in psutil.process_iter(["cmdline"]):
        try:
            command = " ".join(process.info["cmdline"] or ())
            if profile in command:
                memory += process.memory_full_info().uss // 1024
                counts[kind(command)] += 1
        except (psutil.Error, OSError):
            continue
    return dict(sorted(counts.items())), memory // 1024


async def main(sessions: int, pages: int) -> dict:
    origin = await Origin().start()
    users = {f"user{index}": f"secret{index}" for index in range(sessions)}
    proxy = await AuthProxy(users).start()
    report: dict = {"sessions": sessions}

    started = time.perf_counter()
    anchor = AsyncSession()
    await anchor.get(origin.url("/"))
    report["cold_start_and_first_page_s"] = round(time.perf_counter() - started, 2)
    state = leanpage.stats()[0]
    report["max_pages"] = state["max_pages"]
    profile = state["profile"]
    await asyncio.sleep(engine_options().tab_ttl + 2)  # The first page's tab is closed again.
    by_type, memory = census(profile)
    report["idle_one_session"] = {"processes": sum(by_type.values()), "mb": memory, **by_type}

    peak = 0
    running = True

    async def watch():
        nonlocal peak
        while running:
            peak = max(peak, (await asyncio.to_thread(census, profile))[1])
            await asyncio.sleep(0.2)

    watcher = asyncio.ensure_future(watch())
    opened = [AsyncSession(proxy=proxy.url(user)) for user in users]
    started = time.perf_counter()
    loads = [session.get(origin.url("/headers")) for session in opened for _ in range(pages)]
    answers = await asyncio.gather(*loads)
    elapsed = time.perf_counter() - started
    running = False
    await watcher
    report["pages"] = len(answers)
    report["all_ok"] = all(answer.status_code == 200 for answer in answers)
    report["pages_per_second"] = round(len(answers) / elapsed, 1)
    report["peak_mb"] = peak

    by_type, memory = census(profile)
    report["just_after_the_burst"] = {"processes": sum(by_type.values()), "mb": memory}
    # Emptied tabs wait `tab_ttl` seconds for their session's next request, then are closed.
    await asyncio.sleep(engine_options().tab_ttl + 2)
    by_type, memory = census(profile)
    report["idle_all_sessions"] = {"processes": sum(by_type.values()), "mb": memory, **by_type}

    started = time.perf_counter()
    for _ in range(30):
        await anchor.get(origin.url("/status/200"))
    report["ms_per_page_sequential"] = round((time.perf_counter() - started) / 30 * 1000)

    await asyncio.gather(anchor.close(), *(session.close() for session in opened))
    await origin.close()
    await proxy.close()
    by_type, memory = census(profile)
    report["after_close"] = {
        "processes": sum(by_type.values()),
        "profile_left": Path(profile).exists(),
    }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sessions", type=int, default=40)
    parser.add_argument("--pages", type=int, default=4, help="page loads per session")
    options = parser.parse_args()
    print(json.dumps(asyncio.run(main(options.sessions, options.pages)), indent=2))
