"""Workspace and Android lunch target discovery for build servers."""

from __future__ import annotations

import logging
import re
import shlex
from typing import Any

from features.build.executor import BuildExecutionError, validate_workspace


logger = logging.getLogger(__name__)


def discover_workspaces(
    server: dict[str, Any],
    backend: Any,
    base_dir: str = "",
    *,
    browse_directories: bool = False,
) -> list[str]:
    """List authorized Android SDK directories under the configured workspace root."""
    configured_root = str(server.get("workspace_root") or "").strip()
    if not configured_root.startswith("/"):
        raise BuildExecutionError("Build server requires an absolute workspace_root")
    root = validate_workspace(base_dir.strip() or configured_root, configured_root)
    # Resolve both roots on the actual build host; lexical containment is
    # insufficient if a parent component of a requested directory is a symlink.
    command = (
        f"allowed=$(realpath -e -- {shlex.quote(configured_root)}) && "
        f"candidate=$(realpath -e -- {shlex.quote(root)}) && "
        'case "$candidate/" in "${allowed%/}/"*) ;; *) exit 64;; esac && '
        'find "$candidate" -maxdepth 1 -mindepth 1 -type d -not -name ".*" '
    )
    if not browse_directories:
        command += r"\( -name '*Android*' -o -name '*android*' \) "
    command += r"-printf '%f\0' "
    code, out, err = backend._run(server, command, timeout=30)
    if code != 0:
        raise BuildExecutionError(err or out or "failed to discover SDK directories")
    # NUL-separated names preserve spaces and never interpret embedded
    # newlines as additional directories. The browser only receives safe
    # single path components; it cannot traverse a symlink.
    items = sorted({
        name for name in out.split("\0")
        if name and name not in {".", ".."} and "/" not in name
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
    })
    if len(items) > 500:
        raise BuildExecutionError("Too many source directories; narrow the authorized scan range")
    return items


def parse_scoped_lunch_options(output: str) -> list[str]:
    match = re.search(
        r"^__GMS_LUNCH_BEGIN__\s*$([\s\S]*?)^__GMS_LUNCH_END__\s*$",
        output or "",
        flags=re.MULTILINE,
    )
    return parse_lunch_options(match.group(1)) if match else []


def parse_lunch_options(output: str) -> list[str]:
    options: list[str] = []
    seen: set[str] = set()
    patterns = [
        re.compile(r"^\s*\d+[\).]\s*([A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+)\s*$"),
        re.compile(r"^\s*[-*]\s*([A-Za-z0-9_.-]+-[A-Za-z0-9_.-]+)\s*$"),
        re.compile(r"\b([A-Za-z0-9_.-]+-(?:user|userdebug|eng))\b"),
    ]
    lines = (output or "").splitlines()
    if any("Lunch menu" in line for line in lines):
        scoped: list[str] = []
        in_menu = False
        for line in lines:
            if "Lunch menu" in line:
                in_menu = True
                continue
            if in_menu and "Which would you like" in line:
                break
            if in_menu:
                scoped.append(line)
        lines = scoped

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        for pattern in patterns:
            match = pattern.search(line)
            if not match:
                continue
            value = match.group(1).strip()
            if not re.search(r"-(?:userdebug|user|eng)$", value):
                continue
            if value and value not in seen:
                seen.add(value)
                options.append(value)
            break
    return options[:200]


