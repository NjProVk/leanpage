"""What leanpage takes from Python 3.11, for Python 3.10.

On 3.11 and newer every name here is the standard library's own. On 3.10 they are small
stand-ins that behave the same way for the way leanpage uses them; the one difference is
`cancelling()`, which 3.10 cannot answer and always reports as 0.
"""

import asyncio
import sys

__all__ = [
    "ExceptionGroup",
    "Runner",
    "TaskGroup",
    "add_note",
    "cancelling",
    "timeout",
    "timeout_at",
]

if sys.version_info >= (3, 11):
    import builtins
    from asyncio import Runner, TaskGroup, timeout, timeout_at

    ExceptionGroup = builtins.ExceptionGroup

    def add_note(error: BaseException, note: str) -> None:
        error.add_note(note)

    def cancelling(task: asyncio.Task) -> int:
        return task.cancelling()

else:
    import contextvars

    from exceptiongroup import ExceptionGroup  # Also prints `__notes__` in tracebacks.

    def add_note(error: BaseException, note: str) -> None:
        error.__notes__ = [*getattr(error, "__notes__", ()), note]

    def cancelling(task: asyncio.Task) -> int:
        return 0  # Python 3.10 keeps no count of cancellation requests.

    class Timeout:
        """`asyncio.Timeout`: cancels the task at the deadline and raises TimeoutError."""

        def __init__(self, when: float | None):
            self._when = when
            self._loop = asyncio.get_running_loop()
            self._task: asyncio.Task | None = None
            self._handle: asyncio.TimerHandle | None = None
            self._expired = False

        def when(self) -> float | None:
            return self._when

        def expired(self) -> bool:
            return self._expired

        def reschedule(self, when: float | None) -> None:
            if self._handle is not None:
                self._handle.cancel()
                self._handle = None
            self._when = when
            if when is not None and self._task is not None and not self._expired:
                self._handle = self._loop.call_at(when, self._expire)

        def _expire(self) -> None:
            self._handle = None
            self._expired = True
            self._task.cancel()

        async def __aenter__(self) -> "Timeout":
            self._task = asyncio.current_task()
            if self._task is None:
                raise RuntimeError("Timeout should be used inside a task")
            self.reschedule(self._when)
            return self

        async def __aexit__(self, kind, error, traceback) -> None:
            if self._handle is not None:
                self._handle.cancel()
                self._handle = None
            if self._expired and kind is asyncio.CancelledError:
                raise TimeoutError from error

    def timeout(delay: float | None) -> Timeout:
        loop = asyncio.get_running_loop()
        return Timeout(None if delay is None else loop.time() + delay)

    def timeout_at(when: float | None) -> Timeout:
        return Timeout(when)

    class TaskGroup:
        """`asyncio.TaskGroup`: the first failure cancels the rest, errors come as a group."""

        def __init__(self):
            self._tasks: list[asyncio.Task] = []

        async def __aenter__(self) -> "TaskGroup":
            return self

        def create_task(self, coroutine, *, name: str | None = None) -> asyncio.Task:
            task = asyncio.get_running_loop().create_task(coroutine, name=name)
            self._tasks.append(task)
            return task

        async def __aexit__(self, kind, error, traceback) -> None:
            if kind is not None:
                self._cancel()
            pending = set(self._tasks)
            try:
                while pending:
                    done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
                    if any(not task.cancelled() and task.exception() for task in done):
                        self._cancel()
            except asyncio.CancelledError:
                self._cancel()
                await asyncio.gather(*self._tasks, return_exceptions=True)
                raise
            errors = [
                task.exception()
                for task in self._tasks
                if not task.cancelled() and task.exception() is not None
            ]
            if errors:
                raise ExceptionGroup("unhandled errors in a TaskGroup", errors)

        def _cancel(self) -> None:
            for task in self._tasks:
                if not task.done():
                    task.cancel()

    class Runner:
        """`asyncio.Runner`: one event loop, closed with its leftovers cancelled."""

        def __init__(self):
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

        def __enter__(self) -> "Runner":
            return self

        def get_loop(self) -> asyncio.AbstractEventLoop:
            return self._loop

        def run(self, coroutine):
            context = contextvars.copy_context()  # Like 3.11: each run in a copy of the context.
            task = context.run(self._loop.create_task, coroutine)
            return self._loop.run_until_complete(task)

        def __exit__(self, kind, error, traceback) -> None:
            loop = self._loop
            try:
                leftovers = asyncio.all_tasks(loop)
                for task in leftovers:
                    task.cancel()
                if leftovers:
                    loop.run_until_complete(asyncio.gather(*leftovers, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
                loop.run_until_complete(loop.shutdown_default_executor())
            finally:
                asyncio.set_event_loop(None)
                loop.close()
