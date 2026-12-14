"""Prepare and verify Gerrit source in a private SSH build workspace."""

from __future__ import annotations

import re
import shlex
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .executor import BuildExecutionError, PreparedCommand, build_command_from_template, validate_workspace


GERRIT_BUILD_MARKER = ".gms_ats_source"
_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REF_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,254}")


def gerrit_fetch_base(server: dict) -> str:
    base = str(server.get("gerrit_fetch_base") or "").rstrip("/")
    url = urlsplit(base)
    if (url.scheme not in {"https", "ssh"} or not url.hostname or url.password
            or url.fragment or url.query or (url.scheme == "https" and url.username)):
        raise BuildExecutionError("请在构建服务器配置可信 Gerrit HTTPS/SSH 仓库地址")
    return base


def patch_identity(patch: dict) -> dict[str, str]:
    fields = {key: str(patch.get(key) or "") for key in ("change_id", "patchset", "project", "branch", "commit")}
    for field in ("change_id", "patchset"):
        if not re.fullmatch(r"[1-9][0-9]{0,9}", fields[field]):
            raise BuildExecutionError("Invalid Gerrit Change or Patchset")
    for field in ("project", "branch"):
        value = fields[field]
        if not _REF_PART.fullmatch(value) or any(part in {"", ".", ".."} for part in value.split("/")):
            raise BuildExecutionError("Invalid Gerrit project or branch")
    if not _SHA.fullmatch(fields["commit"]):
        raise BuildExecutionError("Gerrit patch commit is not pinned")
    return fields


def isolated_workspace(server: dict, job_id: str) -> str:
    root = server["workspace_root"]
    return validate_workspace(str(PurePosixPath(root) / ".gms_ats_builds" / job_id), root)


def prepare_patch_build(
    server: dict, template: dict, parameters: dict, prepared: PreparedCommand,
    job_root: str, manifest: dict,
) -> PreparedCommand:
    patch = patch_identity(manifest["gerrit_patch"])
    sdk = str(PurePosixPath(job_root) / "sdk")
    snapshot_template = {**template, "workspace": sdk}
    schema = dict(template.get("parameters_schema") or {})
    if "workspace" in schema:
        # The caller's path passed the original schema. Only Build chooses the
        # private path used for subsequent template rendering.
        schema["workspace"] = {"type": "path"}
        snapshot_template["parameters_schema"] = schema
    compiled = build_command_from_template(snapshot_template, server, {**parameters, "workspace": sdk})
    change = patch["change_id"]
    patch_ref = f"refs/changes/{int(change) % 100:02d}/{change}/{patch['patchset']}"
    arguments = [
        prepared.workspace, job_root, patch["project"], patch["branch"],
        f"{gerrit_fetch_base(server)}/{patch['project']}", patch_ref,
        patch["commit"], manifest["manifest_commit"], manifest["workspace_mode"],
    ]
    prepare = shlex.join(["bash", "-c", _PREPARE_SNAPSHOT, "gms-prepare-sdk", *arguments])
    return PreparedCommand(
        workspace=job_root, command=compiled.command,
        init_commands=[
            prepare,
            f"cd {shlex.quote(sdk)}",
            *compiled.init_commands,
        ],
        artifact_patterns=patch_artifact_patterns(compiled.artifact_patterns),
    )


