"""Isolated agent subprocess sandbox: private workspace, private HOME, deny-all tool policy."""

from __future__ import annotations

import asyncio
import copy
import os
import shutil
import tempfile
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import tomli_w


try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib

from foundation.proc.processes import run_local_command


_workspace: tempfile.TemporaryDirectory | None = None
# kkagent loads plugins, skills and permission overrides from HOME/XDG dirs.
# Inheriting the service account's home would advertise unrelated native
# tools to a turn that must only emit one JSON decision.
_HOME_ENV_KEYS = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")
_sandbox_home: tempfile.TemporaryDirectory | None = None

_SANDBOX_POLICY_SETTINGS: dict[str, str] = {
    "default_permission_mode": '"manual"',
    "permission.rules": '[{decision="deny", pattern="*", scope="user"}]',
    "mcp_servers": "{}",
    "hooks": "[]",
}
_SANDBOX_POLICY_TOP_KEYS = ("default_permission_mode", "permission", "mcp_servers", "hooks")
# Cache the schema-verified TOML policy keys emitted by the installed CLI so
# multi-round turns do not spawn 4 serial ``kkagent config set`` subprocesses
# per round. Keyed by (binary_identity, binary_mtime_ns, binary_size, runner_id)
# so upgrading the binary or injecting a test double refreshes automatically.
_policy_cache_lock = threading.Lock()
_policy_cache: dict[tuple[str, int, int, int], dict[str, Any]] = {}


def clear_policy_cache() -> None:
    """Clear the in-process verified sandbox policy cache (primarily for tests)."""
    with _policy_cache_lock:
        _policy_cache.clear()


def _binary_cache_key(binary: str, command_runner: Callable[..., Any]) -> tuple[str, int, int, int]:
    resolved = shutil.which(binary) or binary
    try:
        st = os.stat(resolved)
        return (resolved, st.st_mtime_ns, st.st_size, id(command_runner))
    except OSError:
        return (resolved, 0, 0, id(command_runner))


def _apply_cached_policy(config: Path, policy_tables: dict[str, Any]) -> None:
    """Merge cached CLI-verified policy tables into ``config`` preserving 0600 permissions."""
    if not policy_tables:
        return
    raw = config.read_text(encoding="utf-8") if config.exists() else ""
    parsed = tomllib.loads(raw) if raw.strip() else {}
    for key, value in policy_tables.items():
        parsed[key] = copy.deepcopy(value)
    serialized = tomli_w.dumps(parsed)
    tmp_path = config.with_name(f".{config.name}.policy.tmp")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(serialized)
        os.replace(tmp_path, config)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _extract_policy_tables(config: Path) -> dict[str, Any]:
    if not config.exists():
        return {}
    raw = config.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    parsed = tomllib.loads(raw)
    return {
        key: copy.deepcopy(parsed[key])
        for key in _SANDBOX_POLICY_TOP_KEYS
        if key in parsed
    }


def _policy_looks_applied(extracted: dict[str, Any]) -> bool:
    permission = extracted.get("permission")
    rules = permission.get("rules") if isinstance(permission, dict) else None
    return (
        extracted.get("default_permission_mode") == "manual"
        and extracted.get("mcp_servers") == {}
        and extracted.get("hooks") == []
        and isinstance(rules, list)
        and any(
            isinstance(rule, dict)
            and rule.get("decision") == "deny"
            and rule.get("pattern") == "*"
            for rule in rules
        )
    )


def _temp_root() -> str:
    """Scratch parent inside the runtime data tree, not the system temp dir."""
    from foundation.config.paths import runtime_tmp_root

    root = str(runtime_tmp_root())
    os.makedirs(root, exist_ok=True)
    return root


def _empty_workspace() -> str:
    # Keep the workspace stable across --resume calls. No user files, credentials
    # or project configuration are placed here; session IDs remain owner-bound
    # in the Controller session registry.
    global _workspace
    if _workspace is None:
        _workspace = tempfile.TemporaryDirectory(prefix="gms-agent-workspace-", dir=_temp_root())
    return _workspace.name


def _private_home() -> str:
    # Stable for the same reason as the workspace: ``--resume`` resolves the
    # session from this home's store, so a per-call directory would lose it.
    global _sandbox_home
    if _sandbox_home is None:
        _sandbox_home = tempfile.TemporaryDirectory(prefix="gms-agent-home-", dir=_temp_root())
    return _sandbox_home.name


@asynccontextmanager
async def restricted_runtime_with_config(
    binary: str,
    env: dict[str, str],
    *,
    config_provider: Callable[[str, dict[str, str]], Any],
    command_runner: Callable[..., Any] = run_local_command,
):
    """Run an agent subprocess inside an isolated workspace and deny-all policy."""
    with config_provider("", env) as (config, config_env):
        env.update(config_env)
        home = _private_home()
        previous = {key: env.get(key) for key in _HOME_ENV_KEYS}
        env.update({key: home for key in _HOME_ENV_KEYS})
        try:
            cache_key = _binary_cache_key(binary, command_runner)
            with _policy_cache_lock:
                cached_policy = _policy_cache.get(cache_key)

            if cached_policy is not None:
                _apply_cached_policy(Path(config), cached_policy)
            else:
                directory = str(config.parent)
                # Validate & generate the policy once via the installed CLI's own
                # schema writer; never modify host config and never cache failures.
                for key, value in _SANDBOX_POLICY_SETTINGS.items():
                    result = await asyncio.to_thread(
                        command_runner,
                        [binary, "--config", str(config), "config", "set", key, value],
                        timeout=10,
                        env=env,
                        cwd=directory,
                    )
                    if not result.ok:
                        raise RuntimeError("kkagent 无法应用隔离工具策略，已停止模型调用")
                extracted = _extract_policy_tables(Path(config))
                if _policy_looks_applied(extracted):
                    with _policy_cache_lock:
                        _policy_cache[cache_key] = extracted
            yield config, _empty_workspace()
        finally:
            for key, value in previous.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value


__all__ = [
    "_HOME_ENV_KEYS",
    "_empty_workspace",
    "_private_home",
    "_temp_root",
    "clear_policy_cache",
    "restricted_runtime_with_config",
]
