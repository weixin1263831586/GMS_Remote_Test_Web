#!/usr/bin/env python3
"""Generate the CLI reference from the canonical command metadata registry."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _common import find_repo_root


PROJECT_ROOT = find_repo_root()
RUNTIME = PROJECT_ROOT / "agent/gms-remote-test/runtime"
sys.path.insert(0, str(RUNTIME))
from gms_agent.cli_inventory import cli_command_names  # noqa: E402


CLI_SCRIPT = RUNTIME / "gms-remote-test.sh"
REGISTRY = RUNTIME / "cli/command-registry.json"
OUTPUT_PATH = PROJECT_ROOT / "docs/cli/command-reference.md"

HEADER = "# gms-rt 命令参考\n\n> 此文件由 `tools/scripts/docs/generate_cli_docs.py` 生成，请勿手工编辑。\n> 真源：`agent/gms-remote-test/runtime/cli/command-registry.json`\n> 与命令帮助、机器可读清单和执行模式元数据同源。\n\n| 命令 | 用途 | 用法 |\n|---|---|---|\n"

def _escape(cell: str) -> str:
    return cell.replace("|", "\\|")


def build_document() -> str:
    records = json.loads(REGISTRY.read_text(encoding="utf-8"))
    names = [entry["name"] for entry in records]
    if len(names) != len(set(names)) or set(names) != cli_command_names(CLI_SCRIPT):
        raise SystemExit("CLI implementations and command registry differ")
    rows = [
        f"| `{entry['name']}` | {_escape(entry['summary'])} | {_escape(entry['usage'])} |"
        for entry in sorted(records, key=lambda entry: entry["name"])
    ]
    return HEADER + "\n".join(rows) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail with a diff summary instead of writing when the document is stale",
    )
    args = parser.parse_args()

    document = build_document()
    if not args.check:
        OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUTPUT_PATH.write_text(document, encoding="utf-8")
        print(f"wrote {OUTPUT_PATH} ({len(document.splitlines())} lines)")
        return 0

    if not OUTPUT_PATH.exists():
        print(f"DRIFT: {OUTPUT_PATH} does not exist", file=sys.stderr)
        return 1
    current = OUTPUT_PATH.read_text(encoding="utf-8")
    if current == document:
        print("cli docs up to date")
        return 0
    current_lines = current.splitlines()
    generated_lines = document.splitlines()
    diff: list[str] = []
    for index in range(max(len(current_lines), len(generated_lines))):
        old = current_lines[index] if index < len(current_lines) else "<missing>"
        new = generated_lines[index] if index < len(generated_lines) else "<missing>"
        if old != new:
            diff.append(f"  line {index + 1}:\n    - {old}\n    + {new}")
        if len(diff) >= 10:
            break
    print("DRIFT: docs/cli/command-reference.md is stale; rerun "
          "python3 tools/scripts/docs/generate_cli_docs.py to update it.\n" + "\n".join(diff),
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
