"""Typed access to runtime environment settings, including secrets.

Ad-hoc ``os.getenv`` calls scattered across features made two things hard:
finding where a value is read (a secret could be read inline in three modules
with three different defaults) and failing closed (``os.getenv(name)`` returns
``None`` for a required secret unless every caller remembers a default).

This module is the one place a ``GMS_*`` runtime setting or secret is read:

* structure settings get a typed accessor (bool/int/seconds) with the default
  documented next to the parser;
* secrets are read once, stripped, and never defaulted — an absent secret is an
  empty string, and callers decide whether that is fatal. Nothing here logs or
  echoes a secret value.

Environment overrides for *configuration-declared* keys keep living in
``foundation.config.ConfigManager`` (its override table); paths keep living in
``foundation.config_paths``. This module covers the runtime flags and injected
secrets that were previously read inline.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from typing import Any


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _raw(name: str, *, environ: Mapping[str, str] | None = None) -> str:
    return (_env(environ).get(name) or "").strip()


def env_get(name: str, default: Any = None, *, environ: Mapping[str, str] | None = None) -> Any:
    """Read one process variable. A missing name returns ``default`` unchanged.

    This is the only ``GMS_*`` read. The value is not stripped, matching
    ``os.getenv``: callers that need a blank default, a path, or their own
    parser keep that behavior. Typed helpers cover flags, integers, durations
    and secrets.
    """
    env = _env(environ)
    if name not in env:
        return default
    return env[name]


def env_require(name: str, *, environ: Mapping[str, str] | None = None) -> str:
    """Read a variable the process already published. Missing raises ``KeyError``."""
    env = _env(environ)
    if name not in env:
        raise KeyError(name)
    return env[name]


def env_text(name: str, *, environ: Mapping[str, str] | None = None) -> str:
    """Read a non-secret runtime string; absent is an empty string, never None."""
    return _raw(name, environ=environ)


def env_secret(name: str, *, environ: Mapping[str, str] | None = None) -> str:
    """Read an injected secret. Absent is empty: callers must fail closed themselves."""
    return _raw(name, environ=environ)


def env_flag(name: str, *, default: bool = False, environ: Mapping[str, str] | None = None) -> bool:
    """Read a boolean flag; ``1/true/yes/on`` are true, everything else false."""
    value = _raw(name, environ=environ).lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def env_int(
    name: str, *, default: int, minimum: int | None = None, maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Read a bounded integer; an unparseable value falls back to ``default``."""
    try:
        value = int(_raw(name, environ=environ) or default)
    except (TypeError, ValueError):
        return default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def env_seconds(name: str, *, default: float, environ: Mapping[str, str] | None = None) -> float:
    """Read a duration in seconds; non-positive, non-finite, or unparseable falls back."""
    try:
        value = float(_raw(name, environ=environ) or default)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


# ---- injected secrets / configured files (one read site each) --------------

def metrics_token() -> str:
    """Bearer token required by the metrics endpoint (empty when unset)."""
    return env_secret("GMS_METRICS_TOKEN")


def bootstrap_token() -> str:
    """One-time first-run bootstrap token (empty when unset)."""
    return env_secret("GMS_BOOTSTRAP_TOKEN")


def assistant_api_key() -> str:
    """API key forwarded to the upstream GMS assistant (empty when unset)."""
    return env_secret("GMS_ASSISTANT_API_KEY")


def anthropic_auth_token() -> str:
    """Anthropic-compatible API token used by the Redmine analyser."""
    return env_secret("ANTHROPIC_AUTH_TOKEN")


def worker_tokens_file() -> str:
    """Configured Worker token store path (empty -> the canonical default)."""
    return env_text("GMS_WORKER_TOKENS_FILE")


def pdf_python() -> str:
    """Configured interpreter for the isolated PDF parser runtime."""
    return env_text("GMS_PDF_PYTHON")


def assistant_url_override() -> str:
    """Environment override of the assistant URL (empty -> runtime config)."""
    return env_text("GMS_ASSISTANT_URL")


def tool_environ(overrides: Mapping[str, str]) -> dict[str, Any]:
    """Child-process environment: a copy with ``overrides``, never a mutation.

    Reading a setting must not change this process's own environment; a tool
    that needs ``PATH``/``TESSDATA_PREFIX`` receives a copy.
    """
    return {**os.environ, **overrides}
