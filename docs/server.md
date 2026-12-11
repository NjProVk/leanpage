# Running on a server

## Linux in five lines

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install leanpage
leanpage install --with-deps    # a current Chrome, and the libraries it needs
leanpage doctor
```

`leanpage install` downloads Google's "Chrome for Testing" (the regular Chrome, packaged for
automation) for this machine into `~/.cache/leanpage/browsers` of the user who runs it, and
that user's sessions use the newest one there before any browser of the system. So run it
as the user your service runs as, not with `sudo`. When system libraries Chrome needs are
missing, `--with-deps` prints the one `sudo apt-get satisfy ...` command that installs them,
from the list Google ships with Chrome (Debian and Ubuntu); as root it runs it. More in
[cli.md](cli.md#leanpage-install).

A browser from the system's packages works just as well and updates with the system:

```bash
sudo apt install ./google-chrome-stable_current_amd64.deb    # or: sudo apt install chromium
```

An outdated browser is a mark of its own: sites see the version. When the browser is more than
about six versions behind current Chrome, the first session logs a warning, and
`leanpage doctor` lists it as a problem.

`leanpage doctor` prints a report and exits with 0 when the machine is ready:

```json
{
  "leanpage": "0.11.0",
  "python": "3.12.3",
  "platform": "Linux-5.15.167.4-microsoft-standard-WSL2-x86_64-with-glibc2.39",
  "max_pages": 8,
  "browser": "/opt/google/chrome/chrome",
  "temp_dir": "/tmp",
  "sandbox": "on",
  "shared_memory": "ok",
  "watchdog": true,
  "websockets": "17.4",
  "curl_cffi": null,
  "selectolax": null,
  "launch": "ok",
  "browser_version": "158.0.8127.107",
  "ready": true,
  "problems": []
}
```

When something is wrong, `problems` says what, with Chromium's own last words attached.

## Settings by environment

| Variable | Meaning |
| --- | --- |
| `LEANPAGE_MAX_PAGES` | Tabs at once, loading or waiting. Default: the CPU count, between 2 and 8; in a container, its CPU quota and memory limit count (see [Memory](#memory)). |
| `LEANPAGE_TAB_TTL` | Seconds an emptied tab waits for its session's next request. Default 3. `0` gives every request a new tab. |
| `LEANPAGE_TEMP_DIR` | Where the temporary profile is created. A directory of its own makes leftovers obvious. |
| `LEANPAGE_EXECUTABLE` | Path to the browser, if it is not found automatically. |
| `LEANPAGE_SANDBOX` | `0` starts Chromium with `--no-sandbox`. |
| `LEANPAGE_PROXY` | Default proxy for the command line. Keeps the password out of the process list. |

The same settings are available in code as `leanpage.configure(...)`.

## The sandbox

Chromium's sandbox needs unprivileged user namespaces or a setuid helper.

- **As root on Linux** Chromium refuses to start with its sandbox. leanpage then adds
  `--no-sandbox` and logs that once. To make this an error instead, call
  `leanpage.configure(sandbox=True)`.
- **In a container** the sandbox usually cannot start even for a normal user. Set
  `LEANPAGE_SANDBOX=0`; the container is the boundary. The Dockerfile does this.
- **Everywhere else** the sandbox stays on.

Without the sandbox, a malicious page that exploits the browser reaches your process's user.
Run as an unprivileged user, in a container, or both.

## Memory

The numbers to plan with:

| | Memory |
| --- | --- |
| Chromium idle | about 275 MB |
| Each idle session | about 2 MB |
| Each open tab | typically 50 to 300 MB for real pages, more for heavy ones |
| Each emptied tab waiting for its session | about 55 MB, for `tab_ttl` seconds |

So the working set is roughly `300 MB + max_pages x page size`. With `max_pages=4` and ordinary
pages, 1.5 to 2 GB is a comfortable budget. Lower `max_pages` before anything else when memory
is tight; it trades throughput for memory one to one. Waiting tabs count toward `max_pages`
and are closed after `tab_ttl` seconds, so they never raise that ceiling.

The default `max_pages` follows from this. Inside a container `os.cpu_count()` is the host's
count, so leanpage reads the container's cgroup (v2 or v1): its CPU quota counts as the CPU
count, and a memory limit caps the tabs at `(limit - 300 MB) / 250 MB`, at least one. A pod
limited to one CPU and 1 GiB gets two tabs, one with 512 MiB. `LEANPAGE_MAX_PAGES` or
`configure(max_pages=...)` still decide when set.

Each session also keeps an in-memory HTTP cache, as an incognito window does. Chromium bounds
its size, and closing the session drops it.

What already keeps the footprint down, without configuration:

- images, media and fonts are not downloaded; in fast mode, the default, stylesheets and
  trackers neither; raw and status mode render nothing at all,
- one renderer per tab instead of one per embedded site,
- no start-up tab, no built-in extensions, no background services,
- a tab's renderer exits at the latest `tab_ttl` seconds after its session's last request.

`/dev/shm`: Chromium uses shared memory for rendering. Containers give it 64 MB by default,
which crashes tabs on larger pages. leanpage checks the size at start and, below 512 MB,
tells Chromium to use the temporary directory instead. Nothing to configure.

## Docker

```bash
docker build -t leanpage .
docker run --rm leanpage doctor
docker run --rm leanpage get https://example.com --eval "document.title"
```

The image is `python:3.12-slim` with Debian's Chromium, runs as an unprivileged user, and sets
`LEANPAGE_SANDBOX=0`. To use it as a base for your own service:

```dockerfile
FROM leanpage
COPY --chown=leanpage worker.py .
ENTRYPOINT ["python", "worker.py"]
```

- `--init` is optional. leanpage collects the processes it starts even as PID 1.
- `--shm-size` is optional, for the reason above.
- Limit memory with `--memory`. If the kernel kills Chromium, leanpage starts a new one on
  the next request. If it kills Python, the container ends.

The CI workflow builds this image and loads a page in it. It has no production deployment
behind it; treat it as a starting point. The image builds for `linux/amd64` and `linux/arm64`;
each release publishes both as `ghcr.io/njprovk/leanpage:<version>`.

## Kubernetes

[deploy/kubernetes.yaml](../deploy/kubernetes.yaml) runs `leanpage serve` from that image: a
Deployment with the token from a Secret, probes on `/health`, a non-root user, and a Service.
With limits of one CPU and 1 GiB, leanpage sizes itself to two tabs (see [Memory](#memory)).
A pod that is killed for its memory is restarted by Kubernetes; inside it, a renderer that the
kernel kills only fails its own page load.

## systemd

[deploy/leanpage-worker.service](../deploy/leanpage-worker.service) is an example unit.
The lines that matter:

```ini
Environment=LEANPAGE_MAX_PAGES=4
Environment=LEANPAGE_TEMP_DIR=/var/tmp/leanpage
MemoryMax=3G
OOMPolicy=continue
TimeoutStopSec=15
```

- `systemctl stop` sends `SIGTERM`. Python needs no signal handler: the watchdog removes
  Chromium's profile once Python is gone.
- `OOMPolicy=continue` lets the service survive the kernel killing one tab or Chromium under
  `MemoryMax`. The systemd default would stop the whole service.

## A long-running worker

```python
import asyncio
import logging
import leanpage
from leanpage import AsyncSession, ProxyPool, Retry

