# Nothing left behind: how cleanup works

A browser on a server leaves two kinds of litter: processes and profile directories.
This page says what leanpage guarantees about both and how it does it, so that you can
judge it rather than trust it.

## What is guaranteed

| Situation | Processes | Temporary profile |
| --- | --- | --- |
| `with` block ends, also by an exception or cancellation | stopped | removed |
| A request is cancelled or times out | its tab is closed | n/a |
| Sessions never closed, interpreter exits | stopped at exit | removed at exit |
| Sessions never closed, their event loop ended | stopped by the next request | removed then |
| Python is killed on Linux or macOS (`SIGKILL`, `SIGTERM`, OOM killer) | stopped by the watchdog | removed by the watchdog |
| Python is killed on Windows | stopped by the OS | removed by a later start |
| Chromium itself is killed | replaced on the next request | removed |

In the tests, a killed Python on Linux was cleaned up within a tenth of a second.
The same tests run on Linux, Windows and macOS.

## The pieces

### One profile directory, owned and marked

Chromium runs with a fresh profile in `leanpage-XXXXXXXX` under the temporary directory
(`temp_dir`, `LEANPAGE_TEMP_DIR`, or the system default). Chromium's own `TMP`, its cache and
its crash database are redirected into that directory, so removing it removes everything.

The directory carries an owner marker. Before deleting, leanpage checks that the path is the
one it created, is not a symlink, and still has its marker. It never deletes a directory you
supplied, only the one it generated inside it.

### Tabs

A tab serves one request at a time and only ever one session. When a request ends normally,
its tab is emptied: it navigates to `about:blank`, which ends the page's scripts, timers and
connections, and its site's `sessionStorage` is cleared first. Then it waits up to `tab_ttl`
seconds, 3 by default, for the same session's next request.

A tab is closed instead when its request failed, timed out or was cancelled, when its page was
still loading, when its session closes, when its time is up, and when another session needs
the room. If a request is cancelled in the instant between asking Chromium for a tab and
learning its id, the id is caught when it arrives and the tab is closed then. A slot of
`max_pages` is released only once the tab is emptied or Chromium has confirmed it is gone.
There are never more tabs than `max_pages`, waiting ones included.

### The process tree

Chromium is started in a process group of its own on Linux and macOS and in a job object on
Windows.
Stopping it kills that whole group or job, then waits for it, so nothing stays defunct.

Chromium's crash handler deliberately leaves the process group. leanpage finds it by the
profile path on its command line and stops it explicitly. On macOS it would otherwise outlive
the browser and write into the profile again, so the profile is removed only once every
process of the browser has ended.

### Sessions that were never closed

- At interpreter exit a hook kills the tree and removes the profile, synchronously.
- If an event loop ended with sessions still open, the next request on any loop notices and
  does the same.

Closing sessions is still the right thing to do: it is what releases the browser's memory at a
time of your choosing.

### A killed Python: the watchdog (Linux, macOS)

Python cannot run cleanup code after `SIGKILL`, after the OOM killer, or after a `SIGTERM`
it does not handle. One notification still arrives: the kernel closes the dead process's pipes.

leanpage starts one sleeping `sh` per Chromium, about 1 MB, in a session of its own. It waits
on a pipe held by Python. When that pipe closes without the word that announces an orderly
shutdown, the watchdog:

1. reads the Chromium pid it was given and checks that this pid still has the profile path
   on its command line, so a recycled pid is never touched,
2. kills Chromium's process group,
3. kills the crash handler, found by the profile path on its command line,
4. removes the profile directory.

It ignores `SIGTERM`, `SIGHUP` and `SIGINT`, so that it outlives a `systemctl stop` or a closed
terminal long enough to do its job, and then exits.

Limits: the watchdog needs `sh`, and `/proc` or `ps` to read a command line. A process that
inherited Python's file descriptors through a bare `os.fork()` keeps the pipe open and delays
the watchdog until it exits too.

### A killed Python everywhere: the sweep

Each profile holds a lock file that its owner keeps locked for its whole life. The operating
system releases the lock when the owner dies, however it dies.

Every Chromium start looks at the temporary directory. A `leanpage-*` directory with a marker
and a lock nobody holds belongs to a dead process. On Linux and macOS a Chromium still running
from it is killed, after the same pid check as above; then the directory is removed.

This is what removes the profile on Windows, and anywhere the watchdog could not run. To be
safe against a process that is just starting, profiles younger than 30 seconds are left for
the next start. `leanpage sweep` runs the sweep now, without that grace period.

The sweep only ever touches directories that are named `leanpage-*`, carry the marker, and
have a free lock. A profile kept on purpose (`cleanup=False` in the interactive API) has no
lock file and is never swept.

### Python as PID 1

In a container without an init process, Python is PID 1. Orphaned processes are then
re-parented to Python, and unless it waits for them they stay in the process table as defunct
entries forever. This is the classic source of "zombie chrome" in containers.

After stopping Chromium, leanpage waits for the members of its process group and for the
crash handler it noted at startup. It waits only for those, never for "any child", so it does
not steal the exit status of processes your own code started.

## What is not guaranteed

- **Windows after a kill**: processes are stopped at once, the profile directory waits for a
  later start in the same `temp_dir`.
- **Power loss**: nothing runs. The next start sweeps.
- **A profile you asked to keep** is kept.
