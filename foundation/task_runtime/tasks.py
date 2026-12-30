from __future__ import annotations

import asyncio
import logging
import threading
import time as _time
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, time, timedelta
from enum import Enum
from functools import partial
from typing import Any

from foundation.observability.timestamps import as_utc, next_wall_occurrence


_BULKHEAD_LOCK = threading.Lock()
_BULKHEAD_LIMITERS: dict[str, Any] = {}


def get_bulkhead_limiter(name: str, limit: int = 8) -> Any:
    """Return a named AnyIO CapacityLimiter to isolate slow blocking operations."""
    import anyio

    key = str(name or "default").strip() or "default"
    bounded = max(1, int(limit))
    with _BULKHEAD_LOCK:
        limiter = _BULKHEAD_LIMITERS.get(key)
        if limiter is None or getattr(limiter, "total_tokens", None) != bounded:
            limiter = anyio.CapacityLimiter(bounded)
            _BULKHEAD_LIMITERS[key] = limiter
        return limiter


async def run_in_bulkhead(
    name: str,
    operation: Callable[..., Any],
    *args: Any,
    limit: int = 8,
    **kwargs: Any,
) -> Any:
    """Execute a slow blocking callable in a bounded bulkhead off the default 40-thread pool."""
    import anyio

    limiter = get_bulkhead_limiter(name, limit=limit)
    call = partial(operation, *args, **kwargs) if (args or kwargs) else operation
    return await anyio.to_thread.run_sync(call, limiter=limiter)


async def run_owned_thread(operation, *args, cancel_event: threading.Event | None = None, **kwargs):
    """Keep caller-owned resources alive until the worker has stopped using them.

    Cancellation signals cooperative workers and waits for their actual exit.
    A thread cannot be forcibly terminated; callers must bound blocking I/O.
    Repeated cancellation must not release the owner's files or connections early.
    """
    return await run_owned_task(asyncio.to_thread(operation, *args, **kwargs), cancel_event=cancel_event)


async def run_owned_task(operation: Awaitable[Any], *, cancel_event: threading.Event | None = None) -> Any:
    """Drain an accepted operation before releasing its caller-owned resources.

    Without a cancel event, disconnect only stops waiting for the response;
    physical operations already accepted by the server finish under their lease.
    """
    pending = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        if cancel_event is not None:
            cancel_event.set()
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not pending.cancelled():
            pending.exception()
        raise


async def run_periodic(
    tick: Callable[[], Awaitable[float | None]],
    *,
    interval: float,
    logger: logging.Logger,
    name: str,
    initial_delay: float = 0,
    error_delay: float | None = None,
    stopped: Callable[[], bool] | None = None,
) -> None:
    """Run one tick at a time, with cancellation and an optional per-tick interval."""
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while stopped is None or not stopped():
        try:
            next_interval = await tick()
        except Exception:
            logger.exception('%s failed', name)
            next_interval = error_delay
        await asyncio.sleep(max(0.0, float(interval if next_interval is None else next_interval)))


def run_periodic_sync(
    tick: Callable[[], float | None],
    *,
    interval: float,
    logger: logging.Logger,
    name: str,
    stop_event: threading.Event,
    wake_event: threading.Event | None = None,
    initial_delay: float = 0,
    error_delay: float | None = None,
) -> None:
    """Thread counterpart of :func:`run_periodic` for loops that must not use asyncio.

    One tick at a time, stop-aware pacing between ticks and the same error
    isolation: a failing tick is logged and rescheduled after ``error_delay``
    instead of silently ending the thread. A tick may return its own next
    interval (``None`` keeps ``interval``). When ``wake_event`` is provided,
    a caller can interrupt the inter-tick wait early without stopping the loop.
    """
    if stop_event.wait(initial_delay):
        return
    while not stop_event.is_set():
        if wake_event is not None:
            wake_event.clear()
        try:
            next_interval = tick()
        except Exception:
            logger.exception('%s failed', name)
            next_interval = error_delay
        wait_seconds = max(0.0, float(interval if next_interval is None else next_interval))
        if wake_event is not None:
            deadline = _time.monotonic() + wait_seconds
            while not stop_event.is_set():
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    break
                if wake_event.wait(min(remaining, 0.1)):
                    wake_event.clear()
                    break
            if stop_event.is_set():
                return
        elif stop_event.wait(wait_seconds):
            return


