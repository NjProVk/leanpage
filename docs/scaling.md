# Scaling: several browsers, and browsers that are replaced

By default one Chromium serves every session of an event loop. Each session is an isolated
browser context in it, and at most `max_pages` tabs load at a time. Two settings change that
for large machines and long-running services:

```python
import leanpage

leanpage.configure(
    browsers=2,             # two Chromium processes per event loop
    max_pages=6,            # tabs at once in each of them
    recycle_after=5000,     # replace a browser after 5000 page loads
    max_memory_mb=3000,     # or when its processes use more than 3000 MB together
)
```

| Setting | Environment | Default | Meaning |
| --- | --- | --- | --- |
| `browsers` | `LEANPAGE_BROWSERS` | 1 | Chromium processes per event loop; `"auto"` adds them as needed, up to half the cores and at most 4. |
| `linger` | `LEANPAGE_LINGER` | 0 | Seconds a browser stays after its last session closed, for the next session to use. |
| `spare_contexts` | `LEANPAGE_SPARE_CONTEXTS` | 0 | Browser contexts made ahead, each with a tab, for sessions with a proxy. |
| `imageless` | `LEANPAGE_IMAGELESS` | off | Fast-mode sessions get a browser whose pages never request images or web fonts. |
| `experimental_spread` | `LEANPAGE_EXPERIMENTAL_SPREAD` | off | Experimental: `browsers="auto"`, `linger=5` and `imageless`, unless given. |
| `recycle_after` | `LEANPAGE_RECYCLE_AFTER` | off | Page loads after which a browser is replaced. |
| `max_memory_mb` | `LEANPAGE_MAX_MEMORY_MB` | off | Memory of a browser's processes, in MB, above which it is replaced. Linux and Windows. |
| `recycle_wait` | `LEANPAGE_RECYCLE_WAIT` | 60 | Seconds a replacement waits for busy tabs before it is put off. |

Call `configure` before the first request. A browser takes the settings that were current
when its first session attached to it. `0` in the environment or in `configure` turns
`recycle_after` and `max_memory_mb` off.

## Several browsers

All tabs of one Chromium share its browser process: it routes their network traffic, their
DevTools messages and their navigations. With many tabs at once that one process can become
the limit while the machine still has CPU to spare. `browsers=N` gives each event loop up to
N Chromium processes, each with its own process tree, temporary profile and `max_pages`
slots.

- A session is attached to a browser the first time it needs one: its first request, its
  first `open()`, or `warm()`. It gets the browser with the fewest sessions and stays on it
  until it is closed.
- A browser is started only when a session needs it. While every running browser has at
  least one session and there are fewer than N, a new session gets a new browser.
- With `browsers="auto"` the limit is half the cores, at most 4, and a new browser starts
  only while every running one has requests waiting for a tab or a process busy for most of
  a core, and the machine's CPU is not full. Without load it stays at one browser.
- A browser whose last session closes is stopped and its profile removed, as with one browser.
  With `linger=N` it stays N seconds first: a session opened meanwhile uses it instead of
  waiting for a new Chromium to start.
- `max_pages` applies to each browser: N browsers load up to N x `max_pages` pages at once.
- Blocking `Session`s share one background event loop and are spread over its browsers the
  same way. Each other event loop that uses sessions has browsers of its own.
- Everything about cleanup holds for each browser: the exit hook, the Linux watchdog, the
  Windows job object and the sweep of abandoned profiles (see [cleanup.md](cleanup.md)).

A session never moves to another browser, so one session uses one browser however many
there are. Several browsers help only when there are at least as many sessions working at
the same time.

`leanpage.stats()` returns one entry per browser:

```python
for state in leanpage.stats():
    print(state["pid"], state["sessions"], state["open_tabs"], state["queued"])
```

## Replacing a browser

A Chromium that runs for days grows: caches, the browser process's own bookkeeping, memory
that its processes do not give back. Replacing it now and then keeps the footprint flat.
leanpage does this at a quiet moment, without failing a request and without closing a page
somebody has open.

A browser is due for replacement when either is true:

- it has loaded `recycle_after` pages since it started, or
- its processes together use more than `max_memory_mb` MB.

What happens then, for that browser only:

1. New requests for it wait. They wait outside their `timeout`, as for a free tab.
2. Requests in flight finish, and pages opened with `session.open()` stay open until they
   are closed. Tabs given back meanwhile are closed instead of being kept for reuse.
3. When no tab slot is in use, every session attached to it reads its cookies, for each of
   its proxies.
4. Chromium is stopped and its profile removed.
5. The waiting requests go on. The first one starts a new Chromium. Each session gets new
   contexts there, and each context starts with the cookies its session had for that proxy.

