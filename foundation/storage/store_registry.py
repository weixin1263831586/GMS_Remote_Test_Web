"""Unified process-level registry for lazily initialized singleton stores.

Replaces ad-hoc module-level ``_STORE`` + ``_STORE_LOCK`` pairs across feature
modules with a single thread-safe :class:`LazyStore` primitive registered in
:data:`process_store_registry` so tests and lifecycle hooks can reset or inspect
all stores uniformly.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, Generic, TypeVar


T = TypeVar("T")


class LazyStore(Generic[T]):
    """Thread-safe lazy singleton container with deterministic reset support."""

    def __init__(
        self,
        name: str,
        factory: Callable[[], T],
        *,
        on_reset: Callable[[T], None] | None = None,
    ) -> None:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("store name is required")
        self.name = cleaned
        self._factory = factory
        self._on_reset = on_reset
        self._lock = threading.RLock()
        self._instance: T | None = None

    @property
    def is_initialized(self) -> bool:
        with self._lock:
            return self._instance is not None

    def get(self) -> T:
        instance = self._instance
        if instance is not None:
            return instance
        with self._lock:
            if self._instance is None:
                self._instance = self._factory()
            return self._instance

    def set(self, instance: T | None) -> T | None:
        with self._lock:
            previous = self._instance
            self._instance = instance
            return previous

    def reset(self) -> None:
        with self._lock:
            previous = self._instance
            self._instance = None
        if previous is not None and self._on_reset is not None:
            self._on_reset(previous)


class KeyedStoreMap(Generic[T]):
    """Thread-safe keyed store cache registered in :class:`ProcessStoreRegistry`."""

    def __init__(
        self,
        name: str,
        *,
        on_reset: Callable[[T], None] | None = None,
    ) -> None:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("store map name is required")
        self.name = cleaned
        self._on_reset = on_reset
        self._lock = threading.RLock()
        self._items: dict[str, T] = {}
        self._key_locks: dict[str, threading.RLock] = {}

    def get_or_create(self, key: str, factory: Callable[[], T]) -> T:
        with self._lock:
            existing = self._items.get(key)
            if existing is not None:
                return existing
            key_lock = self._key_locks.get(key)
            if key_lock is None:
                key_lock = threading.RLock()
                self._key_locks[key] = key_lock
        with key_lock:
            with self._lock:
                existing = self._items.get(key)
                if existing is not None:
                    return existing
            instance = factory()
            with self._lock:
                existing = self._items.get(key)
                if existing is not None:
                    return existing
                self._items[key] = instance
                return instance

    def get(self, key: str) -> T | None:
        with self._lock:
            return self._items.get(key)

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._items.keys())

    def pop(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._items.pop(key, default)

    def clear(self) -> None:
        self.reset()

    def reset(self) -> None:
        with self._lock:
            previous = list(self._items.values())
            self._items.clear()
            self._key_locks.clear()
        if self._on_reset is not None:
            for item in previous:
                self._on_reset(item)


class _ResetHook:
    """Stateless reset callback registered in :class:`ProcessStoreRegistry`."""

    def __init__(self, name: str, on_reset: Callable[[], None]) -> None:
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ValueError("reset hook name is required")
        self.name = cleaned
        self._on_reset = on_reset

    def reset(self) -> None:
        self._on_reset()


class ProcessStoreRegistry:
    """Process-wide registry of named :class:`LazyStore` and :class:`KeyedStoreMap` instances."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._stores: dict[str, LazyStore | KeyedStoreMap | _ResetHook] = {}

    def register(
        self,
        name: str,
        factory: Callable[[], T],
        *,
        on_reset: Callable[[T], None] | None = None,
    ) -> LazyStore[T]:
        store: LazyStore[T] = LazyStore(name, factory, on_reset=on_reset)
        with self._lock:
            self._stores[store.name] = store
        return store

    def register_keyed(
        self,
        name: str,
        *,
        on_reset: Callable[[T], None] | None = None,
    ) -> KeyedStoreMap[T]:
        store_map: KeyedStoreMap[T] = KeyedStoreMap(name, on_reset=on_reset)
        with self._lock:
            self._stores[store_map.name] = store_map
        return store_map

    def register_reset_hook(
        self,
        name: str,
        on_reset: Callable[[], None],
    ) -> None:
        hook = _ResetHook(name, on_reset)
        with self._lock:
            self._stores[hook.name] = hook

    def get_holder(self, name: str) -> LazyStore | KeyedStoreMap | _ResetHook | None:
        with self._lock:
            return self._stores.get(str(name or "").strip())

    def list_names(self) -> list[str]:
        with self._lock:
            return sorted(self._stores.keys())

    def reset(self, name: str) -> bool:
        holder = self.get_holder(name)
        if holder is None:
            return False
        holder.reset()
        return True

    def reset_all(self) -> int:
        with self._lock:
            holders = list(self._stores.values())
        for holder in holders:
            holder.reset()
        return len(holders)


process_store_registry = ProcessStoreRegistry()

__all__ = [
    "KeyedStoreMap",
    "LazyStore",
    "ProcessStoreRegistry",
    "process_store_registry",
]