async def renew_lease_until_lost(
    renew: Callable[[], bool],
    *,
    interval: float,
    on_error: Callable[[], None] | None = None,
    on_lost: Callable[[], None] | None = None,
) -> bool:
    """Pace a synchronous, fenced renewal until ownership ends or the caller cancels.

    Returns ``True`` while this task still owns the lease and ``False`` once
    renewal is refused. ``on_lost`` runs at that point so the owner can stop its
    execution instead of finishing work it no longer owns; ``on_error`` keeps
    the previous behavior for a renewal that raised.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            if not await run_owned_thread(renew):
                if on_lost is not None:
                    on_lost()
                return False
        except Exception:
            if on_error is None:
                raise
            on_error()


class LeaseLostError(RuntimeError):
    """The task no longer owns its lease, so its work must not be committed."""


class TaskLeaseScope:
    """Run a task under a heartbeat and stop it as soon as the lease is lost.

    The repository already refuses a terminal write without a live lease, which
    protects stored results. It does not stop the work: a diagnosis that lost
    its lease kept calling the model. This scope gives the waiter one signal
    (the heartbeat ends, ``lost`` is set, ``check()`` raises
    ``LeaseLostError``) so model calls, evidence collection and the final commit
    all observe the same ownership loss instead of racing it.
    """

    __slots__ = ("_heartbeat", "_lost", "interval", "lost_reason", "on_error", "renew")

    def __init__(self, renew: Callable[[], bool], *, interval: float,
                 on_error: Callable[[], None] | None = None):
        self.renew = renew
        self.interval = interval
        self.on_error = on_error
        self._lost = asyncio.Event()
        self._heartbeat: asyncio.Task | None = None
        self.lost_reason = ""

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def check(self) -> None:
        """Raise once ownership is gone; call before each committed side effect."""
        if self.lost:
            raise LeaseLostError(self.lost_reason or "task lease lost")

    async def __aenter__(self) -> TaskLeaseScope:
        def mark_lost() -> None:
            # Runs in the event loop thread; the executor thread observes the flag.
            self.lost_reason = self.lost_reason or "task lease lost"
            self._lost.set()

        async def heartbeat() -> None:
            try:
                await renew_lease_until_lost(
                    self.renew, interval=self.interval, on_lost=mark_lost,
                )
            except Exception:
                # A failed renewal cannot prove continued execution ownership.
                mark_lost()
                if self.on_error is not None:
                    self.on_error()
                else:
                    logging.getLogger(__name__).exception("Task lease renewal failed")

        self._heartbeat = asyncio.create_task(heartbeat())
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
            await asyncio.gather(self._heartbeat, return_exceptions=True)
        if exc_type is None and self.lost:
            # The work finished after ownership was gone: do not report success.
            raise LeaseLostError(self.lost_reason or "task lease lost")


def cancel_keyed_task(tasks: dict, key: str, *, detach: bool = True) -> None:
    """Cancel the registered operation; optionally keep it busy while unwinding."""
    task = tasks.pop(key, None) if detach else tasks.get(key)
    if task is not None and not task.done():
        task.cancel()


def finish_keyed_task(tasks: dict, key: str, task: asyncio.Task) -> None:
    """Only the owning task may clear its registry slot."""
    if tasks.get(key) is task:
        tasks.pop(key, None)


def start_background_task(
    operation: Awaitable[Any],
    *,
    name: str | None = None,
    logger: logging.Logger | None = None,
    on_done: Callable[[asyncio.Task[Any]], None] | None = None,
) -> asyncio.Task[Any]:
    """Start an asyncio background task with consistent unhandled-error logging."""
    task = asyncio.create_task(operation, name=name)
    log = logger or logging.getLogger(__name__)

    def _completed(done: asyncio.Task[Any]) -> None:
        if not done.cancelled():
            error = done.exception()
            if error is not None:
                log.error(
                    "Background task %s failed: %s",
                    name or done.get_name(),
                    type(error).__name__,
                    exc_info=error,
                )
        if on_done is not None:
            on_done(done)

    task.add_done_callback(_completed)
    return task


def start_daemon_thread(
    target: Callable[..., Any],
    *args: Any,
    name: str | None = None,
    daemon: bool = True,
    **kwargs: Any,
) -> threading.Thread:
    """Create and start a named background thread through one shared entry point."""
    thread = threading.Thread(
        target=target,
        args=args,
        kwargs=kwargs,
        name=name,
        daemon=daemon,
    )
    thread.start()
    return thread


def start_keyed_task(tasks: dict, key: str, operation, *, on_done=None) -> asyncio.Task:
    """Replace a keyed task; also reclaim tasks cancelled before their first tick."""
    cancel_keyed_task(tasks, key)
    task = asyncio.create_task(operation)
    tasks[key] = task

    def completed(done):
        finish_keyed_task(tasks, key, done)
        if not done.cancelled():
            error = done.exception()
            if error is not None:
                logging.getLogger(__name__).error(
                    "Registered background task failed: %s",
                    type(error).__name__,
                    exc_info=error,
                )
        if on_done is not None:
            on_done(done)

    task.add_done_callback(completed)
    return task


class SingleFlightTask:
    """Own one asynchronous operation and prevent duplicate concurrent starts."""

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self.last_result: Any = None
        self.last_error: BaseException | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def task(self) -> asyncio.Task | None:
        return self._task

    async def start(
        self,
        operation: Callable[[], Awaitable[Any]],
    ) -> asyncio.Task:
        async with self._lock:
            if self.running:
                return self._task
            self.last_result = None
            self.last_error = None
            self._task = asyncio.create_task(self._run(operation))

            def _consume_exception(done: asyncio.Task) -> None:
                if not done.cancelled():
                    done.exception()

            self._task.add_done_callback(_consume_exception)
            return self._task

    async def _run(self, operation: Callable[[], Awaitable[Any]]) -> Any:
        try:
            self.last_result = await operation()
            return self.last_result
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self.last_error = exc
            raise

    async def cancel(self) -> None:
        async with self._lock:
            task = self._task
            if task is None or task.done():
                self._task = None
                return
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            logging.getLogger(__name__).debug("Single-flight task failed during cancel", exc_info=True)
        finally:
            async with self._lock:
                if self._task is task:
                    self._task = None


def _aware(value: datetime) -> datetime:
    """Reject naive clocks: a wall-clock schedule is meaningless without a zone."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Schedule requires a timezone-aware clock")
    return as_utc(value)


