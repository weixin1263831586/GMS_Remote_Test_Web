"""Static command discovery for installed monolithic and modular CLI payloads."""

from __future__ import annotations

import json
import re
from pathlib import Path


def cli_command_names(cli: Path) -> set[str]:
    source = cli.read_text(encoding="utf-8")
    modules = re.findall(r'^source "\$_gms_runtime_dir/cli/([a-z0-9-]+\.sh)"', source, re.M)
    sources = [source, *((cli.parent / "cli" / name).read_text(encoding="utf-8")
                         for name in modules)]
    implemented = {name for text in sources
                   for name in re.findall(r"^(gms-rt-[a-z0-9-]+)\(\)", text, re.M)}
    registry = cli.parent / "cli" / "command-registry.json"
    if registry.is_file():
        names = [entry["name"] for entry in json.loads(registry.read_text(encoding="utf-8"))]
        if len(names) != len(frozenset(names)) or frozenset(names) != implemented:
            raise ValueError("CLI command registry does not match implementations")
    elif any("command-registry.json" in text for text in sources):
        raise ValueError("CLI command registry missing")
    return implemented
