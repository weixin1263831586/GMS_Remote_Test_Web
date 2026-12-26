"""Keyed task registry preserves replacement ownership and pre-start cancellation."""
import asyncio

import pytest

from foundation.task_runtime.tasks import cancel_keyed_task, start_keyed_task


def test_prestart_cancel_reclaims_registration():
    async def run():
        tasks = {}
        async def never_started():
            pytest.fail("cancelled before first tick")
        task = start_keyed_task(tasks, "a", never_started())
        cancel_keyed_task(tasks, "a", detach=False)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tasks == {}
    asyncio.run(run())


def test_replaced_task_cannot_remove_new_registration():
    async def run():
        tasks = {}
        entered = asyncio.Event()
        release = asyncio.Event()

        async def first():
            entered.set()
            await asyncio.sleep(60)

        async def second():
            await release.wait()

        old = start_keyed_task(tasks, "a", first())
        await entered.wait()
        new = start_keyed_task(tasks, "a", second())
        with pytest.raises(asyncio.CancelledError):
            await old
        assert tasks["a"] is new
        release.set()
        await new
        assert tasks == {}
    asyncio.run(run())
