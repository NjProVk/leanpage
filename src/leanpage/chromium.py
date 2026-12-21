import asyncio
import base64
import contextlib
import copy
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from . import compat
from .cdp import CDP
from .errors import BrowserNotFoundError, LeanpageError, ProtocolError
from .fonts import FontPreferences
from .processes import SUSPENDED, ProcessTree, Watchdog, adopted_helpers, kill_strays
from .proxy import Proxy
from .relay import Relay, Resolver
from .relay import needed as relay_needed
from .storage import PID, ProfileDirectory
from .workers import Workers

log = logging.getLogger(__name__)
_root_notice = False  # Said once per process, not once per browser start.

# What every Chromium leanpage starts goes without, the Browser API's too: Chromium's own
# services that talk to their servers in the background, through the browser's proxy
# (translation, hints, media discovery, autofill, certificate lists, feeds, crash reports,
# pings), and built-in extensions with background pages, a process per browser context.
QUIET_ARGS = (
    "--disable-component-extensions-with-background-pages",
    "--disable-breakpad",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-search-engine-choice-screen",
    "--no-pings",
    "--no-service-autorun",
    "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,"
    "CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions",
)
STARTUP_TIMEOUT = 60.0  # Seconds a cold Chromium start may take.
_LONGEST_LOG = 1 << 20  # Bytes of a running browser's log.


def _diagnosis(profile: Path) -> str:
    """Why Chromium failed, from its own log, before that log is removed with the profile."""
    try:
        text = (profile / "browser.log").read_bytes()[-2000:].decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()][-5:]
    if not lines:
        return ""
    hint = ""
    lowered = text.lower()
    if "shared libraries" in lowered:
        hint = (
            " A system library is missing: install the browser with the system package"
            " manager so that its dependencies come with it."
        )
    elif "sandbox" in lowered:
        hint = (
            " The sandbox cannot start here (common in containers): set LEANPAGE_SANDBOX=0"
            " or call configure(sandbox=False)."
        )
    elif "display" in lowered or "x server" in lowered:
        hint = " headless=False needs a display."
    return "." + hint + " Chromium said: " + " | ".join(lines)


def _small_shared_memory() -> bool:
    """Containers default /dev/shm to 64 MB, which crashes renderers on heavier pages."""
    try:
        stats = os.statvfs("/dev/shm")
    except OSError:
        return True
    return stats.f_frsize * stats.f_blocks < 512 * 1024 * 1024


def registered_browsers() -> list[Path]:
    """Where Windows says Chrome and Edge are installed (their App Paths entries)."""
    import winreg

    found = []
    for name in ("chrome.exe", "msedge.exe"):
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            key = f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\{name}"
            try:
                with winreg.OpenKey(hive, key) as entry:
                    found.append(Path(winreg.QueryValue(entry, None).strip('"')))
            except OSError:
                pass
    return found


def _unwrapped(found: str) -> str:
    """Linux packages put a shell launcher on PATH that adds two `cat` processes; skip it."""
    real = Path(found).resolve()
    for name in ("chrome", "msedge"):
        binary = real.parent / name
        if real.name != name and real.parent.name in {"chrome", "msedge"} and binary.is_file():
            with contextlib.suppress(OSError):
                with real.open("rb") as launcher:
                    if launcher.read(2) == b"#!" and os.access(binary, os.X_OK):
                        return str(binary)
    return found


# Chromium's own requests that would otherwise go through a customer's proxy, from every
# browser context: it keeps a connection to its default search engine (google.com) open,
# with retries and a ping every 27 s (SearchEnginePreconnect2, on by default since about
# 2025; PreconnectToSearch before), and newer versions ask www.google.com whether the
# profile may use AI Mode (/async/folae, AimEnabled and AimServerRequestOnStartupEnabled).
_ALWAYS_DISABLED = (
    "PreconnectToSearch",
    "SearchEnginePreconnect2",
    "AimEnabled",
    "AimServerRequestOnStartupEnabled",
)


