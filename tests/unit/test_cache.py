import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from foundation.storage.cache import TTLCache


def test_expired_observations_respect_per_entry_ttl_and_capacity(monkeypatch):
    now = [0.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    cache = TTLCache(30, max_entries=2, retain_expired=True)
    cache.set('default', ['device-a'], ttl_seconds=5)
    cache.set('backoff', [], ttl_seconds=60)
    now[0] = 5
    assert cache.get('default') is None
    assert cache.get('default', allow_expired=True) == ['device-a']
    observation = cache.get('backoff')
    assert observation == []
    assert cache.replace('backoff', observation, ['offline'], ttl_seconds=0)
    assert not cache.replace('backoff', observation, ['old'])
    assert cache.get('backoff') is None
    cache.set('new', [])
    assert cache.get('default', allow_expired=True) is None


def test_per_entry_ttl_cannot_exceed_instance_ttl(monkeypatch):
    now = [0.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    cache = TTLCache(5)
    cache.set('key', 'value', ttl_seconds=60)
    now[0] = 5
    assert cache.get('key') is None


def test_shortened_instance_ttl_expires_existing_entries(monkeypatch):
    now = [0.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    cache = TTLCache(900)
    cache.set('previous', 1)
    now[0] = 2
    cache.ttl_seconds = 1
    cache.set('fresh', 2)
    assert 'previous' not in cache
    assert list(cache) == ['fresh']


@pytest.mark.asyncio
async def test_forced_refresh_bypasses_fresh_value_and_shares_one_load():
    cache = TTLCache(10)
    cache.set('inventory', 'previous')
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def load():
        calls.append(True)
        started.set()
        await release.wait()
        return 'new observation'

    refreshes = asyncio.gather(*(cache.get_or_load_async('inventory', load, refresh=True) for _ in range(100)))
    await started.wait()
    assert cache.get('inventory') == 'previous'
    release.set()
    assert await refreshes == ['new observation'] * 100
    assert cache.get('inventory') == 'new observation'
    assert len(calls) == 1


def test_lru_capacity_and_expired_entries_are_pruned(monkeypatch):
    now = [100.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    cache = TTLCache(10, max_entries=2)
    cache.set('a', 1)
    cache.set('b', 2)
    assert cache.get('a') == 1
    cache.set('c', 3)
    assert cache.get('b') is None
    now[0] += 10
    cache.set('d', 4)
    assert list(cache._items) == ['d']


def test_concurrent_cold_loads_are_coalesced():
    cache = TTLCache(10, max_entries=2)
    barrier = Barrier(8)
    calls = []

    def load():
        calls.append(True)
        return 'value'

    def read(_):
        barrier.wait(timeout=5)
        return cache.get_or_load('key', load)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(read, range(8))) == ['value'] * 8
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_one_hundred_waiters_share_a_cached_null_result():
    cache = TTLCache(10)
    calls = []

    async def load():
        calls.append(True)
        await asyncio.sleep(0)
        return None

    assert await asyncio.gather(*(cache.get_or_load_async('key', load) for _ in range(100))) == [None] * 100
    assert cache.get_or_load('key', lambda: 'fallback') is None
    assert 'key' in cache and calls == [True]


@pytest.mark.asyncio
async def test_explicit_write_survives_an_earlier_async_load():
    cache = TTLCache(10)
    started, release = asyncio.Event(), asyncio.Event()

    async def load():
        started.set()
        await release.wait()
        return 'old'

    pending = asyncio.create_task(cache.get_or_load_async('key', load))
    await started.wait()
    cache.set('key', 'new')
    release.set()
    assert await pending == 'old'
    assert cache.get('key') == 'new'


def test_clear_prevents_slow_sync_load_from_repopulating_cache():
    cache = TTLCache(10)
    started, release = Event(), Event()

    def load():
        started.set()
        assert release.wait(timeout=5)
        return 'old'

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cache.get_or_load, 'key', load)
        try:
            assert started.wait(timeout=5)
            cache.clear()
        finally:
            release.set()
        assert future.result(timeout=5) == 'old'
    assert cache.get('key') is None


def test_async_loads_coalesce_and_waiter_cancellation_does_not_cancel_load():
    async def scenario():
        cache = TTLCache(10)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def load():
            calls.append(True)
            started.set()
            await release.wait()
            return 'value'

        first = asyncio.create_task(cache.get_or_load_async('key', load))
        await started.wait()
        second = asyncio.create_task(cache.get_or_load_async('key', load))
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == 'value'
        assert await cache.get_or_load_async('key', load) == 'value'
        assert len(calls) == 1

    asyncio.run(scenario())


def test_failed_async_load_is_retried_and_clear_fences_inflight_result():
    async def scenario():
        cache = TTLCache(10)

        async def fail():
            raise ValueError('dependency failed')

        with pytest.raises(ValueError):
            await cache.get_or_load_async('key', fail)
        started, release = asyncio.Event(), asyncio.Event()

        async def old():
            started.set()
            await release.wait()
            return 'old'

        async def new():
            return 'new'

        previous = asyncio.create_task(cache.get_or_load_async('key', old))
        await started.wait()
        cache.clear()
        assert await cache.get_or_load_async('key', new) == 'new'
        release.set()
        assert await previous == 'old'
        assert cache.get('key') == 'new'

    asyncio.run(scenario())


def test_disabled_cache_does_not_retain_values():
    cache = TTLCache(0)
    cache.set('key', 'value')
    assert not cache._items


def test_reader_ttl_hides_entry_without_dropping_it_for_longer_ttl_readers(monkeypatch):
    now = [0.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    cache = TTLCache(600)
    cache.set('stats', {'count': 1}, ttl_seconds=600)
    now[0] = 20
    assert cache.get('stats', max_age_seconds=600) == {'count': 1}
    # A configuration shortened to 10 seconds no longer sees the 20 second old entry.
    assert cache.get('stats', max_age_seconds=10) is None
    # The stricter reader did not evict it, and it still expires by its own TTL.
    assert cache.get('stats', max_age_seconds=600) == {'count': 1}
    now[0] = 600
    assert cache.get('stats', max_age_seconds=600) is None
    assert 'stats' not in cache
    with pytest.raises(ValueError):
        cache.get('stats', max_age_seconds=-1)


def test_invalidating_another_key_keeps_sync_load_cacheable():
    cache = TTLCache(10)
    started, release = Event(), Event()

    def load():
        started.set()
        assert release.wait(timeout=5)
        return 'B-value'

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cache.get_or_load, 'B', load)
        try:
            assert started.wait(timeout=5)
            cache.invalidate('A')
        finally:
            release.set()
        assert future.result(timeout=5) == 'B-value'
    assert cache.get('B') == 'B-value'
    assert not cache._key_versions


def test_async_invalidation_affects_only_its_key():
    async def scenario():
        cache = TTLCache(10)
        started, release = asyncio.Event(), asyncio.Event()

        async def load():
            started.set()
            await release.wait()
            return 'value'

        task = asyncio.create_task(cache.get_or_load_async('B', load))
        await started.wait()
        cache.invalidate('A')
        release.set()
        assert await task == 'value'
        assert cache.get('B') == 'value'
        started.clear()
        release.clear()
        task = asyncio.create_task(cache.get_or_load_async('C', load))
        await started.wait()
        cache.invalidate('C')
        release.set()
        assert await task == 'value'
        assert cache.get('C') is None
        assert not cache._key_versions

    asyncio.run(scenario())


def test_mixed_sync_async_interleave_keeps_newest_started_load():
    """同步/异步对同一键交错完成时，后启动的加载持有缓存槽位（外部评审 P2）。"""
    cache = TTLCache(10)

    async def scenario():
        loop = asyncio.get_running_loop()
        async_started, async_release = asyncio.Event(), asyncio.Event()
        sync_started, sync_release = Event(), Event()

        async def async_load():
            async_started.set()
            await async_release.wait()
            return 'old'

        async_task = asyncio.create_task(cache.get_or_load_async('key', async_load))
        await async_started.wait()

        def sync_load():
            sync_started.set()
            assert sync_release.wait(5)
            return 'new'

        with ThreadPoolExecutor(max_workers=1) as pool:
            sync_future = pool.submit(cache.get_or_load, 'key', sync_load)
            await loop.run_in_executor(None, sync_started.wait, 5)
            # 同步加载（后启动）先完成并写入；异步（先启动）最后完成。
            sync_release.set()
            assert sync_future.result(5) == 'new'
            async_release.set()
            assert await async_task == 'old'
        assert cache.get('key') == 'new'
        assert not cache._key_versions
        assert not cache._load_seq

    asyncio.run(scenario())


def test_reverse_mixed_interleave_also_keeps_newest_started_load():
    """先同步后异步交错完成，同样是后启动的异步加载持有缓存槽位。"""
    cache = TTLCache(10)
    sync_started, sync_release = Event(), Event()

    def sync_load():
        sync_started.set()
        assert sync_release.wait(5)
        return 'old'

    async def scenario():
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as pool:
            sync_future = pool.submit(cache.get_or_load, 'key', sync_load)
            await loop.run_in_executor(None, sync_started.wait, 5)
            async_started, async_release = asyncio.Event(), asyncio.Event()

            async def async_load():
                async_started.set()
                await async_release.wait()
                return 'new'

            async_task = asyncio.create_task(cache.get_or_load_async('key', async_load))
            await async_started.wait()
            # 先启动的同步加载最后完成，只回调用方、不回写缓存。
            sync_release.set()
            assert sync_future.result(5) == 'old'
            async_release.set()
            assert await async_task == 'new'
        assert cache.get('key') == 'new'

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_clearing_during_dynamic_load_detaches_shared_waiters_and_prevents_refill():
    cache = TTLCache(100)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def old_load():
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return 'old config'

    waiters = [asyncio.create_task(cache.get_or_load_async('stats', old_load, ttl_seconds=10)) for _ in range(2)]
    await started.wait()
    cache.clear()

    async def new_load():
        return 'new config'

    assert await cache.get_or_load_async('stats', new_load, ttl_seconds=10, refresh=True) == 'new config'
    finish.set()
    assert await asyncio.gather(*waiters) == ['old config', 'old config']
    assert cache.get('stats') == 'new config'
    assert calls == 1


@pytest.mark.asyncio
async def test_invalidate_where_is_tenant_scoped_and_drops_inflight_stale_loads():
    cache = TTLCache(60, max_entries=16)
    cache.set(('alice', 'dept'), 'a1')
    cache.set(('bob', 'dept'), 'b1')
    started, finish = asyncio.Event(), asyncio.Event()

    async def slow_alice():
        started.set()
        await finish.wait()
        return 'stale-a2'

    inflight = asyncio.create_task(cache.get_or_load_async(('alice', 'proj'), slow_alice))
    await started.wait()
    removed = cache.invalidate_where(lambda key: key[0] == 'alice')
    assert removed == 1
    assert cache.get(('alice', 'dept')) is None
    assert cache.get(('bob', 'dept')) == 'b1'
    finish.set()
    assert await inflight == 'stale-a2'
    assert cache.get(('alice', 'proj')) is None
    assert cache.stats()['stale_drops'] >= 1


@pytest.mark.asyncio
async def test_singleflight_coalesces_different_positive_ttls_and_tracks_stats():
    cache = TTLCache(600, max_entries=16)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        started.set()
        await finish.wait()
        return {'v': 1}

    t1 = asyncio.create_task(cache.get_or_load_async('shared', load, ttl_seconds=60))
    await started.wait()
    t2 = asyncio.create_task(cache.get_or_load_async('shared', load, ttl_seconds=120))
    await asyncio.sleep(0)
    finish.set()
    assert await asyncio.gather(t1, t2) == [{'v': 1}, {'v': 1}]
    assert calls == 1
    stats = cache.stats()
    assert stats['coalesced'] == 1
    assert stats['entries'] == 1


@pytest.mark.asyncio
async def test_on_hit_runs_outside_cache_lock():
    cache = TTLCache(60, max_entries=8)
    cache.set('k', {'n': 1})
    lock_held_in_callback = None

    def probe_lock():
        acquired = cache._lock.acquire(blocking=False)
        if acquired:
            cache._lock.release()
        return acquired

    def on_hit_check(val):
        nonlocal lock_held_in_callback
        with ThreadPoolExecutor(max_workers=1) as pool:
            lock_held_in_callback = not pool.submit(probe_lock).result(timeout=2)
        return {**val, 'hit': True}

    result = await cache.get_or_load_async('k', lambda: asyncio.sleep(0), on_hit=on_hit_check)
    assert result == {'n': 1, 'hit': True}
    assert lock_held_in_callback is False
