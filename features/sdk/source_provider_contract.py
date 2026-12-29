"""只读 SDK 源码 provider。

统一 ``SourceProvider`` 接口；实现三种 provider：

- ``local_git`` / ``codesearch``：见下文既有约束；
- ``ssh_git``：SDK 仓库在远端编译服务器上，经 ADR 0004 的统一 SSH 执行层
  （``SSHManager`` 连接池 + ``SSHExecutor``）在远端执行只读 git 四件套
  （``rev-parse --verify`` / ``log -1`` / ``grep`` / ``show``，全部
  ``--no-optional-locks``，参数 ``shlex.quote``，子命令白名单硬校验），
  远端仓库永不写入；SSH 凭据只从管理员部署配置解析（环境变量优先）。

共同安全约束：

- provider 与仓库根目录只来自管理员部署配置（config ``sdk_sources.providers``），
  客户端不能提供 base URL、本地路径或 SSH 目标；
- revision 必须通过 ``git rev-parse --verify <rev>^{commit}`` 解析成 commit；
- 文件读取使用 ``git show <commit>:<path>``（blob 内容），保证可复现且不读
  工作树未提交内容；
- 结果 ID 为服务端签名的 opaque token（source/commit/path 的 HMAC），后续
  read 不接受自由路径；
- 拒绝 ``.git`` 私有数据与绝对路径/``..``。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html as html_module
import json
import logging
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from foundation.config.runtime_env import env_get
from foundation.proc.processes import run_checked_command
from foundation.web.error_model import API_ERROR_CODES, ApiError


logger = logging.getLogger(__name__)

# git grep 单次超时。30s 在 frameworks/base 这类大仓的全树字面量检索
# （如 PATTERN_RESTRICTED_ANDROID_SUBTREES）上会被 deadline 掐掉，
# limited=True 且零命中，分析端随后凭记忆伪造 source 引用被证据门禁
# 拒绝（2026-10-27 晨报 #644070 实测 40.6s 超时）；放宽到 60s。
GIT_TIMEOUT_SECONDS = 60
MAX_BLOB_BYTES = 8 * 1024 * 1024
SEARCH_DEFAULT_LIMIT = 50
SEARCH_MAX_LIMIT = 200

# codesearch（OpenGrok 1.14+ /api/v1 REST）provider 参数。
CODESEARCH_TIMEOUT_SECONDS = 30
CODESEARCH_MAX_HITS_PER_FILE = 3

# result_id 是自包含的 opaque token：``src1_<base64url(payload)>_<hmac16>``。
# payload 内编码 source_id/commit/path；HMAC 防篡改，后续 read 只接受
# result_id，不再接受自由 path/commit。
RESULT_ID_PREFIX = "src1_"
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")


class SourceProviderError(Exception):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code

    def as_api_error(self) -> ApiError:
        """Publish a classified failure without exposing unexpected provider diagnostics."""
        if self.status_code != 500 and self.status_code in API_ERROR_CODES.values():
            return ApiError.from_status(str(self), self.status_code)
        logger.error("Unexpected SDK provider error", exc_info=self)
        return ApiError.internal("SDK 源码服务发生内部错误")


def _git(repo_root: str, *args: str, timeout: int = GIT_TIMEOUT_SECONDS) -> str:
    """以参数数组调用 git；任何输出异常都转成 SourceProviderError。"""
    try:
        completed = run_checked_command(["git", "-C", repo_root, *args], timeout=timeout)
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        raise SourceProviderError(
            f"git 调用失败: {type(exc).__name__}", status_code=502
        ) from exc
    if completed.code != 0:
        stderr = (completed.stderr or "").strip().splitlines()
        detail = stderr[0][:200] if stderr else f"git exit {completed.code}"
        raise SourceProviderError(f"git: {detail}", status_code=422)
    return completed.stdout


def _safe_repo_path(path: str) -> str:
    normalized = str(path or "").replace("\\", "/").strip()
    if not normalized or normalized.startswith("/") or "\x00" in normalized:
        raise SourceProviderError("非法路径", status_code=422)
    parts = [part for part in normalized.split("/") if part not in (".", "")]
    if ".." in parts or ".git" in parts or re.match(r"^[A-Za-z]:", normalized):
        raise SourceProviderError("非法路径", status_code=422)
    normalized = "/".join(parts)
    # 只拒绝 .git 目录本身；.github/.gitignore 等合法路径不受前缀误伤。
    parts = normalized.split("/")
    if parts[0] == ".git" or ".git" in parts:
        raise SourceProviderError("拒绝读取 .git 私有数据", status_code=422)
    return normalized


@dataclass(frozen=True)
class ProviderConfig:
    source_id: str
    provider: str
    repo_root: str = ""
    default_revision: str = ""
    # codesearch 专用：OpenGrok /api/v1 base_url、项目名与 Bearer token。
    base_url: str = ""
    project: str = ""
    token: str = ""
    # ssh_git 专用：远端编译服务器连接参数（只读 git 检索）。
    ssh_host: str = ""
    ssh_port: int = 22
    ssh_username: str = ""
    ssh_use_key_auth: bool = False
    ssh_key_path: str = ""
    ssh_password: str = ""
    # ssh_git repo_manifest 多仓模式：非空时 repos 为远端子仓绝对路径
    # （有序），检索按子仓逐仓 HEAD 聚合；为空时退回单 git 仓模式
    # （repo_root 必须本身是 git 仓库）。
    repos: tuple[str, ...] = ()
    # ssh_git 全量发现模式：不再依赖手工维护的 repos 清单，检索前自动
    # 枚举 repo_root 下全部 git 子仓（find -name .git，剪除 .repo 内部），
    # 结果缓存（进程内 + data_root 磁盘，TTL 过期后下次检索重新发现）。
    discover_repos: bool = False
    discover_ttl_hours: int = 24
    # 展示元数据：Android 版本标签（如 "16"），来自静态配置或用户注册
    # 记录；仅供管理页「Android 版本」列展示，不参与检索语义。
    android_version: str = ""
    # 租户归属标识（静态配置为空，用户私有源为规范化后的 owner_id），
    # 用于隔离远端仓库发现磁盘缓存等租户级状态。
    owner_id: str = ""


def _codesearch_token(item: dict[str, Any]) -> str:
    """token 来源：token_env 环境变量优先（避免明文入库），其次明文 token。"""
    token_env = str(item.get("token_env") or "").strip()
    if token_env:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise SourceProviderError(
                f"source '{item.get('source_id')}' 的 token_env 非法", status_code=422
            )
        return str(env_get(token_env, "") or "").strip()
    return str(item.get("token") or "").strip()


def _ssh_password(item: dict[str, Any]) -> str:
    """ssh_git 口令来源：ssh_password_env 环境变量优先，其次明文 ssh_password。"""
    password_env = str(item.get("ssh_password_env") or "").strip()
    if password_env:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", password_env):
            raise SourceProviderError(
                f"source '{item.get('source_id')}' 的 ssh_password_env 非法",
                status_code=422,
            )
        return str(env_get(password_env, "") or "").strip()
    return str(item.get("ssh_password") or "").strip()


def load_provider_configs(config: dict[str, Any]) -> list[ProviderConfig]:
    section = (config or {}).get("sdk_sources") or {}
    providers: list[ProviderConfig] = []
    seen: set[str] = set()
    for item in section.get("providers") or []:
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("source_id") or "").strip()
        provider = str(item.get("provider") or "").strip()
        repo_root = str(item.get("repo_root") or "").strip()
        if not source_id or source_id in seen:
            continue
        if provider == "codesearch":
            base_url = str(item.get("base_url") or "").strip()
            project = str(item.get("project") or "").strip()
            if not base_url or not project:
                logger.warning(
                    "codesearch SDK source '%s' 缺少 base_url/project，已忽略", source_id
                )
                continue
            try:
                token = _codesearch_token(item)
            except SourceProviderError as exc:
                logger.warning("%s", exc)
                continue
            if not token:
                logger.warning(
                    "codesearch SDK source '%s' 无可用 token，已忽略", source_id
                )
                continue
            seen.add(source_id)
            providers.append(ProviderConfig(
                source_id=source_id,
                provider=provider,
                default_revision=str(item.get("default_revision") or "").strip(),
                base_url=base_url,
                project=project,
                token=token,
                android_version=str(item.get("android_version") or "").strip(),
            ))
            continue
        if provider == "ssh_git":
            ssh_host = str(item.get("ssh_host") or "").strip()
            repos = tuple(dict.fromkeys(
                str(x).strip() for x in (item.get("repos") or []) if str(x).strip()
            ))
            discover_repos = bool(item.get("discover_repos"))
            if not ssh_host or (not repo_root and not repos and not discover_repos):
                logger.warning(
                    "ssh_git SDK source '%s' 缺少 ssh_host 或 repo_root/repos/"
                    "discover_repos，已忽略",
                    source_id,
                )
                continue
            use_key_auth = bool(item.get("ssh_use_key_auth"))
            try:
                ssh_password = _ssh_password(item)
            except SourceProviderError as exc:
                logger.warning("%s", exc)
                continue
            if not use_key_auth and not ssh_password:
                logger.warning(
                    "ssh_git SDK source '%s' 未配置密钥认证且无可用口令，已忽略",
                    source_id,
                )
                continue
            try:
                discover_ttl = max(1, int(item.get("discover_ttl_hours") or 24))
            except (TypeError, ValueError):
                discover_ttl = 24
            seen.add(source_id)
            providers.append(ProviderConfig(
                source_id=source_id,
                provider=provider,
                repo_root=repo_root,
                default_revision=str(item.get("default_revision") or "").strip(),
                ssh_host=ssh_host,
                ssh_port=int(item.get("ssh_port") or 22),
                ssh_username=str(item.get("ssh_username") or "").strip(),
                ssh_use_key_auth=use_key_auth,
                ssh_key_path=str(item.get("ssh_key_path") or "").strip(),
                ssh_password=ssh_password,
                repos=repos,
                discover_repos=discover_repos,
                discover_ttl_hours=discover_ttl,
                android_version=str(item.get("android_version") or "").strip(),
                owner_id=str(item.get("owner_id") or "").strip(),
            ))
            continue
        if provider != "local_git":
            logger.warning("未知 SDK provider 类型已忽略: %s", provider)
            continue
        if not repo_root:
            continue
        seen.add(source_id)
        providers.append(
            ProviderConfig(
                source_id=source_id,
                provider=provider,
                repo_root=repo_root,
                default_revision=str(item.get("default_revision") or "").strip(),
                android_version=str(item.get("android_version") or "").strip(),
                owner_id=str(item.get("owner_id") or "").strip(),
            )
        )
    return providers


def _make_signed_id(payload: dict[str, Any], secret: bytes) -> str:
    """模块级 result_id 签名：``src1_<base64url(payload)>_<hmac16>``。"""
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).decode("ascii").rstrip("=")
    signature = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()[:16]
    return f"{RESULT_ID_PREFIX}{encoded}_{signature}"


def decode_signed_id(result_id: str, secret: bytes) -> dict[str, Any]:
    """校验并解码自包含 result_id 载荷；任何失败都是 422。"""
    value = str(result_id or "").strip()
    if not value.startswith(RESULT_ID_PREFIX):
        raise SourceProviderError("result_id 格式非法", status_code=422)
    encoded, sep, signature = value[len(RESULT_ID_PREFIX):].rpartition("_")
    if not sep or not encoded or not signature:
        raise SourceProviderError("result_id 格式非法", status_code=422)
    # 非 ASCII 载荷在这里是非法输入（签名内容只可能是 base64url/hex），
    # 必须映射 422 而不是让 UnicodeEncodeError 穿透成 500。
    if not encoded.isascii():
        raise SourceProviderError("result_id 格式非法", status_code=422)
    expected = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(expected, signature):
        raise SourceProviderError("result_id 校验失败", status_code=422)
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )
    except (ValueError, UnicodeDecodeError) as exc:
        raise SourceProviderError("result_id 载荷非法", status_code=422) from exc
    if not isinstance(payload, dict):
        raise SourceProviderError("result_id 载荷非法", status_code=422)
    return payload


def _strip_opengrok_path(raw_path: str, project: str) -> str:
    """/<project>/<repo path> -> <repo path>；无项目前缀时仅去掉开头斜杠。"""
    marker = f"/{project}/"
    text = str(raw_path or "")
    if marker in text:
        return text.split(marker, 1)[1]
    return text.lstrip("/")


_OPENGROK_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html_tags(value: str) -> str:
    return html_module.unescape(_OPENGROK_TAG_RE.sub("", str(value or ""))).strip()


def _opengrok_line_number(value: Any) -> int:
    try:
        return int(str(value or "").strip())
    except (TypeError, ValueError):
        return 0
