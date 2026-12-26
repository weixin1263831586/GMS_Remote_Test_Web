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
        self._ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._retain_expired = retain_expired
        self._items: OrderedDict[KeyT, tuple[float, float | None, ValueT]] = OrderedDict()
        self._lock = threading.RLock()
        # Per-key refcounted load locks avoid hash-collision head-of-line blocking
        # while keeping bookkeeping strictly bounded to active synchronous loads.
        self._sync_locks: dict[KeyT, tuple[threading.Lock, int]] = {}
        self._pending: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._generation = 0
        self._key_versions: dict[KeyT, _KeyVersion] = {}
        self._load_seq: dict[KeyT, int] = {}
        self._min_expires_at: float | None = None
        self._hits = 0
        self._misses = 0
        self._evictions = 0
        self._coalesced = 0
        self._stale_drops = 0

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    @ttl_seconds.setter
    def ttl_seconds(self, value: float) -> None:
        if value < 0:
            raise ValueError('ttl_seconds must be non-negative')
        with self._lock:
            self._ttl_seconds = value
            # Force re-check on next write when instance TTL is tightened.
            self._min_expires_at = 0.0

    def _acquire_sync_lock(self, key: KeyT) -> threading.Lock:
        with self._lock:
            entry = self._sync_locks.get(key)
            if entry is None:
                key_lock = threading.Lock()
                self._sync_locks[key] = (key_lock, 1)
            else:
                key_lock, count = entry
                self._sync_locks[key] = (key_lock, count + 1)
            return key_lock

    def _release_sync_lock(self, key: KeyT, key_lock: threading.Lock) -> None:
        with self._lock:
            entry = self._sync_locks.get(key)
            if entry is not None and entry[0] is key_lock:
                if entry[1] <= 1:
                    self._sync_locks.pop(key, None)
                else:
                    self._sync_locks[key] = (key_lock, entry[1] - 1)

    def _entry_expires_at(self, item: tuple[float, float | None, ValueT]) -> float:
        created_at, ttl, _ = item
        effective_ttl = self._ttl_seconds if ttl is None else min(self._ttl_seconds, ttl)
        return created_at + effective_ttl

    def _recompute_min_expiry(self) -> None:
        if not self._items:
            self._min_expires_at = None
        else:
            self._min_expires_at = min(self._entry_expires_at(item) for item in self._items.values())

    def stats(self) -> dict[str, int]:
        """Return lightweight observability counters for this cache instance."""
        with self._lock:
            return {
                'entries': len(self._items),
                'hits': self._hits,
                'misses': self._misses,
                'evictions': self._evictions,
                'coalesced': self._coalesced,
                'stale_drops': self._stale_drops,
            }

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
            else:
                self._stale_drops += 1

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
                self._misses += 1
                return default
            now = time.monotonic()
            if self._expired(item, now):
                if not self._retain_expired:
                    self._items.pop(key)
                    self._evictions += 1
                    self._misses += 1
                    return default
                if not allow_expired:
                    self._misses += 1
                    return default
            elif max_age_seconds is not None and now - item[0] >= max_age_seconds:
                self._misses += 1
                return default
            self._items.move_to_end(key)
            self._hits += 1
            return item[2]

    def _expired(self, item: tuple[float, float | None, ValueT], now: float) -> bool:
        return now >= self._entry_expires_at(item)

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
        if (
            not self._retain_expired
            and self._min_expires_at is not None
            and now >= self._min_expires_at
        ):
            expired = [k for k, item in self._items.items() if self._expired(item, now)]
            for expired_key in expired:
                del self._items[expired_key]
            self._evictions += len(expired)
            self._recompute_min_expiry()
        ttl = self._ttl_seconds if ttl_seconds is None else min(self._ttl_seconds, ttl_seconds)
        if ttl == 0 and not self._retain_expired:
            self._items.pop(key, None)
            self._recompute_min_expiry()
            return
        self._items[key] = (now, ttl, value)
        self._items.move_to_end(key)
        expires_at = now + ttl
        if self._min_expires_at is None or expires_at < self._min_expires_at:
            self._min_expires_at = expires_at
        if self.max_entries is not None:
            evicted = False
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)
                self._evictions += 1
                evicted = True
            if evicted:
                self._recompute_min_expiry()

    def get_or_load(self, key: KeyT, load: Callable[[], ValueT]) -> ValueT:
        """Coalesce synchronous cold loads without holding the cache-wide lock."""
        cached = self.get(key, _MISSING)
        if cached is not _MISSING:
            return cached
        key_lock = self._acquire_sync_lock(key)
        try:
            with key_lock:
                with self._lock:
                    cached = self.get(key, _MISSING)
                    if cached is not _MISSING:
                        self._coalesced += 1
                        return cached
                    generation, version, seq = self._begin_load(key)
                try:
                    value = load()
                    self._store_loaded(key, value, generation, version, seq)
                    return value
                finally:
                    self._end_load(key, version)
        finally:
            self._release_sync_lock(key, key_lock)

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
        hit_found = False
        hit_value: ValueT | object = _MISSING
        with self._lock:
            if not refresh and ttl_seconds != 0:
                cached = self.get(key, _MISSING, max_age_seconds=max_age_seconds)
                if cached is not _MISSING:
                    hit_found = True
                    hit_value = cached
            if not hit_found:
                pending = self._pending.setdefault(loop, {})
                no_cache = ttl_seconds == 0
                flight_key = (key, refresh, no_cache)
                task = pending.get((key, True, False)) or pending.get(flight_key)
                if task is not None:
                    self._coalesced += 1
                else:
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
        if hit_found:
            return hit_value if on_hit is None else on_hit(hit_value)  # type: ignore[arg-type,return-value]
        return await asyncio.shield(task)

    def invalidate(self, key: KeyT) -> None:
        with self._lock:
            removed = self._items.pop(key, _MISSING) is not _MISSING
            self._forget_loads(key)
            if removed:
                self._recompute_min_expiry()

    def invalidate_where(self, predicate: Callable[[KeyT], bool]) -> int:
        """Invalidate all cached entries and in-flight loads matching ``predicate``."""
        with self._lock:
            matched_items = [key for key in list(self._items) if predicate(key)]
            for key in matched_items:
                self._items.pop(key, None)
            matched_loads = {key for key in list(self._key_versions) if predicate(key)}
            for pending in self._pending.values():
                for flight_key in list(pending):
                    if predicate(flight_key[0]):
                        matched_loads.add(flight_key[0])
            for key in set(matched_items) | matched_loads:
                self._forget_loads(key)
            if matched_items:
                self._recompute_min_expiry()
            return len(matched_items)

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
            self._min_expires_at = None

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
