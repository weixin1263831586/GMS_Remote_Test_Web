import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from features.build.executor import BuildExecutionError, build_command_from_template
from features.build.gerrit_workspace import (
    _INPLACE_CLEANUP,
    _PRECHECK_PATCHES,
    _PREPARE_INPLACE,
    _PREPARE_SNAPSHOT,
    compatibility_receipt,
    gerrit_fetch_base,
    inplace_patch_cleanup_script,
    inplace_patch_receipt_path,
    inplace_patch_rollback_path,
    patch_identities,
    patch_project_requests,
    patch_series_receipt,
    patch_source_receipt,
    prepare_inplace_patch_build,
    prepare_patch_build,
)
from features.sdk.source_project_identity import PROJECT_PROBE, project_probe_environment
from foundation.proc.processes import run_local_command, run_local_shell_command


def _git(workspace, *args):
    result = run_local_command(
        ["git", "-C", str(workspace), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        timeout=10,
    )
    assert result.code == 0, result.stderr
    return result.stdout.strip()


def _probe(source, requests):
    return run_local_command(
        ["python3", "-c", PROJECT_PROBE, str(source), json.dumps(requests)], timeout=30,
    )


def _snapshot_env(source, project):
    remote = "ssh://builder@gerrit.example/" + project
    _git(source, "remote", "add", "origin", remote)
    requests = {project: remote}
    result = _probe(source, requests)
    assert result.code == 0, result.stderr
    return ["env", *project_probe_environment(requests, json.loads(result.stdout))]


def test_single_repo_identity_detects_remote_head_and_dirty_changes(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "commit", "--allow-empty", "-m", "base")
    requests = {"android/project": "ssh://builder@gerrit.example/android/project"}
    _git(tmp_path, "remote", "add", "origin", "other@gerrit.example:android/project.git")
    first = _probe(tmp_path, requests)
    assert first.code == 0, first.stderr
    evidence = json.loads(first.stdout)
    assert evidence["projects"][0]["repo_path"] == "."
    assert evidence["projects"][0]["remote_verified"] is True
    _git(tmp_path, "commit", "--allow-empty", "-m", "next")
    second = _probe(tmp_path, requests)
    assert second.code == 0, second.stderr
    assert json.loads(second.stdout) != evidence
    _git(tmp_path, "remote", "set-url", "origin", "ssh://other.example/android/project")
    assert "Remote identity mismatch" in _probe(tmp_path, requests).stderr
    _git(tmp_path, "remote", "set-url", "origin", requests["android/project"])
    (tmp_path / "dirty.txt").write_text("not committed")
    dirty_probe = _probe(tmp_path, requests)
    assert dirty_probe.code == 0, dirty_probe.stderr
    assert json.loads(dirty_probe.stdout)["projects"][0]["remote_verified"] is True


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync like the SSH build host")
@pytest.mark.parametrize("conflict", [False, True])
def test_patch_snapshot_preserves_base_and_refuses_conflicts(tmp_path, conflict):
    source = tmp_path / "base"
    source.mkdir()
    _git(source, "init", "-b", "main")
    code = source / "test.txt"
    code.write_text("base\n")
    _git(source, "add", "test.txt")
    _git(source, "commit", "-m", "base")
    _git(source, "switch", "-c", "change")
    code.write_text("patch\n")
    _git(source, "commit", "-am", "change")
    revision = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/23/123/1", revision)
    _git(source, "switch", "main")
    if conflict:
        code.write_text("conflict\n")
        _git(source, "commit", "-am", "conflict")
    base = _git(source, "rev-parse", "HEAD")
    job = tmp_path / "job"
    job.mkdir()
    marker = job / ".gms_ats_source"
    # Use a local Git transport in the test. Production only uses SSH or HTTPS.
    script = _PREPARE_SNAPSHOT.replace("protocol.file.allow=never", "protocol.file.allow=always")
    result = run_local_command([
        *_snapshot_env(source, "android"), "bash", "-c", script, "prepare", str(source), str(job), "android",
        "main", str(source), "refs/changes/23/123/1", revision, base, "single_repo",
    ], timeout=30)
    assert _git(source, "rev-parse", "HEAD") == base
    assert code.read_text() == ("conflict\n" if conflict else "base\n")
    if conflict:
        assert result.code != 0
        assert "conflicts with the SDK checkout" in result.stderr
        assert not marker.exists()
    else:
        assert result.code == 0, result.stderr
        assert (job / "sdk" / "test.txt").read_text() == "patch\n"
        receipt = patch_source_receipt(marker.read_text(), {"commit": revision})
        assert receipt["head_commit"] == _git(job / "sdk", "rev-parse", "HEAD")
        assert receipt["tree"] == _git(job / "sdk", "rev-parse", "HEAD^{tree}")


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync like the SSH build host")
def test_snapshot_rejects_moved_project_before_copy(tmp_path):
    source = tmp_path / "sdk"
    source.mkdir()
    _git(source, "init", "-b", "main")
    _git(source, "commit", "--allow-empty", "-m", "base")
    base = _git(source, "rev-parse", "HEAD")
    env = _snapshot_env(source, "android")
    _git(source, "commit", "--allow-empty", "-m", "changed after pin")
    job = tmp_path / "job"
    job.mkdir()
    result = run_local_command([
        *env, "bash", "-c", _PREPARE_SNAPSHOT, "prepare", str(source), str(job),
        "android", "main", "ssh://gerrit.example/android", "refs/changes/23/123/1",
        "a" * 40, base, "single_repo",
    ], timeout=30)
    assert result.code != 0
    assert "identity changed" in result.stderr
    assert not (job / "sdk").exists()


def test_patch_build_uses_private_path_and_relative_artifacts():
    server = {"workspace_root": "/sdk", "gerrit_fetch_base": "ssh://builder@gerrit.example"}
    template = {
        "workspace": "{workspace}", "command": "printf '%s' {workspace}",
        "parameters_schema": {"workspace": {"type": "path", "choices": ["/sdk/base"]}},
        "artifact_patterns": ["rockdev/update.img"],
    }
    parameters = {"workspace": "/sdk/base"}
    base = build_command_from_template(template, server, parameters)
    launch = prepare_patch_build(server, template, parameters, base, "/sdk/jobs/job-1", {
        "manifest_commit": "a" * 40, "workspace_mode": "single_repo",
        "project_identity": {"schema_version": 1, "workspace_mode": "single_repo",
                             "projects": [{"project": "vendor/android", "repo_path": ".",
                                           "base_commit": "a" * 40, "remote_sha256": "c" * 64,
                                           "remote_verified": True}]},
        "gerrit_patch": {
            "change_id": "123", "patchset": "1", "project": "vendor/android", "branch": "main",
            "commit": "b" * 40,
        },
    })
    assert launch.command == "printf '%s' /sdk/jobs/job-1/sdk"
    assert launch.artifact_patterns == ["sdk/rockdev/update.img"]
    assert run_local_shell_command("bash -n <<'SCRIPT'\n" + launch.init_commands[0] + "\nSCRIPT", timeout=10).code == 0
    with pytest.raises(BuildExecutionError, match="可信 Gerrit"):
        gerrit_fetch_base({"gerrit_fetch_base": "file:///tmp/repo"})


def test_patch_series_identity_and_receipt_are_ordered():
    def patch(change, commit):
        return {"change_id": change, "patchset": "1", "project": "android",
                "branch": "main", "commit": commit * 40}
    first, second = patch("123", "a"), patch("124", "b")
    assert patch_identities(first) == [first]
    assert patch_identities([first, second]) == [first, second]
    with pytest.raises(BuildExecutionError, match="Duplicate"):
        patch_identities([first, first])
    with pytest.raises(BuildExecutionError, match="multiple branches"):
        patch_identities([first, {**second, "branch": "other"}])
    row1 = " ".join(x * 40 for x in "acde")
    row2 = " ".join(x * 40 for x in "bdf0")
    assert len(patch_series_receipt(row1 + "\n" + row2, [first, second])) == 2
    assert patch_series_receipt(row2 + "\n" + row1, [first, second]) is None
    assert patch_series_receipt(row1, [first, second]) is None
    assert patch_series_receipt(row1 + "\n" + row2.replace("d" * 40, "c" * 40), [first, second]) is None


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync like the SSH build host")
@pytest.mark.parametrize("scenario", ["ordered", "reverse", "bad_sha"])
def test_dependent_patch_series_uses_one_private_snapshot(tmp_path, scenario):
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    code = source / "test.txt"
    code.write_text("base\n")
    _git(source, "add", "test.txt")
    _git(source, "commit", "-m", "base")
    base = _git(source, "rev-parse", "HEAD")
    _git(source, "switch", "-c", "changes")
    identities = []
    for change, content in [("123", "first"), ("124", "second")]:
        code.write_text(content + "\n")
        _git(source, "commit", "-am", content)
        revision = _git(source, "rev-parse", "HEAD")
        ref = f"refs/changes/{int(change) % 100:02d}/{change}/1"
        _git(source, "update-ref", ref, revision)
        identities.append((ref, revision, {"change_id": change, "patchset": "1",
                         "project": "android", "branch": "main", "commit": revision}))
    _git(source, "switch", "main")
    if scenario == "reverse":
        identities.reverse()
    if scenario == "bad_sha":
        ref, _, identity = identities[1]
        identities[1] = (ref, "0" * 40, {**identity, "commit": "0" * 40})
    job = tmp_path / "job"
    job.mkdir()
    args = []
    for ref, rev, _ in identities:
        args.extend(["android", "main", str(source), ref, rev])
    script = _PREPARE_SNAPSHOT.replace("protocol.file.allow=never", "protocol.file.allow=always")
    result = run_local_command([*_snapshot_env(source, "android"), "bash", "-c", script, "prepare", str(source), str(job),
                                *args[:5], base, "single_repo", *args[5:]], timeout=30)
    marker = job / ".gms_ats_source"
    assert _git(source, "rev-parse", "HEAD") == base
    assert code.read_text() == "base\n"
    assert not (job / ".gms_ats_source.part").exists()
    if scenario != "ordered":
        assert result.code != 0
        assert not marker.exists()
    else:
        assert result.code == 0, result.stderr
        assert (job / "sdk" / "test.txt").read_text() == "second\n"
        receipt = patch_series_receipt(marker.read_text(), [item[2] for item in identities])
        assert receipt and receipt[-1]["head_commit"] == _git(job / "sdk", "rev-parse", "HEAD")


@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync like the SSH build host")
@pytest.mark.parametrize("mapping", ["unique", "missing", "ambiguous", "status_error"])
def test_repo_patch_uses_checkout_path_not_gerrit_basename(tmp_path, mapping, monkeypatch):
    sdk = tmp_path / "sdk"
    project = "android/rk/device/rockchip/rksdk"
    checkout = "device/rockchip/common"
    source = sdk / checkout
    manifests = sdk / ".repo/manifests"
    for directory in (source, manifests):
        directory.mkdir(parents=True)
        _git(directory, "init", "-b", "main")
        _git(directory, "commit", "--allow-empty", "-m", "base")
    base = _git(source, "rev-parse", "HEAD")
    (source / "change.txt").write_text("patched\n")
    _git(source, "add", "change.txt")
    _git(source, "commit", "-m", "change")
    revision = _git(source, "rev-parse", "HEAD")
    ref = "refs/changes/83/333983/1"
    _git(source, "update-ref", ref, revision)
    _git(source, "switch", "--detach", base)
    job = tmp_path / "job"
    job.mkdir()
    listing = ["device/rockchip/rksdk : unrelated/project"]
    if mapping != "missing":
        listing.append(f"{checkout} : {project}")
    if mapping == "ambiguous":
        listing.append(f"vendor/duplicate : {project}")
    # Put a Repo fixture on PATH so the shared Python probe and snapshot
    # both use the same metadata. Git worktrees and cherry-pick are real.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    repo_cli = bin_dir / "repo"
    repo_cli.write_text("#!/bin/bash\n" + r"""
case "$1" in
    list) printf '%s\n' """ + shlex.quote("\n".join(listing)) + r""" ;;
    manifest) echo '<manifest/>' ;;
    forall)
        if [[ "$3" != "-c" ]]; then
            printf '%s\t%s\t%s\n' """ + shlex.quote(project) + " " + shlex.quote(checkout) + r""" origin
        elif [[ "${GMS_TEST_STATUS_ERROR:-}" ]]; then
            bash -c "$4"
        fi ;;
    *) exit 1 ;;
esac
""")
    repo_cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    remote = "ssh://builder@gerrit.example/" + project
    _git(source, "remote", "add", "origin", remote)
    requests = {project: remote}
    evidence = _probe(sdk, requests)
    if mapping in ("missing", "ambiguous"):
        assert evidence.code != 0
        assert "must map to exactly one SDK project" in evidence.stderr
        assert not (job / "sdk").exists()
        return
    assert evidence.code == 0, evidence.stderr
    identity = json.loads(evidence.stdout)
    assert identity["projects"][0]["repo_path"] == checkout
    if mapping == "status_error":
        # Execute the forall check outside a Git worktree to force status to fail.
        monkeypatch.setenv("GMS_TEST_STATUS_ERROR", "1")
    script = _PREPARE_SNAPSHOT.replace("protocol.file.allow=never", "protocol.file.allow=always")
    result = run_local_command([
        "env", *project_probe_environment(requests, identity),
        "bash", "-c", script, "prepare", str(sdk), str(job), project, "main",
        str(source), ref, revision, _git(manifests, "rev-parse", "HEAD"), "repo",
    ], timeout=30)
    assert not (source / "change.txt").exists()
    if mapping == "status_error":
        assert result.code != 0
        assert "SDK has modified or untracked project files" in result.stderr
        assert not (job / "sdk" / checkout).exists()
        return
    assert result.code == 0, result.stderr
    assert (job / "sdk" / checkout / "change.txt").read_text() == "patched\n"

@pytest.mark.parametrize("scenario", ["compatible", "conflict", "already_applied", "missing_dependency", "wrong_sha"])
def test_lightweight_patch_precheck_preserves_source(tmp_path, monkeypatch, scenario):
    source = tmp_path / "sdk"
    source.mkdir()
    _git(source, "init", "-b", "main")
    code = source / "file.txt"
    code.write_text("base\n")
    _git(source, "add", "file.txt")
    _git(source, "commit", "-m", "base")
    _git(source, "switch", "-c", "change")
    if scenario == "missing_dependency":
        _git(source, "commit", "--allow-empty", "-m", "dependency")
    code.write_text("patch\n")
    _git(source, "commit", "-am", "patch")
    revision = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/23/123/1", revision)
    _git(source, "switch", "main")
    if scenario == "conflict":
        code.write_text("conflict\n")
        _git(source, "commit", "-am", "conflict")
    if scenario == "already_applied":
        _git(source, "merge", "--ff-only", "change")
    before = _git(source, "rev-parse", "HEAD")
    before_refs = _git(source, "show-ref")
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    env = _snapshot_env(source, "android")
    script = _PRECHECK_PATCHES.replace("protocol.file.allow=never", "protocol.file.allow=always")
    commit = "0" * 40 if scenario == "wrong_sha" else revision
    result = run_local_command([
        *env, "bash", "-c", script, "precheck", str(source),
        "android", "main", str(source), "refs/changes/23/123/1", commit,
    ], timeout=30)
    assert _git(source, "rev-parse", "HEAD") == before
    assert _git(source, "show-ref") == before_refs
    assert not _git(source, "status", "--porcelain")
    assert not list(temp.iterdir())
    if scenario == "compatible":
        assert result.code == 0, result.stderr
        assert len(result.stdout.strip().split()) == 4
        expected = json.loads(env[-1].split("=", 1)[1])
        receipt = compatibility_receipt(result.stdout, [{"project": "android", "commit": revision}], expected)
        assert receipt["status"] == "compatible"
    else:
        assert result.code != 0
        assert "GMS_PATCH_ERROR:" in result.stderr

def test_trusted_remote_alias_policy_is_sdk_scoped(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "commit", "--allow-empty", "-m", "base")
    alias = "https://mirror.example/vendor/renamed"
    _git(tmp_path, "remote", "add", "origin", alias)
    patches = [{"project": "android/project"}]
    server = {"gerrit_fetch_base": "ssh://gerrit.example",
              "gerrit_project_bindings": {"registered": {"android/project": {
                  "manifest_projects": ["vendor/renamed"], "remote_urls": [alias], "repo_path": ".",
              }}}}
    denied = _probe(tmp_path, patch_project_requests(server, patches, "other-sdk"))
    assert denied.code != 0
    allowed = _probe(tmp_path, patch_project_requests(server, patches, "registered"))
    assert allowed.code == 0, allowed.stderr
    row = json.loads(allowed.stdout)["projects"][0]
    assert row["repo_path"] == "."
    assert row["match_method"] == "configured_path"
    server["gerrit_project_bindings"]["registered"]["android/project"]["repo_path"] = "other"
    assert _probe(tmp_path, patch_project_requests(server, patches, "registered")).code != 0

@pytest.mark.skipif(not shutil.which("rsync"), reason="requires rsync like the SSH build host")
def test_full_snapshot_refuses_preflight_tree_mismatch(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    file = source / "file.txt"
    file.write_text("base\n")
    _git(source, "add", "file.txt")
    _git(source, "commit", "-m", "base")
    base = _git(source, "rev-parse", "HEAD")
    _git(source, "switch", "-c", "patch")
    file.write_text("patch\n")
    _git(source, "commit", "-am", "patch")
    revision = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/23/123/1", revision)
    _git(source, "switch", "main")
    job = tmp_path / "job"
    job.mkdir()
    env = _snapshot_env(source, "android")
    result = run_local_command([
        *env, 'GMS_EXPECTED_PATCH_TREES=["' + "0" * 40 + '"]',
        "bash", "-c", _PREPARE_SNAPSHOT.replace("protocol.file.allow=never", "protocol.file.allow=always"),
        "prepare", str(source), str(job), "android", "main", str(source),
        "refs/changes/23/123/1", revision, base, "single_repo",
    ], timeout=30)
    assert result.code != 0
    assert "result tree differs" in result.stderr
    assert not (job / ".gms_ats_source").exists()
    assert _git(source, "rev-parse", "HEAD") == base
    assert file.read_text() == "base\n"

def test_candidate_discovery_requires_explicit_verified_checkout(tmp_path, monkeypatch):
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    (sdk / ".repo" / "manifests").mkdir(parents=True)
    project = "android/vendor/project"
    remote = "ssh://gerrit.example/" + project
    for path in ("device/first", "device/second", "device/untrusted"):
        checkout = sdk / path
        checkout.mkdir(parents=True)
        _git(checkout, "init", "-b", "main")
        _git(checkout, "commit", "--allow-empty", "-m", "base")
        _git(checkout, "remote", "add", "origin", remote if path != "device/untrusted" else "ssh://other.example/project")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    repo = bin_dir / "repo"
    repo.write_text("""#!/bin/bash
case "$1" in
list) printf '%s\\n' 'device/first : android/vendor/project' 'device/second : android/vendor/project' 'device/untrusted : android/vendor/project';;
manifest) echo '<manifest/>';;
forall) printf 'android/vendor/project\\t%s\\torigin\\n' "$3";;
*) exit 1;;
esac
""")
    repo.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    server = {"gerrit_fetch_base": "ssh://gerrit.example"}
    patch = {"project": project}
    ambiguous = _probe(sdk, patch_project_requests(server, [patch]))
    assert ambiguous.code != 0
    discovery = _probe(sdk, patch_project_requests(server, [patch], discover=True))
    assert discovery.code == 0, discovery.stderr
    result = json.loads(discovery.stdout)
    assert result["match_status"] == "selection_required"
    assert [row["repo_path"] for row in result["candidates"]] == ["device/first", "device/second"]
    selected = _probe(sdk, patch_project_requests(server, [{**patch, "repo_path": "device/second"}]))
    assert selected.code == 0, selected.stderr
    assert json.loads(selected.stdout)["projects"] == [result["candidates"][1]]
    for path in ("device/untrusted", "device/missing"):
        assert _probe(sdk, patch_project_requests(server, [{**patch, "repo_path": path}])).code != 0


def test_inplace_patch_build_keeps_patches_across_sequential_builds(tmp_path):
    source = tmp_path / "sdk"
    source.mkdir()
    _git(source, "init", "-b", "main")
    file_a = source / "a.txt"
    file_b = source / "b.txt"
    file_a.write_text("base-a\n")
    file_b.write_text("base-b\n")
    _git(source, "add", "a.txt", "b.txt")
    _git(source, "commit", "-m", "base")
    base = _git(source, "rev-parse", "HEAD")

    _git(source, "switch", "-c", "g1")
    file_a.write_text("gerrit-1\n")
    _git(source, "commit", "-am", "gerrit 1")
    rev1 = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/01/101/1", rev1)

    _git(source, "switch", "-c", "g2", "main")
    file_b.write_text("gerrit-2\n")
    _git(source, "commit", "-am", "gerrit 2")
    rev2 = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/02/102/1", rev2)
    _git(source, "switch", "main")

    # Existing out/ cache in SDK must remain intact for incremental compilation.
    cache_marker = source / "out" / "cache.o"
    cache_marker.parent.mkdir(parents=True)
    cache_marker.write_text("cached-object\n")
    (source / ".gitignore").write_text("/out/\n/.gms_build_logs/\n")
    _git(source, "add", ".gitignore")
    _git(source, "commit", "-m", "ignore build artifacts")
    base = _git(source, "rev-parse", "HEAD")

    server = {
        "id": "srv-1",
        "backend": "ssh",
        "workspace_root": str(tmp_path),
        "gerrit_fetch_base": "ssh://gerrit.example",
    }
    template = {
        "id": "tpl-1",
        "workspace": str(source),
        "command": "echo building in $workspace",
        "artifact_patterns": ["rockdev/Image-*/update.img"],
        "parameters_schema": {"workspace": {"type": "path"}},
    }
    env1 = _snapshot_env(source, "android")
    requests = {"android": "ssh://builder@gerrit.example/android"}
    probe1 = _probe(source, requests)
    assert probe1.code == 0, probe1.stderr
    identity1 = json.loads(probe1.stdout)
    manifest1 = {
        "manifest_commit": base,
        "workspace_mode": "single_repo",
        "source_id": "sdk-1",
        "project_identity": identity1,
        "gerrit_patch": {
            "change_id": "101", "patchset": "1", "project": "android",
            "branch": "main", "commit": rev1,
        },
    }
    base_cmd = build_command_from_template(template, server, {"workspace": str(source)})
    keep_prepared = prepare_inplace_patch_build(
        server, template, {"workspace": str(source)}, base_cmd, manifest1,
        job_id="build_keep_1", keep_patch=True,
    )
    assert keep_prepared.workspace == str(source)
    assert keep_prepared.artifact_patterns == ["rockdev/Image-*/update.img"]
    assert keep_prepared.exit_trap_commands == []
    assert keep_prepared.workspace_lock_path.endswith("/.gms_build_logs/.gms_inplace_patch.lock")
    assert run_local_shell_command("bash -n <<'SCRIPT'\n" + keep_prepared.init_commands[0] + "\nSCRIPT", timeout=10).code == 0
    apply_script = _PREPARE_INPLACE.replace("protocol.file.allow=never", "protocol.file.allow=always")
    receipt1 = inplace_patch_receipt_path("build_keep_1", str(source))
    rollback1 = inplace_patch_rollback_path("build_keep_1", str(source))
    res1 = run_local_command([
        *env1,
        "GMS_KEEP_PATCH=1",
        "bash", "-c", apply_script, "prepare",
        str(source), receipt1, rollback1,
        "android", "main", str(source), "refs/changes/01/101/1", rev1,
        base, "single_repo",
    ], timeout=30)
    assert res1.code == 0, res1.stderr
    assert file_a.read_text() == "gerrit-1\n"
    assert cache_marker.read_text() == "cached-object\n"
    assert not os.path.exists(rollback1)
    head_after_1 = _git(source, "rev-parse", "HEAD")
    assert head_after_1 != base
    assert patch_series_receipt(
        Path(receipt1).read_text(encoding="utf-8"), [manifest1["gerrit_patch"]],
        manifest1["project_identity"],
    )

    # Run 2 on the same ahead-of-main SDK: PROJECT_PROBE ignores .gms_build_logs and
    # _PRECHECK_PATCHES / _PREPARE_INPLACE both succeed with GMS_ALLOW_AHEAD_BASE=1.
    probe2 = _probe(source, requests)
    assert probe2.code == 0, probe2.stderr
    identity2 = json.loads(probe2.stdout)
    assert identity2["projects"][0]["base_commit"] == head_after_1
    env2 = ["env", *project_probe_environment(requests, identity2)]
    precheck_script = _PRECHECK_PATCHES.replace("protocol.file.allow=never", "protocol.file.allow=always")
    assert "trap cleanup EXIT" in precheck_script
    precheck_res = run_local_command([
        *env2,
        "GMS_ALLOW_AHEAD_BASE=1",
        "bash", "-c", precheck_script, "precheck",
        str(source), "android", "main", str(source), "refs/changes/02/102/1", rev2,
    ], timeout=30)
    assert precheck_res.code == 0, precheck_res.stderr
    compat2 = compatibility_receipt(
        precheck_res.stdout,
        [{"change_id": "102", "patchset": "1", "project": "android", "branch": "main", "commit": rev2}],
        identity2,
    )

    receipt2 = inplace_patch_receipt_path("build_keep_2", str(source))
    rollback2 = inplace_patch_rollback_path("build_keep_2", str(source))
    res2 = run_local_command([
        *env2,
        "GMS_ALLOW_AHEAD_BASE=1",
        "GMS_KEEP_PATCH=1",
        "GMS_EXPECTED_PATCH_TREES=" + json.dumps([compat2["patches"][0]["tree"]]),
        "bash", "-c", apply_script, "prepare",
        str(source), receipt2, rollback2,
        "android", "main", str(source), "refs/changes/02/102/1", rev2,
        head_after_1, "single_repo",
    ], timeout=30)
    assert res2.code == 0, res2.stderr
    assert file_a.read_text() == "gerrit-1\n"
    assert file_b.read_text() == "gerrit-2\n"
    assert cache_marker.read_text() == "cached-object\n"


@pytest.mark.parametrize("build_fails", [False, True])
def test_inplace_patch_build_rollback_on_completion_and_failure(tmp_path, build_fails):
    source = tmp_path / "sdk"
    source.mkdir()
    _git(source, "init", "-b", "main")
    file_a = source / "a.txt"
    file_a.write_text("base\n")
    _git(source, "add", "a.txt")
    _git(source, "commit", "-m", "base")
    _git(source, "switch", "-c", "change")
    file_a.write_text("patched\n")
    _git(source, "commit", "-am", "patch")
    rev = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/03/103/1", rev)
    _git(source, "switch", "main")
    base = _git(source, "rev-parse", "HEAD")

    receipt_path = inplace_patch_receipt_path("build_rb_1", str(source))
    rollback_path = inplace_patch_rollback_path("build_rb_1", str(source))
    cleanup_cmd = inplace_patch_cleanup_script(rollback_path)
    apply_script = _PREPARE_INPLACE.replace("protocol.file.allow=never", "protocol.file.allow=always")
    seen_during_build = tmp_path / "seen.txt"

    env = _snapshot_env(source, "android")
    apply_cmd = shlex.join([
        *env,
        "GMS_KEEP_PATCH=0",
        "bash", "-c", apply_script, "prepare",
        str(source), receipt_path, rollback_path,
        "android", "main", str(source), "refs/changes/03/103/1", rev,
        base, "single_repo",
    ])
    full_script = "\n".join([
        "#!/usr/bin/env bash",
        "set -o pipefail",
        "__gms_cleanup_armed=0",
        "__gms_exit_trap_done=0",
        "__gms_exit_cleanup() {",
        "    local _gms_rc=$?",
        '    if [ "${__gms_exit_trap_done:-0}" = "1" ]; then return "$_gms_rc"; fi',
        "    __gms_exit_trap_done=1",
        "    trap - EXIT HUP INT TERM",
        '    if [ "${__gms_cleanup_armed:-0}" = "1" ]; then { ' + cleanup_cmd + '; } || true; fi',
        '    return "$_gms_rc"',
        "}",
        "trap __gms_exit_cleanup EXIT",
        "__gms_cleanup_armed=1",
        apply_cmd + " || exit $?",
        f"cat {shlex.quote(str(file_a))} > {shlex.quote(str(seen_during_build))}",
        "exit 1" if build_fails else "exit 0",
    ])
    run_res = run_local_command(["bash", "-c", full_script], timeout=30)
    assert (run_res.code != 0) is build_fails
    assert seen_during_build.read_text() == "patched\n"
    assert _git(source, "rev-parse", "HEAD") == base
    assert file_a.read_text() == "base\n"
    assert not os.path.exists(rollback_path)
    assert os.path.exists(receipt_path)
    assert "cleanup_inplace" not in _INPLACE_CLEANUP


def test_inplace_patch_allows_unrelated_local_changes_and_diverged_commits_and_preserves_edits_on_rollback(tmp_path):
    source = tmp_path / "sdk"
    source.mkdir()
    _git(source, "init", "-b", "main")
    target_file = source / "usb.c"
    unrelated_file = source / "other.c"
    target_file.write_text("int usb = 1;\n")
    unrelated_file.write_text("int other = 1;\n")
    _git(source, "add", "usb.c", "other.c")
    _git(source, "commit", "-m", "base")

    # Gerrit branch moves forward with an extra commit + patchset on top
    _git(source, "switch", "-c", "gerrit_branch")
    (source / "upstream.c").write_text("int upstream = 1;\n")
    _git(source, "add", "upstream.c")
    _git(source, "commit", "-m", "upstream commit")
    target_file.write_text("int usb = 2;\n")
    _git(source, "commit", "-am", "gerrit patch")
    rev = _git(source, "rev-parse", "HEAD")
    _git(source, "update-ref", "refs/changes/44/339144/1", rev)

    # Local SDK diverges from gerrit_branch with a local commit + unrelated dirty & untracked files
    _git(source, "switch", "main")
    (source / "local.c").write_text("int local_only = 1;\n")
    _git(source, "add", "local.c")
    _git(source, "commit", "-m", "local commit")
    base = _git(source, "rev-parse", "HEAD")
    unrelated_file.write_text("int other = 999;\n")
    untracked = source / "notes.tmp"
    untracked.write_text("keep me\n")

    env = _snapshot_env(source, "android/rk/hardware/rk35/usb")
    apply_script = _PREPARE_INPLACE.replace("protocol.file.allow=never", "protocol.file.allow=always")
    receipt_path = inplace_patch_receipt_path("build_dirty_1", str(source))
    rollback_path = inplace_patch_rollback_path("build_dirty_1", str(source))

    # 1. Cherry-pick succeeds despite diverged local commit + unrelated dirty/untracked files
    res = run_local_command([
        *env,
        "GMS_ALLOW_AHEAD_BASE=1",
        "GMS_KEEP_PATCH=0",
        "bash", "-c", apply_script, "prepare",
        str(source), receipt_path, rollback_path,
        "android/rk/hardware/rk35/usb", "gerrit_branch", str(source),
        "refs/changes/44/339144/1", rev, base, "single_repo",
    ], timeout=30)
    assert res.code == 0, res.stderr
    assert target_file.read_text() == "int usb = 2;\n"
    assert unrelated_file.read_text() == "int other = 999;\n"
    assert untracked.read_text() == "keep me\n"

    # 2. Rollback resets the patch commit while preserving unrelated dirty/untracked edits
    cleanup_res = run_local_command(
        ["bash", "-c", _INPLACE_CLEANUP, "cleanup", rollback_path], timeout=30,
    )
    assert cleanup_res.code == 0, cleanup_res.stderr
    assert _git(source, "rev-parse", "HEAD") == base
    assert target_file.read_text() == "int usb = 1;\n"
    assert unrelated_file.read_text() == "int other = 999;\n"
    assert untracked.read_text() == "keep me\n"

    # 3. Overlapping local modification in usb.c blocks cherry-pick without losing local edit
    target_file.write_text("int usb = 777;\n")
    receipt_path2 = inplace_patch_receipt_path("build_dirty_2", str(source))
    rollback_path2 = inplace_patch_rollback_path("build_dirty_2", str(source))
    conflict_res = run_local_command([
        *env,
        "GMS_ALLOW_AHEAD_BASE=1",
        "GMS_KEEP_PATCH=0",
        "bash", "-c", apply_script, "prepare",
        str(source), receipt_path2, rollback_path2,
        "android/rk/hardware/rk35/usb", "gerrit_branch", str(source),
        "refs/changes/44/339144/1", rev, base, "single_repo",
    ], timeout=30)
    assert conflict_res.code != 0
    assert "conflicts with the SDK checkout" in conflict_res.stderr
    assert _git(source, "rev-parse", "HEAD") == base
    assert target_file.read_text() == "int usb = 777;\n"
    assert unrelated_file.read_text() == "int other = 999;\n"

