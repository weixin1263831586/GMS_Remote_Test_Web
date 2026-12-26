"""A lost lease stops the work, not just the stored result."""

from __future__ import annotations

import asyncio
import unittest

from foundation.task_runtime.tasks import LeaseLostError, TaskLeaseScope, renew_lease_until_lost


class LeaseScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_finishing_after_lease_loss_is_not_reported_as_success(self):
        calls = {"n": 0}

        def renew():
            calls["n"] += 1
            return calls["n"] < 2  # ownership refused on the second renewal

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0.01) as lease:
                while not lease.lost:
                    await asyncio.sleep(0.01)
                # The work finished, but ownership was already gone.
        self.assertTrue(lease.lost)

    async def test_check_lets_the_caller_stop_before_committing(self):
        executed = []

        def renew():
            return False  # lost on the first renewal

        with self.assertRaises(LeaseLostError):
            async with TaskLeaseScope(renew, interval=0.01) as lease:
                executed.append("model call")
                await asyncio.sleep(0.05)
                # The loss is observed before the result is committed.
                lease.check()
                executed.append("commit")

        self.assertEqual(executed, ["model call"])

    async def test_held_lease_completes_and_stops_the_heartbeat(self):
        async with TaskLeaseScope(lambda: True, interval=0.01) as lease:
            await asyncio.sleep(0.05)
            lease.check()
        self.assertFalse(lease.lost)
        self.assertTrue(lease._heartbeat.done())

    async def test_renewal_reports_whether_it_ended_by_loss(self):
        lost = []
        held = asyncio.Event()

        async def run(renew, *, on_lost):
            return await renew_lease_until_lost(renew, interval=0.01, on_lost=on_lost)

        # Ownership refused: the pace returns False and reports the loss.
        self.assertFalse(await run(lambda: False, on_lost=lambda: lost.append("lost")))
        self.assertEqual(lost, ["lost"])

        # Ownership held: the pace keeps running until the owner cancels it.
        task = asyncio.create_task(run(lambda: True, on_lost=lambda: held.set()))
        await asyncio.sleep(0.05)
        self.assertFalse(held.is_set())
        self.assertFalse(task.done())
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class RenewalContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_renewal_calls_on_error_not_on_lost(self):
        events = []

        def renew():
            raise RuntimeError("database busy")

        with self.assertRaises(RuntimeError):
            await renew_lease_until_lost(renew, interval=0.01)
        self.assertEqual(events, [])

        task = asyncio.create_task(
            renew_lease_until_lost(renew, interval=0.01, on_error=lambda: events.append("error")),
        )
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(events)


if __name__ == "__main__":
    unittest.main()