def _with_disabled_features(args: list[str], always: tuple[str, ...]) -> list[str]:
    """`args` with every --disable-features merged into one that also lists `always`.

    Chromium reads only the last --disable-features it is given, so two of them, ours and
    a caller's, would silently undo each other.
    """
    prefix = "--disable-features="
    names: list[str] = []
    kept = []
    for arg in args:
        if arg.startswith(prefix):
            names += [name for name in arg[len(prefix) :].split(",") if name]
        else:
            kept.append(arg)
    names = list(dict.fromkeys([*names, *always]))
    return [*kept, prefix + ",".join(names)]


def find_browser(executable: str | Path | None = None) -> str:
    explicit = executable or os.environ.get("LEANPAGE_EXECUTABLE")
    if explicit:
        path = Path(explicit).expanduser()
        found = str(path.resolve()) if path.is_file() else shutil.which(str(explicit))
        if found:
            return found
        raise BrowserNotFoundError("Configured Chromium executable does not exist")
    from .install import installed

    for _version, executable in installed():  # `leanpage install` put it there: use it.
        return str(executable)
    candidates: list[Path] = []
    if sys.platform == "win32":
        # MCP clients start servers with a short environment that has no PROGRAMFILES, so the
        # standard folders are tried by name too, and then the paths browsers register.
        drive = os.environ.get("SYSTEMDRIVE", "C:")
        roots = (
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
            f"{drive}\\Program Files",
            f"{drive}\\Program Files (x86)",
        )
        for root in dict.fromkeys(root for root in roots if root):
            candidates.extend(
                Path(root) / suffix
                for suffix in (
                    "Google/Chrome/Application/chrome.exe",
                    "Microsoft/Edge/Application/msedge.exe",
                    "Chromium/Application/chrome.exe",
                )
            )
        candidates.extend(registered_browsers())
    elif sys.platform == "darwin":
        candidates.extend(
            Path(p)
            for p in (
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            )
        )
    for path in candidates:
        if path.is_file():
            return str(path)
    names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome")
    for name in (*names, "microsoft-edge"):
        if found := shutil.which(name):
            return _unwrapped(found)
    raise BrowserNotFoundError(
        "No Chrome, Chromium or Edge found. `leanpage install` downloads Chrome; or set "
        "executable=... / LEANPAGE_EXECUTABLE. HTTP mode works without a browser."
    )


# Waits between attempts to remove a profile, about 3.5 s in all; most need none.
_REMOVAL_PAUSES = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.0)


# The User-Agent profile of each browser build this process has started: (executable,
# product, headless) -> profile. Reading it costs a tab and a page load.
_IDENTITIES: dict[tuple, dict] = {}


