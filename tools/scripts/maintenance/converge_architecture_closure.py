#!/usr/bin/env python3
"""Final architecture closure automation for GMS_Remote_Test_Web.

Default mode is ``--dry-run`` (read-only preview). Pass ``--apply`` with one or
more phase flags (or ``--all``) to execute:

  1. ``--retire-hollow-features`` (P0 #2):
     Move ``features/retrieval/tests/*.py`` -> ``tests/unit/retrieval/``,
     ``features/retrieval/README.md`` -> ``foundation/retrieval/README.md``,
     ``features/diagnosis/tests/*.py`` -> ``tests/unit/diagnosis/``,
     remove both hollow directories, update ``.github/workflows/ci.yml``, and
     upgrade ``tests/architecture/test_dependency_rules.py`` to strict absence
     ratchets.

  2. ``--converge-foundation-root`` (P2 #15):
     Move all 64 flat ``foundation/*.py`` modules into 10 domain subpackages
     (``config/``, ``storage/``, ``devices/``, ``net/``, ``proc/``,
     ``security/``, ``web/``, ``observability/``, ``media/``, ``tradefed/``),
     rewrite Python imports, string patch targets, and architecture test path
     references across the repository, and tighten ``allowed_root_modules`` in
     ``tests/architecture/test_dependency_rules.py`` from 64 -> 0.

  3. ``--sync-openapi``:
     Regenerate ``tests/contract/snapshots/openapi.json`` from ``app.app``.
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

ROOT_PY_FILES: tuple[str, ...] = (
    "app.py",
    "conftest.py",
)

# Exact 64 flat foundation/*.py -> destination relative path under foundation/.
FOUNDATION_ROOT_MOVES: dict[str, str] = {
    # config/ (9)
    "config.py": "config/__init__.py",
    "config_paths.py": "config/paths.py",
    "dashboard_config.py": "config/dashboard.py",
    "pinned_runtime.py": "config/pinned_runtime.py",
    "private_config.py": "config/private.py",
    "runtime_config_store.py": "config/runtime_store.py",
    "runtime_contracts.py": "config/runtime_contracts.py",
    "runtime_env.py": "config/runtime_env.py",
    "runtime_settings.py": "config/runtime_settings.py",
    # storage/ (6)
    "archives.py": "storage/archives.py",
    "cache.py": "storage/cache.py",
    "database.py": "storage/database.py",
    "files.py": "storage/files.py",
    "key_cache.py": "storage/key_cache.py",
    "sqlite_store.py": "storage/sqlite_store.py",
    # devices/ (7)
    "device_action_spec.py": "devices/action_spec.py",
    "device_claim_policy.py": "devices/claim_policy.py",
    "device_claims.py": "devices/claims.py",
    "device_locks.py": "devices/locks.py",
    "fastboot_workflow.py": "devices/fastboot_workflow.py",
    "firmware_flash_policy.py": "devices/firmware_flash_policy.py",
    "serial_port.py": "devices/serial_port.py",
    # net/ (8)
    "gms_assistant_url.py": "net/gms_assistant_url.py",
    "networking.py": "net/networking.py",
    "outbound.py": "net/outbound.py",
    "outbound_aiohttp.py": "net/outbound_aiohttp.py",
    "remote_execution.py": "net/remote_execution.py",
    "transport_contract.py": "net/transport_contract.py",
    "transport_policy.py": "net/transport_policy.py",
    "websocket_registry.py": "net/websocket_registry.py",
    # proc/ (6)
    "command_result.py": "proc/command_result.py",
    "host_metrics.py": "proc/host_metrics.py",
    "loop_watchdog.py": "proc/loop_watchdog.py",
    "process_inventory.py": "proc/inventory.py",
    "process_sync.py": "proc/sync.py",
    "processes.py": "proc/processes.py",
    # security/ (5)
    "partner_android.py": "security/partner_android.py",
    "redaction.py": "security/redaction.py",
    "secrets.py": "security/secrets.py",
    "security.py": "security/__init__.py",
    "security_audit.py": "security/audit.py",
    # web/ (8)
    "browser_assets.py": "web/browser_assets.py",
    "error_model.py": "web/error_model.py",
    "errors.py": "web/errors.py",
    "html_tables.py": "web/html_tables.py",
    "request_cancel.py": "web/request_cancel.py",
    "responses.py": "web/responses.py",
    "routing_introspection.py": "web/routing_introspection.py",
    "static_routes.py": "web/static_routes.py",
    # observability/ (7)
    "events.py": "observability/events.py",
    "evidence_delivery.py": "observability/evidence_delivery.py",
    "failure_identity.py": "observability/failure_identity.py",
    "log_setup.py": "observability/log_setup.py",
    "log_slicing.py": "observability/log_slicing.py",
    "policy_evidence.py": "observability/policy_evidence.py",
    "timestamps.py": "observability/timestamps.py",
    # media/ (4)
    "native_tools.py": "media/native_tools.py",
    "novnc.py": "media/novnc.py",
    "product.py": "media/product.py",
    "scrcpy_runtime.py": "media/scrcpy_runtime.py",
    # tradefed/ (4)
    "common_utils.py": "tradefed/common_utils.py",
    "test_execution_options.py": "tradefed/execution_options.py",
    "tradefed_progress.py": "tradefed/progress.py",
    "tradefed_report_type.py": "tradefed/report_type.py",
}


def _module_name(rel_under_foundation: str) -> str:
    stem = rel_under_foundation.removesuffix(".py")
    if stem.endswith("/__init__"):
        stem = stem.removesuffix("/__init__")
    return "foundation." + stem.replace("/", ".")


def _build_module_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for src, dst in FOUNDATION_ROOT_MOVES.items():
        old_mod = _module_name(src)
        new_mod = _module_name(dst)
        if old_mod != new_mod:
            mapping[old_mod] = new_mod
    return mapping


def _build_path_map() -> dict[str, str]:
    return {f"foundation/{src}": f"foundation/{dst}" for src, dst in FOUNDATION_ROOT_MOVES.items()}


def _git_mv(src: Path, dst: Path, *, apply: bool) -> None:
    rel_src = src.relative_to(ROOT).as_posix()
    rel_dst = dst.relative_to(ROOT).as_posix()
    if not src.exists():
        return
    if not apply:
        print(f"  [dry-run] git mv {rel_src} -> {rel_dst}")
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "mv", rel_src, rel_dst], cwd=ROOT, check=True)


def _iter_repo_py_files() -> list[Path]:
    files: list[Path] = []
    for name in ROOT_PY_FILES:
        path = ROOT / name
        if path.is_file():
            files.append(path)
    for base in SCAN_DIRS:
        root_dir = ROOT / base
        if not root_dir.is_dir():
            continue
        for path in sorted(root_dir.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in rel or rel == SELF_REL:
                continue
            files.append(path)
    return files


def retire_hollow_features(*, apply: bool) -> None:
    print("=== Phase 1: Retire Hollow Feature Directories (P0 #2) ===")
    moves: list[tuple[Path, Path]] = []
    ret_readme = ROOT / "features/retrieval/README.md"
    if ret_readme.exists():
        moves.append((ret_readme, ROOT / "foundation/retrieval/README.md"))
    for src in sorted((ROOT / "features/retrieval/tests").glob("*.py")) if (ROOT / "features/retrieval/tests").exists() else []:
        moves.append((src, ROOT / "tests/unit/retrieval" / src.name))
    for src in sorted((ROOT / "features/diagnosis/tests").glob("*.py")) if (ROOT / "features/diagnosis/tests").exists() else []:
        moves.append((src, ROOT / "tests/unit/diagnosis" / src.name))

    print(f"[move] {len(moves)} files from features/{{retrieval,diagnosis}}")
    for src, dst in moves:
        _git_mv(src, dst, apply=apply)

    if apply:
        for hollow in ("features/retrieval", "features/diagnosis"):
            target = ROOT / hollow
            if target.exists():
                shutil.rmtree(target)
                print(f"  [rm] {hollow}/")

    # Update .github/workflows/ci.yml
    ci_path = ROOT / ".github/workflows/ci.yml"
    if ci_path.exists():
        ci_text = ci_path.read_text(encoding="utf-8")
        updated_ci = ci_text.replace(
            "pytest features/diagnosis features/assistant",
            "pytest tests/unit/diagnosis tests/unit/retrieval features/assistant",
        ).replace(
            "features/email features/retrieval features/mcp",
            "features/email features/mcp",
        )
        if updated_ci != ci_text:
            print("[ci] updating .github/workflows/ci.yml test paths")
            if apply:
                ci_path.write_text(updated_ci, encoding="utf-8")

    # Tighten test_dependency_rules.py to strict absence ratchet
    dep_path = ROOT / "tests/architecture/test_dependency_rules.py"
    if dep_path.exists():
        dep_text = dep_path.read_text(encoding="utf-8")
        old_block = """        legacy_prod = [
            str(path.relative_to(ROOT))
            for path in (ROOT / 'features' / 'retrieval').rglob('*.py')
            if 'tests' not in path.relative_to(ROOT).parts
        ]
        self.assertEqual(legacy_prod, [], f'Retired features/retrieval still has production modules: {legacy_prod}')"""
        new_block = """        self.assertFalse(
            (ROOT / 'features' / 'retrieval').exists(),
            'Retired hollow directory features/retrieval must not exist',
        )
        self.assertFalse(
            (ROOT / 'features' / 'diagnosis').exists(),
            'Retired hollow directory features/diagnosis must not exist',
        )"""
        if old_block in dep_text:
            print("[ratchet] upgrading tests/architecture/test_dependency_rules.py to strict directory absence")
            if apply:
                dep_path.write_text(dep_text.replace(old_block, new_block, 1), encoding="utf-8")


def _rewrite_from_foundation_imports(text: str, rel: str, rel_map: dict[str, str]) -> str:
    """Rewrite ``from foundation import <moved>`` and relative equivalents via AST."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return text
    in_foundation_subpkg = rel.startswith("foundation/") and rel.count("/") == 2
    lines = text.splitlines(keepends=True)
    replacements: list[tuple[int, int, list[str]]] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.end_lineno is None:
            continue
        is_abs_foundation = node.level == 0 and node.module == "foundation"
        is_rel_foundation = (
            in_foundation_subpkg
            and node.module is None
            and node.level == 2
        )
        if not (is_abs_foundation or is_rel_foundation):
            continue
        moved_aliases = [
            alias
            for alias in node.names
            if alias.name in rel_map and rel_map[alias.name] != f"foundation.{alias.name}"
        ]
        if not moved_aliases:
            continue

        start_idx = node.lineno - 1
        end_idx = node.end_lineno
        indent_match = re.match(r"^(\s*)", lines[start_idx])
        indent = indent_match.group(1) if indent_match else ""
        kept_aliases = [alias for alias in node.names if alias not in moved_aliases]

        new_lines: list[str] = []
        if kept_aliases:
            kept_str = ", ".join(
                f"{a.name} as {a.asname}" if a.asname else a.name for a in kept_aliases
            )
            prefix = "from foundation import " if is_abs_foundation else f"from {'.' * node.level} import "
            new_lines.append(f"{indent}{prefix}{kept_str}\n")
        for alias in moved_aliases:
            target_mod = rel_map[alias.name]
            pkg, leaf = target_mod.rsplit(".", 1)
            local_name = alias.asname or alias.name
            if leaf == local_name:
                new_lines.append(f"{indent}from {pkg} import {leaf}\n")
            else:
                new_lines.append(f"{indent}from {pkg} import {leaf} as {local_name}\n")
        replacements.append((start_idx, end_idx, new_lines))

    if not replacements:
        return text
    for start_idx, end_idx, new_lines in sorted(replacements, key=lambda item: item[0], reverse=True):
        lines[start_idx:end_idx] = new_lines
    return "".join(lines)


