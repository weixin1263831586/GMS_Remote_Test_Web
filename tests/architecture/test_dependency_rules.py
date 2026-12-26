import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path

from tests.architecture._import_refs import module_names


ROOT = Path(__file__).resolve().parents[2]


def resolved_module(path: Path, node: ast.ImportFrom) -> str | None:
    """Resolve ``ImportFrom`` to a dotted name, including relative imports.

    ``level`` is counted from the package that contains the module.
    ``features/foo/bar.py`` is package ``features.foo``; its
    ``__init__.py`` is package ``features.foo``. ``from ..redmine.internal``
    in ``features/foo/bar.py`` is ``features.redmine.internal``.
    """
    if node.level <= 0:
        return node.module
    package = ".".join(path.relative_to(ROOT).parent.parts)
    try:
        return resolve_name("." * node.level + (node.module or ""), package)
    except ImportError:
        return None


def imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'))
    relative = path.relative_to(ROOT)
    return module_names(tree, ".".join(relative.parent.parts), include_dynamic="tests" not in relative.parts)


def imported_symbols(path: Path) -> list[tuple[str, str]]:
    """Return ``(module, symbol_name)`` pairs for every ``from X import Y``."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    result: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = resolved_module(path, node)
            if not module:
                continue
            for alias in node.names:
                result.append((module, alias.name))
    return result


class DependencyRuleTests(unittest.TestCase):
    def test_retrieval_is_independent_of_business_features(self):
        self.assertFalse(
            (ROOT / 'features' / 'retrieval').exists(),
            'Retired hollow directory features/retrieval must not exist',
        )
        self.assertFalse(
            (ROOT / 'features' / 'diagnosis').exists(),
            'Retired hollow directory features/diagnosis must not exist',
        )
        checked = 0
        offenders = []
        for path in (ROOT / 'foundation' / 'retrieval').rglob('*.py'):
            if 'tests' in path.relative_to(ROOT).parts:
                continue
            checked += 1
            for name in imports(path):
                if name == 'features' or name.startswith('features.') or name == 'bootstrap' or name.startswith('bootstrap.'):
                    offenders.append((str(path.relative_to(ROOT)), name))
        self.assertGreater(checked, 0, 'foundation/retrieval must contain production modules to verify')
        self.assertEqual(offenders, [])

    def test_foundation_never_imports_features(self):
        offenders = []
        for path in (ROOT / 'foundation').rglob('*.py'):
            bad = sorted(
                name
                for name in imports(path)
                if name == 'features' or name.startswith('features.')
            )
            if bad:
                offenders.append((str(path.relative_to(ROOT)), bad))
        self.assertEqual(offenders, [])

    def test_features_never_import_other_feature_internals(self):
        offenders = []
        for path in (ROOT / 'features').rglob('*.py'):
            # Internal test fixtures may construct another feature's repository;
            # production modules must still respect the typed port boundary.
            if 'tests' in path.relative_to(ROOT / 'features').parts:
                continue
            feature = path.relative_to(ROOT / 'features').parts[0]
            for name in imports(path):
                if not name.startswith('features.'):
                    continue
                parts = name.split('.')
                if (
                    len(parts) >= 3
                    and parts[1] != feature
                ):
                    offenders.append((str(path.relative_to(ROOT)), name))
        self.assertEqual(offenders, [])

    def test_new_code_does_not_import_old_packages(self):
        offenders = []
        for base in ('bootstrap', 'foundation', 'features', 'worker'):
            for path in (ROOT / base).rglob('*.py'):
                relative = str(path.relative_to(ROOT))
                bad = sorted(
                    name
                    for name in imports(path)
                    if name in {'core', 'routers', 'modules', 'workflows', 'scripts_local'}
                    or name.startswith(('core.', 'routers.', 'modules.', 'workflows.', 'scripts_local.'))
                )
                if bad:
                    offenders.append((relative, bad))
        self.assertEqual(offenders, [])

    def test_never_import_private_symbols_across_features(self):
        """``_``-prefixed names must not leak across feature boundaries.

        Symbols like ``_helper`` are package-private.  Importing them from
        another feature (or from ``bootstrap``) couples consumers to internal
        implementation details.  If a name is needed externally, drop the
        underscore and re-export it from the feature package.
        """
        offenders = []
        for base in ('features', 'bootstrap'):
            for path in (ROOT / base).rglob('*.py'):
                relative = str(path.relative_to(ROOT))
                if '/tests/' in relative or '__pycache__' in relative:
                    continue
                current_feature = None
                parts_path = path.relative_to(ROOT).parts
                if parts_path[0] == 'features' and len(parts_path) > 1:
                    current_feature = parts_path[1]
                for module, symbol in imported_symbols(path):
                    if not module.startswith('features.'):
                        continue
                    mod_parts = module.split('.')
                    target_feature = mod_parts[1] if len(mod_parts) >= 2 else None
                    if target_feature == current_feature:
                        continue
                    if symbol.startswith('_'):
                        offenders.append((relative, f'from {module} import {symbol}'))
        self.assertEqual(offenders, [])

    def test_bootstrap_never_imports_foundation_private_symbols(self):
        """``bootstrap`` may only use foundation's public API surface.

        ``foundation.security.secrets._load_key`` style imports couple the composition
        root to implementation details; if a capability is needed, foundation
        must expose it (e.g. ``derive_application_key``).
        """
        offenders = []
        for path in (ROOT / 'bootstrap').rglob('*.py'):
            relative = str(path.relative_to(ROOT))
            if '__pycache__' in relative:
                continue
            for module, symbol in imported_symbols(path):
                if module.startswith('foundation.') and symbol.startswith('_'):
                    offenders.append((relative, f'from {module} import {symbol}'))
        self.assertEqual(offenders, [])

    def test_features_never_import_app_or_bootstrap(self):
        """Domain features must never reverse-depend on the composition root (app/bootstrap)."""
        offenders = []
        for path in (ROOT / 'features').rglob('*.py'):
            relative = str(path.relative_to(ROOT))
            if '/tests/' in relative or '__pycache__' in relative:
                continue
            bad = sorted(
                name
                for name in imports(path)
                if name in {'app', 'bootstrap'} or name.startswith(('app.', 'bootstrap.'))
            )
            if bad:
                offenders.append((relative, bad))
        self.assertEqual(offenders, [])

    def test_cluster_port_registration_is_restricted_to_owner_and_bootstrap(self):
        offenders = []
        allowed = {
            'features/cluster/__init__.py',
            'bootstrap/lifecycle.py',
        }
        for base in ('features', 'foundation', 'worker', 'bootstrap'):
            for path in (ROOT / base).rglob('*.py'):
                relative = str(path.relative_to(ROOT))
                if '/tests/' in relative or '__pycache__' in relative or relative in allowed:
                    continue
                for module, symbol in imported_symbols(path):
                    if module == 'foundation.ports.cluster' and symbol.startswith('register_'):
                        offenders.append((relative, symbol))
        self.assertEqual(offenders, [])

    def test_cluster_port_does_not_read_repository_storage(self):
        text = (ROOT / 'foundation' / 'ports' / 'cluster.py').read_text(encoding='utf-8')
        self.assertNotIn('repository.db_path', text)
        self.assertNotIn('repository.claims', text)
        self.assertNotIn('def db_path', text)

    def test_cluster_port_exposes_no_public_repository_contract(self):
        """Port 只发布能力函数；Repository 契约本体会强迫业务依赖存储细节。"""
        port_path = ROOT / 'foundation' / 'ports' / 'cluster.py'
        text = port_path.read_text(encoding='utf-8')
        tree = ast.parse(text)
        public_names = {
            node.name for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith('_')
        }
        leaked = sorted(name for name in public_names if 'Repository' in name)
        self.assertEqual(leaked, [], f'cluster_port leaked storage contracts: {leaked}')
        contract_path = ROOT / 'foundation' / 'ports' / 'cluster_contracts.py'
        contract_tree = ast.parse(contract_path.read_text(encoding='utf-8'))
        self.assertIn(
            ('foundation.ports.cluster_contracts', 'ClusterServiceContract'),
            imported_symbols(port_path),
        )
        service_contract = next(
            node for node in contract_tree.body
            if isinstance(node, ast.ClassDef) and node.name == 'ClusterServiceContract'
        )
        attributes = {
            node.name for node in service_contract.body
            if isinstance(node, ast.FunctionDef) and any(
                isinstance(decorator, ast.Name) and decorator.id == 'property'
                for decorator in node.decorator_list
            )
        }
        self.assertNotIn('repository', attributes)
        # ``claims`` publishes ``foundation.devices.claims.DeviceClaimRegistry``,
        # a foundation contract rather than cluster storage, so it stays.
        claims_property = next(
            node for node in service_contract.body
            if isinstance(node, ast.FunctionDef) and node.name == 'claims'
        )
        self.assertIsInstance(claims_property.returns, ast.Name)
        self.assertEqual(claims_property.returns.id, 'DeviceClaimRegistry')

    def test_cluster_repository_is_not_exported_as_public_feature_api(self):
        """Business consumers must not obtain Cluster storage from the package."""
        path = ROOT / 'features' / 'cluster' / '__init__.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        imports_from_storage = [
            node for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and node.level == 1 and node.module == 'repository'
        ]
        self.assertEqual(imports_from_storage, [])
        exports = [
            item.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name) and target.id == '__all__'
            and isinstance(node.value, (ast.List, ast.Tuple))
            for item in node.value.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
        self.assertNotIn('ClusterRepository', exports)

    def test_cluster_repository_never_imports_device_executor(self):
        """Repository recovery and claim rollback must not depend on execution."""
        offenders = []
        for path in (ROOT / 'features' / 'cluster' / 'repository').rglob('*.py'):
            for module in imports(path):
                if module == 'features.cluster.device_operations' or module.startswith(
                    'features.cluster.device_operations.'
                ):
                    offenders.append((str(path.relative_to(ROOT)), module))
        self.assertEqual(offenders, [], f'Cluster repository imported executor: {offenders}')

    def test_business_features_do_not_reach_cluster_repository(self):
        """跨业务访问集群存储只能经 foundation.ports.cluster 的能力函数。

        门禁用 AST 而非字符串搜索：注释和文档里提到 ``repository`` 是允许的，
        真正的属性读取 ``<expr>.repository`` 才是越界依赖。
        """
        offenders = []
        for base in ('features', 'foundation', 'worker'):
            for path in (ROOT / base).rglob('*.py'):
                relative = path.relative_to(ROOT).as_posix()
                if '/tests/' in relative or '__pycache__' in relative:
                    continue
                if relative.startswith('features/cluster/'):
                    continue
                for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                    if (
                        isinstance(node, ast.Attribute)
                        and node.attr in {'repository', 'claims'}
                        and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Name)
                        and node.value.func.id in {'get_cluster_service', 'service'}
                    ):
                        offenders.append((relative, node.lineno, node.attr))
        self.assertEqual(offenders, [], f'business code reached cluster storage: {offenders}')

    def test_knowledge_storage_never_imports_upload_progress_runtime(self):
        storage_path = ROOT / 'features' / 'knowledge' / 'storage.py'
        imported = imports(storage_path)
        bad = [
            name for name in imported
            if name == 'upload_progress' or name.endswith('.upload_progress')
        ]
        self.assertEqual(bad, [], f'knowledge/storage.py must stay decoupled from upload_progress: {bad}')

    def test_bootstrap_lifecycle_does_not_hardcode_feature_outbox_databases(self):
        tree = ast.parse((ROOT / 'bootstrap' / 'lifecycle.py').read_text(encoding='utf-8'))
        replay_fn = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == '_replay_task_outboxes'
        )
        hardcoded = [
            node.value for node in ast.walk(replay_fn)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and '.sqlite3' in node.value
        ]
        self.assertEqual(hardcoded, [])

    def test_foundation_root_flat_modules_do_not_grow(self):
        """New foundation capabilities belong in foundation/<domain>/ subpackages, not flat root files."""
        allowed_root_modules: frozenset[str] = frozenset()
        actual = {
            path.name
            for path in (ROOT / 'foundation').glob('*.py')
            if path.name != '__init__.py'
        }
        added = sorted(actual - allowed_root_modules)
        self.assertEqual(
            added,
            [],
            f'New flat modules under foundation/ are disallowed; place them in a domain subpackage: {added}',
        )