def patch_artifact_patterns(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        path = PurePosixPath(pattern)
        if path.is_absolute() or ".." in path.parts:
            raise BuildExecutionError("Gerrit 补丁编译产物规则必须位于隔离 SDK 目录内")
    return [str(PurePosixPath("sdk") / pattern) for pattern in patterns]


def patch_source_receipt(output: str, patch: dict) -> dict[str, str] | None:
    values = output.split()
    if len(values) != 4 or any(not _SHA.fullmatch(value) for value in values):
        return None
    revision, base, head, tree = values
    if revision != patch["commit"] or base == head:
        return None
    return {**patch, "base_commit": base, "head_commit": head, "tree": tree}


_PREPARE_SNAPSHOT = r"""
set -euo pipefail
umask 077
source_dir=$(realpath -e -- "$1")
root=$(realpath -e -- "$2")
project=$3
branch=$4
remote=$5
patch_ref=$6
revision=$7
manifest=$8
mode=$9
sdk="$root/sdk"
fail() { printf '%s\n' "$*" >&2; exit 1; }
git_at() { local dir=$1; shift; git -C "$dir" -c core.hooksPath=/dev/null "$@"; }
clean() { test -z "$(git_at "$1" status --porcelain --untracked-files=normal)" ; }
test "$source_dir" = "$1" && test "$root" = "$2" ||
    fail 'SDK and build root must use their canonical paths'
case "$root/" in
    "$source_dir/.gms_ats_builds/"*) ;;
    "$source_dir/"*) fail 'Isolated workspace is inside the SDK source' ;;
esac
mkdir -- "$sdk"
if [ "$mode" = repo ]; then
    (cd "$source_dir"; repo forall -e -c 'test -z "$(git status --porcelain)"') ||
        fail 'SDK has modified or untracked project files'
    (cd "$source_dir"; repo manifest -r) > "$root/base-manifest.xml"
else
    clean "$source_dir" || fail 'SDK has modified or untracked files'
fi
rsync -a --exclude=/.gms_ats_builds/ --exclude=/.gms_build_logs/ --exclude=/out/ -- "$source_dir/" "$sdk/"
if [ "$mode" = repo ]; then
    test "$(git_at "$sdk/.repo/manifests" rev-parse HEAD)" = "$manifest" ||
        fail 'SDK manifest moved during snapshot'
    (cd "$sdk"; repo manifest -r) > "$root/copied-manifest.xml"
    cmp -s "$root/base-manifest.xml" "$root/copied-manifest.xml" ||
        fail 'SDK projects moved while copying the workspace'
    (cd "$sdk"; repo forall -e -c 'test -z "$(git status --porcelain)"') ||
        fail 'Snapshot contains modified or untracked project files'
    listing=$(cd "$sdk"; repo list)
    repo_path=$(printf '%s\n' "$listing" | awk -F ' : ' -v project="$project" '$2 == project {print $1}')
    test -n "$repo_path" && [[ "$repo_path" != *$'\n'* ]] ||
        fail 'Gerrit project must map to exactly one SDK project'
else
    repo_path=.
    test "$(git_at "$sdk" rev-parse HEAD)" = "$manifest" || fail 'SDK moved during snapshot'
fi
worktree=$(realpath -e -- "$sdk/$repo_path")
case "$worktree/" in "$sdk/"*) ;; *) fail 'Project path is outside the snapshot' ;; esac
test "$(git_at "$worktree" rev-parse --show-toplevel)" = "$worktree"
for git_path in --absolute-git-dir --git-common-dir; do
    dir=$(git_at "$worktree" rev-parse --path-format=absolute "$git_path")
    case "$(realpath -e -- "$dir")/" in
        "$sdk/"*) ;; *) fail 'Project Git directory is outside the snapshot' ;;
    esac
done
clean "$worktree" || fail 'Gerrit project is not clean'
base=$(git_at "$worktree" rev-parse HEAD)
git_at "$worktree" -c protocol.file.allow=never fetch --no-tags -- "$remote" \
    "$patch_ref:refs/gms/patch" "refs/heads/$branch:refs/gms/branch"
test "$(git_at "$worktree" rev-parse refs/gms/patch)" = "$revision" ||
    fail 'Fetched Patchset SHA differs from Gerrit'
git_at "$worktree" merge-base --is-ancestor "$base" refs/gms/branch ||
    fail 'SDK project base does not belong to the Gerrit target branch'
parent=$(git_at "$worktree" rev-list --parents -n 1 "$revision")
read -r _ parent extra <<< "$parent"
test -n "$parent" && test -z "$extra" || fail 'Patchset must have exactly one parent'
git_at "$worktree" merge-base --is-ancestor "$parent" "$base" ||
    fail 'Patchset dependencies are missing from the SDK base'
git_at "$worktree" -c user.name='GMS Build' -c user.email='gms-build@localhost' cherry-pick "$revision" ||
    fail 'Gerrit patch conflicts with the SDK checkout'
head=$(git_at "$worktree" rev-parse HEAD)
tree=$(git_at "$worktree" rev-parse 'HEAD^{tree}')
printf '%s %s %s %s\n' "$revision" "$base" "$head" "$tree" > "$root/.gms_ats_source"
"""
