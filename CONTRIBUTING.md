# Contributing

## Setup

```bash
git clone https://github.com/NjProVk/leanpage.git && cd leanpage
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
leanpage doctor
```

You need Chrome, Chromium or Edge installed. The tests never leave the machine: they talk to a
tiny site and an authenticated proxy that run on loopback ([tests/servers.py](tests/servers.py)).

## Before a pull request

```bash
ruff check . && ruff format --check .
pytest
```

The suite takes one to two minutes. Useful selections:

```bash
pytest tests/test_proxy_pool.py            # one topic
pytest -k "retry or rate"                  # by name
pytest -m "not child"                      # skip tests that start child interpreters
```

Every test ends with a check that no engine, no background thread and no profile directory is
left ([tests/conftest.py](tests/conftest.py)). A test that leaks fails, even if its own
assertions passed.

### Linux, and Linux as PID 1

Process handling differs by platform, so changes to it should be run on Linux as well as on
Windows. The case that containers hit, Python as PID 1 without an init, can be reproduced
without Docker:

```bash
sudo unshare --pid --fork --mount-proc python -m pytest -m "not child"
```

That run also asserts that no defunct processes remain. The `child` tests are excluded
there because the test process itself would inherit their orphans.

## Layout

| Path | What lives there |
| --- | --- |
| `src/leanpage/session.py` | `AsyncSession`, `Session`, the retry and rotation loop |
| `src/leanpage/tab.py` | One tab, reused: settings as differences, interception, waiting, raw bodies, capture, emptying |
| `src/leanpage/engine.py` | The shared Chromium: start on demand, restart, slots, idle tabs, settings |
| `src/leanpage/blocking.py` | What fast mode leaves out: resource types and tracker hosts |
| `src/leanpage/proxypool.py`, `retry.py` | `ProxyPool`, `Retry`, `RateLimit`; no browser needed to test them |
| `src/leanpage/chromium.py` | Launching and stopping one Chromium |
| `src/leanpage/processes.py`, `storage.py` | Process tree, watchdog, profile directory, sweep |
| `src/leanpage/cdp.py` | The DevTools protocol connection |
| `src/leanpage/browser.py`, `page.py`, `pool.py`, `sync.py`, ... | The interactive API |

## Principles

- **Nothing left behind** is a feature with tests, not a hope. A change that starts a process,
  opens a tab or creates a file needs the test that shows it is gone afterwards, including
  when the request is cancelled.
- **The network stream stays unread.** Sessions get status and headers from the one document
  request they intercept. The Network domain is on only so that service workers can be
  bypassed; its events, like every event nobody listens for, are dropped in `cdp.py` before
  they are parsed. Reading them would cost CPU on every page for every user.
- **A reused tab starts empty.** Whatever a request sets on its tab (viewport, User-Agent,
  certificate handling, blocked URLs) is sent as a difference and undone for the next one.
  `tests/test_modes.py` checks that nothing carries over; extend it with every new setting.
- **Measure before adding a Chromium flag.** `benchmarks/memory.py` prints processes and
  memory, `benchmarks/speed.py` the time of each mode next to a plain HTTP client; a flag
  earns its place with a number. Compare within one run: other load on the machine moves
  absolute timings by half or more.
- **Say what is not covered.** If something was not run, the documentation says so.
- Text in the repository is English. Comments explain why, not what.

## Reporting a problem

Please include the output of `leanpage doctor`, the operating system, and the smallest script
that shows the problem. Remove proxy credentials first.
