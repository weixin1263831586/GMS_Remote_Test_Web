from __future__ import annotations

import json
import socket
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from foundation.config.private import atomic_write_json
from foundation.config.runtime_env import env_get
from foundation.config.runtime_settings import is_production_environment


# Fields the cluster UI may read and change while the Worker is running.
RUNTIME_CONFIG_FIELDS: dict[str, Callable[[Any], Any]] = {"max_jobs": int}


def worker_config_path() -> Path:
    """The Worker agent's configuration file (deployment-level, may hold secrets)."""
    return Path(env_get("GMS_WORKER_CONFIG", Path.home() / ".config/gms-worker/config.json"))


def _default_worker_data_root() -> Path:
    """Default Worker data root; kept as the local name used across worker/."""
    from foundation.config.paths import local_worker_data_root

    return local_worker_data_root(Path(__file__).resolve().parent.parent)


def _runtime_document(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # A missing or damaged file reads as empty: the runtime fields are all
        # optional and WorkerConfig.load reports the real startup failures.
        raw = {}
    return raw if isinstance(raw, dict) else {}


def read_runtime_config(path: Path | None = None) -> dict[str, Any]:
    """Return the runtime-configurable fields currently stored on this Worker."""
    raw = _runtime_document(path or worker_config_path())
    return {key: raw.get(key) for key in RUNTIME_CONFIG_FIELDS}


def update_runtime_config(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Validate, persist atomically and return the fields that changed.

    Unknown fields are ignored and unrelated stored fields are preserved. The
    whole file is republished through a private 0600 temporary file in the
    two-space format the Worker has always stored, so a crash never leaves a
    truncated configuration. Raises ``ValueError`` for a value that does not
    convert to its field type; nothing is written in that case.
    """
    target = path or worker_config_path()
    raw = _runtime_document(target)
    changed: dict[str, Any] = {}
    for key, caster in RUNTIME_CONFIG_FIELDS.items():
        if key in updates:
            try:
                raw[key] = caster(updates[key])
            except (TypeError, ValueError):
                raise ValueError(f"invalid value for {key}") from None
            changed[key] = raw[key]
    if changed:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(target, raw)
    return changed


def _is_production() -> bool:
    """Worker 与 Controller 使用同一 GMS_ENV 语义。"""
    return is_production_environment()


@dataclass
class WorkerConfig:
    worker_id: str
    controller_url: str
    token: str
    name: str = ""
    address: str = ""
    ssh_user: str = ""
    controller_ca: str = ""
    heartbeat_interval: int = 15
    suite_scan_interval: int = 300
    max_jobs: int = 1
    source_only: bool = False
    # Deployments pin this in the Worker config file. The default keeps a
    # Worker co-located with a Controller inside its data tree so operators
    # reclaim space from one directory; a remote Worker sets an explicit path.
    data_root: Path = field(default_factory=_default_worker_data_root)
    suite_roots: list[Path] = field(default_factory=list)

    @classmethod
    def load(cls) -> WorkerConfig:
        config_path = worker_config_path()
        raw = {}
        if config_path.exists():
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        token = env_get("GMS_WORKER_TOKEN", "")
        token_file = Path(raw.get("worker_token_file", "")) if raw.get("worker_token_file") else None
        if not token and token_file and token_file.exists():
            if stat.S_IMODE(token_file.stat().st_mode) & 0o077:
                raise RuntimeError("worker token file permissions must be 0600")
            token = token_file.read_text(encoding="utf-8").strip()
        worker_id = env_get("GMS_WORKER_ID", raw.get("worker_id", ""))
        controller_url = env_get("GMS_CONTROLLER_URL", raw.get("controller_url", ""))
        if not worker_id or not controller_url or not token:
            raise RuntimeError("worker_id, controller_url and worker token are required")
        parsed_controller = urlsplit(controller_url)
        if parsed_controller.scheme not in {"http", "https"} or not parsed_controller.hostname:
            raise RuntimeError("controller_url must be an absolute HTTP(S) URL")
        production = _is_production()
        if production and parsed_controller.scheme != "https":
            raise RuntimeError("production Workers require an HTTPS Controller URL")
        controller_ca = env_get("GMS_CONTROLLER_CA", raw.get("controller_ca", ""))
        if controller_ca and not Path(controller_ca).is_file():
            raise RuntimeError("configured Controller CA file does not exist")
        roots = raw.get("suite_roots") or [str(Path.home() / "GMS-Suite"), "/opt/GMS-Suite"]
        return cls(
            worker_id=worker_id,
            controller_url=controller_url.rstrip("/"),
            token=token,
            name=raw.get("name") or socket.gethostname(),
            address=env_get("GMS_WORKER_ADDRESS", raw.get("address", "")),
            ssh_user=env_get("GMS_WORKER_SSH_USER", raw.get("ssh_user", "")),
            controller_ca=controller_ca,
            heartbeat_interval=int(raw.get("heartbeat_interval_seconds", 15)),
            suite_scan_interval=int(raw.get("suite_scan_interval_seconds", 300)),
            max_jobs=int(raw.get("max_jobs", 1)),
            source_only=bool(raw.get("source_only", False)),
            data_root=Path(raw.get("data_root", _default_worker_data_root())),
            suite_roots=[Path(item).expanduser() for item in roots],
        )