What the sessions keep: their cookies, settings, proxies and fingerprint. What they lose, as
when Chromium is restarted after a crash: the HTTP cache, `localStorage`, `IndexedDB` and
other site storage, and emptied tabs kept for reuse. Other browsers of the same process are
not affected and keep serving their sessions.

The cost is one Chromium start, plus the wait for the requests that were in flight. A
request that arrives meanwhile takes that much longer, once. On the machine this was written
on, with nothing in flight, the request that found its browser due took about 0.3 s on Linux
and 0.4 s on Windows, against about 12 ms for the same small page otherwise.

### Pages that stay open

A page from `session.open()` holds a tab slot until it is closed, and a replacement waits
for it. If slots are still busy after `recycle_wait` seconds, the replacement is put off:
the waiting requests go on in the old browser, which keeps working as before. It is tried
again at the first moment no slot of that browser is in use, or else after a pause that
starts at `recycle_wait` (at least one second) and doubles with each try that is put off,
up to an hour.

A page kept open while the same browser has requests to serve therefore costs up to
`recycle_wait` seconds of waiting for those requests at each try. With recycling on, close
pages when you are done with them, or lower `recycle_wait`.

## What is measured, and how

Page loads: every request and every `session.open()` counts when it gets its tab slot,
whatever its outcome. `pages_since_start` in `stats()` is the count for the running
Chromium, and `recycle_after` is compared with it. When several requests take slots at the
same moment, a browser can serve up to `max_pages` loads more than `recycle_after` before
the replacement begins.

Memory: measured on a worker thread when a page load ends, at most every 10 seconds, so the
event loop never waits for it. The result is `memory_mb` in `stats()`, and `max_memory_mb`
is compared with it. It is `None` before the first measurement of the running Chromium,
while none is running, and on systems where it is not measured.

| System | What is summed |
| --- | --- |
| Linux | Every live process in Chromium's process group (Chromium is started as a group of its own, so that is its whole tree): the PSS from `/proc/<pid>/smaps_rollup`, which counts a page shared by several processes once in all. Where that file cannot be read, the RSS from `/proc/<pid>/status`, which counts shared pages in full. |
| Windows | Every process in the job object that holds Chromium's tree: its private bytes (`PrivateUsage` from `GetProcessMemoryInfo`), the memory committed to it alone. |
| Other systems | Not measured. `memory_mb` is `None`, and only `recycle_after` replaces browsers. |

The two measures differ: PSS includes each process's share of the program code and other
mapped files, private bytes do not. The same browser after one small page measured about
310 MB on Linux and about 90 MB on Windows on the machine this was written on. Choose
`max_memory_mb` from what `memory_mb` shows on your own system.

Not counted on Linux: Chromium's two crash handler processes, which leave the process group
when they start. They use about 1 MB each.

## Choosing the numbers

