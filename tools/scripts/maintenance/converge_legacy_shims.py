#!/usr/bin/env python3
"""Converge all legacy compatibility shims to canonical ``foundation/*`` modules.

Default mode is ``--dry-run`` (read-only audit). Pass ``--apply`` to:
  1. Promote ``foundation/pdf_native_fidelity.py`` into ``foundation/documents/pdf_native_fidelity.py``
     (eliminating the reverse shim).
  2. Rewrite all Python imports and string-based patch targets across the repository
     from the 41 legacy shim module paths to their canonical ``foundation/*`` paths.
  3. Upgrade the 6 ``tests/architecture/test_*_boundary.py`` gates so they enforce
     that retired legacy shim files remain absent instead of asserting module identity.
  4. Remove the retired shim files (and hollow ``features/retrieval/`` &
     ``features/diagnosis/`` directories) via ``git rm -f``.
  5. Optionally clean untracked root clutter files when ``--clean-root`` is set.
  6. Run ``ruff check --fix .`` and architecture gate tests.
"""

from __future__ import annotations

import argparse
import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


ROOT = find_repo_root()
SELF_REL = Path(__file__).resolve().relative_to(ROOT).as_posix()

# Ordered longest-prefix-first when compiling regex replacements.
SHIM_MODULE_MAP: dict[str, str] = {
    # 1. features/retrieval/ (11 files, hollow feature dir)
    "features.retrieval.claim_values": "foundation.retrieval.claim_values",
    "features.retrieval.conflicts": "foundation.retrieval.conflicts",
    "features.retrieval.evidence": "foundation.retrieval.evidence",
    "features.retrieval.grounded_answer": "foundation.retrieval.grounded_answer",
    "features.retrieval.intelligence": "foundation.retrieval.intelligence",
    "features.retrieval.passages": "foundation.retrieval.passages",
    "features.retrieval.semantic": "foundation.retrieval.semantic",
    "features.retrieval.service": "foundation.retrieval.service",
    "features.retrieval.structure": "foundation.retrieval.structure",
    "features.retrieval.understanding": "foundation.retrieval.understanding",
    "features.retrieval": "foundation.retrieval",
    # 2. foundation/aoa_*.py (7 files)
    "foundation.aoa_calibration": "foundation.aoa.calibration",
    "foundation.aoa_certification": "foundation.aoa.certification",
    "foundation.aoa_display": "foundation.aoa.display",
    "foundation.aoa_hid_mode": "foundation.aoa.hid_mode",
    "foundation.aoa_profile": "foundation.aoa.profile",
    "foundation.aoa_recovery_policy": "foundation.aoa.recovery_policy",
    "foundation.aoa_semantics": "foundation.aoa.semantics",
    # 3. diagnosis shims (4 flat + 3 hollow feature dir)
    "foundation.diagnosis_evidence": "foundation.diagnosis.evidence",
    "foundation.diagnosis_gate": "foundation.diagnosis.gate",
    "foundation.diagnosis_read_model": "foundation.diagnosis.read_model",
    "foundation.diagnosis_version": "foundation.diagnosis.version",
    "features.diagnosis.repository": "foundation.diagnosis.repository",
    "features.diagnosis.service": "foundation.diagnosis.service",
    "features.diagnosis": "foundation.diagnosis",
    # 4. foundation/documents shims (4 files, after promoting pdf_native_fidelity)
    "foundation.document_parser": "foundation.documents.parser",
    "foundation.document_progress": "foundation.documents.progress",
    "foundation.pdf_table_fidelity": "foundation.documents.pdf_table_fidelity",
    "foundation.pdf_native_fidelity": "foundation.documents.pdf_native_fidelity",
    # 5. features/kkagent pure shims (4 files)
    "features.kkagent.errors": "foundation.agent_runtime.errors",
    "features.kkagent.process": "foundation.agent_runtime.process",
    "features.kkagent.trace": "foundation.agent_runtime.trace",
    "features.kkagent.health": "foundation.ai",
    # 6. features/auth pure shims (4 files)
    "features.auth.constants": "foundation.auth.constants",
    "features.auth.timestamps": "foundation.auth.timestamps",
    "features.auth.rate_limit": "foundation.auth.rate_limit",
    "features.auth.approval_tokens": "foundation.auth.approval_tokens",
    # 7. foundation/ai_runtime.py (1 file)
    "foundation.ai_runtime": "foundation.ai",
    # 8. adb / transfer / ports / ssh_runtime / pdf_llm_repair shims
    "worker.adb_proxy": "foundation.adb.proxy",
    "foundation.adb_binary": "foundation.adb.binary",
    "foundation.adb_suppression": "foundation.adb.suppression",
    "foundation.artifact_commit": "foundation.transfer.artifact_commit",
    "foundation.uploads": "foundation.transfer.uploads",
    "foundation.cluster_contracts": "foundation.ports.cluster_contracts",
    "foundation.cluster_port": "foundation.ports.cluster",
    "foundation.pdf_llm_repair": "foundation.documents.pdf_llm_repair",
    "foundation.execution_spec": "foundation.task_runtime.execution_spec",
    "foundation.job_env": "foundation.task_runtime.job_env",
    "foundation.task_mirror": "foundation.task_runtime.mirror",
    "foundation.ssh": "foundation.ssh_runtime.client",
    "foundation.ssh_connection": "foundation.ssh_runtime.connection",
    "foundation.ssh_executor": "foundation.ssh_runtime.executor",
    "foundation.ssh_pool": "foundation.ssh_runtime.pool",
    "foundation.ssh_security": "foundation.ssh_runtime.security",
    # 9. remaining ports & task_runtime shims
    "foundation.automation_port": "foundation.ports.automation",
    "foundation.devices_port": "foundation.ports.devices",
    "foundation.ops_port": "foundation.ports.ops",
    "foundation.system_event_port": "foundation.ports.system_event",
    "foundation.tasks": "foundation.task_runtime.tasks",
    "foundation.task_execution": "foundation.task_runtime.execution",
    "foundation.task_lifecycle": "foundation.task_runtime.lifecycle",
    "foundation.task_progress": "foundation.task_runtime.progress",
    "foundation.task_registry": "foundation.task_runtime.registry",
}