def converge_foundation_root(*, apply: bool) -> None:
    print("=== Phase 2: Converge 64 foundation/ Flat Modules into Subpackages (P2 #15) ===")
    mod_map = _build_module_map()
    path_map = _build_path_map()

    # 1. Create package __init__.py files where not directly filled by a moved module
    subpackages = sorted({dst.split("/", 1)[0] for dst in FOUNDATION_ROOT_MOVES.values()})
    for pkg in subpackages:
        init_path = ROOT / "foundation" / pkg / "__init__.py"
        if not init_path.exists() and f"{pkg}/__init__.py" not in FOUNDATION_ROOT_MOVES.values():
            if apply:
                init_path.parent.mkdir(parents=True, exist_ok=True)
                init_path.write_text(f'"""Consolidated foundation.{pkg} subpackage."""\n', encoding="utf-8")
            else:
                print(f"  [dry-run] create foundation/{pkg}/__init__.py")

    # 2. Move the 64 flat modules
    existing_moves = [
        (ROOT / "foundation" / src, ROOT / "foundation" / dst)
        for src, dst in sorted(FOUNDATION_ROOT_MOVES.items())
        if (ROOT / "foundation" / src).exists()
    ]
    print(f"[move] {len(existing_moves)} flat foundation/*.py modules -> 10 subpackages")
    for src, dst in existing_moves:
        _git_mv(src, dst, apply=apply)

    # 3. Rewrite relative imports inside newly moved foundation/<pkg>/*.py files
    rel_map = {src.removesuffix(".py"): _module_name(dst) for src, dst in FOUNDATION_ROOT_MOVES.items()}
    # Only rewrite double-dot relative imports (from ..<moved>) in subpackages;
    # single-dot imports inside pre-existing subpackages (e.g. foundation/auth/timestamps.py)
    # refer to local siblings.
    moved_dests = {f"foundation/{dst}" for dst in FOUNDATION_ROOT_MOVES.values()}
    single_dot_pattern = re.compile(
        r"^(\s*from\s+)\.(" + "|".join(sorted(rel_map, key=len, reverse=True)) + r")\b",
        re.MULTILINE,
    )
    double_dot_pattern = re.compile(
        r"^(\s*from\s+)\.\.(" + "|".join(sorted(rel_map, key=len, reverse=True)) + r")\b",
        re.MULTILINE,
    )

    # 4. Rewrite dotted module references and repo-relative path strings across repo
    mod_pattern = re.compile(
        r"\b(" + "|".join(re.escape(k) for k in sorted(mod_map, key=len, reverse=True)) + r")\b"
    )
    path_pattern = re.compile(
        r"(" + "|".join(re.escape(k) for k in sorted(path_map, key=len, reverse=True)) + r")"
    )

    changed_files: list[str] = []
    for path in _iter_repo_py_files():
        rel = path.relative_to(ROOT).as_posix()
        text = path.read_text(encoding="utf-8")
        updated = text
        if rel in moved_dests:
            updated = single_dot_pattern.sub(lambda m: f"{m.group(1)}{rel_map[m.group(2)]}", updated)
        if rel.startswith("foundation/") and rel.count("/") == 2:
            updated = double_dot_pattern.sub(lambda m: f"{m.group(1)}{rel_map[m.group(2)]}", updated)
        updated = _rewrite_from_foundation_imports(updated, rel, rel_map)
        updated = mod_pattern.sub(lambda m: mod_map[m.group(1)], updated)
        updated = path_pattern.sub(lambda m: path_map[m.group(1)], updated)
        if updated != text:
            changed_files.append(rel)
            if apply:
                path.write_text(updated, encoding="utf-8")
    print(f"[rewrite] {len(changed_files)} Python files updated")

    # 5. Tighten allowed_root_modules in test_dependency_rules.py -> empty frozenset()
    dep_path = ROOT / "tests/architecture/test_dependency_rules.py"
    if dep_path.exists():
        dep_text = dep_path.read_text(encoding="utf-8")
        tightened = re.sub(
            r"allowed_root_modules = frozenset\(\{.*?\}\)",
            "allowed_root_modules: frozenset[str] = frozenset()",
            dep_text,
            count=1,
            flags=re.DOTALL,
        )
        if tightened != dep_text:
            print("[ratchet] shrinking allowed_root_modules in test_dependency_rules.py (64 -> 0)")
            if apply:
                dep_path.write_text(tightened, encoding="utf-8")