def discover_lunch_options(
    server: dict[str, Any],
    backend: Any,
    workspace: str,
    *,
    cache: Any,
    cache_key: tuple[str, str],
    force_refresh: bool = False,
) -> list[str]:
    """Discover Android lunch options on a build server with tiered fast-path probing."""
    workspace = validate_workspace(workspace, str(server.get("workspace_root") or ""))
    if force_refresh:
        cache.invalidate(cache_key)
    else:
        cached = cache.get(cache_key)
        if cached is not None:
            return list(cached)

    def remember(options: list[str]) -> list[str]:
        cache.set(cache_key, list(options))
        return options

    # Rockchip Android trees register the SDK-specific products below
    # device/rockchip (and occasionally vendor/rockchip). Reading those
    # declarations is much faster and more precise than asking Soong for
    # COMMON_LUNCH_CHOICES, which also includes dozens of generic AOSP
    # products that are not useful firmware targets for this SDK.
    rockchip_products_command = (
        f"cd {shlex.quote(workspace)} && "
        "timeout 12s bash --noprofile --norc -c '"
        "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
        "{ find device/rockchip -type f -name AndroidProducts.mk -exec "
        "grep -hEo \"[A-Za-z0-9_.-]+-(userdebug|user|eng)\" {} + 2>/dev/null; "
        "find vendor/rockchip -type f -name AndroidProducts.mk -exec "
        "grep -hEo \"[A-Za-z0-9_.-]+-(userdebug|user|eng)\" {} + 2>/dev/null; "
        "} 2>/dev/null | sort -u; "
        "printf \"__GMS_LUNCH_END__\\n\"'"
    )
    rockchip_code, rockchip_out, _rockchip_err = backend._run(
        server,
        rockchip_products_command,
        timeout=15,
    )
    if rockchip_code == 0:
        options = parse_scoped_lunch_options(rockchip_out)
        if options:
            return remember(options)

    # Rockchip 的 rkbuild_lunch 会在 COMMON_LUNCH_CHOICES 之上再按当前
    # SDK/板级配置生成菜单。优先解析该菜单，避免把源码树中的通用产品
    # 全部展示成可用于当前 SDK 的选项。命令运行在独立 shell 中，即使
    # stdin EOF 触发了默认项，也不会污染后续构建环境。
    rkbuild_command = (
        f"cd {shlex.quote(workspace)} && "
        "timeout 35s bash --noprofile --norc -c '"
        "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
        "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; "
        "else exit 3; fi; "
        "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
        "if declare -F rkbuild_lunch >/dev/null 2>&1; then "
        "rkbuild_lunch </dev/null 2>&1 || true; fi; "
        "printf \"__GMS_LUNCH_END__\\n\""
        "'"
    )
    rkbuild_code, rkbuild_out, _rkbuild_err = backend._run(
        server,
        rkbuild_command,
        timeout=45,
    )
    if rkbuild_code == 0:
        options = parse_scoped_lunch_options(rkbuild_out)
        if options:
            return remember(options)

    # 标准 Android 源码没有 rkbuild_lunch，回退到 envsetup 为当前源码树
    # 计算出的 COMMON_LUNCH_CHOICES，并用哨兵隔离 shell/profile 噪声。
    discover_command = (
        f"cd {shlex.quote(workspace)} && "
        "timeout 60s bash --noprofile --norc -c '"
        "unset TARGET_PRODUCT TARGET_RELEASE TARGET_BUILD_VARIANT TARGET_BUILD_APPS; "
        "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
        "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; "
        "else exit 3; fi; "
        "printf \"__GMS_LUNCH_BEGIN__\\n\"; "
        "if command -v get_build_var >/dev/null 2>&1; then "
        "get_build_var COMMON_LUNCH_CHOICES 2>/dev/null | tr \" \" \"\\n\"; fi; "
        "printf \"__GMS_LUNCH_END__\\n\""
        "'"
    )
    code, out, err = backend._run(server, discover_command, timeout=75)
    if code != 0:
        detail = (err or "").strip().splitlines()[-1:] or [""]
        raise BuildExecutionError(f"读取 {workspace} 的 lunch 选项失败{': ' + detail[0][:240] if detail[0] else ''}")
    options = parse_scoped_lunch_options(out)
    if options:
        return remember(options)

    fallback_command = (
        f"cd {shlex.quote(workspace)} && "
        "bash --noprofile --norc -c '"
        "if [ -f build/envsetup.sh ]; then source build/envsetup.sh >/dev/null 2>&1; "
        "elif [ -f build/make/envsetup.sh ]; then source build/make/envsetup.sh >/dev/null 2>&1; fi; "
        "if command -v get_build_var >/dev/null 2>&1; then "
        "TARGET_BUILD_APPS= TARGET_PRODUCT= TARGET_RELEASE= TARGET_BUILD_VARIANT= get_build_var COMMON_LUNCH_CHOICES 2>/dev/null | tr \" \" \"\\n\"; "
        "fi; "
        "grep -R --include=\"AndroidProducts.mk\" -hE \"^[[:space:]]*[A-Za-z0-9_.-]+-(userdebug|user|eng)[[:space:]]*(\\\\\\\\)?$\" device vendor 2>/dev/null || true"
        "'"
    )
    code, fallback_out, fallback_err = backend._run(server, fallback_command, timeout=120)
    if code != 0:
        raise BuildExecutionError(fallback_err or fallback_out or "failed to discover lunch options")
    options = parse_lunch_options(fallback_out)
    if not options:
        logger.warning("No lunch options discovered for workspace %s", workspace)
        raise BuildExecutionError(f"源码目录 {workspace} 未发现可用 lunch 选项，请检查 envsetup 和 AndroidProducts.mk")
    return remember(options)
