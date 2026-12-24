"""Apply and safely roll back Agent-generated unified_diff patches in a build workspace.

Used by the autonomous convergence loop (Breakpoint 2) so approved unified diffs
from ConvergenceService are actually applied to the remote/local SDK source tree
before compilation and deterministically restored on job exit (success, failure,
or cancellation) when keep_patch=False.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

from .executor import BuildExecutionError, PreparedCommand


MAX_CONVERGENCE_PATCHES = 20
MAX_PATCH_DIFF_BYTES = 512 * 1024  # 512 KiB per patch

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_job_segment(job_id: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(job_id or "").strip())[:120]
    return cleaned or "job"


def convergence_patch_receipt_path(job_id: str, workspace: str) -> str:
    """Return external receipt path so SDK git status stays clean."""
    base = workspace.rstrip("/") or "/"
    return str(PurePosixPath(base) / ".gms_build_logs" / f"{_safe_job_segment(job_id)}.conv_receipt.json")


def convergence_patch_rollback_dir(job_id: str, workspace: str) -> str:
    """Return external rollback snapshot directory beside build logs."""
    base = workspace.rstrip("/") or "/"
    return str(PurePosixPath(base) / ".gms_build_logs" / f"{_safe_job_segment(job_id)}.conv_rollback")


def normalize_convergence_patches(patches: Any) -> list[dict[str, Any]]:
    """Validate and normalize an ordered list of unified_diff patch records."""
    if patches is None:
        return []
    if not isinstance(patches, list):
        raise BuildExecutionError("convergence_patches must be a list")
    if len(patches) > MAX_CONVERGENCE_PATCHES:
        raise BuildExecutionError(f"Too many convergence patches (max {MAX_CONVERGENCE_PATCHES})")

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(patches):
        if not isinstance(item, dict):
            raise BuildExecutionError(f"convergence_patches[{idx}] must be an object")
        diff = str(item.get("unified_diff") or "")
        if not diff.strip():
            raise BuildExecutionError(f"convergence_patches[{idx}] is missing unified_diff")
        if "\x00" in diff:
            raise BuildExecutionError(f"convergence_patches[{idx}] contains null bytes")
        raw_bytes = diff.encode("utf-8")
        if len(raw_bytes) > MAX_PATCH_DIFF_BYTES:
            raise BuildExecutionError(
                f"convergence_patches[{idx}] exceeds max size ({MAX_PATCH_DIFF_BYTES} bytes)"
            )
        patch_id = str(item.get("patch_id") or f"conv_patch_{idx + 1}").strip()
        if patch_id in seen_ids:
            raise BuildExecutionError(f"Duplicate convergence patch_id: {patch_id}")
        seen_ids.add(patch_id)
        normalized.append({
            "patch_id": patch_id,
            "iteration_index": int(item.get("iteration_index") or (idx + 1)),
            "summary": str(item.get("summary") or "").strip()[:300],
            "unified_diff": diff,
            "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        })
    return normalized


_APPLY_CONVERGENCE_PATCHES_PY = r"""
import base64
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile

sdk_root = os.path.realpath(sys.argv[1])
receipt_path = sys.argv[2]
rollback_dir = sys.argv[3]
payload_b64 = os.environ.get("GMS_CONVERGENCE_PATCHES_B64", "").strip()
if not payload_b64:
    payload_b64 = sys.stdin.read().strip()
if not payload_b64:
    print("Missing convergence patch payload (stdin or GMS_CONVERGENCE_PATCHES_B64)", file=sys.stderr)
    sys.exit(1)

patches = json.loads(base64.b64decode(payload_b64.encode("ascii")).decode("utf-8"))
if not isinstance(patches, list) or not patches:
    sys.exit(0)

os.makedirs(os.path.dirname(receipt_path), exist_ok=True)
files_backup_dir = os.path.join(rollback_dir, "files")
os.makedirs(files_backup_dir, exist_ok=True)
manifest_file = os.path.join(rollback_dir, "manifest.json")

backed_up = set()
created_files = []


def parse_diff_paths(diff_text):
    paths = []
    for raw in diff_text.splitlines():
        if raw.startswith("+++ ") or raw.startswith("--- "):
            token = raw[4:].split("\t", 1)[0].strip()
            if token == "/dev/null" or not token:
                continue
            if token.startswith("a/") or token.startswith("b/"):
                token = token[2:]
            norm = posixpath.normpath(token)
            if norm.startswith("/") or norm == ".." or norm.startswith("../"):
                raise RuntimeError(f"Unsafe patch target path: {token}")
            if norm not in paths:
                paths.append(norm)
    return paths


def save_manifest():
    with open(manifest_file, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "sdk_root": sdk_root,
                "backed_up": sorted(backed_up),
                "created": sorted(set(created_files)),
            },
            fh,
            ensure_ascii=False,
        )


def rollback_now():
    for rel in reversed(created_files):
        target = os.path.join(sdk_root, rel)
        if os.path.lexists(target):
            os.unlink(target)
    for rel in backed_up:
        src = os.path.join(files_backup_dir, rel)
        dst = os.path.join(sdk_root, rel)
        if os.path.exists(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)


