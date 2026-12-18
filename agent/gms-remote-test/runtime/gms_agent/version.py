"""Canonical Agent release metadata, usable without repository dependencies.

Source layout: package.yaml. Installed layout: scripts/VERSION. The generated
CLI literal is a compatibility field for already-deployed standalone installers,
never an independent source of truth.
"""
from __future__ import annotations

import json
import re
from pathlib import Path


VERSION_RE = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
CLI_SOURCE_LINE = 'GMS_RT_VERSION="$(python3 "$_gms_runtime_dir/gms_agent/version.py")" || { return 2 2>/dev/null || exit 2; }'


def validate_version(value: str) -> str:
    if not VERSION_RE.fullmatch(value):
        raise ValueError(f"invalid Agent release version: {value!r}")
    return value


def parse_source_version(text: str) -> str:
    matches = re.findall(r"^version:\s*([^\s]+)\s*$", text, re.M)
    if len(matches) != 1:
        raise ValueError("package.yaml must contain exactly one release version")
    return validate_version(matches[0])


def read_source_version(path: Path) -> str:
    return parse_source_version(path.read_text(encoding="utf-8"))


def version_in(root: Path) -> str | None:
    """Identify a real package, failing closed on inconsistent metadata."""
    root = Path(root)
    try:
        for directory in ("scripts", "runtime"):
            cli = root / directory / "gms-remote-test.sh"
            if not cli.is_file():
                continue
            source = cli.read_text(encoding="utf-8")
            legacy = re.findall(r'^GMS_RT_VERSION="([^"]+)"$', source, re.M)
            if len(legacy) > 1:
                return None
            literal = validate_version(legacy[0]) if legacy else None
            if directory == "scripts":
                marker = root / directory / "VERSION"
                if marker.is_file():
                    value = validate_version(marker.read_text(encoding="utf-8").strip())
                    return value if literal == value else None
                if (root / directory / "gms_agent/version.py").is_file():
                    return None  # New-format packages must carry their metadata.
            if directory == "runtime" and (root / "package.yaml").is_file():
                value = read_source_version(root / "package.yaml")
                if CLI_SOURCE_LINE in source:
                    return value if literal is None and source.count(CLI_SOURCE_LINE) == 1 else None
                return value if literal == value else None
            return literal  # Legacy installed/standalone package format.
    except (OSError, ValueError):
        return None
    return None


def get_package_version() -> str:
    value = version_in(Path(__file__).resolve().parents[2])
    if value is None:
        raise RuntimeError("Agent package version metadata missing or inconsistent")
    return value


def render_cli(source: bytes, version: str) -> bytes:
    text = source.decode("utf-8")
    validate_version(version)
    if text.count(CLI_SOURCE_LINE) != 1:
        raise ValueError("expected one canonical CLI version reader")
    return text.replace(CLI_SOURCE_LINE, f'GMS_RT_VERSION="{version}"').encode("utf-8")


def render_manifest(source: bytes, version: str) -> bytes:
    data = json.loads(source)
    validate_version(version)
    if not isinstance(data, dict) or not data.get("name") or "version" in data:
        raise ValueError("source manifest must declare a name and no release version")
    result = {}
    for key, value in data.items():
        result[key] = value
        if key == "name":
            result["version"] = version
    return (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


if __name__ == "__main__":
    print(get_package_version())
