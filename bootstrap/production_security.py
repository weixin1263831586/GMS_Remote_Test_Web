"""Fail-closed production security configuration checks."""

from __future__ import annotations

from urllib.parse import urlsplit

from features.auth import authentication_required, secure_cookies_enabled
from features.cluster import worker_tokens
from features.system.agent_package.signing import skill_verify_key_b64
from foundation.config.runtime_env import bootstrap_token, env_secret, env_text, metrics_token
from foundation.config.runtime_settings import allowed_origins, is_production_environment
from foundation.security.audit import security_audit_logger
from foundation.security.secrets import validate_secret_configuration


def _require_secret(name: str, value: str, minimum: int = 32) -> None:
    if len(str(value or "").strip()) < minimum:
        raise RuntimeError(f"{name} must contain at least {minimum} characters")


def _validate_https_origin(origin: str) -> None:
    """Reject entries that cannot match a browser's exact Origin header."""
    message = "GMS_ALLOWED_ORIGINS must contain exact HTTPS origins in production"
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError(message) from exc
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path or parsed.query or parsed.fragment
            or "*" in parsed.netloc or any(ch.isspace() or ord(ch) < 32 for ch in origin)
            or origin != f"https://{parsed.netloc}" or port == 0):
        raise RuntimeError(message)


def validate_production_security_configuration() -> None:
    """Validate every control-plane secret before accepting traffic."""

    if not is_production_environment():
        return
    if not authentication_required():
        raise RuntimeError("GMS_AUTH_REQUIRED cannot be disabled in production")
    if not secure_cookies_enabled():
        raise RuntimeError("GMS_SECURE_COOKIES cannot be disabled in production")
    if len(bootstrap_token()) < 32:
        raise RuntimeError(
            "GMS_BOOTSTRAP_TOKEN must be set (>= 32 chars) in production "
            "to protect first-run admin setup"
        )

    validate_secret_configuration()
    security_audit_logger.validate_configuration()
    # the agent package trust chain must not silently
    # degrade to SHA-only in production — manifest SHA and artifact come
    # from the same Controller, so only the Ed25519 signature forms a real
    # release trust chain. The runtime environment supplies the signing key path
    # via GMS_SKILL_SIGNING_KEY_FILE (see configs/examples/runtime.example.json).
    if not skill_verify_key_b64().strip():
        raise RuntimeError(
            "GMS_SKILL_SIGNING_KEY_FILE must contain an Ed25519 signing key "
            "in production (agent package distribution is signed)"
        )
    _require_secret("GMS_METRICS_TOKEN", metrics_token())
    _require_secret(
        "GMS_AUTOMATION_WEBHOOK_TOKEN",
        env_secret("GMS_AUTOMATION_WEBHOOK_TOKEN"),
    )
    if not env_text("GMS_AUTOMATION_OWNER_ID"):
        raise RuntimeError("GMS_AUTOMATION_OWNER_ID is required in production")

    tokens = worker_tokens()
    if not tokens:
        raise RuntimeError(
            "worker tokens are required in production "
            "(configure GMS_WORKER_TOKENS_FILE or configs/secrets/worker_tokens.json)"
        )
    for worker_id, token in tokens.items():
        if not worker_id.strip():
            raise RuntimeError("Worker token entries require a worker id")
        _require_secret(f"worker token for {worker_id}", token)

    origins = allowed_origins()
    if not origins:
        raise RuntimeError("GMS_ALLOWED_ORIGINS is required in production")
    for origin in origins:
        _validate_https_origin(origin)