receipts = []
try:
    for entry in patches:
        diff_text = entry["unified_diff"]
        if not diff_text.endswith("\n"):
            diff_text += "\n"
        touched = parse_diff_paths(diff_text)
        if not touched:
            raise RuntimeError(f"Patch {entry['patch_id']} contains no target files")

        for rel in touched:
            abs_target = os.path.realpath(os.path.join(sdk_root, rel))
            if abs_target != sdk_root and not abs_target.startswith(sdk_root + os.sep):
                raise RuntimeError(f"Patch target escapes SDK root: {rel}")
            if rel not in backed_up and rel not in created_files:
                if os.path.exists(abs_target):
                    backup_dst = os.path.join(files_backup_dir, rel)
                    os.makedirs(os.path.dirname(backup_dst), exist_ok=True)
                    shutil.copy2(abs_target, backup_dst)
                    backed_up.add(rel)
                else:
                    created_files.append(rel)
        save_manifest()

        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".patch", delete=False) as tf:
            tf.write(diff_text)
            patch_file = tf.name
        try:
            dry = subprocess.run(
                ["patch", "-p1", "--batch", "--forward", "--dry-run", "-i", patch_file],
                cwd=sdk_root,
                capture_output=True,
                text=True,
            )
            if dry.returncode != 0:
                raise RuntimeError(
                    f"Dry-run failed for patch {entry['patch_id']}: {(dry.stderr or dry.stdout).strip()}"
                )
            apply_res = subprocess.run(
                ["patch", "-p1", "--batch", "--forward", "--no-backup-if-mismatch", "-i", patch_file],
                cwd=sdk_root,
                capture_output=True,
                text=True,
            )
            if apply_res.returncode != 0:
                raise RuntimeError(
                    f"Apply failed for patch {entry['patch_id']}: {(apply_res.stderr or apply_res.stdout).strip()}"
                )
        finally:
            try:
                os.unlink(patch_file)
            except OSError:
                pass

        receipts.append({
            "patch_id": entry["patch_id"],
            "iteration_index": entry.get("iteration_index", 0),
            "summary": entry.get("summary", ""),
            "sha256": entry.get("sha256", ""),
            "touched_files": touched,
        })

    with open(receipt_path, "w", encoding="utf-8") as fh:
        json.dump({"applied_convergence_patches": receipts}, fh, ensure_ascii=False)
    print(f"[convergence-patch] Applied {len(receipts)} patch(es) to {sdk_root}")
except Exception as exc:
    print(f"[convergence-patch] ERROR: {exc}", file=sys.stderr)
    rollback_now()
    shutil.rmtree(rollback_dir, ignore_errors=True)
    sys.exit(1)
""".strip()


_CLEANUP_CONVERGENCE_PATCHES_PY = r"""
import json
import os
import shutil
import sys

rollback_dir = sys.argv[1]
manifest_file = os.path.join(rollback_dir, "manifest.json")
if not os.path.isfile(manifest_file):
    sys.exit(0)

with open(manifest_file, "r", encoding="utf-8") as fh:
    data = json.load(fh)

sdk_root = data.get("sdk_root", "")
files_backup_dir = os.path.join(rollback_dir, "files")

for rel in reversed(data.get("created", [])):
    target = os.path.join(sdk_root, rel)
    if os.path.lexists(target):
        try:
            os.unlink(target)
        except OSError:
            pass

for rel in data.get("backed_up", []):
    src = os.path.join(files_backup_dir, rel)
    dst = os.path.join(sdk_root, rel)
    if os.path.exists(src):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)

shutil.rmtree(rollback_dir, ignore_errors=True)
print(f"[convergence-patch] Restored SDK workspace from {rollback_dir}")
""".strip()


def convergence_patch_cleanup_script(rollback_dir: str) -> str:
    """Build the exit-trap command that restores modified SDK files cleanly."""
    return shlex.join(["python3", "-c", _CLEANUP_CONVERGENCE_PATCHES_PY, rollback_dir])


def prepare_convergence_patch_build(
    prepared: PreparedCommand,
    patches: list[dict[str, Any]],
    *,
    job_id: str,
    keep_patch: bool = False,
) -> PreparedCommand:
    """Wrap a PreparedCommand to apply unified_diff patches and clean up on exit."""
    normalized = normalize_convergence_patches(patches)
    if not normalized:
        return prepared

    sdk = prepared.workspace
    receipt_path = convergence_patch_receipt_path(job_id, sdk)
    rollback_dir = convergence_patch_rollback_dir(job_id, sdk)
    lock_path = prepared.workspace_lock_path or str(
        PurePosixPath(sdk.rstrip("/") or "/") / ".gms_build_logs" / ".gms_inplace_patch.lock"
    )
    payload_b64 = base64.b64encode(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")

    # Pass payload via stdin heredoc instead of an env CLI argument to avoid
    # Linux MAX_ARG_STRLEN (E2BIG) failures when patches exceed ~96 KiB.
    # Base64 output uses [A-Za-z0-9+/=] only, so the underscore delimiter cannot collide.
    heredoc_delim = "__GMS_CONV_PATCH_EOF__"
    py_cmd = shlex.join([
        "python3",
        "-c",
        _APPLY_CONVERGENCE_PATCHES_PY,
        sdk,
        receipt_path,
        rollback_dir,
    ])
    apply_cmd = f"{py_cmd} <<'{heredoc_delim}'\n{payload_b64}\n{heredoc_delim}"
    exit_traps = list(prepared.exit_trap_commands)
    if not keep_patch:
        exit_traps.append(convergence_patch_cleanup_script(rollback_dir))

    return PreparedCommand(
        workspace=prepared.workspace,
        command=prepared.command,
        init_commands=[apply_cmd, *prepared.init_commands],
        artifact_patterns=list(prepared.artifact_patterns),
        exit_trap_commands=exit_traps,
        workspace_lock_path=lock_path,
    )
