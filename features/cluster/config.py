from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from foundation.config.paths import cluster_config_path, example_config_path
from foundation.config.runtime_env import env_get
from foundation.ports.cluster import DEFAULT_LOCAL_WORKER_ID


def configured_max_bytes(env_name: str, configured: int) -> int:
    """Resolve a positive capacity limit from product config, then env."""
    return max(1, int(env_get(env_name, str(configured))))


def normalize_max_jobs(value: int | str) -> int:
    """Keep configured and legacy Worker capacities within the API's 1–32 range."""
    return min(32, max(1, int(value)))


@dataclass(frozen=True)
class ClusterConfig:
    enabled: bool = False
    remote_dispatch_enabled: bool = False
    global_device_pool_enabled: bool = False
    lease_enforcement_enabled: bool = False
    local_worker_id: str = DEFAULT_LOCAL_WORKER_ID
    worker_offline_seconds: int = 45
    worker_lost_fail_seconds: int = 3600
    lease_ttl_seconds: int = 90
    worker_registration_timeout_seconds: int = 45
    artifact_max_bytes: int = 20 * 1024**3
    firmware_max_bytes: int = 20 * 1024**3
    transfer_max_bytes: int = 20 * 1024**3
    log_analysis_max_bytes: int = 5 * 1024**3
    default_max_jobs: int = 6

    @classmethod
    def load(cls) -> ClusterConfig:
        root = Path(__file__).resolve().parents[2]
        default_path = cluster_config_path(root)
        if not default_path.is_file() and env_get("GMS_CLUSTER_CONFIG") is None:
            default_path = example_config_path(root, "cluster.json")
        path = Path(env_get("GMS_CLUSTER_CONFIG", default_path))
        raw = {}
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
        env_enabled = env_get("GMS_CLUSTER_ENABLED")
        enabled = (env_enabled.lower() in {"1", "true", "yes", "on"}
                   if env_enabled is not None else bool(raw.get("enabled", False)))
        return cls(
            enabled=enabled,
            remote_dispatch_enabled=enabled and bool(raw.get("remote_dispatch_enabled", False)),
            global_device_pool_enabled=enabled and bool(raw.get("global_device_pool_enabled", False)),
            lease_enforcement_enabled=enabled and bool(raw.get("lease_enforcement_enabled", False)),
            local_worker_id=str(raw.get("local_worker_id") or DEFAULT_LOCAL_WORKER_ID),
            worker_offline_seconds=max(15, int(raw.get("worker_offline_seconds", 45))),
            worker_lost_fail_seconds=max(
                60, int(raw.get("worker_lost_fail_seconds", 3600))
            ),
            lease_ttl_seconds=max(30, int(raw.get("lease_ttl_seconds", 90))),
            worker_registration_timeout_seconds=max(
                15, int(raw.get("worker_registration_timeout_seconds", 45))
            ),
            artifact_max_bytes=max(
                1, int(raw.get("artifact_max_bytes", 20 * 1024**3))
            ),
            firmware_max_bytes=max(
                1, int(raw.get("firmware_max_bytes", 20 * 1024**3))
            ),
            transfer_max_bytes=max(
                1, int(raw.get("transfer_max_bytes", 20 * 1024**3))
            ),
            log_analysis_max_bytes=max(
                1, int(raw.get("log_analysis_max_bytes", 5 * 1024**3))
            ),
            default_max_jobs=normalize_max_jobs(raw.get("default_max_jobs", 6)),
        )
