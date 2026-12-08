"""leanpage.compat: the standard library's own names on 3.11+, stand-ins on 3.10."""

import asyncio

import pytest

from leanpage import compat


def test_timeout_raises_the_builtin_timeout_error():
    async def scenario():
        with pytest.raises(TimeoutError):
            async with compat.timeout(0.01):
                await asyncio.sleep(5)
        async with compat.timeout(None) as budget:
            assert budget.when() is None
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_a_rescheduled_deadline_replaces_the_first():
    async def scenario():
        async with compat.timeout(0.05) as budget:
            budget.reschedule(budget.when() + 0.3)
            await asyncio.sleep(0.15)  # Past the first deadline, before the second.
        assert not budget.expired()
        with pytest.raises(TimeoutError):
            async with compat.timeout_at(asyncio.get_running_loop().time() + 0.01):
                await asyncio.sleep(5)

    asyncio.run(scenario())


def test_nested_timeouts_report_to_the_one_that_expired():
    async def scenario():
        async with compat.timeout(5) as outer:
            with pytest.raises(TimeoutError):
                async with compat.timeout(0.01):
                    await asyncio.sleep(5)
            await asyncio.sleep(0)  # The outer one is not affected.
        assert not outer.expired()

    asyncio.run(scenario())


def test_task_group_cancels_the_rest_and_groups_the_errors():
    async def scenario():
        cancelled = asyncio.Event()

        async def slow():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        async def failing():
            raise ValueError("boom")

        with pytest.raises(compat.ExceptionGroup) as caught:
            async with compat.TaskGroup() as group:
                group.create_task(slow())
                group.create_task(failing())
        assert [type(error) for error in caught.value.exceptions] == [ValueError]
        assert cancelled.is_set()

    asyncio.run(scenario())


def test_runner_cancels_leftovers_and_closes_its_loop():
    leftovers = []

    async def background():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            leftovers.append("cancelled")
            raise

    async def main():
        asyncio.get_running_loop().create_task(background())
        await asyncio.sleep(0)
        return 42

    with compat.Runner() as runner:
        loop = runner.get_loop()
        assert runner.run(main()) == 42
    assert leftovers == ["cancelled"]
    assert loop.is_closed()


def test_add_note():
    error = ValueError("x")
    compat.add_note(error, "first")
    compat.add_note(error, "second")
    assert error.__notes__ == ["first", "second"]