def next_retry_at(
    now: datetime, *, attempts: int, max_attempts: int, delay: float,
) -> datetime | None:
    """Return the next eligible time after a failed attempt, or None if exhausted.

    Only call for work whose replay is known to be safe. Persist the returned
    deadline and attempt count with the owning task's state, not in a timer.
    """
    if attempts < 1 or max_attempts < 1 or delay < 0:
        raise ValueError("Invalid retry budget")
    if attempts >= max_attempts:
        return None
    return _aware(now) + timedelta(seconds=delay)


class MissedRunPolicy(str, Enum):
    """What a fixed-time trigger does with a tick after its scheduled instant."""

    SKIP = "skip"
    # The first tick at or after the scheduled instant starts the run, so a
    # service that was down at that time runs when it comes back. An
    # occurrence older than ``catch_up_window`` is not owed: a restart the
    # next day does not repeat a run that was already finished.
    CATCH_UP = "catch_up"


class WallClockTrigger:
    """Fixed local-time trigger shared by background schedulers.

    The trigger owns the "which occurrence is pending" bookkeeping and leaves
    the run to the caller: :meth:`due` returns the pending occurrence when a
    tick should start it, :meth:`started` advances to the next occurrence and
    :meth:`failed` keeps the occurrence pending for a bounded, paced retry.
    Weekdays, the DST gap and repeated hours resolve through
    :func:`foundation.observability.timestamps.next_wall_occurrence`, the same rule the
    persisted ``next_run_at`` schedules use.
    """

    _LOOKBACK = timedelta(days=15)

    def __init__(
        self, *, clock: time, zone, weekdays: Collection[int] | None = None,
        gap_policy: str = "skip", policy: MissedRunPolicy = MissedRunPolicy.CATCH_UP,
        max_attempts: int = 3, retry_delay: float = 60,
        catch_up_window: timedelta = timedelta(hours=12),
    ):
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        if retry_delay < 0:
            raise ValueError("retry_delay must be non-negative")
        if catch_up_window <= timedelta(0):
            raise ValueError("catch_up_window must be positive")
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self.catch_up_window = catch_up_window
        self._pending: datetime | None = None
        self._attempts = 0
        self._retry_after: datetime | None = None
        self.configure(clock=clock, zone=zone, weekdays=weekdays, gap_policy=gap_policy, policy=policy)

    def configure(
        self, *, clock: time, zone, weekdays: Collection[int] | None = None,
        gap_policy: str = "skip", policy: MissedRunPolicy = MissedRunPolicy.CATCH_UP,
    ) -> None:
        """Apply schedule settings; unchanged settings keep the pending occurrence.

        A changed schedule recomputes the pending occurrence on the next tick
        with the first-tick rules (catch-up window and retry budget included),
        because an occurrence computed under the old settings has no meaning.
        """
        signature = (
            (clock.hour, clock.minute, clock.second), str(zone),
            tuple(sorted(weekdays)) if weekdays is not None else None, gap_policy, policy,
        )
        if getattr(self, "_signature", None) == signature:
            return
        self._signature = signature
        self._pending = None
        self._attempts = 0
        self._retry_after = None
        self.policy = policy
        self._clock = time(clock.hour, clock.minute, clock.second)
        self._zone = zone
        self._weekdays = weekdays
        self._gap_policy = gap_policy

    def _occurrence_after(self, instant: datetime) -> datetime:
        return next_wall_occurrence(
            instant, zone=self._zone, clock=self._clock,
            weekdays=self._weekdays, gap_policy=self._gap_policy,
        )

    def _latest_occurrence(self, now: datetime) -> datetime:
        """The most recent scheduled occurrence at or before ``now``."""
        candidate = self._occurrence_after(now - self._LOOKBACK)
        following = self._occurrence_after(candidate)
        while following <= now:
            candidate, following = following, self._occurrence_after(following)
        return candidate

    def due(self, now: datetime) -> datetime | None:
        """Return the pending occurrence to start on this tick, or None."""
        now = _aware(now)
        window = timedelta(minutes=1) if self.policy is MissedRunPolicy.SKIP else self.catch_up_window
        expired = self._pending is not None and (
            now - self._pending > window
            or (self.policy is MissedRunPolicy.SKIP and now - self._pending == window)
        )
        if self._pending is None or expired:
            latest = self._latest_occurrence(now)
            self._advance_from(latest)
            age = now - latest
            if timedelta(0) <= age <= window and not (self.policy is MissedRunPolicy.SKIP and age == window):
                self._pending = latest
        pending = self._pending
        if pending > now:
            return None
        if self._attempts >= self.max_attempts:
            self._advance_from(pending)
            return None
        if self._retry_after is not None and now < self._retry_after:
            return None
        return pending

    def _advance_from(self, occurrence: datetime) -> None:
        self._attempts = 0
        self._retry_after = None
        self._pending = self._occurrence_after(occurrence)

    def started(self) -> None:
        """Close the pending occurrence; the next one is scheduled from it."""
        closed = self._pending
        if closed is not None:
            self._advance_from(closed)

    def failed(self, now: datetime) -> None:
        """Keep the occurrence pending; the next attempt waits for ``retry_delay``."""
        self._attempts += 1
        self._retry_after = next_retry_at(
            now, attempts=self._attempts, max_attempts=self.max_attempts, delay=self.retry_delay,
        )


