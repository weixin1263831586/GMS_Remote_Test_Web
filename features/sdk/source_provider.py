"""SDK source providers and registry public surface.

provider 实现按模块拆分：``local_git`` 见 :mod:`source_local_git`、
``codesearch`` 见 :mod:`source_codesearch`、``ssh_git``（远端编译服务器
只读检索）见 :mod:`source_ssh_git`；本模块只保留注册表与进程级初始化，
并 re-export 各 provider 以维持既有公共导出面。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from foundation.config.paths import require_owner_id
from foundation.config.private import config_file_stamp

from .source_codesearch import CodesearchProvider
from .source_local_git import LocalGitProvider
from .source_provider_contract import (
    CODESEARCH_TIMEOUT_SECONDS as CODESEARCH_TIMEOUT_SECONDS,
)
from .source_provider_contract import (
    ProviderConfig as ProviderConfig,
)
from .source_provider_contract import (
    SourceProviderError as SourceProviderError,
)
from .source_provider_contract import (
    decode_signed_id as decode_signed_id,
)
from .source_provider_contract import (
    load_provider_configs as load_provider_configs,
)
from .source_ssh_git import SSHGitProvider
from .source_user_store import UserSourceStore as UserSourceStore
from .source_user_store import UserSourceStoreError as UserSourceStoreError
from .source_user_store import (
    user_source_to_provider_config as user_source_to_provider_config,
)


class SourceRegistry:
    """管理所有已配置 provider；secret 用于 result_id 签名。"""

    _PROVIDER_CLASSES = {
        "local_git": LocalGitProvider,
        "codesearch": CodesearchProvider,
        "ssh_git": SSHGitProvider,
    }

    def __init__(self, configs: list[ProviderConfig], secret: bytes):
        self._providers: dict[str, LocalGitProvider | CodesearchProvider | SSHGitProvider] = {}
        for item in configs:
            provider_class = self._PROVIDER_CLASSES.get(item.provider)
            if provider_class is None:  # load_provider_configs 已过滤；双保险
                continue
            self._providers[item.source_id] = provider_class(item, secret)

    def list_sources(self) -> list[dict[str, Any]]:
        # repo_root 永不暴露；ssh_git 额外给出连接目标（host:port）与
        # 检索模式，供管理页只读展示——不含任何凭据。
        listing = []
        for provider in self._providers.values():
            entry = {
                "source_id": provider.config.source_id,
                "provider": provider.kind,
                "default_revision": provider.config.default_revision,
                "android_version": provider.config.android_version,
                "repo_root_exposed": False,
            }
            if isinstance(provider, SSHGitProvider):
                entry["ssh_host"] = provider.config.ssh_host
                entry["ssh_port"] = provider.config.ssh_port
                entry["ssh_username"] = provider.config.ssh_username
                entry["multi_repo"] = provider._multi
                entry["discover_repos"] = provider.config.discover_repos
            listing.append(entry)
        return listing

    def get(self, source_id: str) -> LocalGitProvider | CodesearchProvider | SSHGitProvider:
        provider = self._providers.get(str(source_id or "").strip())
        if provider is None:
            raise SourceProviderError(
                f"SDK source '{source_id}' 未配置；可用: {sorted(self._providers)}",
                status_code=404,
            )
        return provider

    def read_signed(
        self, result_id: str, *, offset: int = 0, limit: int = 400,
        unit: str = "lines", expected_sha256: str = "",
        principal: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """用自包含 result_id 读取；provider 由 result_id 载荷决定。

        ``principal``（owner, actor）来自已完成权限校验的路由，只用于给
        共享字节缓存分区；SDK 内部调用方不带 principal 时按不缓存读取。
        """
        # 先用一个临时 provider 解码载荷以拿到 source_id（所有 provider 共享
        # registry secret，解码结果一致）。
        any_provider = next(iter(self._providers.values()), None)
        if any_provider is None:
            raise SourceProviderError("SDK source 未配置", status_code=404)
        decoded = decode_signed_id(result_id, any_provider._secret)
        provider = self.get(str(decoded.get("source_id") or ""))
        if unit == "bytes":
            if not isinstance(provider, LocalGitProvider):
                raise SourceProviderError("Byte-exact reads require a commit-pinned Git source", status_code=422)
            return provider.read_bytes_signed(
                result_id, offset=offset, limit=limit, expected_sha256=expected_sha256,
                principal=principal,
            )
        return provider.read_signed(result_id, offset=offset, limit=limit)

    def verify_workspace_manifest(self, manifest_id: str, revision: str = "") -> dict[str, Any]:
        """Resolve the provider from a signed ``manifest_id`` and re-check it.

        The token names its own source, so verification never accepts a
        client-chosen source to look the pin up in.
        """
        any_provider = next(iter(self._providers.values()), None)
        if any_provider is None:
            raise SourceProviderError("SDK source 未配置", status_code=404)
        decoded = decode_signed_id(manifest_id, any_provider._secret)
        provider = self.get(str(decoded.get("source_id") or ""))
        if not isinstance(provider, LocalGitProvider):
            raise SourceProviderError(
                f"SDK 源 '{provider.config.source_id}'（{provider.kind}）不支持工作区 manifest 复核",
                status_code=422,
            )
        return provider.verify_workspace_manifest(manifest_id, revision)


DEFAULT_SDK_OWNER_ID = "anonymous"
_MAX_CACHED_OWNERS = 256

_RUNTIME_LOCK = threading.RLock()
_REGISTRY: SourceRegistry | None = None
# reload 复用的密钥与静态配置快照（initialize 时缓存；未初始化时为 None）。
_REGISTRY_SECRET: bytes | None = None
_LAST_STATIC_CONFIG: dict[str, Any] | None = None
_USER_STORE: UserSourceStore | None = None
_USER_STORES: OrderedDict[tuple[str, str], UserSourceStore] = OrderedDict()
_REGISTRIES: OrderedDict[str, SourceRegistry] = OrderedDict()
_REGISTRY_BUILT_AT_BY_OWNER: dict[
    str, tuple[int, int, int, int, int] | tuple[str] | None
] = {}


def _reset_source_runtime_state() -> None:
    global _REGISTRY, _REGISTRY_SECRET, _LAST_STATIC_CONFIG, _USER_STORE, _REGISTRY_BUILT_AT
    with _RUNTIME_LOCK:
        _REGISTRY = None
        _REGISTRY_SECRET = None
        _LAST_STATIC_CONFIG = None
        _USER_STORE = None
        _USER_STORES.clear()
        _REGISTRIES.clear()
        _REGISTRY_BUILT_AT_BY_OWNER.clear()
        _REGISTRY_BUILT_AT = None


def _register_sdk_source_provider_reset() -> None:
    from foundation.storage.store_registry import process_store_registry

    process_store_registry.register_reset_hook(
        "features.sdk.source_provider",
        _reset_source_runtime_state,
    )


_register_sdk_source_provider_reset()


def _owner_registry_secret(secret: bytes, owner_id: str) -> bytes:
    """按租户派生独立的 HMAC 签名子密钥，防止同名 source_id 跨用户重放令牌。"""
    return hmac.new(
        secret, f"owner:{owner_id}".encode(), hashlib.sha256
    ).digest()


def _normalize_owner_id(owner_id: str | None = None) -> str:
    raw = str(owner_id or "").strip()
    if not raw or raw.lower() == DEFAULT_SDK_OWNER_ID:
        return DEFAULT_SDK_OWNER_ID
    return require_owner_id(raw)


def registry_state(owner_id: str | None = None) -> str:
    """注册表状态：UNINITIALIZED / AVAILABLE / UNAVAILABLE。

    进程内未初始化 ≠ 部署确认无 source。独立 Worker /
    CLI 必须先调用 :func:`initialize_source_runtime`；否则
    ``sdk_sources_available()`` 不能当作"部署没有 SDK 源"的证据。
    """
    if _REGISTRY is None:
        return "UNINITIALIZED"
    if _REGISTRY_SECRET is None or owner_id is None:
        return "AVAILABLE" if _REGISTRY.list_sources() else "UNAVAILABLE"
    owner = _normalize_owner_id(owner_id)
    if owner not in _REGISTRIES:
        try:
            reg = source_registry(owner_id=owner)
        except Exception:
            logger.exception("SDK source registry 惰性加载失败（owner=%s）", owner)
            return "UNAVAILABLE"
    else:
        reg = _REGISTRIES.get(owner)
    if reg is None:
        return "UNAVAILABLE"
    return "AVAILABLE" if reg.list_sources() else "UNAVAILABLE"


def initialize_source_runtime(config: dict[str, Any] | None = None) -> str:
    """进程无关的 SDK source 运行时初始化（FastAPI / Worker / CLI 共用）。

    之前只有 Web bootstrap 调 configure_source_registry，导致独立
    daily-brief Worker 的 ``sdk_sources_available()`` 恒为 False，evidence
    gate 对测试类失败降级放行（与 Web 进程行为不一致）。返回 registry
    状态字符串。

    配置读取 / 密钥派生失败时**显式抛错**，绝不吞异常后用空配置兜底：
    registry 保持 UNINITIALIZED（``sdk_sources_available()`` → None），
    evidence gate 按 fail-safe 强制取证，而不是把初始化失败误标成
    UNAVAILABLE（部署明明配置了 source 却被降级）。

    配置来源 = 静态 ``configs/local/config.json`` 的
    ``sdk_sources.providers`` **加上**该账号在「用户管理 → SDK 配置」注册的
    私有动态源（:mod:`features.sdk.source_user_store`）；同 source_id 冲突时
    静态配置优先，动态条目跳过并告警。
    """
    global _REGISTRY_SECRET, _LAST_STATIC_CONFIG
    if config is None:
        # 与 Web bootstrap 相同的配置来源；features → foundation 是合法
        # 依赖方向（注意实际模块是 foundation.config）。
        from foundation.config import config_manager

        config = config_manager.load_config()
    from foundation.security.secrets import derive_application_key

    secret = derive_application_key("gms-sdk-source-v1:")
    with _RUNTIME_LOCK:
        _REGISTRY_SECRET = secret
        _LAST_STATIC_CONFIG = dict(config or {})
        _REGISTRIES.clear()
        _REGISTRY_BUILT_AT_BY_OWNER.clear()
    _rebuild_source_registry(_LAST_STATIC_CONFIG, secret, owner_id=DEFAULT_SDK_OWNER_ID)
    return registry_state()


def user_source_store(owner_id: str | None = None) -> UserSourceStore:
    """按账号隔离的用户 SDK 源存储（进程内按 (project_root, owner_id) 有界缓存）。"""
    from foundation.config import settings
    from foundation.config.paths import sdk_user_sources_path

    owner = _normalize_owner_id(owner_id)
    root_key = str(Path(settings.project_root).resolve())
    cache_key = (root_key, owner)
    with _RUNTIME_LOCK:
        store = _USER_STORES.get(cache_key)
        if store is not None:
            _USER_STORES.move_to_end(cache_key)
            return store
        store = UserSourceStore(
            sdk_user_sources_path(settings.project_root, owner)
        )
        _USER_STORES[cache_key] = store
        while len(_USER_STORES) > _MAX_CACHED_OWNERS:
            _USER_STORES.popitem(last=False)
        return store


def _build_registry_configs(
    config: dict[str, Any], *, owner_id: str | None = None
) -> list[ProviderConfig]:
    """静态 providers + 指定账号的私有注册源合并。

    单条记录解密/解析失败只跳过该条（不拖垮其他源与静态源）；但存储
    **文件损坏**（JSON 解析失败）必须向上抛——吞掉它会让热重载/初始化
    用"没有用户源"的空视图重建 registry，表现为已注册源静默消失。
    """
    providers = load_provider_configs(config)
    static_ids = {item.source_id for item in providers}
    try:
        records = user_source_store(owner_id).list_sources()
    except UserSourceStoreError:
        raise  # 存储文件损坏/不可读：调用方决定保留旧 registry 或显式失败
    except ValueError as exc:
        if _normalize_owner_id(owner_id) == DEFAULT_SDK_OWNER_ID:
            return providers
        logger.warning("用户 SDK 源存储不可读，仅使用静态配置：%s", exc)
        return providers
    except Exception as exc:
        logger.warning("用户 SDK 源存储不可读，仅使用静态配置：%s", exc)
        return providers
    for record in records:
        sid = str(record.get("source_id") or "")
        if not sid or sid in static_ids:
            if sid in static_ids:
                logger.warning(
                    "用户 SDK 源 '%s' 与静态配置冲突，静态优先，已跳过", sid
                )
            continue
        try:
            password = UserSourceStore.password_from_record(record)
            item = user_source_to_provider_config(record, password=password)
            item["owner_id"] = _normalize_owner_id(owner_id)
            provider_config = load_provider_configs(
                {"sdk_sources": {"providers": [item]}}
            )
            if provider_config:
                providers.append(provider_config[0])
        except UserSourceStoreError as exc:
            logger.warning("用户 SDK 源 '%s' 加载失败，已跳过：%s", sid, exc)
        except Exception as exc:
            logger.warning("用户 SDK 源 '%s' 构建异常，已跳过：%s", sid, exc)
    return providers


def reload_source_runtime(owner_id: str | None = None) -> str:
    """「添加SDK / 编辑 / 删除」后的进程内按账号热重载（不重新派生密钥）。

    复用 initialize 时的静态配置快照（:data:`_LAST_STATIC_CONFIG`），否则
    空 config 会把静态 providers 全部清掉。进程尚未初始化时回退到完整
    :func:`initialize_source_runtime` 并按需构建目标账号注册表。
    """
    owner = _normalize_owner_id(owner_id)
    if _REGISTRY_SECRET is None:
        initialize_source_runtime()
        if owner == DEFAULT_SDK_OWNER_ID:
            return registry_state(owner_id=owner)
    assert _REGISTRY_SECRET is not None
    _rebuild_source_registry(_LAST_STATIC_CONFIG or {}, _REGISTRY_SECRET, owner_id=owner)
    return registry_state(owner_id=owner)


def _rebuild_source_registry(
    config: dict[str, Any], secret: bytes, *, owner_id: str | None = None
) -> SourceRegistry:
    global _REGISTRY, _REGISTRY_BUILT_AT
    owner = _normalize_owner_id(owner_id)
    # 在读取记录前取指纹：构建期间的并发写入必须由下一次读检测到。
    fingerprint = _user_store_fingerprint(owner)
    owner_secret = _owner_registry_secret(secret, owner)
    registry = SourceRegistry(_build_registry_configs(config, owner_id=owner), owner_secret)
    with _RUNTIME_LOCK:
        _REGISTRIES[owner] = registry
        _REGISTRIES.move_to_end(owner)
        _REGISTRY_BUILT_AT_BY_OWNER[owner] = fingerprint
        while len(_REGISTRIES) > _MAX_CACHED_OWNERS:
            evicted_owner, _ = _REGISTRIES.popitem(last=False)
            if evicted_owner == DEFAULT_SDK_OWNER_ID and _REGISTRY is not None:
                _REGISTRIES[DEFAULT_SDK_OWNER_ID] = _REGISTRY
                _REGISTRIES.move_to_end(DEFAULT_SDK_OWNER_ID)
            else:
                _REGISTRY_BUILT_AT_BY_OWNER.pop(evicted_owner, None)
        if owner == DEFAULT_SDK_OWNER_ID:
            _REGISTRY = registry
            _REGISTRY_BUILT_AT = fingerprint
    return registry


def configure_source_registry(configs: list[ProviderConfig], secret: bytes) -> None:
    global _REGISTRY, _REGISTRY_SECRET, _REGISTRY_BUILT_AT
    registry = SourceRegistry(configs, secret)
    fingerprint = _user_store_fingerprint(DEFAULT_SDK_OWNER_ID)
    with _RUNTIME_LOCK:
        _REGISTRY = registry
        _REGISTRY_SECRET = None
        _REGISTRY_BUILT_AT = fingerprint
        _REGISTRIES.clear()
        _REGISTRY_BUILT_AT_BY_OWNER.clear()
        _REGISTRIES[DEFAULT_SDK_OWNER_ID] = registry
        _REGISTRY_BUILT_AT_BY_OWNER[DEFAULT_SDK_OWNER_ID] = fingerprint


_REGISTRY_BUILT_AT: tuple[int, int, int, int, int] | tuple[str] | None = None


_FINGERPRINT_MISSING: tuple[str] = ("missing",)


def _user_store_fingerprint(
    owner_id: str | None = None,
) -> tuple[int, int, int, int, int] | tuple[str] | None:
    """用户存储文件指纹（三态）。

    - 文件标识：存储存在，包含 inode 以识别时间戳相同的原子替换；
    - ``_FINGERPRINT_MISSING``：文件确认不存在（无用户源的基线，与
      "存在但内容没变"是不同状态——文件被删除后旧 registry 必须重建，
      不能继续用已消失的用户源）；
    - ``None``：stat 失败（权限/I/O 错误）——**歧义态**，调用方必须按
      "可能已变化"处理（触发重建），不能当作无变化静默沿用旧 registry。
    """
    try:
        stamp = config_file_stamp(user_source_store(owner_id).path)
    except ValueError:
        if _normalize_owner_id(owner_id) == DEFAULT_SDK_OWNER_ID:
            return _FINGERPRINT_MISSING
        return None
    except OSError:
        return None
    return _FINGERPRINT_MISSING if stamp is None else stamp


def _registry_is_stale(owner_id: str | None = None) -> bool:
    """构建后该账号存储被其他进程改动（或尚未加载/文件消失/stat 失败）→ 需要重建。"""
    if _REGISTRY is None or _REGISTRY_SECRET is None:
        return False  # 未初始化进程或显式注入的测试 registry 不做隐式重建
    owner = _normalize_owner_id(owner_id)
    if owner not in _REGISTRIES:
        return True
    current = _user_store_fingerprint(owner)
    if current is None:
        # stat 歧义态：保守判定为 stale。重建读失败时保留旧 registry 并
        # 记录错误（显式可见），绝不把"读不出状态"当成"没有变化"。
        return True
    return current != _REGISTRY_BUILT_AT_BY_OWNER.get(owner)


def source_registry(owner_id: str | None = None) -> SourceRegistry:
    """按账号隔离的 SDK source registry。

    进程必须先通过 :func:`initialize_source_runtime` 初始化，未初始化返回
    503，保留证据门禁所需的 UNINITIALIZED 状态。读路径检测其他进程对该账号
    源存储的更新，按需重建该账号的 registry。重建失败会留用旧 registry 并记录错误。
    """
    if _REGISTRY is None:
        raise SourceProviderError(
            "SDK source 运行时未初始化；请先调用 initialize_source_runtime()",
            status_code=503,
        )
    if _REGISTRY_SECRET is None:
        return _REGISTRY
    owner = _normalize_owner_id(owner_id)
    if _registry_is_stale(owner):
        try:
            reload_source_runtime(owner_id=owner)
        except Exception:
            if owner in _REGISTRIES:
                logger.exception("SDK source registry 热更新失败；沿用旧 registry")
            else:
                raise
    with _RUNTIME_LOCK:
        reg = _REGISTRIES.get(owner)
        if reg is not None:
            _REGISTRIES.move_to_end(owner)
            return reg
    # 并发 initialize 清空后按需重建目标租户，严禁静默回退到 anonymous 注册表。
    reload_source_runtime(owner_id=owner)
    with _RUNTIME_LOCK:
        reg = _REGISTRIES.get(owner)
        if reg is not None:
            return reg
    raise SourceProviderError(
        "SDK source 运行时尚未就绪，请稍后重试", status_code=503
    )


logger = logging.getLogger(__name__)

__all__ = [
    "CODESEARCH_TIMEOUT_SECONDS",
    "DEFAULT_SDK_OWNER_ID",
    "CodesearchProvider",
    "LocalGitProvider",
    "ProviderConfig",
    "SSHGitProvider",
    "SourceProviderError",
    "SourceRegistry",
    "UserSourceStore",
    "UserSourceStoreError",
    "configure_source_registry",
    "initialize_source_runtime",
    "load_provider_configs",
    "registry_state",
    "reload_source_runtime",
    "source_registry",
    "user_source_store",
    "user_source_to_provider_config",
]


def sdk_sources_available(owner_id: str | None = None) -> bool | None:
    """Whether any SDK source provider is configured for ``owner_id`` in this process.

    Public surface for other features (e.g. the daily brief's evidence gate):
    an empty *initialized* registry means source-level verification tools
    have nothing to query, so the gate degrades instead of dead-locking
    test-failure issues. ``None`` = 进程未初始化（fail-safe：调用方不得
    由此降级，evidence gate 按强制处理）。
    """
    if _REGISTRY is None:
        return None
    # registry 已初始化（AVAILABLE/UNAVAILABLE）：空 registry = 该账号确认
    # 无源（降级依据），有源 = 要求取证。读路径同样检查跨进程更新，
    # 避免初始为空的 Worker 永久绕过新注册源的取证要求。
    return bool(source_registry(owner_id=owner_id).list_sources())
