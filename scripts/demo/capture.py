"""Run the terminal scene's commands for real and keep what they printed, and when.

    python scripts/demo/capture.py scripts/demo/terminal.json

Run it on Linux with the Python of a virtual environment that has leanpage installed from
PyPI, as a user would. Each command runs in bash in this folder; every line of its output is
kept with the second it arrived, so the recording replays the real timing.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMMANDS = [
    "cat books.py",
    "python books.py",
    "leanpage api https://quotes.toscrape.com/scroll",
]


def run(command: str) -> dict:
    environment = os.environ | {"PYTHONUNBUFFERED": "1", "COLUMNS": "100"}
    started = time.perf_counter()
    process = subprocess.Popen(
        ["bash", "-c", command],
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=environment,
        text=True,
        bufsize=1,
    )
    lines = []
    for line in process.stdout:
        lines.append([round(time.perf_counter() - started, 3), line.rstrip("\n")])
    process.wait()
    return {
        "command": command,
        "lines": lines,
        "end": round(time.perf_counter() - started, 3),
        "status": process.returncode,
    }


def main() -> None:
    target = Path(sys.argv[1] if len(sys.argv) > 1 else HERE / "terminal.json")
    # The venv's own python and leanpage, under their plain names.
    path = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    os.environ["PATH"] = path
    scene = [run(command) for command in COMMANDS]
    target.write_text(json.dumps(scene, indent=1, ensure_ascii=False), encoding="utf-8")
    for step in scene:
        print(step["command"], "->", len(step["lines"]), "lines,", step["end"], "s")


if __name__ == "__main__":
    main()