RETIRED_SHIM_FILES: tuple[str, ...] = (
    # features/retrieval/
    "features/retrieval/__init__.py",
    "features/retrieval/claim_values.py",
    "features/retrieval/conflicts.py",
    "features/retrieval/evidence.py",
    "features/retrieval/grounded_answer.py",
    "features/retrieval/intelligence.py",
    "features/retrieval/passages.py",
    "features/retrieval/semantic.py",
    "features/retrieval/service.py",
    "features/retrieval/structure.py",
    "features/retrieval/understanding.py",
    # foundation/aoa_*.py
    "foundation/aoa_calibration.py",
    "foundation/aoa_certification.py",
    "foundation/aoa_display.py",
    "foundation/aoa_hid_mode.py",
    "foundation/aoa_profile.py",
    "foundation/aoa_recovery_policy.py",
    "foundation/aoa_semantics.py",
    # diagnosis
    "foundation/diagnosis_evidence.py",
    "foundation/diagnosis_gate.py",
    "foundation/diagnosis_read_model.py",
    "foundation/diagnosis_version.py",
    "features/diagnosis/__init__.py",
    "features/diagnosis/repository.py",
    "features/diagnosis/service.py",
    # documents
    "foundation/document_parser.py",
    "foundation/document_progress.py",
    "foundation/pdf_table_fidelity.py",
    "foundation/pdf_native_fidelity.py",
    # kkagent pure shims
    "features/kkagent/errors.py",
    "features/kkagent/process.py",
    "features/kkagent/trace.py",
    "features/kkagent/health.py",
    # auth pure shims
    "features/auth/constants.py",
    "features/auth/timestamps.py",
    "features/auth/rate_limit.py",
    "features/auth/approval_tokens.py",
    # ai_runtime + adb + transfer + ports + ssh_runtime + pdf_llm_repair shims
    "foundation/ai_runtime.py",
    "worker/adb_proxy.py",
    "foundation/adb_binary.py",
    "foundation/adb_suppression.py",
    "foundation/artifact_commit.py",
    "foundation/uploads.py",
    "foundation/cluster_contracts.py",
    "foundation/cluster_port.py",
    "foundation/pdf_llm_repair.py",
    "foundation/execution_spec.py",
    "foundation/job_env.py",
    "foundation/task_mirror.py",
    "foundation/ssh.py",
    "foundation/ssh_connection.py",
    "foundation/ssh_executor.py",
    "foundation/ssh_pool.py",
    "foundation/ssh_security.py",
    # remaining ports & task_runtime shims
    "foundation/automation_port.py",
    "foundation/devices_port.py",
    "foundation/ops_port.py",
    "foundation/system_event_port.py",
    "foundation/tasks.py",
    "foundation/task_execution.py",
    "foundation/task_lifecycle.py",
    "foundation/task_progress.py",
    "foundation/task_registry.py",
)

