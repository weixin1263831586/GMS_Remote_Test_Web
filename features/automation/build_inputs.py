"""Shared inputs for validating and dispatching an ATS build."""

import asyncio
import json
import re
from typing import Any
from urllib.parse import unquote, urlsplit

from foundation.cache import TTLCache


# Coalesce concurrent requests in one event loop; never reuse a prior mutable
# workspace observation as fresh authority. The execution path rechecks again.
_patch_resolution_flights = TTLCache(0, max_entries=32)


def run_plan_inputs(plan: Any) -> tuple[dict, dict]:
    if not isinstance(plan, dict):
        raise ValueError("test_plan must be an object")
    build = plan.get("build", {})
    if not isinstance(build, dict):
        raise ValueError("test_plan.build must be an object")
    return plan, build


def has_build_config(build: dict) -> bool:
    return bool(build.get("provider") or build.get("server_id") or build.get("template_id"))


def firmware_sources(body: dict, build: dict, flash: dict) -> tuple[bool, bool]:
    """Validate new inputs before the executor can replace them with build outputs."""
    building = has_build_config(build) or bool(body.get("jenkins_job"))
    artifacts = (
        flash.get("firmware_share_id"), body.get("artifact_path"), body.get("artifact_url"),
    )
    count = sum(bool(str(value or "").strip()) for value in artifacts)
    if count + int(building) > 1:
        raise ValueError("Firmware sources are mutually exclusive: choose one build, share, path or URL")
    if flash.get("mode") != "skip" and not (building or count):
        raise ValueError("Firmware artifact or build configuration is required")
    return building, bool(count)


VALID_CLEAN_MODES = frozenset({"incremental", "make_clean"})
VALID_BUILD_ARCHITECTURES = frozenset({"single_sdk", "grf_ssi"})


def effective_build_command(parameters: dict[str, Any]) -> str:
    """Return the effective build command, prepending `make clean` when requested."""
    command = str((parameters or {}).get("build_command") or "").strip()
    clean_mode = str((parameters or {}).get("clean_mode") or "incremental").strip()
    if clean_mode == "make_clean" and command:
        if not re.match(r"^(?:make\s+clean|rm\s+-rf\s+out\b)", command):
            return f"make clean && {command}"
    return command


_SAFE_BUILD_TARGET_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_DIRECT_MAKE_RE = re.compile(r"^(?:make|m)(?:\s+-j\S*)?$")


def apply_incremental_build_strategy(
    parameters: dict[str, Any],
    strategy: dict[str, Any] | None,
) -> dict[str, Any]:
    """Wire convergence incremental build targets & partition hints into build parameters."""
    updated = dict(parameters or {})
    if not isinstance(strategy, dict):
        return updated
    raw_targets = strategy.get("build_targets") or []
    targets = [
        str(t).strip()
        for t in raw_targets
        if isinstance(t, str)
        and str(t).strip()
        and str(t).strip() != "full_incremental"
        and _SAFE_BUILD_TARGET_RE.fullmatch(str(t).strip())
    ]
    raw_partitions = strategy.get("flash_partitions") or []
    partitions = [
        str(p).strip()
        for p in raw_partitions
        if isinstance(p, str)
        and str(p).strip()
        and str(p).strip() != "full"
        and _SAFE_BUILD_TARGET_RE.fullmatch(str(p).strip())
    ]
    if targets:
        updated["convergence_build_targets"] = targets
    if partitions:
        updated["convergence_flash_partitions"] = partitions
    command = str(updated.get("build_command") or "").strip()
    if command and (targets or partitions):
        if targets and not strategy.get("full_flash_required") and _DIRECT_MAKE_RE.fullmatch(command):
            command = f"{command} {' '.join(targets)}"
        env_prefix: list[str] = []
        if targets and "GMS_CONVERGENCE_BUILD_TARGETS=" not in command:
            env_prefix.append(f"GMS_CONVERGENCE_BUILD_TARGETS={' '.join(targets)!r}")
        if partitions and "GMS_CONVERGENCE_FLASH_PARTITIONS=" not in command:
            env_prefix.append(f"GMS_CONVERGENCE_FLASH_PARTITIONS={','.join(partitions)!r}")
        if env_prefix:
            command = f"export {' '.join(env_prefix)} && {command}"
        updated["build_command"] = command
    return updated


