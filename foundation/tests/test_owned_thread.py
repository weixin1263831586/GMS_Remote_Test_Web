"""Cancellation must not release resources while a thread is using them."""
import asyncio
import threading

import pytest

from foundation.task_runtime.tasks import run_owned_thread


def test_repeated_cancellation_keeps_owned_resource_until_worker_exits(tmp_path):
    path = tmp_path / "staged.txt"
    path.write_text("data")
    entered = threading.Event()
    cancelled = threading.Event()
    proceed = threading.Event()

    def worker():
        entered.set()
        assert cancelled.wait(5)
        assert proceed.wait(5)
        assert path.read_text() == "data"

    async def run():
        async def owner():
            try:
                await run_owned_thread(worker, cancel_event=cancelled)
            finally:
                path.unlink()

        task = asyncio.create_task(owner())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            assert await asyncio.to_thread(cancelled.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            assert path.exists()
            assert not task.done()
        finally:
            proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not path.exists()

    asyncio.run(run())


def test_owned_thread_preserves_normal_result_and_error():
    def fail():
        raise ValueError("worker failed")

    assert asyncio.run(run_owned_thread(lambda: 42)) == 42
    with pytest.raises(ValueError, match="worker failed"):
        asyncio.run(run_owned_thread(fail))
