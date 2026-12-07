from __future__ import annotations

import asyncio
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Generic, TypeVar


KeyT = TypeVar('KeyT')
ValueT = TypeVar('ValueT')
_MISSING = object()


@dataclass
class _KeyVersion:
    users: int = 0


class TTLCache(Generic[KeyT, ValueT]):
    """Small thread-safe in-memory cache with monotonic expiry.

    Per-key load contract: every cold load takes a start sequence number and
    only the latest-started load may populate the cache slot. A slow earlier
    load (sync or async) still returns its own value to its caller but cannot
    overwrite a newer load's stored value, so mixing ``get_or_load`` and
    ``get_or_load_async`` on one key degrades to "newest load wins" instead of
    stale-over-fresh.

    The instance TTL is an upper bound for every entry; ``set(ttl_seconds=)``
    shortens one entry and ``get(max_age_seconds=)`` lets a reader apply a
    shorter TTL of its own.
    """

    def __init__(self, ttl_seconds: float, *, max_entries: int | None = None, retain_expired: bool = False):
        if ttl_seconds < 0:
            raise ValueError('ttl_seconds must be non-negative')
        if max_entries is not None and max_entries < 1:
            raise ValueError('max_entries must be positive')
        if retain_expired and max_entries is None:
            raise ValueError('retaining expired entries requires a capacity limit')
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._retain_expired = retain_expired
        self._items: OrderedDict[KeyT, tuple[float, float | None, ValueT]] = OrderedDict()
        self._lock = threading.RLock()
        # Fixed stripes bound lock bookkeeping even when keys are unbounded.
        self._load_locks = tuple(threading.Lock() for _ in range(16))
        self._pending: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._generation = 0
        self._key_versions: dict[KeyT, _KeyVersion] = {}
        self._load_seq: dict[KeyT, int] = {}

    def _begin_load(self, key):
        with self._lock:
            version = self._key_versions.setdefault(key, _KeyVersion())
            version.users += 1
            seq = self._load_seq.get(key, 0) + 1
            self._load_seq[key] = seq
            return self._generation, version, seq

    def _end_load(self, key, version):
        with self._lock:
            version.users -= 1
            if version.users == 0 and self._key_versions.get(key) is version:
                self._key_versions.pop(key)
                self._load_seq.pop(key, None)

    def _store_loaded(self, key, value, generation, version, seq, *, ttl_seconds=None):
        with self._lock:
            if (
                generation == self._generation
                and self._key_versions.get(key) is version
                and self._load_seq.get(key) == seq
            ):
                self._put(key, value, ttl_seconds=ttl_seconds)

    def get(
        self, key: KeyT, default: ValueT | None = None, *, allow_expired: bool = False,
        max_age_seconds: float | None = None,
    ) -> ValueT | None:
        """Return the entry stored for ``key`` unless it is stale.

        ``max_age_seconds`` applies the caller's own TTL on top of the entry's:
        an entry older than that is a miss for this caller even while its
        stored TTL still has time left, so readers whose configuration was
        shortened stop seeing it without one cache instance per configuration.
        Such an entry stays available to callers with a longer TTL until its
        own expiry evicts it.
        """
        if max_age_seconds is not None and max_age_seconds < 0:
            raise ValueError('max_age_seconds must be non-negative')
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return default
            now = time.monotonic()
            if self._expired(item, now):
                if not self._retain_expired:
                    self._items.pop(key)
                    return default
                if not allow_expired:
                    return default
            elif max_age_seconds is not None and now - item[0] >= max_age_seconds:
                return default
            self._items.move_to_end(key)
            return item[2]

    def _expired(self, item: tuple[float, float | None, ValueT], now: float) -> bool:
        created_at, ttl, _ = item
        return now - created_at >= (self.ttl_seconds if ttl is None else min(self.ttl_seconds, ttl))

    def set(self, key: KeyT, value: ValueT, *, ttl_seconds: float | None = None) -> None:
        if ttl_seconds is not None and ttl_seconds < 0:
            raise ValueError('ttl_seconds must be non-negative')
        with self._lock:
            self._forget_loads(key)
            self._put(key, value, ttl_seconds=ttl_seconds)

    def replace(self, key: KeyT, expected: ValueT, value: ValueT, *, ttl_seconds: float | None = None) -> bool:
        """Replace an observation only while it is still the current cache entry."""
        with self._lock:
            item = self._items.get(key)
            if item is None or item[2] is not expected:
                return False
            self.set(key, value, ttl_seconds=ttl_seconds)
            return True

    def _put(self, key: KeyT, value: ValueT, *, ttl_seconds: float | None = None) -> None:
        now = time.monotonic()
        if not self._retain_expired:
            expired = [key for key, item in self._items.items() if self._expired(item, now)]
            for expired_key in expired:
                del self._items[expired_key]
        ttl = self.ttl_seconds if ttl_seconds is None else min(self.ttl_seconds, ttl_seconds)
        if ttl == 0 and not self._retain_expired:
            self._items.pop(key, None)
            return
        self._items[key] = (now, ttl, value)
        self._items.move_to_end(key)
        if self.max_entries is not None:
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def get_or_load(self, key: KeyT, load: Callable[[], ValueT]) -> ValueT:
        """Coalesce synchronous cold loads without holding the cache-wide lock."""
        cached = self.get(key, _MISSING)
        if cached is not _MISSING:
            return cached
        with self._load_locks[hash(key) % len(self._load_locks)]:
            with self._lock:
                cached = self.get(key, _MISSING)
                if cached is not _MISSING:
                    return cached
                generation, version, seq = self._begin_load(key)
            try:
                value = load()
                self._store_loaded(key, value, generation, version, seq)
                return value
            finally:
                self._end_load(key, version)

    async def get_or_load_async(
        self, key: KeyT, load: Callable[[], Awaitable[ValueT]], *, refresh: bool = False,
        max_age_seconds: float | None = None, ttl_seconds: float | None = None,
        cache_if: Callable[[ValueT], bool] | None = None,
        on_hit: Callable[[ValueT], ValueT] | None = None,
    ) -> ValueT:
        """Share a load in the calling event loop; cancellation affects only its waiter."""
        if ttl_seconds is not None and ttl_seconds < 0:
            raise ValueError('ttl_seconds must be non-negative')
        loop = asyncio.get_running_loop()
        with self._lock:
            if not refresh and ttl_seconds != 0:
                cached = self.get(key, _MISSING, max_age_seconds=max_age_seconds)
                if cached is not _MISSING:
                    return cached if on_hit is None else on_hit(cached)
            pending = self._pending.setdefault(loop, {})
            flight_key = (key, refresh, ttl_seconds)
            task = pending.get((key, True, ttl_seconds)) or pending.get(flight_key)
            if task is None:
                generation, version, seq = self._begin_load(key)

                async def fill():
                    value = await load()
                    if cache_if is None or cache_if(value):
                        self._store_loaded(key, value, generation, version, seq, ttl_seconds=ttl_seconds)
                    return value

                task = loop.create_task(fill())
                pending[flight_key] = task

                def finished(done):
                    self._end_load(key, version)
                    with self._lock:
                        if pending.get(flight_key) is done:
                            pending.pop(flight_key)
                    # Retrieve failures even if every waiter was cancelled.
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(finished)
        return await asyncio.shield(task)

    def invalidate(self, key: KeyT) -> None:
        with self._lock:
            self._items.pop(key, None)
            self._forget_loads(key)

    def _forget_loads(self, key: KeyT) -> None:
        self._key_versions.pop(key, None)
        self._load_seq.pop(key, None)
        for pending in self._pending.values():
            for flight_key in list(pending):
                if flight_key[0] == key:
                    pending.pop(flight_key)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._generation += 1
            self._key_versions.clear()
            self._load_seq.clear()
            self._pending.clear()

    # Mapping-style read access so callers can inspect eviction/expiry without
    # reaching into the private OrderedDict. Iteration skips entries that have
    # already expired, mirroring get().
    def __contains__(self, key: KeyT) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def __len__(self) -> int:
        with self._lock:
            now = time.monotonic()
            return sum(1 for item in self._items.values() if not self._expired(item, now))

    def __iter__(self) -> Iterator[KeyT]:
        with self._lock:
            now = time.monotonic()
            return iter([key for key, item in self._items.items() if not self._expired(item, now)])
