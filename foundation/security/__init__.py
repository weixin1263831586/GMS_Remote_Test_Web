from __future__ import annotations

import hashlib
import hmac
import re
from typing import Any


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def parse_int(value: Any, default: int = 0) -> int:
    """Parse ``value`` as an int, preserving ``0`` and returning ``default`` on invalid inputs."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_optional_int(value: Any) -> int | None:
    """Parse ``value`` as an int, or return ``None`` if unparseable."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def positive_int(value: Any) -> int:
    """Parse ``value`` as a positive int; non-positive or invalid values return ``0``."""
    parsed = parse_int(value, 0)
    return parsed if parsed > 0 else 0


# 设备序列号仅允许安全字符，禁止 Shell 元字符、空白和路径分隔符。
_DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def is_safe_device_id(value: str | None) -> bool:
    """True when ``value`` is a safe device serial (no shell/path metacharacters).

    Device ids flow from the client into adb/scrcpy commands, SSH command
    strings, and log file names (``/tmp/scrcpy_<id>.log``). A value carrying
    ``;``/``$()``/backticks would be a remote command-injection vector, so any
    id that is not a strict alphanumeric serial must be rejected upstream.
    """
    if not value:
        return False
    text = str(value)
    if text in {".", ".."} or text.startswith("-"):
        return False
    return _DEVICE_ID_PATTERN.fullmatch(text) is not None


def bearer_token(authorization: str | None) -> str | None:
    """Extract the credential from an ``Authorization: Bearer <token>`` header.

    Strict scheme parsing: a missing separator or a non-Bearer scheme yields
    ``None`` instead of silently accepting a bare token. Callers must still
    compare credentials with :func:`secrets_equal`.
    """
    if not authorization:
        return None
    scheme, separator, supplied = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return None
    supplied = supplied.strip()
    return supplied or None


def secrets_equal(left: str, right: str) -> bool:
    """Encode secrets as UTF-8 and compare fixed-length SHA-256 digests."""

    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left_digest = hashlib.sha256(left.encode("utf-8")).digest()
    right_digest = hashlib.sha256(right.encode("utf-8")).digest()
    return hmac.compare_digest(left_digest, right_digest)


def sanitize_device_ids(values) -> list[str]:
    """Return only the safe device ids from ``values``, dropping the rest.

    Callers that fan a device list out into shell/SSH commands should filter
    with this rather than trusting the raw request payload.
    """
    if not values or isinstance(values, (str, bytes)):
        return []
    return [str(v) for v in values if is_safe_device_id(v)]


_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x1f\x7f]")


def has_control_chars(value: str | None) -> bool:
    """True when ``value`` contains ASCII control characters (incl. newline)."""
    return bool(value) and _CONTROL_CHAR_PATTERN.search(str(value)) is not None


def quote_device_shell_arg(value: str) -> str:
    """Single-quote one argument for the Android device shell (mksh/toybox).

    ``adb shell a b c`` joins its trailing args into one line that the *device*
    shell re-parses, so free-form values (WiFi SSID/password) carrying ``;``,
    ``$()`` or backticks would execute on the device. Wrapping each value in
    single quotes and escaping embedded quotes forces literal interpretation.
    """
    return "'" + str(value).replace("'", "'\\''") + "'"
