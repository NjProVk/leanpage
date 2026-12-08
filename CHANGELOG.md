# Changelog

## 0.1.0

First release.

### Sessions

- `AsyncSession` and `Session`: a page load with the shape of an HTTP client call. One hidden
  Chromium per process, one isolated context per session, one short-lived tab per request.
- `leanpage.get()` and `leanpage.post()` for one-shot use.
- `Response` with `status_code`, `headers`, rendered `text`, `complete`, `attempts`, `proxy`,
  and optional `css()` selectors.
- Per-session authenticated proxies without interception of the page's subresources.
- `ProxyPool`: rotation, failure counting, rests with probation, shared between sessions.
- `Retry` with backoff, jitter and `Retry-After`; `RateLimit` per host.
- `evaluate`, `screenshot` and `pdf` options on a request; `viewport`.
- `configure()` and environment variables for process-wide settings; `stats()` for monitoring.
- Automatic restart of a Chromium that died, with one transparent repeat for a `GET` in flight.

### Speed

- Three modes per session or request: `full` (default), `fast` and `raw`.
  - `raw` stops a real Chromium navigation the moment the response body arrived: the server's
    bytes, with the session's cookies, proxy and TLS, in a few milliseconds.
  - `fast` runs the page's scripts but reads it at `DOMContentLoaded`, without stylesheets,
    images, fonts, media and the trackers in `leanpage.TRACKERS`.
- Tabs are reused: emptied after a request and kept `tab_ttl` seconds (3 by default) for the
  same session's next one. A rendered request on a tiny page went from 44 to 74 ms to about
  23 ms in the same run, a raw one from 35 to 64 ms to about 7 ms.
- `block_urls`: URL patterns that are never requested, in any mode.
- `fresh` (on by default): a page the session has loaded before is asked for again, as on a
  refresh, instead of being served from the browser's cache.
- `session.warm()` starts Chromium before the first request; the browser's own identity is
  read in the background instead of before the first page.
- Dialogs (`alert`, `confirm`, "leave this page?") are answered so that they cannot hold a tab.
- `stats()` reports `idle_tabs`; `configure(tab_ttl=...)` and `LEANPAGE_TAB_TTL`.
- `benchmarks/speed.py` compares the modes with a plain HTTP client.

### Cleanup

- A tab is emptied after its request and closed after `tab_ttl`; it is closed at once on a
  failure, a timeout or a cancellation, including a cancellation that arrives before
  Chromium has answered with the tab's id.
- Chromium and its profile are removed when the last session closes, at interpreter exit, and
  when an event loop ended with sessions still open.
- Linux watchdog: a killed Python (`SIGKILL`, `SIGTERM`, OOM killer) leaves neither processes
  nor a profile directory.
- Lock-based sweep of profiles whose owner died, on every start and with `leanpage sweep`.
- Chromium's crash handler keeps its database inside the profile and is stopped explicitly.
- Orphans inherited as PID 1 are collected, so containers without an init gather no defunct
  processes.

### Server

- `leanpage doctor`, `leanpage get`, `leanpage sweep`.
- `--no-sandbox` only where Chromium cannot start otherwise (root on Linux) or on request.
- Automatic switch away from a small `/dev/shm`.
- Startup failures quote Chromium's own log and suggest the fix.
- Dockerfile, an example systemd unit, a CI workflow.

### Interactive API

- `Browser`, `AsyncBrowser`, `BrowserPool`, `AsyncBrowserPool`, pages, plain-HTTP mode, privacy
  profiles and the Turnstile handler, behind the `full` extra. They share the launch and
  cleanup machinery above.