def build_parameters(build: dict[str, Any]) -> dict[str, Any]:
    raw = build.get("parameters") or {}
    if not isinstance(raw, dict):
        raise ValueError("build.parameters must be an object")
    parameters = dict(raw)
    for key in (
        "workspace",
        "lunch_target",
        "build_command",
        "clean_mode",
        "build_architecture",
        "vendor_sdk_source_id",
        "vendor_workspace",
        "vendor_lunch_target",
        "grf_config",
    ):
        if key in build:
            parameters.setdefault(key, build[key])
    clean_mode = str(parameters.get("clean_mode") or "").strip()
    if clean_mode:
        if clean_mode not in VALID_CLEAN_MODES:
            raise ValueError("不支持的编译清理模式，仅支持 incremental 或 make_clean")
        parameters["clean_mode"] = clean_mode
    build_arch = str(parameters.get("build_architecture") or "").strip()
    if build_arch:
        if build_arch not in VALID_BUILD_ARCHITECTURES:
            raise ValueError("不支持的编译架构模式，仅支持 single_sdk 或 grf_ssi")
        parameters["build_architecture"] = build_arch
    if "grf_config" in parameters and parameters["grf_config"] is not None:
        if not isinstance(parameters["grf_config"], dict):
            raise ValueError("build.parameters.grf_config must be an object")
    if build_arch == "grf_ssi":
        grf = parameters.get("grf_config") or {}
        vendor_ws = str(parameters.get("vendor_workspace") or grf.get("Android_VENDOR_SDK") or "").strip()
        vendor_lunch = str(parameters.get("vendor_lunch_target") or grf.get("vendor_lunch") or "").strip()
        if not vendor_ws:
            raise ValueError("GRF + SSI 编译模式必须指定 Vendor SDK 路径（Android_VENDOR_SDK）")
        if not vendor_lunch:
            raise ValueError("GRF + SSI 编译模式必须指定 Vendor Lunch Target（vendor_lunch）")
        parameters["vendor_workspace"] = vendor_ws
        parameters["vendor_lunch_target"] = vendor_lunch
    return parameters


def patchset_request(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("请选择 Gerrit Change 和 Patchset")
    answer = {key: str(value.get(key) or "").strip() for key in ("change_id", "patchset")}
    if not re.fullmatch(r"[1-9][0-9]{0,9}", answer["change_id"]) or not re.fullmatch(
        r"[1-9][0-9]{0,8}", answer["patchset"],
    ):
        raise ValueError("Gerrit Change 和 Patchset 必须是正整数")
    path = value.get("repo_path")
    if path is not None and path != "":
        from pathlib import PurePosixPath

        if (not isinstance(path, str) or len(path) > 1024 or PurePosixPath(path).is_absolute()
                or ".." in PurePosixPath(path).parts or str(PurePosixPath(path)) != path
                or any(ord(ch) < 32 for ch in path)):
            raise ValueError("SDK 仓库选择无效")
        answer["repo_path"] = path
    return answer


def patchset_requests(value: Any) -> list[dict[str, str]]:
    """Normalize legacy single-patch requests and ordered multi-patch requests."""
    patches = [value] if isinstance(value, dict) else value
    if not isinstance(patches, list) or not 1 <= len(patches) <= 10:
        raise ValueError("请选择 1 至 10 个 Gerrit 补丁")
    result = [patchset_request(patch) for patch in patches]
    if len({patch["change_id"] for patch in result}) != len(result):
        raise ValueError("请勿重复添加同一个 Gerrit Change")
    return result


async def resolve_build_patchsets(owner_id: str, value: Any) -> list[dict[str, Any]]:
    from features.build import BuildExecutionError, patch_identities

    patches = [await resolve_build_patchset(owner_id, patch) for patch in patchset_requests(value)]
    try:
        # Transport and current-patchset flags can change between preflight and launch.
        return patch_identities(patches)
    except BuildExecutionError as exc:
        raise ValueError(str(exc)) from exc


async def resolve_build_patchset(owner_id: str, value: Any) -> dict[str, Any]:
    from features.gerrit import (
        GerritSourceError,
        gerrit_config_manager,
        resolve_patchset_source,
    )

    query = patchset_request(value)
    selected = query.pop("repo_path", "")
    config = gerrit_config_manager.for_owner(owner_id).get_gerrit_dashboard_config()
    try:
        result = await resolve_patchset_source(config, **query)
    except GerritSourceError as exc:
        raise GerritSourceError(
            "无法确认指定 Gerrit Patchset，请检查 Change、Patchset 和账号的 Gerrit 配置",
            status_code=exc.status_code,
        ) from None
    if any(result[key] != expected for key, expected in query.items()):
        raise GerritSourceError("Gerrit 返回了不同的 Change 或 Patchset", status_code=409)
    if selected:
        result["repo_path"] = selected
    return result


def gerrit_change_link(value: str, base_url: str) -> dict[str, str]:
    """Parse a browser link without using it as an outbound network destination."""
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Gerrit 链接无效")
    try:
        url, base = urlsplit(value.strip()), urlsplit(base_url.rstrip("/"))
        if (url.scheme not in {"http", "https"} or not url.hostname
                or url.username or url.password or url.query or url.fragment
                or (url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80))
                != (base.scheme, base.hostname, base.port or (443 if base.scheme == "https" else 80))):
            raise ValueError("Gerrit 链接必须属于当前账号配置的 Gerrit 服务")
    except ValueError as exc:
        raise ValueError("Gerrit 链接无效或不属于当前账号配置的服务") from exc
    prefix = base.path.rstrip("/") + "/c/"
    if not url.path.startswith(prefix):
        raise ValueError("请输入 Gerrit Change 页面链接")
    match = re.fullmatch(r"(.+)/\+/([1-9][0-9]{0,9})(?:/([1-9][0-9]{0,8}))?/?", url.path[len(prefix):])
    if not match:
        raise ValueError("Gerrit 链接应包含项目和 Change 编号")
    project = unquote(match[1])
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,254}", project) or any(
        part in {"", ".", ".."} for part in project.split("/")
    ):
        raise ValueError("Gerrit 项目名无效")
    return {"project": project, "change_id": match[2], "patchset": match[3] or ""}