**max_pages.** The number of tabs that load at the same time in one browser. Each loading
tab is a renderer process using a CPU core while it runs scripts, and 50 to 300 MB of
memory for ordinary pages. Start near the number of cores, or lower when memory is the
limit; see [server.md](server.md#memory). Raise it while throughput grows and the machine
has CPU and memory to spare.

`max_pages="auto"` (or `LEANPAGE_MAX_PAGES=auto`) starts from that same figure and then
follows the memory and the CPU: once a second, while the browser is at work, it reads what
is left (the container's limit and use on Linux, else the machine's) and how busy the CPU
was (the container's quota where one is set). It takes a tab away when less than a tenth of
the memory, or 500 MB, is free, and when the CPU has been at 95% or more for three seconds,
whoever uses it, down to half the start: on a machine without CPU to spare, fewer pages at
once each finish sooner, and fewer run into their timeout. It adds one, up to twice the
start, while requests wait, memory allows, the CPU is below 85% and the browser process is
not the busy one: that process does its work on one core, and once it is busy for most of
it, more tabs only wait inside it, and a second browser helps instead (a log line at INFO
says so, once). A tab taken away finishes its page first. `stats()` reports the limit as it
is, `cpu_busy` (0 to 1) and `browser_cpu` (the cores of the browser process; on Linux its
main thread). Use it where the pages differ a lot in weight, or the machine is shared, so
that heavy ones do not get the container killed and light ones do not leave it idle. The CPU
is read on Linux and Windows.

**browsers.** Start with 1. Consider a second browser when raising `max_pages` no longer
raises throughput although the machine has CPU to spare, and the browser process (the `pid`
in `stats()`) is busy for most of a core. Keep `browsers x max_pages` near the number of
cores. Each browser adds its own base memory, about 275 MB on Linux, and a browser is only
used by the sessions attached to it, so `browsers` above the number of sessions that work at
the same time adds nothing.

**A session for every proxy.** A proxy checker, or anything that opens a session, loads a
page or two and closes it, makes the browser create and drop a context and a tab for each.
That work falls on the browser process, which does it on one core. Measured on Linux with 16
cores, pages a second away, 40 in flight and `max_pages=20`, a new session per page:

| `browsers` | Pages per second |
| --- | --- |
| 1 | 8.2 |
| 2 | 13.3 |
| 3 | 15.5 |

One browser's process was busy for 92% of a core: about 120 ms of its time per page, half
of it the context and the tab. With the default `max_pages` (8 there) the same load gave
5.5 pages a second, most of the time spent waiting for a free tab. For such work raise
`max_pages` to the number of pages you keep in flight, even above the number of cores, as
the pages mostly wait for the network, and add browsers while the browser process is the
busy one. Avoid what costs a request per session: `timezone`, `locale` and `geo` set to
`"auto"` ask a service once for each new proxy.

A proxy checker on loopback, on the same machine: a session per check, each through its own
login on an authenticating HTTP proxy, `timezone="auto"`, `geo="auto"` and
`expect_status=200`, one fast-mode page with `wait_for`, the document 200 ms away as behind a
remote proxy, 30 checks in flight, 200 checks:

| Settings | Checks per second | Median check |
| --- | --- | --- |
| defaults: one browser, `max_pages` 8 | 13.0 | 2.26 s |
| `browsers="auto"`, `linger=5` | 34.4 | 0.70 s |
| `browsers=4` | 38.8 | 0.68 s |
| curl_cffi, the same proxies, no browser | 135.8 | 0.20 s |

With the defaults most of a check is spent waiting for one of the 8 tabs. One browser's
process does 45 to 60 ms of work per check on its one core, so it serves at most about 20
checks a second, and browsers add up nearly in line: 1, 2 and 4 of them gave 19.9, 30.9 and
40.9. A whole check costs 140 to 170 ms of CPU over all of Chrome's processes, against under
1 ms for curl_cffi: count on about 6 checks a second for each core the machine has free. Most
of that is fixed by Chrome itself for each context, a window and a renderer process, and
cannot be skipped without giving up the context's isolation or the browser's fingerprint.

For such work:

```python
leanpage.configure(browsers="auto", linger=5)  # or browsers=4, max_pages=10
```

`browsers="auto"` starts at one browser and adds more under load, so a short burst is faster
with a fixed number. `linger` keeps a browser between waves of checks, which otherwise start
Chromium anew each time the last session of a wave closes.

`imageless=True` gives sessions whose first request is in fast mode a browser where pages
never request images or web fonts. Fast mode blocks them anyway, but each one otherwise stops
in Fetch with a pause and a round trip, about 1 ms of CPU over all processes. On the checker
above, whose page has four images, a check took 127 ms of CPU instead of 130; on a page with
30 images, 21% less. A page can tell: such an image stays incomplete, with no load or error
event, where a blocked one fails. A session that later needs images (full mode, a screenshot,
a PDF, `visible`, `scroll`, `open()`) moves once to an ordinary browser, its cookies carried
over; with such sessions there are two browsers.

A proxy far from the server costs a round trip for each step of a check: at a fixed number
of checks in flight, every round trip saved is throughput. On Linux an HTTP proxy's login
goes through leanpage's relay, which sends it before the proxy asks and opens the tunnel to
the page before the tab is ready (`proxy_relay`, see
[proxies.md](proxies.md#a-proxy-far-away)). The checker above with the proxy 150 ms away
instead of the page, 30 in flight, the site's certificate trusted:

| Version | Site | Checks per second | Median check |
| --- | --- | --- | --- |
| without the relay | HTTP/1.1 | 9.6 to 11.4 | 2.58 to 3.08 s |
| with it | HTTP/1.1 | 11.2 to 13.9 | 2.11 to 2.76 s |
| without the relay | HTTP/2 | 9.9 to 11.5 | 2.56 to 2.99 s |
| with it | HTTP/2 | 12.9 to 15.4 | 1.89 to 2.25 s |
| curl_cffi | HTTP/1.1 | 46.4 | 0.61 s |

Four runs each, half of them with a proxy that closes the connection after asking for the
login. With four checks in flight a check took 1.68 s over HTTP/1.1 and 1.38 to 1.42 s over
HTTP/2, about 10 and 8 round trips and the server's own delays: 4 for the location lookup
(curl through the proxy, which the tab's making overlaps), TLS and the document, and the
page's files; over HTTP/1.1 they need two tunnels more, as the browser opens a connection for
each file it fetches at the same time. A `geo` function from a database of your own skips the
lookup: 1.08 s (see [sessions.md](sessions.md#a-place-from-a-database-of-your-own)).
`html=False` leaves out reading the page's HTML back, for checks that need its status, title,
`extract`, `evaluate` or `detect_blocks` only (see
[sessions.md](sessions.md#checks-without-the-html)).

With fewer tabs than checks in flight (`max_pages=8` and 30 checks), most of a check waits
for a tab, and a tab is held for the context, the tab, the navigation and the page's files:
over HTTP/2 12 to 23 ms, 43 to 134 ms, 319 to 550 ms and 417 to 470 ms (medians), 0.89 to
1.06 s in all, while the wait for a tab was 1.8 to 2.5 s. With `max_pages=32`, nobody waits
for a tab, but the browser is busier: the context took 45 to 110 ms and the tab 330 to 720
ms. Making contexts or tabs at most two or four at a time changed neither the checks a second
(16.1 and 15.9 without a limit, 16.0 to 16.5 with one) nor the slowest tenth (1.87 to 1.96 s).

A proxy that takes the connection and never answers holds its check until the `timeout`: as
long as ten good ones, or more. `proxy_timeout` lets go of it sooner (see
[proxies.md](proxies.md#a-proxy-that-says-nothing)). A checker on loopback that never stops,
`browsers=4`, 30 checks in flight, `timeout=10`, three proxies in ten bad and a quarter of
those silent, one page in ten an `http://` one, for which a silent proxy still takes the whole
`timeout`; runs of a minute, every one given:

| Proxy answers after | `proxy_timeout` | Checks with a page per second | Time spent on silent proxies |
| --- | --- | --- | --- |
| 0.5 s | none | 13.7, 13.8, 13.7 | 48, 49, 48% |
| 0.5 s | 5 | 16.9 | 34% |
| 0.5 s | 3 | 19.4, 19.5 | 27, 27% |
| 50 ms | none | 22.2, 23.4 | 76, 80% |
| 50 ms | 5 | 29.6, 31.5 | 56, 60% |
| 50 ms | 3 | 31.3, 35.8 | 40, 47% |

Half a second away the checks wait for the network, and a good one took 1.03 to 1.06 s at
the median with a limit and without. Near by, the more good checks the time set free lets in,
the longer each takes: the median one 0.18 to 0.34 s without a limit, 0.37 to 0.62 s with 3
seconds. About 36 a second was the most these four browsers did, so where only one near proxy
in a hundred was silent a limit gained nothing: 36.0 and 36.0 without, 36.6 and 34.6 with 3.

Those checks did not ask where the proxy is. With `timezone` and `geo` set to `"auto"` that
goes through the proxy too and is not counted in `timeout`: with `timeout=10` a silent proxy
held its check for 15 to 20 s, with `proxy_timeout=3` for 3.0 to 3.1 s (120 checks each).

To choose the limit, look at good checks through your slowest proxies: the proxy had answered
within the `place`, `context`, `tab` and `navigate` of `response.timings` together, so a limit
above that sum cuts none of them off.

`LEANPAGE_EXPERIMENTAL_SPREAD=1` turns on `browsers="auto"`, `linger=5` and `imageless`
together, to try on a server; whatever is set explicitly wins.

`spare_contexts=N` makes N contexts with a tab ahead of time, each used by one session only.
Their traffic goes through leanpage's relay on this machine, which logs in to the proxy
itself. With few checks in flight it shortened the median check from 460 to 376 ms; when the
browser process is the limit it gains nothing. It costs some CPU in Python for the traffic,
and a proxy that refuses CONNECT to port 80 cannot reach `http://` sites through it.

**recycle_after.** The time between replacements is about `recycle_after` divided by the
pages loaded per second by that browser. Every replacement costs a Chromium start and cold
caches, so aim for minutes or hours, not seconds: at 10 pages per second, 10000 replaces the
browser about every 17 minutes. Lower it if `memory_mb` keeps rising between replacements.

**max_memory_mb.** Watch `memory_mb` under ordinary load for a while. Set the limit well
above the level it settles at, so that it is not reached right after a start, and below
what the machine can give each browser. It applies to each browser on its own.

**recycle_wait.** At least the longest `timeout` your requests use, plus a few seconds, so
that requests in flight can always finish. Lower it if pages are kept open with `open()` and
short waits matter more to you than a timely replacement.

## Monitoring

`stats()` reports for each browser, in addition to the keys in
[sessions.md](sessions.md#process-settings):

| Key | Meaning |
| --- | --- |
| `pages_since_start` | Page loads since this Chromium started. |
| `recycles` | Replacements made on purpose, by `recycle_after` or `max_memory_mb`. |
| `memory_mb` | What its processes use, as last measured; `None` if not measured. |
| `chromium_starts` | Starts, including those after a replacement. Above `recycles + 1`, Chromium died and was restarted. |

A replacement is logged at `INFO` on the `leanpage` logger, with the reason, and so is a
replacement that is put off because tabs stayed busy.
