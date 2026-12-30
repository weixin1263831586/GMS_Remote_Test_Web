"""Canonical paths for the structured configuration directory."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from foundation.config.runtime_env import env_get
from foundation.config.runtime_settings import RuntimeSettings


def config_root(project_root: Path | str) -> Path:
    override = str(env_get("GMS_CONFIG_ROOT", "") or "").strip()
    if override:
        return Path(override).resolve()
    return Path(project_root).resolve() / "configs"


def runtime_data_root(project_root: Path | str) -> Path:
    return RuntimeSettings.from_environment(project_root=Path(project_root)).data_root


def static_config_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "local/config.json"


def example_config_path(project_root: Path | str, name: str = "config.json") -> Path:
    """Resolve grouped configuration templates."""
    example_name = Path(name).with_suffix(".example.json").name
    return Path(project_root).resolve() / "configs" / "examples" / example_name


def runtime_config_path(project_root: Path | str) -> Path:
    root = Path(project_root).resolve()
    return runtime_data_root(root) / "settings/preferences.json"


def runtime_environment_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "local/environment.json"


def secret_environment_path(project_root: Path | str) -> Path:
    return config_root(project_root) / "secrets/environment.json"


def cluster_config_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "local/cluster.json"


def worker_tokens_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "secrets/worker_tokens.json"


def certificates_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "secrets/certs"


def user_tools_path(project_root: Path | str) -> Path:
    root = Path(project_root).resolve()
    return runtime_data_root(root) / "settings/user_tools.json"


def user_utility_tools_path(project_root: Path | str) -> Path:
    root = Path(project_root).resolve()
    return runtime_data_root(root) / "settings/user_utility_tools.json"


def websites_config_path(project_root: Path | str) -> Path:
    return config_root(project_root) / "local/websites.json"


def utility_tools_config_path(project_root: Path | str) -> Path:
    return config_root(project_root) / "local/utility_tools.json"


def local_worker_data_root(project_root: Path | str | None = None) -> Path:
    """Where a Worker on *this* host keeps job data (``<data_root>/worker``).

    A Worker co-located with its Controller writes job logs, report copies and
    firmware staging into the same data tree, so operators have one directory
    to measure and reclaim. Remote Workers pin ``data_root`` in their own
    config file and never use this default. The Worker config and the
    Controller-side disk inventory both resolve the location here so the two
    sides cannot drift apart.
    """
    override = str(env_get("GMS_WORKER_DATA_ROOT", "") or "").strip()
    if override:
        return Path(override).expanduser()
    if project_root is None:
        from foundation.config import PROJECT_ROOT

        project_root = PROJECT_ROOT
    return runtime_data_root(project_root) / "worker"


def runtime_tmp_root(project_root: Path | str | None = None) -> Path:
    """``<data_root>/tmp``: the one scratch root for local processes.

    Every transient file the Controller or a locally attached Worker writes
    must stay under the runtime data root, so an operator can reclaim space by
    looking at a single directory tree. ``project_root`` defaults to the
    running installation; ``GMS_DATA_ROOT`` still moves the whole tree.
    """
    if project_root is not None:
        return runtime_data_root(project_root) / "tmp"
    from foundation.config import settings

    return Path(settings.data_root) / "tmp"


def make_runtime_scratch_dir(prefix: str, project_root: Path | str | None = None) -> Path:
    """Create and return a fresh scratch directory under ``<data_root>/tmp``."""
    import tempfile

    root = runtime_tmp_root(project_root)
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=root))


def sanitize_owner_id(owner_id: object) -> str:
    """owner 标识清洗为单级安全目录名（空值回退 anonymous，防路径穿越）。

    Callers comparing a persisted identifier against its canonical form need a
    total function, so an empty value still maps to a stable label here. Paths
    that hold account-private data must use :func:`require_owner_id` instead.
    """
    safe = "".join(
        ch if ch.isalnum() or ch in ("-", "_") else "_"
        for ch in str(owner_id or "").strip()
    )
    return safe or "anonymous"


def require_owner_id(owner_id: object) -> str:
    """Return a collision-resistant, filesystem-safe owner identifier.

    Account-private storage (credentials, preferences, per-user databases) must
    never fall back to a shared directory: a blank or literal ``anonymous``
    identity is an upstream bug, not a user, and accepting it would mix
    unrelated accounts. Alphanumeric/UUID identifiers stay unchanged; any
    identifier requiring sanitization, containing ``..``, or exceeding 160
    characters receives a deterministic 12-hex SHA-256 suffix so distinct raw
    IDs never collide onto the same directory.
    """
    raw = str(owner_id or "").strip()
    if not raw or raw.lower() == "anonymous":
        raise ValueError("owner identity is required for account-private storage")
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._") or "owner"
    if readable != raw or ".." in readable or len(readable) > 160:
        safe_prefix = readable.replace("..", "_")
        suffix = f"_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]}"
        return safe_prefix[: 160 - len(suffix)] + suffix
    return readable


def ensure_owner_dir(directory: Path) -> Path:
    """Create an account-private directory with 0700 permissions."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    return directory


def legacy_owner_sha256(owner_id: object) -> str:
    """Return the legacy full SHA-256 hex key for read-only backward compatibility."""
    return hashlib.sha256(str(owner_id or "").encode()).hexdigest()


def owner_config_path(project_root: Path | str, feature: str, owner_id: str) -> Path:
    """按用户隔离的「配置/凭据」路径（ADR-0007）。

    canonical 在 ``configs/secrets/<feature>/by_user/<owner>/config_runtime.json``：
    属于配置/凭证，随部署持久，不依赖运行数据目录。
    """
    owner = require_owner_id(owner_id)
    return config_root(project_root) / "secrets" / feature / "by_user" / owner / "config_runtime.json"


def ensure_owner_config_dir(path: Path) -> Path:
    """创建 per-owner 配置目录，权限 0700（父目录缺级时一并收紧）。"""
    ensure_owner_dir(path.parent)
    return path


def automation_profiles_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "local/automation_profiles.json"


def build_servers_path(project_root: Path | str) -> Path:
    root = config_root(project_root)
    return root / "local/build_servers.json"


def legacy_sdk_user_sources_path(project_root: Path | str) -> Path:
    """升级前全局 SDK 源存储路径（仅作只读回退，不再写入）。"""
    return config_root(project_root) / "secrets" / "sdk_sources" / "user_sources.json"


def sdk_user_sources_path(project_root: Path | str, owner_id: str) -> Path:
    """按用户隔离的 SDK 源码源配置路径（ADR-0007 同类）。

    属于账号私有配置/凭据（SSH 口令 Fernet 加密存储），canonical 在
    ``configs/secrets/sdk_sources/by_user/<owner>/user_sources.json``；
    与静态 ``configs/local/config.json`` 的 ``sdk_sources.providers``
    合并后进入该用户的 registry。删 ``data/`` 不得影响，因此不落 data_root。
    """
    owner = require_owner_id(owner_id)
    return (
        config_root(project_root)
        / "secrets"
        / "sdk_sources"
        / "by_user"
        / owner
        / "user_sources.json"
    )


def default_suites_path(config: dict[str, str], ubuntu_user: str) -> str:
    """Resolve the GMS suite root: an explicit ``suites_path`` wins, else
    the suite is assumed under the configured Ubuntu user's home."""
    return config.get("suites_path", f"/home/{ubuntu_user}/GMS-Suite")
