"""Build provenance: compile events, sealed digests and device binding.

The production path is a real local build job: the backend launches a shell
command, the job reaches a terminal state, ``poll_job`` seals its evidence, and
the evidence endpoints serve what was sealed. These tests assert the failure
modes too — a build with no manifest pin, an unsealed artifact or a disagreeing
device must not be reported as bound.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from pathlib import Path

import pytest

from features.build.executor import BuildExecutionError
from features.build.provenance import (
    BuildEvidenceError,
    compile_events,
    device_version_from_snapshot,
    parse_build_prop_version,
    sealed_digest,
)
from features.build.repository import BuildStore
from features.build.service import BuildNotFoundError, BuildService
from foundation.diagnosis_version import SourceVersionMatch, resolve_trusted_build


BUILD_PROP = "\n".join([
    "ro.build.id=RKQ1.240101.001",
    "ro.build.version.sdk=35",
    "ro.build.version.release=16",
    "ro.build.fingerprint=rockchip/rk3566/rk3566:16/RKQ1.240101.001/eng:userdebug/test-keys",
    "ro.vendor.build.fingerprint=vendor/rk3566/rk3566:16/eng:userdebug/test-keys",
    "",
])


def _write_build_prop() -> str:
    """Shell fragment that writes BUILD_PROP byte-exactly (base64, no quoting).

    ``printf %s "<text>"`` would keep ``\\n`` sequences literal, so the
    artifact must carry real newlines or nothing can parse it.
    """
    encoded = base64.b64encode(BUILD_PROP.encode()).decode()
    return f"printf %s {encoded} | base64 -d > out/build.prop"


def _config(tmp_path: Path, command: str) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    config_path = tmp_path / "build_servers.json"
    config_path.write_text(
        json.dumps({
            "servers": [{"id": "local", "backend": "local", "workspace_root": str(tmp_path)}],
            "templates": [{
                "id": "demo",
                "server_id": "local",
                "workspace": str(workspace),
                "command": command,
                "timeout_sec": 30,
                "artifact_patterns": ["out/*.img", "out/build.prop"],
                "parameters_schema": {},
                "enabled": True,
            }],
        }),
        encoding="utf-8",
    )
    return config_path


def _run(service: BuildService, **extra) -> dict:
    job = service.create_job({
        "server_id": "local", "template_id": "demo",
        "owner": "tester", "actor_id": "tester", **extra,
    })
    for _ in range(40):
        job = service.poll_job(job["id"])
        if job["status"] != "running":
            break
        time.sleep(0.1)
    service.reconcile_log_archives()
    return service.get_job(job["id"])


def _service(tmp_path: Path, command: str) -> BuildService:
    return BuildService(
        store=BuildStore(tmp_path / "build.sqlite3"),
        config_path=_config(tmp_path, command),
    )


def test_completed_job_seals_artifact_digests_and_log_digest(tmp_path: Path):
    service = _service(
        tmp_path,
        f"mkdir -p out && echo firmware > out/update.img && {_write_build_prop()} && echo done",
    )

    job = _run(service)

    assert job["status"] == "completed"
    by_path = {item["path"].rsplit("/", 1)[-1]: item for item in job["artifacts"]}
    expected = hashlib.sha256((tmp_path / "workspace" / "out" / "update.img").read_bytes()).hexdigest()
    assert by_path["update.img"]["sha256"] == expected
    seal = job["log_seal"]
    assert seal["sha256"]
    assert seal["size"] > 0
    assert seal["attempt_generation"] == job["attempt_generation"]


def test_evidence_endpoint_reports_events_and_missing_pin(tmp_path: Path):
    service = _service(tmp_path, "mkdir -p out && echo img > out/update.img")
    job = _run(service)

    evidence = service.build_evidence(job["id"])

    assert [event["event"] for event in evidence["events"]][:3] == [
        "queued", "started", "finished",
    ]
    finished = [event for event in evidence["events"] if event["event"] == "finished"]
    assert finished[0]["status"] == "completed"
    assert evidence["events"][-1]["event"] == "log_sealed"
    assert evidence["log_seal"]["sha256"]
    assert evidence["artifacts"][0]["sha256"]
    # No SDK source was named, so no workspace pin exists and the binding is
    # explicitly not ready instead of being invented.
    assert evidence["manifest"] == {}
    assert evidence["device_binding"]["binding_ready"] is False
    assert "pinned SDK workspace manifest" in evidence["device_binding"]["missing"]


def test_unknown_sdk_source_fails_job_creation(tmp_path: Path):
    service = _service(tmp_path, "true")

    with pytest.raises((BuildExecutionError, ValueError)) as ctx:
        service.create_job({
            "server_id": "local", "template_id": "demo",
            "owner": "tester", "actor_id": "tester",
            "sdk_source_id": "not-registered",
        })
    assert "SDK" in str(ctx.value) or "sdk" in str(ctx.value).lower()
    assert service.list_jobs(limit=10) == []


def test_device_binding_matches_the_build_fingerprint(tmp_path: Path):
    command = f"mkdir -p out && echo firmware > out/update.img && {_write_build_prop()}"
    service = _service(tmp_path, command)
    job = _run(service)
    assert job["status"] == "completed"

    result = service.bind_device_version(
        job["id"], {"build_fingerprint": parse_build_prop_version(BUILD_PROP)["build_fingerprint"]},
    )

    assert result["matched"] is True
    assert result["build_fingerprint"].endswith("test-keys")
    # Without a pinned manifest the triad cannot confirm the build: the
    # fingerprint agreement alone never upgrades the verdict.
    assert result["verdict"] == SourceVersionMatch.UNKNOWN.value


def test_device_version_comparison_rejects_same_size_artifact_replacement(tmp_path: Path):
    service = _service(tmp_path, f"mkdir -p out && {_write_build_prop()}")
    job = _run(service)
    version_path = Path(job["artifacts"][0]["path"])
    original = version_path.read_bytes()
    replacement = original.replace(b"test-keys", b"prod-keys")
    assert replacement != original and len(replacement) == len(original)
    version_path.write_bytes(replacement)
    with pytest.raises(BuildEvidenceError, match="封存摘要") as ctx:
        service.bind_device_version(job["id"], {
            "build_fingerprint": parse_build_prop_version(replacement.decode())["build_fingerprint"],
        })
    assert ctx.value.conflict


def test_device_binding_rejects_a_foreign_device(tmp_path: Path):
    command = f"mkdir -p out && echo firmware > out/update.img && {_write_build_prop()}"
    service = _service(tmp_path, command)
    job = _run(service)

    with pytest.raises(BuildEvidenceError) as ctx:
        service.bind_device_version(
            job["id"], {"build_fingerprint": "other/rk3588/rk3588:16/eng:userdebug/other"},
        )
    assert ctx.value.conflict is True


def test_device_binding_requires_a_fingerprint_artifact(tmp_path: Path):
    service = _service(tmp_path, "mkdir -p out && echo img > out/update.img")
    job = _run(service)

    with pytest.raises(BuildEvidenceError) as ctx:
        service.bind_device_version(job["id"], {"build_fingerprint": "any"})
    assert "build.prop" in str(ctx.value)
    assert ctx.value.missing == ("build fingerprint artifact",)


def test_device_binding_requires_a_completed_job(tmp_path: Path):
    service = _service(tmp_path, "true")
    job = service.create_job(
        {"server_id": "local", "template_id": "demo", "owner": "tester", "actor_id": "tester"},
        start=False,
    )

    with pytest.raises(BuildEvidenceError):
        service.bind_device_version(job["id"], {"build_fingerprint": "any"})
    with pytest.raises(BuildNotFoundError):
        service.build_evidence("build_missing")


def test_seal_job_evidence_is_idempotent_after_poll(tmp_path: Path):
    service = _service(tmp_path, "mkdir -p out && echo img > out/update.img")
    job = _run(service)
    first = service.build_evidence(job["id"])

    second = service.seal_job_evidence(job["id"])

    assert second["log_seal"]["sha256"] == first["log_seal"]["sha256"]
    assert second["artifacts"][0]["sha256"] == first["artifacts"][0]["sha256"]


def test_reseal_never_replaces_a_recorded_log_digest(tmp_path: Path):
    service = _service(tmp_path, "mkdir -p out && echo img > out/update.img")
    job = _run(service)
    first = service.build_evidence(job["id"])["log_seal"]
    assert first["sha256"]
    with Path(job["remote_log_path"]).open("ab") as stream:
        stream.write(b"late modification")
    second = service.seal_job_evidence(job["id"])["log_seal"]
    assert second == first


def test_sealing_a_running_job_is_refused(tmp_path: Path):
    service = _service(tmp_path, "sleep 5")
    job = service.create_job({
        "server_id": "local", "template_id": "demo",
        "owner": "tester", "actor_id": "tester",
    })

    with pytest.raises(BuildExecutionError):
        service.seal_job_evidence(job["id"])
    service.cancel_job(job["id"])


def test_parse_build_prop_keeps_only_version_fields():
    parsed = parse_build_prop_version(
        "# comment\nro.build.fingerprint=fp\nro.serialno=XYZ123\nro.build.id=B1\n"
    )
    assert parsed == {"build_fingerprint": "fp", "build_id": "B1"}
    conflicting = parse_build_prop_version("ro.build.id=B1\nro.build.id=B2\n")
    assert conflicting == {}



def test_build_prop_and_device_getprop_share_version_fields():
    from foundation.diagnosis_version import DEVICE_VERSION_KEYS, device_version_from_getprop

    properties = {key: f"value-{index}" for index, key in enumerate(DEVICE_VERSION_KEYS)}
    build_prop = "\n".join(f"{key}={value}" for key, value in properties.items())
    getprop = "\n".join(f"[{key}]: [{value}]" for key, value in properties.items())
    expected = {DEVICE_VERSION_KEYS[key]: value for key, value in properties.items()}
    assert parse_build_prop_version(build_prop) == expected
    assert device_version_from_getprop(getprop) == expected


def test_device_snapshot_drops_private_fields():
    cleaned = device_version_from_snapshot({
        "build_fingerprint": "fp", "ro.serialno": "XYZ123", "android_release": "16",
    })
    assert cleaned == {"build_fingerprint": "fp", "android_release": "16"}
    with pytest.raises(BuildEvidenceError):
        device_version_from_snapshot({"ro.serialno": "XYZ123"})
    with pytest.raises(BuildEvidenceError):
        device_version_from_snapshot("not-a-mapping")


def test_compile_events_follow_the_attempt_generation():
    job = {
        "status": "failed", "attempt_generation": 3, "created_at": "2026-01-01T00:00:00Z",
        "started_at": "2026-01-01T00:00:01Z", "finished_at": "2026-01-01T00:00:09Z",
        "error": "build exited with code 2",
    }
    events = compile_events(job, log_seal={"sha256": "a" * 64, "size": 10,
                                           "sealed_at": "2026-01-01T00:00:10Z"})
    assert [event["event"] for event in events] == [
        "queued", "started", "finished", "log_sealed",
    ]
    assert {event["attempt_generation"] for event in events} == {3}
    assert events[2]["error"].startswith("build exited")


def test_verdict_never_confirms_on_a_fingerprint_alone():
    triad = {
        "manifest": {"build_fingerprint": "fp", "artifact_sha256": "b" * 64},
        "artifact": {"sha256": "b" * 64, "build_fingerprint": "fp"},
        "source": {},
    }
    assert resolve_trusted_build(triad["manifest"], triad["artifact"], triad["source"]) is SourceVersionMatch.UNKNOWN
    assert sealed_digest({"sha256": "B" * 64}) == "b" * 64
    assert sealed_digest({"sha256": "nope"}) == ""
