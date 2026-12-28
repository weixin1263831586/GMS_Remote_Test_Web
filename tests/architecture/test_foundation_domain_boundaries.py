"""Parameterized architecture boundary tests for consolidated ``foundation.*`` subpackages."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.architecture._import_refs import module_names


REPO_ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_PREFIXES = ("features", "worker", "controller", "bootstrap")

DOMAIN_SPECS: tuple[tuple[str, int, tuple[str, ...]], ...] = (
    (
        "agent_runtime",
        1,
        (
            "features/kkagent/errors.py",
            "features/kkagent/process.py",
            "features/kkagent/sandbox.py",
            "features/kkagent/session.py",
            "features/kkagent/trace.py",
        ),
    ),
    (
        "aoa",
        1,
        (
            "foundation/aoa_calibration.py",
            "foundation/aoa_certification.py",
            "foundation/aoa_display.py",
            "foundation/aoa_hid_mode.py",
            "foundation/aoa_profile.py",
            "foundation/aoa_recovery_policy.py",
            "foundation/aoa_semantics.py",
        ),
    ),
    (
        "auth",
        1,
        (
            "features/auth/constants.py",
            "features/auth/timestamps.py",
            "features/auth/rate_limit.py",
            "features/auth/approval_tokens.py",
            "foundation/auth/timestamps.py",
        ),
    ),
    (
        "diagnosis",
        7,
        (
            "foundation/diagnosis_evidence.py",
            "foundation/diagnosis_gate.py",
            "foundation/diagnosis_read_model.py",
            "foundation/diagnosis_version.py",
            "features/diagnosis/repository.py",
            "features/diagnosis/service.py",
        ),
    ),
    (
        "documents",
        1,
        (
            "foundation/document_parser.py",
            "foundation/document_progress.py",
            "foundation/pdf_table_fidelity.py",
            "foundation/pdf_native_fidelity.py",
        ),
    ),
    (
        "ports",
        1,
        (
            "foundation/cluster_port.py",
            "foundation/cluster_contracts.py",
            "foundation/automation_port.py",
            "foundation/devices_port.py",
            "foundation/ops_port.py",
            "foundation/system_event_port.py",
        ),
    ),
    (
        "retrieval",
        11,
        (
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
        ),
    ),
    (
        "task_runtime",
        1,
        (
            "foundation/task_mirror.py",
            "foundation/job_env.py",
            "foundation/execution_spec.py",
            "foundation/tasks.py",
            "foundation/task_execution.py",
            "foundation/task_lifecycle.py",
            "foundation/task_progress.py",
            "foundation/task_registry.py",
        ),
    ),
    (
        "transfer",
        1,
        (
            "foundation/uploads.py",
            "foundation/artifact_commit.py",
        ),
    ),
)


def _iter_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imports.append(node.module)
    return imports


@pytest.mark.parametrize(
    ("subpackage", "min_files", "_retired"),
    DOMAIN_SPECS,
    ids=[spec[0] for spec in DOMAIN_SPECS],
)
def test_foundation_subpackage_has_no_upward_imports(
    subpackage: str, min_files: int, _retired: tuple[str, ...]
) -> None:
    pkg_dir = REPO_ROOT / "foundation" / subpackage
    py_files = sorted(pkg_dir.rglob("*.py"))
    assert len(py_files) >= min_files, f"foundation/{subpackage} expected >= {min_files} files"
    violations: list[str] = []
    for py_file in py_files:
        for mod in _iter_imports(py_file):
            if mod == "features" or any(mod == p or mod.startswith(f"{p}.") for p in FORBIDDEN_PREFIXES):
                violations.append(f"{py_file.relative_to(REPO_ROOT)} imports {mod}")
    assert not violations, f"Upward imports in foundation/{subpackage}:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    ("subpackage", "_min_files", "retired"),
    DOMAIN_SPECS,
    ids=[spec[0] for spec in DOMAIN_SPECS],
)
def test_foundation_subpackage_legacy_shims_are_retired(
    subpackage: str, _min_files: int, retired: tuple[str, ...]
) -> None:
    remaining = [p for p in retired if (REPO_ROOT / p).exists()]
    assert not remaining, f"Retired {subpackage} shims still present: {remaining}"


def test_features_never_import_worker_aoa() -> None:
    offenders: list[str] = []
    for path in sorted((REPO_ROOT / "features").rglob("*.py")):
        relative = path.relative_to(REPO_ROOT).as_posix()
        if "/tests/" in relative or "__pycache__" in relative:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        package = ".".join(path.relative_to(REPO_ROOT).parent.parts)
        bad = sorted(mod for mod in module_names(tree, package) if mod.startswith("worker.aoa"))
        if bad:
            offenders.append(f"{relative}: {bad}")
    assert not offenders, f"features/ must not import worker.aoa*: {offenders}"