ROOT_CLUTTER_PATHS: tuple[str, ...] = (
    "Android_GMS_Developer_Guide_CN.md",
    "Rockchip_User_Guide_Android_GMS_Configuration_CN-20261110.pdf",
    "kkagent-methodology-skills-20261207",
)

SCAN_DIRS: tuple[str, ...] = (
    "agent",
    "bootstrap",
    "features",
    "foundation",
    "scripts",
    "tests",
    "tools",
    "worker",
)

BOUNDARY_TEST_FILES: tuple[str, ...] = (
    "tests/architecture/test_aoa_boundary.py",
    "tests/architecture/test_diagnosis_boundary.py",
    "tests/architecture/test_retrieval_boundary.py",
    "tests/architecture/test_documents_boundary.py",
    "tests/architecture/test_agent_runtime_boundary.py",
    "tests/architecture/test_auth_boundary.py",
    "tests/architecture/test_ports_boundary.py",
    "tests/architecture/test_task_runtime_boundary.py",
)


def _compile_rewriter() -> re.Pattern[str]:
    ordered = sorted(SHIM_MODULE_MAP, key=len, reverse=True)
    escaped = "|".join(re.escape(m) for m in ordered)
    # Match exact dotted module paths (not preceded/followed by identifier chars).
    return re.compile(rf"(?<![A-Za-z0-9_.])({escaped})(?![A-Za-z0-9_])")


