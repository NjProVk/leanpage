# Recipes

leanpage inside the job queues and web frameworks Python services run on. The rule behind all
of them: **one Chromium per process, shared by everything in it.** Every session of a process
uses the same browser, and `max_pages` bounds its tabs. A queue worker that forks a process
per job, or per slot, starts a browser per process; give such workers threads or an event loop
instead, and let `max_pages` set how many pages load at once.

## Celery

Celery's default pool, prefork, runs `--concurrency` child processes. Each child that loads a
page starts its own Chromium: eight children are eight browsers, eight times the memory of one.
Use the threads pool instead, one process with one browser, and as many threads as tabs:

```python
# tasks.py
import threading

from celery import Celery
from celery.signals import worker_process_shutdown, worker_shutdown

from leanpage import NavigationError, RequestTimeout, Session

app = Celery("tasks", broker="redis://localhost:6379/0")

_session = None
_lock = threading.Lock()


def session() -> Session:
    """One Session per worker process, made by the first task that needs it."""
    global _session
    with _lock:
        if _session is None:
            _session = Session(mode="auto", timeout=30)
        return _session


@worker_shutdown.connect
@worker_process_shutdown.connect
def close_session(**_):
    if _session is not None:
        _session.close()


@app.task(autoretry_for=(RequestTimeout, NavigationError), retry_backoff=True, max_retries=3)
def render(url: str) -> dict:
    response = session().get(url)
    return {"url": response.url, "status": response.status_code, "title": response.title}
```

```bash
LEANPAGE_MAX_PAGES=8 celery -A tasks worker --pool=threads --concurrency=8
```

- A `Session` may be used from many threads at once. Threads beyond `max_pages` wait for a
  free tab, so `--concurrency` equal to `max_pages` keeps every tab busy and no thread idle.
- `--pool=solo` runs one task at a time in the worker process itself: the least memory, for
  small volumes.
- Make the session when a task first needs it, as above, never at import time. A `Session`
  starts a background thread, and a process forked after that (prefork does fork) does not
  have it.
- If you keep prefork, for tasks that need processes for other reasons, keep its concurrency
  low and set `LEANPAGE_MAX_PAGES` per child: the machine then holds `children x max_pages`
  tabs and `children` browsers. `worker_process_shutdown` closes each child's browser.
- Use either Celery's retries or leanpage's `retry=`, not both.

## arq

arq runs jobs as coroutines on one event loop: one `AsyncSession` serves them all.

```python
# worker.py
from arq.connections import RedisSettings

from leanpage import AsyncSession


async def startup(ctx):
    ctx["session"] = AsyncSession(mode="auto", timeout=30)


async def shutdown(ctx):
    await ctx["session"].close()


async def render(ctx, url: str) -> dict:
    response = await ctx["session"].get(url)
    return {"url": response.url, "status": response.status_code, "title": response.title}


class WorkerSettings:
    functions = [render]
    on_startup = startup
    on_shutdown = shutdown
    max_jobs = 8  # The same as max_pages: more would only wait for a tab.
    redis_settings = RedisSettings()
```

```bash
arq worker.WorkerSettings
```

## RQ

RQ's default worker forks a new process for every job, which would start a browser per job.
`SimpleWorker` runs jobs in the worker process itself, so the browser stays up between jobs:

```python
# jobs.py
from leanpage import Session

_session = None


def render(url: str) -> dict:
    global _session
    if _session is None:  # Made in the worker, by the first job: never at import time.
        _session = Session(mode="auto", timeout=30)
    response = _session.get(url)
    return {"url": response.url, "status": response.status_code, "title": response.title}
```

```bash
rq worker --worker-class rq.SimpleWorker
```

A `SimpleWorker` runs one job at a time. For more at once, start more workers (each with its
own browser and a small `LEANPAGE_MAX_PAGES`), or move to a queue that runs jobs on threads or
coroutines, as above.

## FastAPI

Open one `AsyncSession` for the application's lifetime, in its lifespan, and share it between
requests. Chromium starts with the application and stops with it.

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from leanpage import AsyncSession, NavigationError, RequestTimeout


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncSession(mode="auto", timeout=20) as session:
        await session.warm()  # Start Chromium now rather than with the first request.
        app.state.session = session
        yield


app = FastAPI(lifespan=lifespan)


@app.get("/title")
async def title(url: str) -> dict:
    try:
        response = await app.state.session.get(url)
    except RequestTimeout:
        raise HTTPException(504, "The page did not arrive in time") from None
    except NavigationError as error:
        raise HTTPException(502, str(error)) from None
    return {"status": response.status_code, "title": response.title}
```

```bash
LEANPAGE_MAX_PAGES=8 uvicorn app:app --host 0.0.0.0 --port 8080
```

- One uvicorn worker is usually enough: page loads are awaited, not blocking, and
  `max_pages` sets how many run at once. Each extra `--workers` process is another browser.
- A shared session shares its cookies between all callers. When callers must not see each
  other's cookies, open a session per request instead (`async with AsyncSession() as
  session:`): it is a new browser context in the same Chromium, not a new browser.
- If the service exists only to fetch pages for other programs, `leanpage serve` is that
  service already; see [serve.md](serve.md).
