"""Native report headers and digest-pinned suite cache actions."""

import hashlib
import io
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from worker.config import WorkerConfig
from worker.report_summaries import native_report_summaries
from worker.suite_actions import execute_suite_action


def make_result(root, directory, *, start=1794550973770, test_type="GTS", suite_plan="", padding=""):
    run = root / "results" / directory
    run.mkdir(parents=True)
    (run / "test_result.xml").write_text(
        f'<Result suite_name="{test_type}" suite_plan="{suite_plan}" suite_version="14_r4" start="{start}" '
        'start_display="Fri Nov 13 14:22:53 CST 2026" end_display="Fri Nov 13 15:21:01 CST 2026" '
        f'devices="RK3326GMS1">{padding}<Summary pass="1236" failed="28" '
        'modules_done="186" modules_total="188"/></Result>', encoding="utf-8",
    )
    return run


def _suite_cache_config(tmp_path):
    root = tmp_path / "suites"
    root.mkdir()
    return WorkerConfig(
        worker_id="w",
        controller_url="https://controller",
        token="private-token",
        suite_roots=[root],
    )


def test_all_headers_are_compared_before_limit_and_type_filter(tmp_path):
    make_result(tmp_path, "2026.11.13_14.22.45.723_8397")
    make_result(tmp_path, "2026.11.14_10.00.00.000_1234", start=1, test_type="CTS")
    make_result(tmp_path, "2026.11.15_10.00.00.000_1234", start=2)
    result = native_report_summaries(tmp_path, test_type="GTS", limit=1)
    assert result["reports"][0]["result_directory"] == "2026.11.13_14.22.45.723_8397"
    assert result["scanned_results"] == 3 and result["count"] == 2
    assert result["coverage_complete"] and not result["errors"]
    assert result["reports"][0]["pass"] == 1236 and result["reports"][0]["fail"] == 28


def test_gts_plan_metadata_is_used_before_filtering(tmp_path):
    scenarios = [
        ("2026.11.13_14.00.00", "gts", "", "GTS"),
        ("2026.11.13_15.00.00", "gts-interactive", "", "GTS-INTERACTIVE"),
        ("2026.11.13_16.00.00", "", '<Build suite_plan="gts_root"/>', "GTS-ROOT"),
    ]
    for directory, plan, build, _ in scenarios:
        make_result(tmp_path, directory, suite_plan=plan, padding=build)
    for directory, _, _, test_type in scenarios:
        result = native_report_summaries(tmp_path, test_type=test_type)
        assert result["coverage_complete"]
        assert [(item["timestamp"], item["test_type"]) for item in result["reports"]] == [(directory, test_type)]


def test_large_metadata_prefix_is_not_skipped(tmp_path):
    make_result(tmp_path, "2026.11.13_14.22.45.723_8397", padding="<!--" + "x" * (3 * 1024 * 1024) + "-->")
    result = native_report_summaries(tmp_path, test_type="GTS")
    assert result["count"] == 1 and result["coverage_complete"]


def test_invalid_or_unreadable_report_is_a_coverage_gap(tmp_path):
    make_result(tmp_path, "2026.11.13_14.22.45.723_8397")
    broken = make_result(tmp_path, "2026.11.14_10.00.00.000_1234")
    (broken / "test_result.xml").write_text("<Result>", encoding="utf-8")
    result = native_report_summaries(tmp_path, test_type="GTS", limit=1)
    assert result["count"] == 1 and not result["coverage_complete"]
    assert result["errors"][0]["result_directory"] == broken.name


def test_symlink_and_entity_reports_cannot_read_outside_the_suite(tmp_path):
    suite = tmp_path / "suite"
    outside = tmp_path / "outside"
    outside.mkdir()
    result = make_result(suite, "2026.11.13_14.22.45.723_8397")
    (result / "test_result.xml").unlink()
    (outside / "test_result.xml").write_text("secret", encoding="utf-8")
    (result / "test_result.xml").symlink_to(outside / "test_result.xml")
    assert not native_report_summaries(suite)["coverage_complete"]
    (result / "test_result.xml").unlink()
    (result / "test_result.xml").write_text(
        '<!DOCTYPE Result [<!ENTITY leak SYSTEM "file:///etc/passwd">]>'
        '<Result suite_name="GTS" start="1"><Summary pass="0" failed="0"/></Result>',
        encoding="utf-8",
    )
    assert not native_report_summaries(suite)["coverage_complete"]


def test_typed_worker_action_preserves_configured_root_boundary(tmp_path):
    suite = tmp_path / "android-gts"
    tools = suite / "tools"
    tools.mkdir(parents=True)
    make_result(suite, "2026.11.13_14.22.45.723_8397")
    worker = WorkerConfig(worker_id="worker", controller_url="https://controller", token="test-token", suite_roots=[tmp_path])
    payload = {"action": "report_summaries", "suite_path": str(tools), "test_type": "GTS", "limit": 1}
    assert execute_suite_action(worker, payload)["count"] == 1
    with pytest.raises(ValueError, match="outside configured roots"):
        execute_suite_action(worker, {**payload, "suite_path": str(tmp_path.parent / "other")})