def _iter_python_files() -> list[Path]:
    retired_set = set(RETIRED_SHIM_FILES) | set(BOUNDARY_TEST_FILES) | {SELF_REL}
    files: list[Path] = []
    for path in sorted(ROOT.glob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel not in retired_set:
            files.append(path)
    for dirname in SCAN_DIRS:
        base = ROOT / dirname
        if not base.exists():
            continue
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or rel in retired_set:
                continue
            files.append(path)
    return files


def _promote_pdf_native_fidelity(apply: bool) -> bool:
    legacy = ROOT / "foundation" / "pdf_native_fidelity.py"
    canonical = ROOT / "foundation" / "documents" / "pdf_native_fidelity.py"
    if not legacy.exists() or not canonical.exists():
        return False
    legacy_lines = legacy.read_text(encoding="utf-8").splitlines()
    canonical_lines = canonical.read_text(encoding="utf-8").splitlines()
    if len(legacy_lines) > 50 and len(canonical_lines) <= 20:
        print(f"[promote] {legacy.relative_to(ROOT)} ({len(legacy_lines)} lines) -> {canonical.relative_to(ROOT)}")
        if apply:
            canonical.write_text(legacy.read_text(encoding="utf-8"), encoding="utf-8")
        return True
    return False


def _resolve_import_from_base(path: Path, level: int) -> list[str] | None:
    """Resolve the package parts for an ``ast.ImportFrom`` at ``path``."""
    pkg_parts = list(path.relative_to(ROOT).parent.parts)
    if level == 0:
        return []
    up = level - 1
    if up > len(pkg_parts):
        return None
    return pkg_parts[: len(pkg_parts) - up] if up else pkg_parts


def _format_aliases(aliases: list[ast.alias]) -> str:
    return ", ".join(f"{a.name} as {a.asname}" if a.asname else a.name for a in aliases)


def _rewrite_parent_imports(source: str, path: Path) -> str:
    """Rewrite absolute and relative ``from ... import ...`` statements via AST."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source

    edits: list[tuple[int, int, list[str]]] = []
    lines = source.splitlines(keepends=True)

    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.lineno is None or node.end_lineno is None:
            continue

        base_parts = _resolve_import_from_base(path, node.level)
        if base_parts is None:
            continue

        if node.level == 0:
            resolved_mod = node.module or ""
        else:
            mod_parts = node.module.split(".") if node.module else []
            resolved_mod = ".".join([*base_parts, *mod_parts])

        first_line = lines[node.lineno - 1]
        indent = first_line[: len(first_line) - len(first_line.lstrip(" \t"))]
        newline = "\r\n" if first_line.endswith("\r\n") else "\n"

        # Case 1: relative import whose module itself is a retired shim
        # e.g. ``from .constants import AGENT_ROLE`` in ``features/auth/authority.py``
        if node.level > 0 and resolved_mod in SHIM_MODULE_MAP:
            target = SHIM_MODULE_MAP[resolved_mod]
            new_lines = [f"{indent}from {target} import {_format_aliases(node.names)}{newline}"]
            edits.append((node.lineno, node.end_lineno, new_lines))
            continue

        # Case 2: absolute or relative parent import of a shim submodule
        # e.g. ``from foundation import cluster_port`` or ``from . import constants``
        if not resolved_mod:
            continue

        remaining: list[str] = []
        rewritten: list[str] = []
        matched = False

        for alias in node.names:
            full_mod = f"{resolved_mod}.{alias.name}"
            if full_mod in SHIM_MODULE_MAP:
                matched = True
                target = SHIM_MODULE_MAP[full_mod]
                new_parent, new_leaf = target.rsplit(".", 1)
                bound = alias.asname or alias.name
                if new_leaf == bound:
                    rewritten.append(f"from {new_parent} import {new_leaf}")
                else:
                    rewritten.append(f"from {new_parent} import {new_leaf} as {bound}")
            else:
                remaining.append(f"{alias.name} as {alias.asname}" if alias.asname else alias.name)

        if not matched:
            continue

        new_lines = []
        if remaining:
            orig_from = ("." * node.level) + (node.module or "")
            new_lines.append(f"{indent}from {orig_from} import {', '.join(remaining)}{newline}")
        for stmt in rewritten:
            new_lines.append(f"{indent}{stmt}{newline}")
        edits.append((node.lineno, node.end_lineno, new_lines))

    if not edits:
        return source

    for start_line, end_line, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        lines[start_line - 1 : end_line] = replacement
    return "".join(lines)


def _rewrite_callers(apply: bool) -> list[str]:
    pattern = _compile_rewriter()
    changed: list[str] = []
    for path in _iter_python_files():
        original = path.read_text(encoding="utf-8")
        updated = _rewrite_parent_imports(original, path)
        updated = pattern.sub(lambda m: SHIM_MODULE_MAP[m.group(1)], updated)
        if updated != original:
            rel = path.relative_to(ROOT).as_posix()
            changed.append(rel)
            if apply:
                path.write_text(updated, encoding="utf-8")
    return changed


def _upgrade_boundary_tests(apply: bool) -> list[str]:
    """Replace legacy shim identity checks with retired-shim absence ratchets."""
    updated_files: list[str] = []
    replacements: dict[str, tuple[str, str]] = {
        "tests/architecture/test_aoa_boundary.py": (
            "    def test_legacy_flat_aoa_shims_alias_canonical_modules(self) -> None:",
            "    def test_legacy_flat_aoa_shims_are_retired(self) -> None:\n"
            "        remaining = [\n"
            "            legacy_name\n"
            "            for legacy_name, _ in LEGACY_AOA_MODULES\n"
            "            if (ROOT / (legacy_name.replace('.', '/') + '.py')).exists()\n"
            "        ]\n"
            "        self.assertEqual(remaining, [], f'Retired AOA shims still present: {remaining}')\n",
        ),
        "tests/architecture/test_diagnosis_boundary.py": (
            "def test_legacy_diagnosis_shims_are_thin_identity_aliases():",
            "def test_legacy_diagnosis_shims_are_retired():\n"
            "    remaining = [\n"
            "        legacy_mod\n"
            "        for legacy_mod in LEGACY_SHIM_MAP\n"
            "        if (ROOT / Path(*legacy_mod.split('.')).with_suffix('.py')).exists()\n"
            "    ]\n"
            "    assert not remaining, f'Retired diagnosis shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_retrieval_boundary.py": (
            "def test_legacy_retrieval_shims_are_thin_identity_aliases():",
            "def test_legacy_retrieval_shims_are_retired():\n"
            "    remaining = [\n"
            "        legacy_mod\n"
            "        for legacy_mod in LEGACY_SHIM_MAP\n"
            "        if (ROOT / Path(*legacy_mod.split('.')).with_suffix('.py')).exists()\n"
            "    ]\n"
            "    assert not remaining, f'Retired retrieval shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_documents_boundary.py": (
            "def test_documents_legacy_shims_preserve_module_identity() -> None:",
            "def test_documents_legacy_shims_are_retired() -> None:\n"
            "    retired = (\n"
            "        'foundation/document_parser.py',\n"
            "        'foundation/document_progress.py',\n"
            "        'foundation/pdf_table_fidelity.py',\n"
            "        'foundation/pdf_native_fidelity.py',\n"
            "    )\n"
            "    remaining = [p for p in retired if (REPO_ROOT / p).exists()]\n"
            "    assert not remaining, f'Retired document shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_agent_runtime_boundary.py": (
            "def test_agent_runtime_legacy_shims_preserve_module_identity() -> None:",
            "def test_agent_runtime_legacy_shims_are_retired() -> None:\n"
            "    retired = (\n"
            "        'features/kkagent/errors.py',\n"
            "        'features/kkagent/process.py',\n"
            "        'features/kkagent/trace.py',\n"
            "    )\n"
            "    remaining = [p for p in retired if (REPO_ROOT / p).exists()]\n"
            "    assert not remaining, f'Retired agent_runtime shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_auth_boundary.py": (
            "def test_auth_legacy_shims_preserve_module_identity() -> None:",
            "def test_auth_legacy_shims_are_retired() -> None:\n"
            "    retired = (\n"
            "        'features/auth/constants.py',\n"
            "        'features/auth/timestamps.py',\n"
            "        'features/auth/rate_limit.py',\n"
            "        'features/auth/approval_tokens.py',\n"
            "    )\n"
            "    remaining = [p for p in retired if (REPO_ROOT / p).exists()]\n"
            "    assert not remaining, f'Retired auth shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_ports_boundary.py": (
            "def test_ports_legacy_shims_preserve_module_identity() -> None:",
            "def test_retired_ports_legacy_shims_are_absent() -> None:\n"
            "    retired = (\n"
            "        'foundation/cluster_port.py',\n"
            "        'foundation/cluster_contracts.py',\n"
            "        'foundation/automation_port.py',\n"
            "        'foundation/devices_port.py',\n"
            "        'foundation/ops_port.py',\n"
            "        'foundation/system_event_port.py',\n"
            "    )\n"
            "    remaining = [p for p in retired if (REPO_ROOT / p).exists()]\n"
            "    assert not remaining, f'Retired ports shims still present: {remaining}'\n",
        ),
        "tests/architecture/test_task_runtime_boundary.py": (
            "def test_task_runtime_aliases_preserve_module_identity() -> None:",
            "def test_retired_task_runtime_shims_are_absent() -> None:\n"
            "    retired = (\n"
            "        'foundation/task_mirror.py',\n"
            "        'foundation/job_env.py',\n"
            "        'foundation/execution_spec.py',\n"
            "        'foundation/tasks.py',\n"
            "        'foundation/task_execution.py',\n"
            "        'foundation/task_lifecycle.py',\n"
            "        'foundation/task_progress.py',\n"
            "        'foundation/task_registry.py',\n"
            "    )\n"
            "    remaining = [p for p in retired if (REPO_ROOT / p).exists()]\n"
            "    assert not remaining, f'Retired task_runtime shims still present: {remaining}'\n",
        ),
    }

    for rel, (anchor, new_body) in replacements.items():
        path = ROOT / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        idx = text.find(anchor)
        if idx == -1:
            continue
        tail_idx = text.find('\nif __name__ == "__main__":', idx)
        updated = text[:idx] + new_body + (text[tail_idx:] if tail_idx != -1 else "")
        updated_files.append(rel)
        if apply:
            path.write_text(updated, encoding="utf-8")
    return updated_files


def _remove_retired_shims(apply: bool) -> list[str]:
    existing = [rel for rel in RETIRED_SHIM_FILES if (ROOT / rel).exists()]
    if apply and existing:
        subprocess.run(["git", "rm", "-f", "--ignore-unmatch", *existing], cwd=ROOT, check=True)
        for rel in existing:
            p = ROOT / rel
            if p.exists():
                p.unlink()
        for empty_dir in ("features/retrieval", "features/diagnosis"):
            d = ROOT / empty_dir
            if d.exists() and not any(x.name != "__pycache__" for x in d.iterdir()):
                shutil.rmtree(d, ignore_errors=True)
    return existing


def _clean_root_clutter(apply: bool) -> list[str]:
    existing = [rel for rel in ROOT_CLUTTER_PATHS if (ROOT / rel).exists()]
    if apply:
        for rel in existing:
            target = ROOT / rel
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
    return existing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Apply rewrites and delete retired shims.")
    parser.add_argument("--clean-root", action="store_true", help="Also remove untracked root clutter files.")
    parser.add_argument("--skip-verify", action="store_true", help="Skip ruff & pytest verification after --apply.")
    args = parser.parse_args()

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== Legacy Shim Convergence ({mode}) ===")

    _promote_pdf_native_fidelity(args.apply)
    rewritten = _rewrite_callers(args.apply)
    print(f"[rewrite] {len(rewritten)} Python files referencing legacy shims")
    for rel in rewritten[:25]:
        print(f"  - {rel}")
    if len(rewritten) > 25:
        print(f"  ... and {len(rewritten) - 25} more")

    boundary_updates = _upgrade_boundary_tests(args.apply)
    print(f"[boundary] {len(boundary_updates)} architecture boundary tests to upgrade to absence ratchets")

    retired = _remove_retired_shims(args.apply)
    print(f"[retire] {len(retired)} legacy shim files to remove")

    if args.clean_root:
        clutter = _clean_root_clutter(args.apply)
        print(f"[root-clutter] {len(clutter)} untracked root items: {clutter}")

    if args.apply and not args.skip_verify:
        print("[verify] running ruff check --fix .")
        subprocess.run(["ruff", "check", "--fix", "."], cwd=ROOT, check=False)
        print("[verify] running architecture gate suite")
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests/architecture/test_file_size_rules.py",
                "tests/architecture/test_frontend_size_rules.py",
                "tests/architecture/test_css_reachability.py",
                "tests/architecture/test_dependency_rules.py",
                "tests/architecture/test_feature_dependency_cycles.py",
                *BOUNDARY_TEST_FILES,
            ],
            cwd=ROOT,
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