def poll_until(
    probe: Callable[[], tuple[bool, Any]],
    *,
    timeout: float,
    interval: float = 0.2,
    stop_event: threading.Event | None = None,
    monotonic: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[bool, Any]:
    """Synchronously poll ``probe()`` until it returns ``(True, value)`` or ``timeout`` elapses."""
    clock = monotonic or _time.monotonic
    sleeper = sleep or _time.sleep
    deadline = clock() + max(0.0, float(timeout))
    sleep_seconds = max(0.01, float(interval))
    last_value: Any = None
    while True:
        ready, last_value = probe()
        if ready:
            return True, last_value
        remaining = deadline - clock()
        if remaining <= 0:
            return False, last_value
        step = min(sleep_seconds, remaining)
        if stop_event is not None:
            if stop_event.wait(step):
                return False, last_value
        else:
            sleeper(step)


async def poll_until_async(
    probe: Callable[[], Awaitable[tuple[bool, Any]]],
    *,
    timeout: float,
    interval: float = 0.2,
) -> tuple[bool, Any]:
    """Asynchronously poll ``await probe()`` until it returns ``(True, value)`` or ``timeout`` elapses."""
    deadline = _time.monotonic() + max(0.0, float(timeout))
    sleep_seconds = max(0.01, float(interval))
    last_value: Any = None
    while True:
        ready, last_value = await probe()
        if ready:
            return True, last_value
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return False, last_value
        await asyncio.sleep(min(sleep_seconds, remaining))
