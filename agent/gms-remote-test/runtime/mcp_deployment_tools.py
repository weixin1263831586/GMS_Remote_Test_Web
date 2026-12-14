"""Typed deployment requests never mint approvals; DB reads never accept raw SQL.

Tool names, descriptions and input schemas are declared once in
``cli/mcp-tool-schemas.json``; these adapters only translate typed arguments
into exact CLI argv. The CLI keeps the authorization, SSH and approval checks.
"""

from __future__ import annotations


def apk_deploy_tool(run_cli, arguments):
    argv = [str(arguments.get(key) or "") for key in ("worker_id", "device", "apk_file")]
    if not all(argv):
        return "worker_id, device and apk_file are required", True
    if arguments.get("replace_existing") is False:
        argv.append("--no-replace")
    if arguments.get("debug_session_id"):
        argv.extend(["--debug-session", str(arguments["debug_session_id"])])
    return run_cli("gms-rt-apk-deploy", argv, timeout=300)


def apk_deployment_status_tool(run_cli, arguments):
    return run_cli(
        "gms-rt-apk-deployment-status",
        [str(arguments.get("request_id") or "")],
        timeout=30,
    )


def devices_db_query_tool(run_cli, arguments):
    argv = [str(arguments.get(key) or "") for key in ("worker_id", "device", "package", "database")]
    if not all(argv):
        return "worker_id, device, package and database are required", True
    if not arguments.get("debug_session_id"):
        return "debug_session_id is required", True
    if arguments.get("table"):
        argv.append(str(arguments["table"]))
    argv.extend(["--debug-session", str(arguments["debug_session_id"])])
    if arguments.get("columns"):
        if not isinstance(arguments["columns"], list) or not all(
            isinstance(column, str) for column in arguments["columns"]
        ):
            return "columns must be a string array", True
        argv.extend(["--columns", ",".join(arguments["columns"])])
    for key in ("limit", "offset"):
        if key in arguments:
            argv.extend(["--" + key, str(arguments[key])])
    return run_cli("gms-rt-devices-db-query", argv, timeout=90)
