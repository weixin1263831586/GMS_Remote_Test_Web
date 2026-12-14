"""Shared inputs for validating and dispatching an ATS build."""

import re
from typing import Any


def build_parameters(build: dict[str, Any]) -> dict[str, Any]:
    raw = build.get("parameters") or {}
    if not isinstance(raw, dict):
        raise ValueError("build.parameters must be an object")
    parameters = dict(raw)
    for key in ("workspace", "lunch_target", "build_command"):
        if key in build:
            parameters.setdefault(key, build[key])
    return parameters


def patchset_request(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("请选择 Gerrit Change 和 Patchset")
    answer = {key: str(value.get(key) or "").strip() for key in ("change_id", "patchset")}
    if not re.fullmatch(r"[1-9][0-9]{0,9}", answer["change_id"]) or not re.fullmatch(
        r"[1-9][0-9]{0,8}", answer["patchset"],
    ):
        raise ValueError("Gerrit Change 和 Patchset 必须是正整数")
    return answer


async def resolve_build_patchset(owner_id: str, value: Any) -> dict[str, Any]:
    from features.gerrit import (
        GerritSourceError,
        gerrit_config_manager,
        resolve_patchset_source,
    )

    query = patchset_request(value)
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
    return result
