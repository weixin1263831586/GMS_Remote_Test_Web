import shutil

import pytest

from features.build.executor import BuildExecutionError, build_command_from_template
from features.build.gerrit_workspace import (
    _PREPARE_SNAPSHOT,
    gerrit_fetch_base,
    patch_source_receipt,
    prepare_patch_build,
)
from foundation.processes import run_local_command, run_local_shell_command


def _git(workspace, *args):
    result = run_local_command(
        ["git", "-C", str(workspace), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        timeout=10,
    )
    assert result.code == 0, result.stderr
    return result.stdout.strip()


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
        "bash", "-c", script, "prepare", str(source), str(job), "android",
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
