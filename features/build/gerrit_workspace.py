"""Prepare and verify Gerrit source in a private SSH build workspace."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .executor import BuildExecutionError, PreparedCommand, build_command_from_template, validate_workspace


GERRIT_BUILD_MARKER = ".gms_ats_source"
PREFLIGHT_COMMAND_TIMEOUT_SECONDS = 240
PREFLIGHT_SSH_TIMEOUT_SECONDS = 270
_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_REF_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,254}")


def _safe_job_segment(job_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(job_id or "").strip())[:120]
    return cleaned or "job"


def inplace_patch_receipt_path(job_id: str, workspace: str) -> str:
    """Return the external patch receipt path so in-place SDK git status stays clean."""
    base = workspace.rstrip("/") or "/"
    return str(PurePosixPath(base) / ".gms_build_logs" / f"{_safe_job_segment(job_id)}.source")


def inplace_patch_rollback_path(job_id: str, workspace: str) -> str:
    """Return the rollback metadata path stored beside build logs."""
    base = workspace.rstrip("/") or "/"
    return str(PurePosixPath(base) / ".gms_build_logs" / f"{_safe_job_segment(job_id)}.rollback")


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
    path = patch.get("repo_path")
    if path is not None and path != "":
        if (not isinstance(path, str) or len(path) > 1024 or PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts or str(PurePosixPath(path)) != path
                or any(ord(ch) < 32 for ch in path)):
            raise BuildExecutionError("Invalid SDK repository selection")
        fields["repo_path"] = path
    return fields


def patch_identities(value: dict | list[dict]) -> list[dict[str, str]]:
    """Validate an ordered patch series; legacy objects use the same path."""
    patches = [value] if isinstance(value, dict) else value
    if not isinstance(patches, list) or not 1 <= len(patches) <= 10:
        raise BuildExecutionError("Expected 1 to 10 Gerrit patches")
    if any(not isinstance(patch, dict) for patch in patches):
        raise BuildExecutionError("Invalid Gerrit patch identity")
    result = [patch_identity(patch) for patch in patches]
    if len({patch["change_id"] for patch in result}) != len(result):
        raise BuildExecutionError("Duplicate Gerrit Change")
    branches = {}
    paths = {}
    for patch in result:
        if branches.setdefault(patch["project"], patch["branch"]) != patch["branch"]:
            raise BuildExecutionError("A Gerrit project cannot target multiple branches")
        if paths.setdefault(patch["project"], patch.get("repo_path", "")) != patch.get("repo_path", ""):
            raise BuildExecutionError("A Gerrit project must use one selected SDK repository")
    return result


def patch_project_requests(server: dict, patches: list[dict], source_id: str = "", *, discover: bool = False) -> dict:
    """Trusted identity policy from server-side, SDK-specific configuration."""
    base = gerrit_fetch_base(server)
    bindings = (server.get("gerrit_project_bindings") or {}).get(source_id, {})
    result = {}
    for patch in patches:
        project = patch["project"]
        url = f"{base}/{project}"
        binding = bindings.get(project) or {}
        selected = patch.get("repo_path", "")
        if not binding and not selected and not discover:
            result[project] = url
            continue
        names = sorted(set([project, *binding.get("manifest_projects", [])]))
        urls = sorted(set([url, *binding.get("remote_urls", [])]))
        configured = binding.get("repo_path", "")
        if selected and configured and selected != configured:
            raise BuildExecutionError("所选仓库路径不符合管理员配置")
        path = configured or selected
        if any(not _REF_PART.fullmatch(name) or any(part in {"", ".", ".."} for part in name.split("/"))
               for name in names):
            raise BuildExecutionError("SDK 项目别名配置无效")
        if path and (PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
                     or str(PurePosixPath(path)) != path or any(ord(ch) < 32 for ch in path)):
            raise BuildExecutionError("SDK 仓库候选路径配置无效")
        for candidate in urls:
            try:
                parsed = urlsplit(candidate)
                _ = parsed.port
            except ValueError as exc:
                raise BuildExecutionError("SDK Remote 别名配置无效") from exc
            if (parsed.scheme not in {"ssh", "https"} or not parsed.hostname or parsed.password
                    or parsed.query or parsed.fragment or (parsed.scheme == "https" and parsed.username)):
                raise BuildExecutionError("SDK Remote 别名须为可信 HTTPS/SSH 完整仓库地址")
        result[project] = {"manifest_projects": names, "remote_urls": urls, "repo_path": path}
        if discover:
            result[project]["discover"] = True
    return result


def patch_arguments(server: dict, patches: list[dict]) -> list[str]:
    base = gerrit_fetch_base(server)
    return [value for patch in patches for value in (
        patch["project"], patch["branch"], f"{base}/{patch['project']}",
        f"refs/changes/{int(patch['change_id']) % 100:02d}/{patch['change_id']}/{patch['patchset']}",
        patch["commit"],
    )]


def patch_compatibility_command(
    server: dict, workspace: str, patches: list[dict], evidence: dict,
    *, source_id: str = "", allow_ahead_base: bool = False,
) -> str:
    """Check only targeted Git projects, never copy the Android SDK."""
    from features.sdk import project_probe_environment

    patches = patch_identities(patches)
    requests = patch_project_requests(server, patches, source_id)
    if sorted(requests) != [row["project"] for row in evidence.get("projects", [])]:
        raise BuildExecutionError("Gerrit 补丁与 SDK 仓库身份不一致")
    return shlex.join([
        "env", *project_probe_environment(requests, evidence),
        "GIT_TERMINAL_PROMPT=0", "GMS_EXPECTED_PATCH_TREES=[]",
        *([ "GMS_ALLOW_AHEAD_BASE=1" ] if allow_ahead_base else []),
        "timeout", "--kill-after=10s", f"{PREFLIGHT_COMMAND_TIMEOUT_SECONDS}s", "bash", "-c", _PRECHECK_PATCHES,
        "gms-check-patches", workspace, *patch_arguments(server, patches),
    ])


def compatibility_receipt(output: str, patches: list[dict], identity: dict) -> dict:
    """Only stable, validated tree evidence is exposed; cherry-pick commit IDs may vary."""
    receipts = patch_series_receipt(output, patches, identity)
    if not receipts:
        raise BuildExecutionError("补丁兼容性检查没有返回完整有序回执")
    return {"status": "compatible", "patches": [
        {"project": row["project"], "commit": row["commit"], "repo_path": row["repo_path"],
         "tree": row["tree"]} for row in receipts
    ]}


def isolated_workspace(server: dict, job_id: str) -> str:
    root = server["workspace_root"]
    return validate_workspace(str(PurePosixPath(root) / ".gms_ats_builds" / job_id), root)


def prepare_patch_build(
    server: dict, template: dict, parameters: dict, prepared: PreparedCommand,
    job_root: str, manifest: dict,
) -> PreparedCommand:
    patches = patch_identities(manifest["gerrit_patch"])
    sdk = str(PurePosixPath(job_root) / "sdk")
    snapshot_template = {**template, "workspace": sdk}
    schema = dict(template.get("parameters_schema") or {})
    if "workspace" in schema:
        # The caller's path passed the original schema. Only Build chooses the
        # private path used for subsequent template rendering.
        schema["workspace"] = {"type": "path"}
        snapshot_template["parameters_schema"] = schema
    compiled = build_command_from_template(snapshot_template, server, {**parameters, "workspace": sdk})
    if manifest["workspace_mode"] != "repo" and len({patch["project"] for patch in patches}) != 1:
        raise BuildExecutionError("Multiple Gerrit projects require a repo SDK")
    evidence = manifest.get("project_identity")
    if not evidence:
        raise BuildExecutionError("Gerrit 构建缺少 SDK 仓库身份凭据，请重新创建任务")
    from features.sdk import project_probe_environment

    if evidence.get("workspace_mode") != manifest["workspace_mode"]:
        raise BuildExecutionError("SDK 仓库身份与 Manifest 类型不一致")
    requests = patch_project_requests(server, patches, manifest.get("source_id", ""))
    if sorted(requests) != [row["project"] for row in evidence.get("projects", [])]:
        raise BuildExecutionError("Gerrit 补丁与 SDK 仓库身份不一致")

    patch_args = patch_arguments(server, patches)
    arguments = [
        prepared.workspace, job_root, *patch_args[:5],
        manifest["manifest_commit"], manifest["workspace_mode"], *patch_args[5:],
    ]
    compatibility = manifest.get("patch_compatibility") or {}
    expected_trees = [row["tree"] for row in compatibility.get("patches", [])]
    if compatibility and (len(expected_trees) != len(patches) or any(not _SHA.fullmatch(tree) for tree in expected_trees)):
        raise BuildExecutionError("补丁预检结果树证据不完整")
    prepare = shlex.join(["env", *project_probe_environment(requests, evidence),
                          "GMS_EXPECTED_PATCH_TREES=" + json.dumps(expected_trees),
                          "bash", "-c", _PREPARE_SNAPSHOT, "gms-prepare-sdk", *arguments])
    return PreparedCommand(
        workspace=job_root, command=compiled.command,
        init_commands=[
            prepare,
            f"cd {shlex.quote(sdk)}",
            *compiled.init_commands,
        ],
        artifact_patterns=patch_artifact_patterns(compiled.artifact_patterns),
    )


def inplace_patch_cleanup_script(rollback_path: str) -> str:
    """Reset any SDK repositories patched for a run back to their pre-patch base commits."""
    return shlex.join(["bash", "-c", _INPLACE_CLEANUP, "gms-cleanup-patch", rollback_path])


def prepare_inplace_patch_build(
    server: dict, template: dict, parameters: dict, prepared: PreparedCommand,
    manifest: dict, *, job_id: str, keep_patch: bool = True,
) -> PreparedCommand:
    """Apply Gerrit patches directly onto the SDK checkout so incremental builds reuse out/."""
    patches = patch_identities(manifest["gerrit_patch"])
    sdk = prepared.workspace
    compiled = build_command_from_template(template, server, parameters)
    if manifest["workspace_mode"] != "repo" and len({patch["project"] for patch in patches}) != 1:
        raise BuildExecutionError("Multiple Gerrit projects require a repo SDK")
    evidence = manifest.get("project_identity")
    if not evidence:
        raise BuildExecutionError("Gerrit 构建缺少 SDK 仓库身份凭据，请重新创建任务")
    from features.sdk import project_probe_environment

    if evidence.get("workspace_mode") != manifest["workspace_mode"]:
        raise BuildExecutionError("SDK 仓库身份与 Manifest 类型不一致")
    requests = patch_project_requests(server, patches, manifest.get("source_id", ""))
    if sorted(requests) != [row["project"] for row in evidence.get("projects", [])]:
        raise BuildExecutionError("Gerrit 补丁与 SDK 仓库身份不一致")

    receipt_path = inplace_patch_receipt_path(job_id, sdk)
    rollback_path = inplace_patch_rollback_path(job_id, sdk)
    lock_path = str(PurePosixPath(sdk.rstrip("/") or "/") / ".gms_build_logs" / ".gms_inplace_patch.lock")
    patch_args = patch_arguments(server, patches)
    arguments = [
        sdk, receipt_path, rollback_path, *patch_args[:5],
        manifest["manifest_commit"], manifest["workspace_mode"], *patch_args[5:],
    ]
    compatibility = manifest.get("patch_compatibility") or {}
    expected_trees = [row["tree"] for row in compatibility.get("patches", [])]
    if compatibility and (len(expected_trees) != len(patches) or any(not _SHA.fullmatch(tree) for tree in expected_trees)):
        raise BuildExecutionError("补丁预检结果树证据不完整")
    prepare = shlex.join([
        "env",
        *project_probe_environment(requests, evidence),
        "GMS_EXPECTED_PATCH_TREES=" + json.dumps(expected_trees),
        "GMS_ALLOW_AHEAD_BASE=1",
        "GMS_KEEP_PATCH=" + ("1" if keep_patch else "0"),
        "bash", "-c", _PREPARE_INPLACE, "gms-prepare-inplace-sdk", *arguments,
    ])
    return PreparedCommand(
        workspace=sdk,
        command=compiled.command,
        init_commands=[
            prepare,
            *compiled.init_commands,
        ],
        artifact_patterns=list(compiled.artifact_patterns),
        exit_trap_commands=[] if keep_patch else [inplace_patch_cleanup_script(rollback_path)],
        workspace_lock_path=lock_path,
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


def patch_series_receipt(
    output: str, patches: list[dict], project_identity: dict | None = None,
) -> list[dict[str, str]] | None:
    """Reject missing, reordered or discontinuous per-project receipts."""
    lines = output.strip().splitlines()
    if len(lines) != len(patches):
        return None
    receipts = []
    heads = {}
    projects = {row["project"]: row for row in (project_identity or {}).get("projects", [])}
    for line, patch in zip(lines, patches, strict=True):
        receipt = patch_source_receipt(line, patch)
        if not receipt or (patch["project"] in heads
                           and receipt["base_commit"] != heads[patch["project"]]):
            return None
        if project_identity is not None:
            identity = projects.get(patch["project"])
            if not identity or (patch["project"] not in heads and receipt["base_commit"] != identity["base_commit"]):
                return None
            receipt.update(repo_path=identity["repo_path"], remote_sha256=identity["remote_sha256"],
                           remote_verified=True, resolved_manifest_digest=project_identity["resolved_manifest_digest"])
        heads[patch["project"]] = receipt["head_commit"]
        receipts.append(receipt)
    return receipts


_GIT_CHECKS = r"""
git_at() { local dir=$1; shift; git -C "$dir" -c core.hooksPath=/dev/null "$@"; }
clean() {
    local changes
    changes=$(git_at "$1" status --porcelain --untracked-files=normal -- ':(exclude).gms_build_logs') && test -z "$changes"
}
"""


_PREPARE_SNAPSHOT = r"""
set -euo pipefail
umask 077
source_dir=$(realpath -e -- "$1")
root=$(realpath -e -- "$2")
manifest=$8
mode=$9
patches=("$3" "$4" "$5" "$6" "$7" "${@:10}")
(( ${#patches[@]} % 5 == 0 )) || exit 1
sdk="$root/sdk"
patch_check=0
fail() { printf '%s\n' "$*" >&2; exit 1; }
""" + _GIT_CHECKS + r"""
test "$source_dir" = "$1" && test "$root" = "$2" ||
    fail 'SDK and build root must use their canonical paths'
case "$root/" in
    "$source_dir/.gms_ats_builds/"*) ;;
    "$source_dir/"*) fail 'Isolated workspace is inside the SDK source' ;;
esac
verify_projects() {
    local actual
    actual=$(python3 -c "$GMS_SDK_PROBE" "$1" "$GMS_SDK_REQUEST") ||
        fail 'SDK repository identity verification failed'
    test "$actual" = "$GMS_SDK_EXPECTED" ||
        fail 'SDK repository identity changed since build creation'
}
# The same SDK probe guards the original checkout and the copied snapshot.
verify_projects "$source_dir"
mkdir -- "$sdk"
if [ "$mode" = repo ]; then
    (cd "$source_dir"; repo forall -e -c 'changes=$(git status --porcelain) && test -z "$changes"') ||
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
    (cd "$sdk"; repo forall -e -c 'changes=$(git status --porcelain) && test -z "$changes"') ||
        fail 'Snapshot contains modified or untracked project files'
else
    test "$(git_at "$sdk" rev-parse HEAD)" = "$manifest" || fail 'SDK moved during snapshot'
fi
verify_projects "$sdk"
"""


_ROLLBACK_HELPERS = r"""
rollback_inplace_worktrees() {
    local rollback_file=$1
    test -f "$rollback_file" || return 0
    local lines=()
    while IFS=$'\t' read -r wt base; do
        test -n "$wt" && test -n "$base" && lines+=("$wt"$'\t'"$base")
    done < "$rollback_file"
    local idx wt base
    for ((idx=${#lines[@]}-1; idx>=0; idx--)); do
        wt=${lines[idx]%%$'\t'*}
        base=${lines[idx]#*$'\t'}
        git_at "$wt" cherry-pick --abort 2>/dev/null || true
        git_at "$wt" reset --hard "$base" >&2 || true
        git_at "$wt" update-ref -d refs/gms/patch 2>/dev/null || true
        git_at "$wt" update-ref -d refs/gms/branch 2>/dev/null || true
    done
    rm -f -- "$rollback_file"
}
"""

_INPLACE_CLEANUP = r"""
set -u
rollback_file=$1
""" + _GIT_CHECKS + _ROLLBACK_HELPERS + r"""
if test -f "$rollback_file"; then
    rollback_inplace_worktrees "$rollback_file"
    printf '[build] removed Gerrit patches from SDK workspace\n'
fi
"""

# Same ordered patch application and receipt checks for full builds and preflight.
_APPLY_PATCH_SERIES = r"""
declare -A original_base=() prior_revision=() project_tree=()
receipt_target=${GMS_PATCH_RECEIPT_PATH:-"$root/.gms_ats_source"}
receipt="${receipt_target}.part"
test ! -e "$receipt_target" && test ! -e "$receipt" || fail 'Snapshot receipt already exists'
cleanup_apply_failure() {
    rm -f -- "$receipt"
    if [[ -n "${GMS_PATCH_ROLLBACK_PATH:-}" && -f "${GMS_PATCH_ROLLBACK_PATH:-}" ]]; then
        rollback_inplace_worktrees "$GMS_PATCH_ROLLBACK_PATH"
    fi
}
trap cleanup_apply_failure EXIT
: > "$receipt"
for ((i=0; i<${#patches[@]}; i+=5)); do
    project=${patches[i]}
    branch=${patches[i+1]}
    remote=${patches[i+2]}
    patch_ref=${patches[i+3]}
    revision=${patches[i+4]}
    repo_path=$(python3 -c 'import json,sys; print(next(row["repo_path"] for row in json.loads(sys.argv[1])["projects"] if row["project"] == sys.argv[2]))' "$GMS_SDK_EXPECTED" "$project") ||
        fail 'Missing verified SDK project path'
    if [ "$patch_check" = 1 ]; then
        repo_path=$(printf '%s' "$repo_path" | sha256sum | cut -d ' ' -f1)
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
    if [[ -n "${project_tree[$worktree]:-}" ]] && [[ "${project_tree[$worktree]}" != "$project" ]]; then
        fail 'Multiple Gerrit projects map to the same SDK worktree'
    fi
    project_tree[$worktree]=$project
    if [[ -z "${original_base[$worktree]:-}" ]]; then
        original_base[$worktree]=$base
        if [[ -n "${GMS_PATCH_ROLLBACK_PATH:-}" ]]; then
            printf '%s\t%s\n' "$worktree" "$base" >> "$GMS_PATCH_ROLLBACK_PATH"
        fi
    fi
    git_at "$worktree" -c protocol.file.allow=never fetch --no-tags -- "$remote" \
        "+$patch_ref:refs/gms/patch" "+refs/heads/$branch:refs/gms/branch" ||
        fail 'Unable to fetch Gerrit Patchset or target branch'
    test "$(git_at "$worktree" rev-parse refs/gms/patch)" = "$revision" ||
        fail 'Fetched Patchset SHA differs from Gerrit'
    git_at "$worktree" merge-base --is-ancestor "${original_base[$worktree]}" refs/gms/branch ||
        ( [[ "${GMS_ALLOW_AHEAD_BASE:-0}" = 1 ]] && git_at "$worktree" merge-base --is-ancestor refs/gms/branch "${original_base[$worktree]}" ) ||
        fail 'SDK project base does not belong to the Gerrit target branch'
    if git_at "$worktree" merge-base --is-ancestor "$revision" "$base"; then
        fail 'Gerrit Patchset already applied to SDK project'
    fi
    parent=$(git_at "$worktree" rev-list --parents -n 1 "$revision")
    read -r _ parent extra <<< "$parent"
    test -n "$parent" && test -z "$extra" || fail 'Patchset must have exactly one parent'
    git_at "$worktree" merge-base --is-ancestor "$parent" "$base" ||
        [[ -n "${prior_revision[$worktree:$parent]:-}" ]] ||
        fail 'Patchset dependencies are missing from the SDK base'
    if ! git_at "$worktree" -c user.name='GMS Build' -c user.email='gms-build@localhost' cherry-pick "$revision" >&2; then
        git_at "$worktree" cherry-pick --abort 2>/dev/null || true
        fail 'Gerrit patch conflicts with the SDK checkout'
    fi
    head=$(git_at "$worktree" rev-parse HEAD)
    tree=$(git_at "$worktree" rev-parse 'HEAD^{tree}')
    if [[ -n "${GMS_EXPECTED_PATCH_TREES:-}" && "$GMS_EXPECTED_PATCH_TREES" != "[]" ]]; then
        expected_tree=$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])[int(sys.argv[2])//5])' "$GMS_EXPECTED_PATCH_TREES" "$i")
        test "$tree" = "$expected_tree" || fail 'Gerrit patch result tree differs from compatibility preflight'
    fi
    prior_revision[$worktree:$revision]=1
    printf '%s %s %s %s\n' "$revision" "$base" "$head" "$tree" >> "$receipt"
done
mv -- "$receipt" "$receipt_target"
trap - EXIT
"""


_PREPARE_INPLACE = r"""
set -euo pipefail
umask 077
source_dir=$(realpath -e -- "$1")
receipt_target=$2
rollback_file=$3
manifest=$9
mode=${10}
patches=("$4" "$5" "$6" "$7" "$8" "${@:11}")
(( ${#patches[@]} % 5 == 0 )) || exit 1
sdk=$source_dir
patch_check=0
fail() { printf '%s\n' "$*" >&2; exit 1; }
""" + _GIT_CHECKS + _ROLLBACK_HELPERS + r"""
test "$source_dir" = "$1" || fail 'SDK must use its canonical path'
verify_projects() {
    local actual
    actual=$(python3 -c "$GMS_SDK_PROBE" "$1" "$GMS_SDK_REQUEST") ||
        fail 'SDK repository identity verification failed'
    test "$actual" = "$GMS_SDK_EXPECTED" ||
        fail 'SDK repository identity changed since build creation'
}
verify_projects "$sdk"
mkdir -p -- "$(dirname -- "$receipt_target")" "$(dirname -- "$rollback_file")"
rm -f -- "$rollback_file"
if [ "$mode" = repo ]; then
    (cd "$sdk"; repo forall -e -c 'changes=$(git status --porcelain) && test -z "$changes"') ||
        fail 'SDK has modified or untracked project files'
    test "$(git_at "$sdk/.repo/manifests" rev-parse HEAD)" = "$manifest" ||
        fail 'SDK manifest moved before patch application'
else
    clean "$sdk" || fail 'SDK has modified or untracked files'
    test "$(git_at "$sdk" rev-parse HEAD)" = "$manifest" || fail 'SDK moved before patch application'
fi
GMS_PATCH_RECEIPT_PATH=$receipt_target
GMS_PATCH_ROLLBACK_PATH=$rollback_file
""" + _APPLY_PATCH_SERIES + r"""
if [ "${GMS_KEEP_PATCH:-1}" = 1 ]; then
    rm -f -- "$rollback_file"
fi
"""

_PREPARE_SNAPSHOT += _APPLY_PATCH_SERIES

_PRECHECK_PATCHES = r"""
set -euo pipefail
umask 077
source_dir=$(realpath -e -- "$1")
test "$source_dir" = "$1" || exit 1
shift
patches=("$@")
(( ${#patches[@]} % 5 == 0 )) || exit 1
fail() { printf 'GMS_PATCH_ERROR: %s\n' "$*" >&2; exit 1; }
""" + _GIT_CHECKS + r"""
verify_projects() {
    local actual
    actual=$(python3 -c "$GMS_SDK_PROBE" "$source_dir" "$GMS_SDK_REQUEST") ||
        fail 'SDK repository identity verification failed'
    test "$actual" = "$GMS_SDK_EXPECTED" ||
        fail 'SDK repository identity changed since build creation'
}
verify_projects
# Reclaim only expired, same-user, private directories with a recognized
# marker and an unlocked owner descriptor. Never follow directory symlinks.
python3 - "${TMPDIR:-/tmp}" <<'GMS_PRECHECK_REAP'
import fcntl
import os
import re
import shutil
import stat
import sys
import time

with os.scandir(sys.argv[1]) as entries:
    for entry in entries:
        if not re.fullmatch(r"gms-patch-check\.[A-Za-z0-9]{8}", entry.name):
            continue
        fd = None
        try:
            info = entry.stat(follow_symlinks=False)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o700 or time.time() - info.st_mtime < 3600):
                continue
            fd = os.open(os.path.join(entry.path, ".gms-precheck-lock"), os.O_RDONLY | os.O_NOFOLLOW)
            marker = os.fstat(fd)
            if not stat.S_ISREG(marker.st_mode) or marker.st_uid != os.getuid() or marker.st_nlink != 1:
                continue
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.read(fd, 32) != b"gms-patch-check-v1\n":
                continue
            current = entry.stat(follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                shutil.rmtree(entry.path)
        except OSError:
            continue
        finally:
            if fd is not None:
                os.close(fd)
GMS_PRECHECK_REAP
root=$(mktemp -d "${TMPDIR:-/tmp}/gms-patch-check.XXXXXXXX")
cleanup() { rm -rf -- "$root"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
exec 9>"$root/.gms-precheck-lock"
flock -n 9 || fail 'Unable to hold preflight workspace ownership'
printf 'gms-patch-check-v1\n' >&9
sdk="$root/sdk"
patch_check=1
# Only new refs, index, objects and checkout are private; source objects
# are borrowed read-only via alternates.
while IFS=$'\t' read -r repo_path base; do
    test -n "$repo_path" && test -n "$base" || fail 'Missing verified SDK project path'
    # Manifest projects may be nested; independent checkout paths avoid overlap.
    target="$sdk/$(printf '%s' "$repo_path" | sha256sum | cut -d ' ' -f1)"
    mkdir -p -- "$(dirname -- "$target")"
    git -c core.hooksPath=/dev/null clone --shared --no-checkout -- "$source_dir/$repo_path" "$target" >&2 ||
        fail 'Unable to create isolated project for compatibility check'
    git_at "$target" checkout --detach "$base" >&2 ||
        fail 'Unable to checkout pinned SDK base'
done < <(python3 -c 'import json,sys; print("\n".join(row["repo_path"]+"\t"+row["base_commit"] for row in json.loads(sys.argv[1])["projects"]))' "$GMS_SDK_EXPECTED")
""" + _APPLY_PATCH_SERIES.replace("trap cleanup_apply_failure EXIT\n", "").replace("trap - EXIT\n", "") + r"""
verify_projects
cat -- "$root/.gms_ats_source"
"""