class Chromium:
    def __init__(
        self,
        *,
        executable=None,
        headless=True,
        proxy: Proxy | None = None,
        privacy=False,
        mask_automation=False,
        timeout=30.0,
        temp_dir: str | Path | None = None,
        cleanup: bool = True,
        window_size: tuple[int, int] | None = None,
        font_preferences: FontPreferences | None = None,
        extensions: tuple = (),
        args: Iterable[str] = (),
        sandbox: bool | None = None,
        resolver: Resolver | None = None,
    ):
        self.args = tuple(args)
        # DNS servers of the caller's (see relay.py), and the relay that uses them or logs
        # in to a SOCKS proxy, which Chromium cannot.
        self.resolver = resolver
        self._relay: Relay | None = None
        self.sandbox = sandbox
        self._watchdog: Watchdog | None = None
        self._adopted: list[int] = []
        self._binary = ""  # The executable started, once it is.
        self.executable = executable
        self.headless = headless
        self.proxy = proxy
        self.privacy = privacy
        self.mask_automation = mask_automation
        self.timeout = timeout
        self.temp_dir = temp_dir
        self.cleanup = cleanup
        self.window_size = window_size
        self.font_preferences = font_preferences
        self.extensions = tuple(Path(path).expanduser().resolve() for path in extensions)
        self.profile_path: Path | None = None
        self.process: subprocess.Popen | None = None
        self.cdp: CDP | None = None
        self._profile: ProfileDirectory | None = None
        self._stderr = None
        self._user_agent_profile = None
        self._identity_lock = asyncio.Lock()
        self.workers: Workers | None = None
        self._tree: ProcessTree | None = None
        self._close_task: asyncio.Task | None = None

    async def native_user_agent(self) -> dict:
        """Read real UA-CH once from a locally fulfilled secure page; no external request.
        The process keeps it per browser build, so a restarted Chromium is not asked again."""
        async with self._identity_lock:
            if self._user_agent_profile is not None:
                return self._user_agent_profile
            version = await self.cdp.send("Browser.getVersion")
            key = (self._binary, version.get("product"), self.headless)
            if key not in _IDENTITIES:
                _IDENTITIES[key] = await self._probe_identity()
            self._user_agent_profile = copy.deepcopy(_IDENTITIES[key])
            return self._user_agent_profile

    async def _probe_identity(self) -> dict:
        """Open a tab on a page served from here and read what this Chromium reports."""
        cdp = self.cdp
        target = await cdp.send("Target.createTarget", {"url": "about:blank"})
        target_id = target["targetId"]
        removers = []
        navigation = None
        try:
            attached = await cdp.send(
                "Target.attachToTarget",
                {
                    "targetId": target_id,
                    "flatten": True,
                },
            )
            session = attached["sessionId"]
            requests: asyncio.Queue = asyncio.Queue()
            loaded = asyncio.Event()
            removers.append(cdp.on("Fetch.requestPaused", requests.put_nowait, session))
            removers.append(cdp.on("Page.loadEventFired", lambda _: loaded.set(), session))
            await cdp.send("Page.enable", session=session)
            await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}, session)
            async with compat.timeout(self.timeout):
                navigation = asyncio.create_task(
                    cdp.send(
                        "Page.navigate",
                        {
                            "url": "https://leanpage.invalid/",
                        },
                        session,
                    )
                )
                request = await requests.get()
                await cdp.send(
                    "Fetch.fulfillRequest",
                    {
                        "requestId": request["requestId"],
                        "responseCode": 200,
                        "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                        "body": base64.b64encode(
                            b"<!doctype html><title>Bootstrap</title>"
                        ).decode(),
                    },
                    session,
                )
                await navigation
                await loaded.wait()
                result = await cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": """(async () => ({
                      userAgent: navigator.userAgent, platform: navigator.platform,
                      metadata: await navigator.userAgentData.getHighEntropyValues([
                        'architecture', 'bitness', 'model', 'platformVersion',
                        'uaFullVersion', 'fullVersionList', 'wow64'])
                    }))()""",
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                    session,
                )
                if "exceptionDetails" in result:
                    raise LeanpageError("Cannot read native User-Agent metadata")
                identity = result["result"]["value"]
                metadata = identity.pop("metadata")
                metadata["fullVersion"] = metadata.pop("uaFullVersion")
                identity["userAgentMetadata"] = metadata
                identity["userAgent"] = identity["userAgent"].replace("HeadlessChrome/", "Chrome/")
                return identity
        finally:
            for remove in removers:
                remove()
            if navigation and not navigation.done():
                navigation.cancel()
                await asyncio.gather(navigation, return_exceptions=True)
            with contextlib.suppress(Exception):
                await cdp.send("Target.closeTarget", {"targetId": target_id}, timeout=2)

    async def _load_extensions(self) -> None:
        """Prefer a confirmed CDP install; older unbranded builds load via their CLI."""
        for path in self.extensions:
            try:
                await self.cdp.send("Extensions.loadUnpacked", {"path": str(path)})
            except ProtocolError as exc:
                # Chromiums with a port-only debugging session may only implement
                # --load-extension. Branded builds can silently ignore that switch.
                loaded = await self._command_line_extensions()
                missing = [str(p) for p in self.extensions if p not in loaded]
                if missing:
                    raise LeanpageError(
                        f"Cannot load unpacked extension(s): {', '.join(missing)}. "
                        f"{exc}. Use a Chrome with Extensions.loadUnpacked support or "
                        "set LEANPAGE_EXECUTABLE to Chromium / Chrome for Testing."
                    ) from exc
                return

    async def _command_line_extensions(self) -> set[Path]:
        """Read enabled unpacked paths from the temporary profile's own extensions page."""
        cdp = self.cdp
        target = await cdp.send("Target.createTarget", {"url": "chrome://extensions/"})
        target_id = target["targetId"]
        try:
            attached = await cdp.send(
                "Target.attachToTarget", {"targetId": target_id, "flatten": True}
            )
            while True:
                data = await cdp.send(
                    "Runtime.evaluate",
                    {
                        "expression": """
                        globalThis.chrome?.developerPrivate?.getExtensionsInfo({includeDisabled:true})
                            .then(items => items.filter(e => e.state === 'ENABLED' && e.path)
                                                .map(e => e.path))""",
                        "returnByValue": True,
                        "awaitPromise": True,
                    },
                    attached["sessionId"],
                )
                paths = data.get("result", {}).get("value")
                if paths is not None:
                    return {Path(path) for path in paths}
                # The target may still be about:blank immediately after creation.
                frame = await cdp.send("Page.getFrameTree", session=attached["sessionId"])
                if frame["frameTree"]["frame"]["url"].startswith("chrome://extensions/"):
                    return set()
                await asyncio.sleep(0.05)
        finally:
            with contextlib.suppress(Exception):
                await cdp.send("Target.closeTarget", {"targetId": target_id}, timeout=2)

    async def start(self) -> CDP:
        executable = find_browser(self.executable)
        self._binary = executable
        if self.font_preferences:
            self.font_preferences.validate()
        if relay_needed(self.proxy, self.resolver):
            self._relay = Relay(self.proxy, self.resolver)
            await self._relay.start()
        # Off the loop: this also sweeps profiles abandoned by a process that was killed.
        # If we are cancelled meanwhile, the unreferenced lock is released and the next
        # start reclaims the directory.
        self._profile = await asyncio.to_thread(
            ProfileDirectory, self.temp_dir, reclaim=self.cleanup
        )
        profile = Path(self._profile.name)
        self.profile_path = profile
        (profile / "tmp").mkdir()
        self._watchdog = Watchdog(profile, remove=self.cleanup)
        args = [
            executable,
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            # Chrome for Testing and Chromium apply a testing set of experiments that Chrome
            # itself does not: with it, Chrome for Testing 158 sent a TLS extension (4832) no
            # Chrome sends, a fingerprint of its own. Chrome ignores the switch.
            "--disable-field-trial-config",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--disable-default-apps",
            "--metrics-recording-only",
            "--password-store=basic",
            "--use-mock-keychain",
            f"--disk-cache-dir={profile / 'cache'}",
            f"--crash-dumps-dir={profile / 'crashes'}",
        ]
        if self.window_size:
            args.append(f"--window-size={self.window_size[0]},{self.window_size[1]}")
        if self.headless:
            args.extend(["--headless=new", "--mute-audio"])
        if self.extensions:
            args.append("--load-extension=" + ",".join(str(path) for path in self.extensions))
        if self.mask_automation:
            args.append("--disable-blink-features=AutomationControlled")
        if self.proxy or self._relay:
            server = self._relay.address if self._relay else self.proxy.server
            args.extend(
                [
                    f"--proxy-server={server}",
                    "--proxy-bypass-list=<-loopback>",
                    "--disable-quic",
                ]
            )
            if self._relay or self.proxy.scheme.startswith("socks"):
                # Names go to the proxy, or to the relay: none is looked up here.
                own = "127.0.0.1" if self._relay else self.proxy.host
                args.append(f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {own}")
        else:
            # Explicit proxy=None means direct, regardless of OS proxy configuration.
            args.append("--no-proxy-server")
        if self.privacy or self.proxy:
            args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        if sys.platform.startswith("linux"):
            # Chromium refuses to start as root with its sandbox. None means: keep the
            # sandbox wherever it can work, and say so where it cannot.
            sandbox = self.sandbox if self.sandbox is not None else os.geteuid() != 0
            if not sandbox:
                global _root_notice
                if self.sandbox is None and not _root_notice:
                    _root_notice = True
                    log.warning("Running as root: Chromium starts with --no-sandbox")
                args.append("--no-sandbox")
            if _small_shared_memory():
                args.append("--disable-dev-shm-usage")
        elif self.sandbox is False:
            args.append("--no-sandbox")
        args = _with_disabled_features(args + list(self.args), _ALWAYS_DISABLED)
        if "--no-startup-window" not in self.args:
            args.append("about:blank")
        try:
            environment = os.environ | {
                "TMP": str(profile / "tmp"),
                "TEMP": str(profile / "tmp"),
                "TMPDIR": str(profile / "tmp"),
                # Linux: otherwise the crash handler keeps its database in ~/.config,
                # outside the profile we remove.
                "BREAKPAD_DUMP_LOCATION": str(profile / "crashes"),
            }
            if self.font_preferences:
                environment.update(self.font_preferences.environment(profile))
            self._stderr = (profile / "browser.log").open("ab")  # Appended to: see _trim_log.
            self._tree = ProcessTree()
            # Popen only spawns; wait() is offloaded below. Keeping spawn atomic
            # avoids leaking a process if cancellation races a to_thread launch.
            self.process = subprocess.Popen(  # noqa: ASYNC220
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=self._stderr,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW | SUSPENDED if sys.platform == "win32" else 0
                ),
                start_new_session=sys.platform != "win32",
                env=environment,
            )
            self._tree.attach(self.process)
            self._watchdog.guard(self.process.pid)
            (profile / PID).write_text(str(self.process.pid), encoding="ascii")
            try:
                # A cold start on a busy machine can take long: the start gets its own budget,
                # not one meant for a protocol call.
                async with compat.timeout(max(self.timeout, STARTUP_TIMEOUT)):
                    port_file = profile / "DevToolsActivePort"
                    while True:
                        if self.process.poll() is not None:
                            code = self.process.returncode
                            raise LeanpageError(
                                f"Chromium exited during startup (code {code})"
                                + _diagnosis(profile)
                            )
                        with contextlib.suppress(OSError, ValueError):
                            lines = port_file.read_text().splitlines()
                            if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/"):
                                self.cdp = await CDP.open(
                                    f"ws://127.0.0.1:{int(lines[0])}{lines[1]}", self.timeout
                                )
                                await self.cdp.send(
                                    "Browser.setDownloadBehavior", {"behavior": "deny"}
                                )
                                # Only PID 1 adopts Chromium's detached crash handler.
                                if os.getpid() == 1:
                                    self._adopted = await asyncio.to_thread(
                                        adopted_helpers, profile, self.process.pid
                                    )
                                if self.extensions:
                                    await self._load_extensions()
                                self.workers = Workers(self.cdp)
                                return self.cdp
                        await asyncio.sleep(0.01)  # Startup is on every cold request's path.
            except TimeoutError:
                waited = max(self.timeout, STARTUP_TIMEOUT)
                raise LeanpageError(
                    f"Chromium was not ready within {waited:g} s" + _diagnosis(profile)
                ) from None
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name="leanpage-process-cleanup")
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise

    async def _close(self) -> None:
        died = (self.process is not None and self.process.poll() is not None) or (
            self.cdp is not None and self.cdp._closed
        )
        if died and self._profile:
            # It went away on its own: what it said goes to the log before its profile does.
            said = _diagnosis(Path(self._profile.name))
            log.warning(
                "Chromium exited by itself (code %s)%s", self.process and self.process.poll(), said
            )
        try:
            if self.workers:
                with contextlib.suppress(Exception):
                    async with compat.timeout(2.5):
                        await self.workers.close()
                self.workers = None
            if self.cdp:
                with contextlib.suppress(Exception):
                    await self.cdp.send("Browser.close", timeout=2)
                with contextlib.suppress(Exception):
                    await self.cdp.close()
                self.cdp = None
            if self.process:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(self.process.wait, timeout=2)
        finally:
            # This runs even if CDP/worker shutdown fails or the root already died.
            tree = self._kill_tree()
            await asyncio.to_thread(self._collect, tree)
            if self._relay is not None:
                await self._relay.close()
                self._relay = None
        await self._clean_profile()
        # Only now: had cleanup failed, the watchdog would still finish it when we exit.
        await asyncio.to_thread(self._release_watchdog)

    def _kill_tree(self) -> ProcessTree | None:
        """Signal the whole tree. Only non-blocking system calls, safe on the event loop."""
        tree, self._tree = self._tree, None
        if tree:
            tree.kill()
        if self.process and self.process.poll() is None:
            with contextlib.suppress(OSError):
                self.process.kill()
        return tree

    def _collect(self, tree: ProcessTree | None) -> None:
        """Wait for what was killed, so nothing stays behind as a defunct process."""
        process, self.process = self.process, None
        if process:
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=3)
        if tree:
            tree.reap()
        if self.profile_path and (process or tree):
            adopted, self._adopted = self._adopted, []
            kill_strays(self.profile_path, adopted)

    def memory(self) -> int | None:
        """Bytes the browser's whole process tree uses; None where it cannot be measured.

        Blocking (it reads every member's accounts): call it off the event loop.
        """
        self._trim_log()  # Asked for every so often while pages load: a moment for this too.
        tree = self._tree
        return tree.memory() if tree else None

    def _trim_log(self) -> None:
        """Chromium's log is read when it fails to start; after that it only grows, by a line
        for every failed TLS handshake, and a browser may run for days."""
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if os.fstat(self._stderr.fileno()).st_size > _LONGEST_LOG:
                self._stderr.truncate(0)

    def _release_watchdog(self) -> None:
        watchdog, self._watchdog = self._watchdog, None
        if watchdog:
            watchdog.release()

    def kill(self) -> None:
        """Synchronous last resort: interpreter exit, or an event loop that is already gone.

        The CDP socket cannot be closed without its loop; killing the tree ends it anyway.
        """
        self._collect(self._kill_tree())
        self.cdp = None
        self.workers = None
        if self._stderr:
            self._stderr.close()
            self._stderr = None
        profile, self._profile = self._profile, None
        if profile and self.cleanup:
            for pause in (*_REMOVAL_PAUSES, None):
                try:
                    profile.cleanup()
                    break
                except RuntimeError:
                    break
                except OSError:
                    # If it keeps failing, its lock is released: the next start sweeps it.
                    if pause is not None:
                        time.sleep(pause)  # noqa: ASYNC251 - not on a live event loop.
        self._release_watchdog()

    async def _clean_profile(self) -> None:
        if self._stderr:
            self._stderr.close()
            self._stderr = None
        if self._profile and self.cleanup:
            # Only this instance's verified generated directory is ever removed.
            # A process that was just killed can hold or still be writing a file for a moment:
            # PermissionError on Windows, "directory not empty" elsewhere. On Windows a virus
            # scanner or the search indexer may also have a file open for a moment.
            for pause in (*_REMOVAL_PAUSES, None):
                try:
                    await asyncio.to_thread(self._profile.cleanup)
                    break
                except RuntimeError:
                    raise
                except OSError:
                    if pause is None:
                        raise
                    await asyncio.sleep(pause)
        self._profile = None