logging.basicConfig(level=logging.INFO)

async def main(queue: asyncio.Queue):
    pool = ProxyPool.from_file("proxies.txt")
    async with AsyncSession(proxy=pool, retry=Retry(3), rate_limit=5) as session:
        while True:
            url = await queue.get()
            try:
                response = await session.get(url, timeout=30)
            except leanpage.LeanpageError as error:
                logging.warning("%s failed: %s", url, error)
                continue
            ...                                   # store response.text
```

The session stays open, so Chromium stays warm. Start several consumers on the same session
to use all `max_pages` tabs. [examples/worker.py](../examples/worker.py) is a complete version.

## Monitoring

```python
state = leanpage.stats()[0]
```

| Key | Watch for |
| --- | --- |
| `queued` | Growing steadily: more work than `max_pages` can carry. |
| `open_tabs` | Stuck at `max_pages` with nothing completing: pages that never finish; lower `timeout`. |
| `idle_tabs` | Emptied tabs waiting for their session's next request. They count toward `max_pages`. |
| `chromium_starts` | Above 1: Chromium died and was replaced. Usually memory. |
| `pages_loaded` | Throughput, by difference. |
| `pid` | The Chromium process, for your own memory graphs. |

`pool.stats()` does the same for proxies: who works, who rests, how fast each is.

## Troubleshooting

**`BrowserNotFoundError`**: no browser was found. Install one, or set `LEANPAGE_EXECUTABLE`.

**"Chromium exited during startup ... shared libraries"**: the browser was copied in instead of
installed. Install it with the package manager.

**"... sandbox ..."** at startup: see [The sandbox](#the-sandbox).

**Every request raises `RequestTimeout`**: check that the server can reach the site at all
(`curl -I`), then the proxy. `leanpage get URL --timeout 60` shows Chromium's own error.

**`ProxyError`**: the message carries Chromium's code. `ERR_PROXY_CONNECTION_FAILED` is a dead
or unreachable proxy, `ERR_TUNNEL_CONNECTION_FAILED` a proxy that refused the target, and
"rejected the credentials (407)" a wrong user name or password.

**Pages come back without the content you see in a browser**: the content is inserted by a
script after loading. Use `wait_for="selector"`.

**Pages look broken in screenshots**: fonts. Install the fonts the pages use, for example
`fonts-liberation` and `fonts-noto-color-emoji` on Debian.

**Memory grows over days**: look at `chromium_starts` and at the Chromium `pid`. Closing all
sessions stops Chromium and returns everything; a service can do that at a quiet moment.

**Leftover `leanpage-*` directories**: they belong to processes that were killed.
`leanpage sweep` removes them now; otherwise the next start does.
