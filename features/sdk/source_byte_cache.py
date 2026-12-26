"""Process-wide, TTL-bounded cache for immutable commit-pinned SDK blob bytes.

A signed byte read re-opens the whole Git blob for *every* page (one SSH
transfer plus one full digest per page), so paging a multi-megabyte evidence
file repeats the same transfer and hash dozens of times. This cache stores the
bytes of a blob that was already read for those pages.

Why entries are scoped: ``commit`` + ``path`` identify content exactly (a Git
blob is immutable), but *who may see it* is not global. Every entry therefore
carries

- the serving provider's exact namespace: an unforgeable per-instance token
  plus the public routing metadata (source id, repository root, SSH endpoint,
  repo manifest, discovery mode). A reload, removal/re-registration, credential
  or endpoint change, or a second provider configured identically all produce a
  fresh namespace, so bytes read under the old provider are unreachable. No
  provider reference and no credential is ever stored here;
- the owner and actor pair resolved by the route *after* the permission gate,
  so a hit cannot cross a user or an Agent Service Token boundary.

SDK-internal callers that have no principal (evidence gate, batch analysis)
bypass this cache instead of sharing one anonymous slot.

Capacity: admission is capped per entry (``SOURCE_BYTE_CACHE_MAX_ENTRY_BYTES``)
and the whole cache is capped gross (``SOURCE_BYTE_CACHE_MAX_TOTAL_BYTES``, LRU
eviction within a bounded entry count) so concurrent paging cannot pin
unbounded memory. Content above the admission cap is still delivered through
the existing on-disk spool: this cache is an optimisation and never a limit on
what evidence a caller can read. Only complete, verified blobs are stored —
a failed transfer or a checksum mismatch leaves no partial entry behind.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from foundation.storage.cache import TTLCache


# A page sequence re-uses the blob within seconds; the short TTL keeps memory
# reachable only while a caller is actually paging through one file.
SOURCE_BYTE_CACHE_TTL_SECONDS = 120.0
# Admission cap for one blob (bytes). Larger evidence is not cached at all.
SOURCE_BYTE_CACHE_MAX_ENTRY_BYTES = 4 * 1024 * 1024
# Gross cap for the whole cache, across providers and principals.
SOURCE_BYTE_CACHE_MAX_TOTAL_BYTES = 64 * 1024 * 1024
SOURCE_BYTE_CACHE_MAX_ENTRIES = 128

# (provider namespace, owner id, actor id, commit, path)
CacheKey = tuple[Any, ...]


@dataclass(frozen=True)
class CachedBlob:
    """Raw blob bytes plus the digest of exactly those bytes."""

    data: bytes
    sha256: str


class SourceByteCache:
    """Thread-safe bounded store of immutable blob bytes.

    ``get`` returns the stored object; callers must only read from it (the
    bytes are immutable) and build their own view, so no seek position is
    ever shared between callers.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = SOURCE_BYTE_CACHE_TTL_SECONDS,
        max_entry_bytes: int = SOURCE_BYTE_CACHE_MAX_ENTRY_BYTES,
        max_total_bytes: int = SOURCE_BYTE_CACHE_MAX_TOTAL_BYTES,
        max_entries: int = SOURCE_BYTE_CACHE_MAX_ENTRIES,
    ):
        self.ttl_seconds = ttl_seconds
        self.max_entry_bytes = max_entry_bytes
        self.max_total_bytes = max_total_bytes
        self._entries: TTLCache[CacheKey, CachedBlob] = TTLCache(
            ttl_seconds, max_entries=max_entries
        )
        # Reservation order doubles as the LRU order of the gross byte budget.
        self._sizes: OrderedDict[CacheKey, int] = OrderedDict()
        self._total_bytes: int = 0
        self._lock = threading.Lock()

    def admits(self, size: int) -> bool:
        """Whether a blob of ``size`` bytes may be cached (admission cap)."""
        return 0 < size <= min(self.max_entry_bytes, self.max_total_bytes)

    def get(self, key: CacheKey) -> CachedBlob | None:
        with self._lock:
            blob = self._entries.get(key)
            if blob is None:
                removed = self._sizes.pop(key, None)
                if removed is not None:
                    self._total_bytes -= removed
            elif key in self._sizes:
                self._sizes.move_to_end(key)
            return blob

    def store(self, key: CacheKey, blob: CachedBlob) -> None:
        size = len(blob.data)
        if not self.admits(size):
            return
        with self._lock:
            previous = self._sizes.pop(key, None)
            if previous is not None:
                self._total_bytes -= previous
            self._sizes[key] = size
            self._total_bytes += size
            self._entries.set(key, blob)
            if self._total_bytes > self.max_total_bytes or len(self._sizes) > (self._entries.max_entries or len(self._sizes)):
                self._evict()

    def _evict(self) -> None:
        # Reconcile any TTL-expired or entry-capped items only when budget pressure arises.
        self._prune_sizes()
        while self._total_bytes > self.max_total_bytes and self._sizes:
            oldest, size = self._sizes.popitem(last=False)
            self._entries.invalidate(oldest)
            self._total_bytes -= size

    def _prune_sizes(self) -> None:
        live = set(self._entries)
        for stale in [key for key in self._sizes if key not in live]:
            self._total_bytes -= self._sizes.pop(stale)

    def total_bytes(self) -> int:
        with self._lock:
            self._prune_sizes()
            return self._total_bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._sizes.clear()
            self._total_bytes = 0


source_byte_cache = SourceByteCache()


def byte_cache_key(
    namespace: tuple[Any, ...],
    principal: tuple[str, str] | None,
    commit: str,
    path: str,
) -> CacheKey | None:
    """Scoped key, or ``None`` when the caller has no principal to scope to."""
    if principal is None:
        return None
    owner_id, actor_id = (str(value or "") for value in principal)
    if not owner_id or not actor_id:
        return None
    return (namespace, owner_id, actor_id, commit, path)
