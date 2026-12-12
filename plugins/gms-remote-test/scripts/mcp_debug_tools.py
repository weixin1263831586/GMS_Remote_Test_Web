"""Typed debug operations use a human-approved grant, never arbitrary shell.

Tool names, descriptions and input schemas are declared once in
``cli/mcp-tool-schemas.json``; these adapters only translate typed arguments
into exact CLI argv. The CLI keeps the grant, scope and approval checks.
"""

from __future__ import annotations


def debug_session_request_tool(run_cli, arguments):
    argv = [str(arguments.get(key) or "") for key in ("worker_id", "device", "package")]
    if not all(argv):
        return "worker_id, device and package are required", True
    installed = arguments.get("installed", False)
    if not isinstance(installed, bool):
        return "installed must be a boolean", True
    operations = None
    if "operations" in arguments:
        operations = arguments["operations"]
        if (
            not isinstance(operations, list)
            or not operations
            or not all(isinstance(operation, str) for operation in operations)
        ):
            return "operations must be a nonempty string array", True
    if installed:
        if arguments.get("apk_file") or "install" in (operations or []):
            return "installed=true cannot include apk_file or install", True
        argv.append("--installed")
    elif arguments.get("apk_file"):
        argv.append(str(arguments["apk_file"]))
    else:
        return (
            "Provide a local apk_file, or set installed=true for an already "
            "installed app",
            True,
        )
    if "duration_minutes" in arguments:
        argv.extend(["--minutes", str(arguments["duration_minutes"])])
    if operations is not None:
        argv.extend(["--operations", ",".join(operations)])
    return run_cli("gms-rt-debug-session-request", argv, timeout=300)


def debug_session_status_tool(run_cli, arguments):
    return run_cli(
        "gms-rt-debug-session-status",
        [str(arguments.get("session_id") or "")],
        timeout=30,
    )


def debug_session_revoke_tool(run_cli, arguments):
    return run_cli(
        "gms-rt-debug-session-revoke",
        [str(arguments.get("session_id") or "")],
        timeout=30,
    )


def debug_action_tool(run_cli, arguments):
    argv = [str(arguments.get("session_id") or ""), str(arguments.get("action") or "")]
    if not all(argv):
        return "session_id and action are required", True
    for key in ("activity", "x", "y", "end_x", "end_y", "duration_ms", "text", "key"):
        if key in arguments:
            argv.extend(["--" + key.replace("_", "-"), str(arguments[key])])
    return run_cli("gms-rt-debug-action", argv, timeout=90)