def test_empty_results_are_complete_metadata_coverage(tmp_path):
    assert native_report_summaries(tmp_path)["coverage_complete"]
    assert native_report_summaries(tmp_path)["reports"] == []


def test_real_xml_is_discoverable_under_a_nonstandard_directory_name(tmp_path):
    make_result(tmp_path, "GTSRUN~1")
    result = native_report_summaries(tmp_path, test_type="GTS")
    assert result["coverage_complete"] and result["count"] == 1
    assert result["reports"][0]["result_directory"] == "GTSRUN~1"


def test_latest_alias_does_not_duplicate_a_physical_report(tmp_path):
    run = make_result(tmp_path, "2026.11.13_14.22.45.723_8397")
    (tmp_path / "results" / "latest").symlink_to(run, target_is_directory=True)
    result = native_report_summaries(tmp_path, test_type="GTS")
    assert result["count"] == result["scanned_results"] == 1
    assert result["reports"][0]["result_directory"] == run.name


def test_verified_cache_hit_avoids_all_network_calls(tmp_path):
    worker = _suite_cache_config(tmp_path)
    archive = worker.suite_roots[0] / "cts.zip"
    archive.write_bytes(b"known archive")
    payload = {
        "action": "download_url",
        "url": "https://example.com/cts.zip",
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    }
    with patch("worker.suite_actions.open_outbound", side_effect=AssertionError("network should not be used")):
        result = execute_suite_action(worker, payload)
    assert result["cache_hit"] is True


def test_download_digest_mismatch_preserves_previous_cache_and_removes_temp(tmp_path):
    worker = _suite_cache_config(tmp_path)
    archive = worker.suite_roots[0] / "cts.zip"
    archive.write_bytes(b"old archive")

    @contextmanager
    def response(*args, **kwargs):
        stream = io.BytesIO(b"corrupt new archive")
        stream.headers = {}
        yield stream

    with patch("worker.suite_actions.resolve_outbound_target"), patch(
        "worker.suite_actions.open_outbound", response
    ), pytest.raises(ValueError, match="SHA-256 mismatch"):
        execute_suite_action(worker, {"action": "download_url", "url": "https://example.com/cts.zip", "sha256": "0" * 64})
    assert archive.read_bytes() == b"old archive"
    assert not list(worker.suite_roots[0].glob("*.part"))


def test_cache_rejects_symlinks(tmp_path):
    worker = _suite_cache_config(tmp_path)
    outside = tmp_path / "outside.zip"
    outside.write_bytes(b"other data")
    (worker.suite_roots[0] / "cts.zip").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        execute_suite_action(worker, {"action": "download_url", "url": "https://example.com/cts.zip", "sha256": "0" * 64})


def test_verified_sidecar_fast_path_skips_rehash_and_lru_evicts_old_archives(tmp_path, monkeypatch):
    worker = _suite_cache_config(tmp_path)
    archive = worker.suite_roots[0] / "cts.zip"
    archive.write_bytes(b"known archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    payload = {"action": "download_url", "url": "https://example.com/cts.zip", "sha256": digest}
    with patch("worker.suite_actions.open_outbound", side_effect=AssertionError("network should not be used")):
        first = execute_suite_action(worker, payload)
        assert first["cache_hit"] is True
        # Second hit must succeed via sidecar stat fingerprint without re-hashing archive bytes.
        with patch("worker.suite_actions.hashlib.sha256", side_effect=AssertionError("should not re-hash archive")):
            second = execute_suite_action(worker, payload)
        assert second["cache_hit"] is True

    # Test LRU disk quota eviction when downloading a newer archive.
    old_archive = worker.suite_roots[0] / "old.zip"
    old_archive.write_bytes(b"x" * 64)
    monkeypatch.setenv("GMS_WORKER_SUITE_CACHE_MAX_BYTES", "30")
    new_bytes = b"y" * 20

    @contextmanager
    def response(*args, **kwargs):
        stream = io.BytesIO(new_bytes)
        stream.headers = {"Content-Length": str(len(new_bytes))}
        yield stream

    with patch("worker.suite_actions.resolve_outbound_target"), patch("worker.suite_actions.open_outbound", response):
        result = execute_suite_action(worker, {
            "action": "download_url",
            "url": "https://example.com/new.zip",
            "sha256": hashlib.sha256(new_bytes).hexdigest(),
        })
    assert result["cache_hit"] is False
    assert (worker.suite_roots[0] / "new.zip").is_file()
    assert not old_archive.exists()