def sync_openapi(*, apply: bool) -> None:
    print("=== Phase 3: Sync Frozen OpenAPI Snapshot ===")
    if not apply:
        print("  [dry-run] would regenerate tests/contract/snapshots/openapi.json")
        return
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from app import app; from tests.contract.snapshot_tools import normalized_openapi, write_json; "
            "write_json('openapi.json', normalized_openapi(app))",
        ],
        cwd=ROOT,
        check=True,
    )
    print("  [ok] tests/contract/snapshots/openapi.json refreshed")


def main() -> int:
    parser = argparse.ArgumentParser(description="Execute remaining GMS_Remote_Test_Web architecture closure phases.")
    parser.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run)")
    parser.add_argument("--all", action="store_true", help="Run all 3 phases")
    parser.add_argument("--retire-hollow-features", action="store_true", help="Retire hollow features/retrieval & features/diagnosis")
    parser.add_argument("--converge-foundation-root", action="store_true", help="Move 64 flat foundation/*.py into domain subpackages")
    parser.add_argument("--sync-openapi", action="store_true", help="Refresh frozen openapi.json contract snapshot")
    args = parser.parse_args()

    do_hollow = args.all or args.retire_hollow_features
    do_foundation = args.all or args.converge_foundation_root
    do_openapi = args.all or args.sync_openapi
    if not (do_hollow or do_foundation or do_openapi):
        do_hollow = do_foundation = do_openapi = True

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"=== Architecture Closure ({mode}) ===")
    if do_hollow:
        retire_hollow_features(apply=args.apply)
    if do_foundation:
        converge_foundation_root(apply=args.apply)
    if do_openapi:
        sync_openapi(apply=args.apply)

    if args.apply:
        print("=== Verify: ruff check --fix . ===")
        subprocess.run(["ruff", "check", "--fix", "."], cwd=ROOT, check=True)
        print("=== Verify: architecture & contract gates ===")
        subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "tests/architecture/", "tests/contract/test_api_contract.py"],
            cwd=ROOT,
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
