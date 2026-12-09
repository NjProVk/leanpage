"""A current Chrome for leanpage: Google's "Chrome for Testing" builds, `leanpage install`.

Chrome for Testing is the regular Chrome, packaged by Google for automation: one archive
per version and platform, without auto-updates. leanpage keeps them in its own folder and
prefers the newest one there to a browser installed on the system.

`shell=True` installs chrome-headless-shell instead: Chrome's old headless mode as a program
of its own, smaller and lighter, but headless only, and sites can tell it from
Chrome by its fingerprint.
"""

import datetime
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from .errors import LeanpageError

log = logging.getLogger(__name__)

_INDEX = "https://googlechromelabs.github.io/chrome-for-testing/"
CHANNELS = ("stable", "beta", "dev", "canary")
CHROME, SHELL = "chrome", "chrome-headless-shell"  # The kinds of download leanpage uses.

# Where Chrome's executable is inside each platform's archive.
_EXECUTABLES = {
    "linux64": "chrome-linux64/chrome",
    "linux-arm64": "chrome-linux-arm64/chrome",
    "win64": "chrome-win64/chrome.exe",
    "win32": "chrome-win32/chrome.exe",
    "mac-x64": (
        "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    ),
    "mac-arm64": (
        "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
    ),
}


def platform_key() -> str | None:
    """Chrome for Testing's name for this machine, or None where it has no build."""
    machine = platform.machine().lower()
    if sys.platform.startswith("linux"):
        if machine in {"x86_64", "amd64"}:
            return "linux64"
        return "linux-arm64" if machine in {"aarch64", "arm64"} else None  # Since Chrome 153.
    if sys.platform == "win32":
        return "win32" if machine in {"x86", "i386", "i686"} else "win64"
    if sys.platform == "darwin":
        return "mac-arm64" if machine == "arm64" else "mac-x64"
    return None


def executable_path(kind: str, key: str) -> str:
    """Where the executable is inside an archive of this kind for this platform."""
    if kind == SHELL:
        return f"{SHELL}-{key}/{SHELL}" + (".exe" if key.startswith("win") else "")
    return _EXECUTABLES[key]


def browsers_dir() -> Path:
    """Where `leanpage install` keeps browsers: LEANPAGE_BROWSERS_PATH, or a cache folder."""
    own = os.environ.get("LEANPAGE_BROWSERS_PATH")
    if own:
        return Path(own).expanduser()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "leanpage" / "browsers"


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def installed() -> list[tuple[str, Path]]:
    """(version, executable) of every Chrome installed here for this machine, newest first.

    Headless shells count too; at the same version Chrome comes first.
    """
    key = platform_key()
    root = browsers_dir()
    if key is None or not root.is_dir():
        return []
    found = []
    for folder in root.iterdir():
        for kind in (CHROME, SHELL):
            match = re.fullmatch(rf"{kind}-([\d.]+)-{re.escape(key)}", folder.name)
            executable = folder / executable_path(kind, key)
            if match and executable.is_file():
                found.append((match.group(1), kind == CHROME, executable))
    found.sort(key=lambda item: (_version(item[0]), item[1]), reverse=True)
    return [(version, executable) for version, _, executable in found]


def _fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as answer:  # noqa: S310 - a fixed https URL
        return json.load(answer)


def resolve(version: str = "stable", *, shell: bool = False) -> tuple[str, str]:
    """(version, download URL) of Chrome for this machine; with `shell`, of its headless shell.

    `version` is a channel ("stable", "beta", "dev", "canary"), a major version ("129")
    or an exact one ("129.0.6668.58").
    """
    key = platform_key()
    if key is None:
        raise LeanpageError(
            f"Google publishes no Chrome for Testing build for {platform.system()} "
            f"{platform.machine()}. Install Chromium with the system's package manager."
        )
    wanted = version.strip().lower()
    if wanted in CHANNELS:
        entry = _fetch_json(_INDEX + "last-known-good-versions-with-downloads.json")
        entry = entry["channels"][wanted.capitalize()]
    elif re.fullmatch(r"\d+", wanted):
        milestones = _fetch_json(_INDEX + "latest-versions-per-milestone-with-downloads.json")
        entry = milestones["milestones"].get(wanted)
        if entry is None:
            raise LeanpageError(f"Chrome for Testing has no version {wanted} (it starts at 113)")
    elif re.fullmatch(r"\d+(\.\d+){3}", wanted):
        versions = _fetch_json(_INDEX + "known-good-versions-with-downloads.json")["versions"]
        entry = next((item for item in versions if item["version"] == wanted), None)
        if entry is None:
            raise LeanpageError(f"Chrome for Testing has no version {wanted}")
    else:
        raise ValueError('version must be a channel ("stable"), a major ("129") or exact')
    kind = SHELL if shell else CHROME
    downloads = entry.get("downloads", {}).get(kind, [])
    url = next((item["url"] for item in downloads if item["platform"] == key), None)
    if url is None:
        raise LeanpageError(f"Chrome for Testing has no {kind} {entry['version']} for {key}")
    return entry["version"], url


def _download(url: str, target: Path, say) -> None:
    with urllib.request.urlopen(url, timeout=60) as answer, target.open("wb") as file:  # noqa: S310
        total = int(answer.headers.get("Content-Length") or 0)
        done = shown = 0
        while chunk := answer.read(1 << 20):
            file.write(chunk)
            done += len(chunk)
            percent = done * 100 // total if total else 0
            if total and percent >= shown + 10:
                shown = percent - percent % 10
                say(f"  {shown}% of {total / 1e6:.0f} MB")


def _unpack(archive: Path, target: Path) -> None:
    if sys.platform == "darwin" and shutil.which("ditto"):
        # An app bundle is full of symbolic links, which Python's zipfile cannot make.
        subprocess.run(["ditto", "-x", "-k", str(archive), str(target)], check=True)
        return
    with zipfile.ZipFile(archive) as bundle:
        for member in bundle.infolist():
            path = Path(bundle.extract(member, target))
            mode = (member.external_attr >> 16) & 0o777
            if mode and sys.platform != "win32":
                path.chmod(mode)  # zipfile drops the executable bits.


def _settle(staging: Path, inner: str) -> None:
    """Give the archive's one top folder the name leanpage expects (`inner`'s first part).

    Older Linux ARM archives, for one, unpack into the folder the x64 ones use.
    """
    expected = staging / inner.split("/", 1)[0]
    folders = [path for path in staging.iterdir() if path.is_dir()]
    if not expected.exists() and len(folders) == 1:
        folders[0].rename(expected)


def install(
    version: str = "stable", *, force: bool = False, shell: bool = False, say=print
) -> Path:
    """Download Chrome for this machine unless it is here already; returns the executable.

    `shell=True` downloads chrome-headless-shell instead (see the module's description).
    """
    exact, url = resolve(version, shell=shell)
    key = platform_key()
    kind = SHELL if shell else CHROME
    name = "Chrome headless shell" if shell else "Chrome"
    root = browsers_dir()
    folder = root / f"{kind}-{exact}-{key}"
    inner = executable_path(kind, key)
    executable = folder / inner
    if executable.is_file() and not force:
        say(f"{name} {exact} is already installed: {executable}")
        return executable
    root.mkdir(parents=True, exist_ok=True)
    say(f"Downloading {name} {exact} for {key} from {url}")
    with tempfile.TemporaryDirectory(prefix=".leanpage-install-", dir=root) as scratch:
        archive = Path(scratch) / "chrome.zip"
        _download(url, archive, say)
        staging = Path(scratch) / "unpacked"
        _unpack(archive, staging)
        _settle(staging, inner)
        if not (staging / inner).is_file():
            raise LeanpageError(f"The archive from {url} has no {inner}")
        if folder.exists():
            shutil.rmtree(folder)
        staging.rename(folder)  # Whole or not at all: a half-unpacked folder never counts.
    say(f"Installed: {executable}")
    return executable


def missing_libraries(executable: Path) -> list[str]:
    """Shared libraries the Linux executable needs and this system lacks."""
    if not sys.platform.startswith("linux") or not shutil.which("ldd"):
        return []
    try:
        report = subprocess.run(
            ["ldd", str(executable)], capture_output=True, text=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return sorted({line.split()[0] for line in report.splitlines() if "not found" in line})


def system_packages(executable: Path) -> list[str]:
    """The Debian packages Chrome lists for itself (deb.deps next to the executable)."""
    listing = executable.parent / "deb.deps"
    if not listing.is_file():
        return []
    return [line.strip() for line in listing.read_text().splitlines() if line.strip()]


def install_system_packages(executable: Path, say=print) -> bool:
    """Install what Chrome needs from apt (Debian, Ubuntu). Needs root."""
    packages = system_packages(executable)
    if not packages or not shutil.which("apt-get"):
        say("No package list for this system; install the libraries `ldd` reports as missing.")
        return False
    command = ["apt-get", "satisfy", "-y", "--no-install-recommends", ", ".join(packages)]
    if os.geteuid() != 0:
        say("Installing the libraries needs root. Run this once:")
        say("  sudo apt-get update && sudo " + " ".join(command[:-1]) + f" '{command[-1]}'")
        return False
    subprocess.run(["apt-get", "update"], check=True)
    subprocess.run(command, check=True)
    return True


# Chrome 129 was released on 2024-09-17; a new major version follows every four weeks.
_KNOWN = (129, datetime.date(2024, 9, 17))


def expected_major(today: datetime.date | None = None) -> int:
    """About which major version current Chrome stable has, without asking the network."""
    major, released = _KNOWN
    return major + ((today or datetime.date.today()) - released).days // 28


def outdated(user_agent: str, today: datetime.date | None = None) -> str | None:
    """A warning when the browser is much older than current Chrome, else None."""
    match = re.search(r"Chrome/(\d+)\.", user_agent)
    if not match:
        return None
    major, current = int(match.group(1)), expected_major(today)
    if major >= current - 6:
        return None
    return (
        f"This Chrome is version {major}; current Chrome is about {current}. Sites can tell an "
        "outdated browser. `leanpage install` downloads a current one."
    )
