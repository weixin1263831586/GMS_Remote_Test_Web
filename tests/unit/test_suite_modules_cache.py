from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock

from features.cluster.jobs import cluster_test_execution as workflow
from foundation.storage.cache import TTLCache


def test_module_cache_normalizes_paths_isolates_results_and_expires(tmp_path, monkeypatch):
    cache = TTLCache(30, max_entries=32)
    monkeypatch.setattr(workflow, '_suite_modules_cache', cache)
    now = [100.0]
    monkeypatch.setattr('foundation.storage.cache.time.monotonic', lambda: now[0])
    (tmp_path / 'First.config').touch()
    first = workflow._list_suite_modules(str(tmp_path))
    first.clear()
    (tmp_path / 'Second.config').touch()
    assert set(workflow._list_suite_modules(str(tmp_path) + '/.')) == {'First'}
    now[0] += 31
    assert set(workflow._list_suite_modules(str(tmp_path))) == {'First', 'Second'}


def test_concurrent_module_checks_scan_once(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, '_suite_modules_cache', TTLCache(30, max_entries=32))
    (tmp_path / 'First.config').touch()
    scan = Mock(wraps=workflow._scan_suite_modules)
    monkeypatch.setattr(workflow, '_scan_suite_modules', scan)
    barrier = Barrier(8)

    def read(_):
        barrier.wait(timeout=5)
        return workflow._list_suite_modules(str(tmp_path))

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(read, range(8)))
    assert all('First' in result for result in results)
    assert scan.call_count == 1


def test_resolve_test_module_accepts_configv2_mobly_modules(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, '_suite_modules_cache', TTLCache(30, max_entries=32))
    tools = tmp_path / 'android-gts' / 'tools'
    testcases = tmp_path / 'android-gts' / 'testcases'
    tools.mkdir(parents=True)
    testcases.mkdir(parents=True)
    (testcases / 'GtsBetocqAqtTests').write_bytes(b'mobly-pkg')
    (testcases / 'GtsBetocqAqtTests.configv2').write_text('<configuration/>', encoding='utf-8')
    assert workflow._resolve_test_module(str(tools), 'GtsBetocqAqtTests') == ''

