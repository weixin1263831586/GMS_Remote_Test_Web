"""Environment-derived immutable process settings."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from foundation.config.runtime_env import env_get


def _env_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(value: str, default: int) -> int:
    try:
        return int(value.strip())
    except (AttributeError, TypeError, ValueError):
        return default


def runtime_environment(environ: dict[str, str] | None = None) -> str:
    """Return the deployment environment name (single source of truth).

    ``GMS_ENV`` wins; every production/development decision in the
    Controller must go through this helper so validation and runtime
    middleware can never disagree (the bug where security checks ran in
    production mode while TrustedHost defaulted to ``*``).
    """
    return str(env_get("GMS_ENV", "development", environ=environ)).strip().lower()


def is_production_environment(environ: dict[str, str] | None = None) -> bool:
    return runtime_environment(environ) == "production"


def allowed_origins(environ: dict[str, str] | None = None) -> list[str]:
    """Return the configured browser origins (single CORS source of truth).

    ``GMS_ALLOWED_ORIGINS`` is the only variable; production validation and
    the actual CORS middleware both consume this list so a deployment that
    passes validation can never run with a different runtime policy.
    """
    raw = env_get("GMS_ALLOWED_ORIGINS", "", environ=environ)
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


@dataclass(frozen=True)
class RuntimeSettings:
    project_root: Path
    data_root: Path
    server_host: str
    server_port: int
    environment: str
    proxy_headers_enabled: bool
    forwarded_allow_ips: str

    @classmethod
    def from_environment(
        cls,
        *,
        project_root: Path | None = None,
        environ: dict[str, str] | None = None,
    ) -> RuntimeSettings:
        # Compiled releases ship resources beside the executable rather than
        # beside the synthetic Nuitka __file__. Explicit callers still win.
        configured_root = str(env_get("GMS_PROJECT_ROOT", "", environ=environ) or "").strip()
        root = (
            Path(project_root).resolve()
            if project_root
            else Path(configured_root).resolve()
            if configured_root
            else Path(__file__).resolve().parents[2]
        )
        environment = runtime_environment(environ)
        return cls(
            project_root=root,
            data_root=Path(
                str(env_get("GMS_DATA_ROOT", str(root / "data"), environ=environ))
            ).resolve(),
            server_host=str(env_get(
                "GMS_SERVER_HOST",
                "127.0.0.1" if environment == "production" else "0.0.0.0",
                environ=environ,
            )),
            server_port=_env_int(str(env_get("GMS_PORT", "5001", environ=environ)), 5001),
            environment=environment,
            proxy_headers_enabled=_env_bool(str(env_get(
                "GMS_PROXY_HEADERS",
                "true" if environment == "production" else "false",
                environ=environ,
            ))),
            forwarded_allow_ips=str(env_get(
                "GMS_FORWARDED_ALLOW_IPS", "127.0.0.1", environ=environ,
            )),
        )