async def resolve_gerrit_match_links(owner_id: str, values: Any) -> list[dict[str, Any]]:
    """Resolve each supplied link against the configured, authorized Gerrit service."""
    from features.gerrit import GerritSourceError, gerrit_config_manager, resolve_patchset_source

    if not isinstance(values, list) or not 1 <= len(values) <= 10:
        raise ValueError("请输入 1 至 10 个 Gerrit 提交链接")
    config = gerrit_config_manager.for_owner(owner_id).get_gerrit_dashboard_config()
    queries = [gerrit_change_link(value, str(config.get("base_url") or "")) for value in values]
    if len({query["change_id"] for query in queries}) != len(queries):
        raise ValueError("请勿重复添加同一个 Gerrit Change")
    results = []
    for query in queries:
        result = await resolve_patchset_source(
            config, change_id=query["change_id"], patchset=query["patchset"],
        )
        if (str(result.get("change_id")) != query["change_id"]
                or result.get("project") != query["project"]
                or (query["patchset"] and str(result.get("patchset")) != query["patchset"])):
            raise GerritSourceError("Gerrit 返回的提交与链接不一致", status_code=409)
        results.append(result)
    return results

async def resolve_run_patch_identity(
    req: dict,
    owner_id: str,
    *,
    refresh: bool = False,
    cancel_check: Any = None,
) -> dict | None:
    """Common authority-neutral resolver; callers must authorize the run first."""
    from features.build import get_build_service, patch_identities

    build = (req.get("test_plan") or {}).get("build") or {}
    if "gerrit_patch" not in build:
        return None
    patches = patch_identities(await resolve_build_patchsets(owner_id, build["gerrit_patch"]))
    server_id = str(build.get("server_id") or "")
    source_id = str(build.get("sdk_source_id") or "")
    workspace = str(build_parameters(build).get("workspace") or "")
    password = str(req.get("build_server_password") or build.get("server_password") or "")

    async def resolve():
        result = await asyncio.to_thread(
            get_build_service().resolve_patch_compatibility,
            server_id, workspace, sdk_source_id=source_id, patches=patches,
            server_password=password,
            owner_id=owner_id,
            refresh=refresh,
            cancel_check=cancel_check,
        )
        return {"patches": patches, **result}

    # Runtime-password calls must not share another caller's authentication.
    if password or refresh:
        return await resolve()
    key = (owner_id, server_id, source_id, workspace, json.dumps(patches, sort_keys=True))
    return await _patch_resolution_flights.get_or_load_async(key, resolve, ttl_seconds=0)


def resolve_run_patch_identity_sync(req: dict, owner_id: str) -> dict | None:
    """Synchronous worker/plan entry, with public validation errors."""
    from features.build import BuildExecutionError, BuildNotFoundError
    from features.gerrit import GerritSourceError

    try:
        return asyncio.run(resolve_run_patch_identity(req, owner_id))
    except (BuildExecutionError, BuildNotFoundError, GerritSourceError) as exc:
        raise ValueError(str(exc)) from exc
