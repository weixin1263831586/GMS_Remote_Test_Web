"""
配置管理器 - 核心业务逻辑
"""
import copy
import getpass
import json
import logging
import os
import re
import socket
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from foundation.config.paths import (
    example_config_path,
    runtime_config_path,
    static_config_path,
    user_tools_path,
    user_utility_tools_path,
    utility_tools_config_path,
    websites_config_path,
)
from foundation.config.private import config_file_stamp, write_private_json
from foundation.config.runtime_env import env_get
from foundation.config.runtime_settings import RuntimeSettings
from foundation.config.runtime_store import RuntimeConfigStore
from foundation.net.networking import is_local_host
from foundation.observability.timestamps import utc_iso
from foundation.ssh_runtime.client import find_device_host_password


logger = logging.getLogger(__name__)


settings = RuntimeSettings.from_environment()

PROJECT_ROOT = str(settings.project_root)
SERVER_PORT = settings.server_port
GMS_ENV = settings.environment
SERVER_HOST = settings.server_host
DEFAULT_SERVER_URL = env_get('GMS_SERVER_URL', f'http://server:{SERVER_PORT}')


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = str(env_get(name, str(default)) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; falling back to %d", name, raw, default)
        return default
    return value if value > 0 else default


DEFAULT_FAVICON_TIMEOUT = 10
MAX_BATCH_SIZE = 20
MAX_LOG_ENTRIES = 1000
CLEANUP_INTERVAL_SECONDS = _parse_positive_int_env('GMS_CLEANUP_INTERVAL_SECONDS', 600)
USER_STATE_MAX_AGE_HOURS = 24
USER_STATE_STALE_RUNNING_HOURS = 8
UPLOAD_PROGRESS_MAX_AGE_SECONDS = 600
USBIP_STATE_MAX_AGE_SECONDS = 86400
FIRMWARE_UPLOAD_PROGRESS_MAX_ITEMS_PER_CLIENT = 1
DEVICE_CACHE_TTL = 3
DEVICE_SSH_POOLS_MAX = 10
VALID_NOTIFICATION_LEVELS = {'info', 'success', 'warning', 'error'}
MAX_NOTIFICATIONS_PER_CLIENT = 200
JADX_PATH = os.path.join(PROJECT_ROOT, 'tools', 'jadx', 'bin', 'jadx')
# 上传目录跟随 GMS_DATA_ROOT（见 RuntimeSettings.data_root），与其它运行
# 数据一致；项目根下的 data/ 只是默认值。
APK_UPLOAD_DIR = os.path.join(str(settings.data_root), 'apk_uploads')
APK_MAX_FILE_SIZE = 500 * 1024 * 1024
APK_MAX_SOURCE_FILE_SIZE = 2 * 1024 * 1024
APK_MAX_TASKS = 50  # Retained APK analysis tasks per resource-owner account.
JADX_TIMEOUT = 600
# 固件/工具 SCP 传输的单调时钟 deadline（秒）：卡死的传输按 504 收口，
# 不得永挂。可用 GMS_FIRMWARE_TRANSFER_TIMEOUT 按网络情况调整。
FIRMWARE_TRANSFER_TIMEOUT = _parse_positive_int_env('GMS_FIRMWARE_TRANSFER_TIMEOUT', 3600)
REDMINE_ISSUE_ID_CACHE_MAX_SIZE = 100
TOOLS_DATA_FILE = str(user_tools_path(PROJECT_ROOT))
USER_UTILITY_TOOLS_FILE = str(user_utility_tools_path(PROJECT_ROOT))
WEBSITES_CONFIG_FILE = str(websites_config_path(PROJECT_ROOT))
UTILITY_TOOLS_CONFIG_FILE = str(utility_tools_config_path(PROJECT_ROOT))

# 测试 Wi-Fi 默认值统一从 config.json 的 wifi 节点读取。
DEFAULT_WIFI_SSID = ""
DEFAULT_WIFI_PASSWORD = ""

PLACEHOLDER_PATTERN = re.compile(r'\$\{([^}]+)\}')


class ConfigManager:
    """Reads/writes static + runtime config with a short TTL cache to cut disk I/O."""

    def __init__(
        self,
        base_dir: str = None,
        cache_ttl: int = 5,
        project_root: str | Path | None = None,
    ):
        """Configure the config root (default: this module's dir) and cache TTL (default 5s)."""
        if project_root is not None:
            root = Path(project_root).resolve()
            base_dir = str(root / 'foundation')
        if base_dir is None:
            # Runtime resources live next to the Nuitka executable in the
            # source-free distribution. Keep source-checkout behavior intact.
            compiled_root = env_get("GMS_PROJECT_ROOT", "").strip()
            base_dir = (
                str(Path(compiled_root).resolve() / "foundation")
                if compiled_root else str(Path(__file__).resolve().parents[1])
            )

        self.base_dir = base_dir
        self.project_root = Path(base_dir).resolve().parent
        # 配置文件位于 configs 目录。真实 config.json 属于本机部署数据
        # （不入库）；缺失时回退到随源码携带的 config.example.json，
        # 保证全新 checkout / CI 可直接启动。
        self.config_path = str(static_config_path(self.project_root))
        self.config_fallback_path = str(example_config_path(self.project_root))
        self.runtime_config_path = str(runtime_config_path(self.project_root))
        self._runtime_store = RuntimeConfigStore(self.project_root)

        self._cache: dict[str, Any] | None = None
        self._cache_json: str | None = None
        self._cache_timestamp: float = 0
        self._cache_ttl: int = cache_ttl
        self._cache_lock: threading.Lock = threading.Lock()
        self._runtime_write_lock = threading.RLock()

        self._file_stamps = None
        self._section_normalizers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}
        self._section_denormalizers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}

    @staticmethod
    def _serialize_cache(config: dict[str, Any] | None) -> str | None:
        if not config:
            return None
        try:
            return json.dumps(config, ensure_ascii=False, separators=(',', ':'))
        except (TypeError, ValueError):
            return None

    def load_config(self, force_reload: bool = False) -> dict[str, Any]:
        """Return the merged static+runtime config, bypassing the cache when force_reload."""
        if not force_reload:
            current_time = time.time()
            with self._cache_lock:
                has_fresh_cache = (
                    self._cache is not None
                    and self._file_stamps is not None
                    and current_time - self._cache_timestamp <= self._cache_ttl
                )
                cached_stamps = self._file_stamps if has_fresh_cache else None
                cached_json = self._cache_json if has_fresh_cache else None
                cached_fallback = (
                    copy.deepcopy(self._cache)
                    if has_fresh_cache and cached_json is None and self._cache
                    else None
                )
            if has_fresh_cache:
                try:
                    stamps_match = cached_stamps == self._config_stamps()
                except OSError as e:
                    logger.warning("Error checking config file identity: %s", e)
                    stamps_match = False
                if stamps_match:
                    if cached_json is not None:
                        return json.loads(cached_json)
                    return cached_fallback if cached_fallback is not None else {}

        with self._runtime_transaction(), self._cache_lock:
            current_time = time.time()
            if not force_reload and self._is_cache_valid(current_time):
                if self._cache_json is not None:
                    return json.loads(self._cache_json)
                return copy.deepcopy(self._cache) if self._cache else {}

            config = self._load_and_merge_config()

            self._cache = config
            self._cache_json = self._serialize_cache(config)
            self._cache_timestamp = current_time

            if self._cache_json is not None:
                return json.loads(self._cache_json)
            return copy.deepcopy(config) if config else {}

    def _is_cache_valid(self, current_time: float) -> bool:
        """True iff the cached snapshot is within its TTL and no config file changed on disk."""
        if self._cache is None:
            return False

        if current_time - self._cache_timestamp > self._cache_ttl:
            return False

        try:
            return self._file_stamps is not None and self._file_stamps == self._config_stamps()
        except OSError as e:
            logger.warning("Error checking config file identity: %s", e)
            return False

    def _load_and_merge_config(self) -> dict[str, Any]:
        """Load static config and overlay runtime overrides, returning the merged dict."""
        try:
            self._file_stamps = self._config_stamps()
        except OSError as e:
            self._file_stamps = None
            logger.warning("Error checking config file identity: %s", e)

        config = self._load_static_config()

        # 运行配置覆盖静态默认值，但保留静态 ai_models 配置。
        runtime_config = self._load_runtime_config()
        if runtime_config:
            ai_config = config.get('ai_models', {})
            config.update(runtime_config)
            if ai_config:
                config['ai_models'] = ai_config

        return config

    def invalidate_cache(self):
        """Drop the cache so the next load_config() reloads from disk."""
        with self._cache_lock:
            self._cache = None
            self._cache_json = None
            self._cache_timestamp = 0

    def get_ai_config(self) -> dict[str, Any]:
        """Return the AI config dict, or {} when AI is unconfigured or disabled."""
        config = self.load_config()
        ai_models = config.get('ai_models', {})

        if not ai_models.get('enabled', False):
            return {}

        return ai_models

    def get_redmine_config(self) -> dict[str, Any]:
        """Return the Redmine config (domain + base_url); raise ValueError if incomplete."""
        config = self.load_config()
        # 补充派生字段只作用于本次调用的配置快照。
        redmine_config = dict(config.get('redmine') or {})

        if not redmine_config or 'base_url' not in redmine_config:
            raise ValueError(
                'Redmine 未配置或配置不完整，请在 configs/local/config.json 中配置 redmine 段，'
                '包含 domain 和 base_url 字段'
            )

        if 'domain' not in redmine_config:
            from urllib.parse import urlparse
            parsed = urlparse(redmine_config['base_url'])
            redmine_config['domain'] = parsed.netloc

        return redmine_config

    def get_redmine_base_url(self, config: dict[str, Any] = None) -> str:
        """Return the configured Redmine base_url, or an empty string if unavailable."""
        try:
            redmine_config = (config if config is not None else self.load_config()).get("redmine") or {}
        except Exception:
            redmine_config = {}
        return str(redmine_config.get("base_url") or "").strip().rstrip("/")

    def get_ai_provider_config(self, provider_name: str) -> dict[str, Any] | None:
        """Return the named provider's config (e.g. 'qwen', 'zhipu'), or None if absent."""
        ai_config = self.get_ai_config()
        if not ai_config:
            return None

        providers = ai_config.get('providers', {})
        return providers.get(provider_name)

    def _load_static_config(self) -> dict[str, Any]:
        """Load and validate the static config from disk (placeholders expanded).

        Falls back to the grouped configs/examples/config.example.json template.
        configs/config.json does not exist (fresh checkout / CI)."""
        path = self.config_path
        if not os.path.isfile(path):
            path = getattr(self, 'config_fallback_path', '')
            if not path or not os.path.isfile(path):
                logger.warning(f"Config file not found: {self.config_path}")
                return {}
        try:
            with open(path, encoding='utf-8') as f:
                config = json.load(f)

                # Deployment identity is shared with static placeholder expansion.
                # Per-owner managers must never inherit global credentials/state.
                if self._uses_runtime_store():
                    from foundation.config.runtime_store import DEPLOYMENT_KEYS

                    try:
                        deployment = self._runtime_store.read()
                    except Exception as e:
                        logger.error(f"Error loading runtime config store: {e}")
                        deployment = {}
                    config.update({key: value for key, value in deployment.items() if key in DEPLOYMENT_KEYS})

                config_copy = self._replace_placeholders(config)

                self._validate_ai_config(config_copy)

                return config_copy

        except FileNotFoundError:
            logger.warning(f"Config file not found: {path}")
            return {}
        except Exception as e:
            logger.error(f"Error loading static config: {e}")
            return {}

    def _validate_ai_config(self, config: dict[str, Any]) -> None:
        """Raise ValueError if the enabled AI config references a missing primary_provider."""
        ai_models = config.get('ai_models', {})
        if not ai_models or not ai_models.get('enabled', False):
            return

        primary_provider = ai_models.get('primary_provider')
        providers = ai_models.get('providers', {})

        if primary_provider and primary_provider not in providers:
            available = list(providers.keys())
            raise ValueError(
                f"AI 配置错误: primary_provider '{primary_provider}' 不存在。"
                f"可用的 providers: {available if available else '(无)'}"
            )

    def _replace_placeholders(self, value: Any, config: dict = None) -> Any:
        """Recursively expand ${name} placeholders: config keys, ${ENV_VAR}, and ${VAR:default}."""
        if isinstance(value, dict):
            # 第一次遍历时保存配置引用
            if config is None:
                config = value
            return {k: self._replace_placeholders(v, config) for k, v in value.items()}
        elif isinstance(value, list):
            return [self._replace_placeholders(item, config) for item in value]
        elif isinstance(value, str):
            # 递归处理嵌套占位符，最多 3 层嵌套
            for _ in range(3):
                if not isinstance(value, str) or '${' not in value:
                    break
                new_value = self._replace_single_placeholder(value, config)
                if new_value == value:
                    break
                value = new_value
            return value
        else:
            return value

    def _replace_single_placeholder(self, value: str, config: dict = None) -> str:
        """Replace a single ${...} placeholder in *value* (env var, config key, or ${VAR:default})."""
        full_placeholder_match = PLACEHOLDER_PATTERN.fullmatch(value)

        def replace_var(match):
            var_expr = match.group(1)
            # 内置占位符：${PROJECT_ROOT} 展开为当前部署树根目录，
            # 配置文件随 checkout/部署目录迁移时无需手工改绝对路径。
            if var_expr == 'PROJECT_ROOT':
                return str(self.project_root)
            if ':' in var_expr:
                var_name, default_val = var_expr.split(':', 1)
                if var_name in os.environ:
                    return os.environ[var_name]
                elif config and var_name in config:
                    return str(config[var_name])
                else:
                    # 默认值可能也是占位符（如 ${USER}），需要进一步处理
                    if '${' in default_val:
                        return self._replace_single_placeholder(default_val, config)
                    return default_val
            else:
                var_name = var_expr
                placeholder = match.group(0)

                if var_name in os.environ:
                    return os.environ[var_name]

                # 常见部署占位符允许在环境变量缺失时兜底，避免 UI 显示 ${...}
                if var_name == 'UBUNTU_HOST':
                    return ''
                if var_name == 'UBUNTU_USER':
                    detected_user = get_ubuntu_user()
                    if detected_user:
                        return detected_user

                # 其次使用配置中的值，但不要把同一个占位符原样递归替回去
                if config and var_name in config:
                    config_value = str(config[var_name])
                    if config_value != placeholder:
                        return config_value

                logger.warning(f"Placeholder ${{{var_name}}} not found in config or environment")
                return placeholder

        replaced = PLACEHOLDER_PATTERN.sub(replace_var, value)
        if full_placeholder_match:
            normalized = replaced.strip().lower()
            if normalized in ('true', 'false'):
                return normalized == 'true'
        return replaced

    def _load_runtime_config(self) -> dict[str, Any] | None:
        """加载运行时配置。

        运行时配置保存安装脚本写入的部署身份和用户操作产生的数据（规范
        位置为 runtime store 分片），覆盖随源码携带的静态默认值（config.json）。
        """
        if self._uses_runtime_store():
            try:
                return self._runtime_store.read(tolerate_corruption=True)
            except Exception as e:
                # runtime store 由多个分片文件组成：单文件损坏时与 legacy
                # 分支同样记录日志并降级为“仅静态配置”，而不是让每个
                # load_config 调用方崩溃。
                logger.error(f"Error loading runtime config store: {e}")
                return None
        try:
            with open(self.runtime_config_path, encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            logger.warning(f"Runtime config {self.runtime_config_path} is not a dict: {type(data).__name__}")
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.error(f"Error loading runtime config {self.runtime_config_path}: {e}")
        return None

    def _uses_runtime_store(self) -> bool:
        return Path(self.runtime_config_path) == self._runtime_store.paths['preferences']

    def _config_stamps(self):
        static = config_file_stamp(self.config_path)
        if static is None:
            static = config_file_stamp(self.config_fallback_path)
        runtime = (
            self._runtime_store.stamp() if self._uses_runtime_store()
            else config_file_stamp(self.runtime_config_path)
        )
        return static, runtime

    def save_config(self, config: dict[str, Any]) -> bool:
        return self._write_config_json(self.config_path, config, 'config')

    def save_runtime_config(self, runtime_config: dict[str, Any]) -> bool:
        return self._write_runtime_config_file(dict(runtime_config or {}))

    def save_runtime(self, updates: dict[str, Any]) -> bool:
        return self.update_runtime_config(updates)

    def save_client_host(self, client_ip: str, username: str) -> bool:
        """Merge a single detected host without replaying credential snapshots."""
        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            hosts = dict(runtime.get('client_hosts') or {})
            hosts[client_ip] = username
            return self.update_runtime_config({'client_hosts': hosts})

    def remove_client_host(self, client_ip: str) -> bool:
        """Remove one configured host without rewriting other runtime sections."""
        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            hosts = dict(runtime.get('client_hosts') or {})
            if client_ip not in hosts:
                return True
            del hosts[client_ip]
            return self.update_runtime_config({'client_hosts': hosts})

    def update_runtime_config(
        self,
        updates: dict[str, Any],
        *,
        remove_keys: set[str] | None = None,
    ) -> bool:
        """Atomically merge selected top-level runtime keys."""
        try:
            with self._runtime_write_lock, self._runtime_transaction():
                runtime = self._load_runtime_config() or {}
                runtime.update(dict(updates or {}))
                for key in remove_keys or set():
                    runtime.pop(key, None)
                return self._write_runtime_config_file(
                    runtime,
                    preserve_redmine_auth=False,
                )
        except Exception as exc:
            logger.error('Error updating runtime config: %s', exc)
            return False

    def _write_runtime_config_file(
        self,
        runtime_config: dict[str, Any],
        preserve_redmine_auth: bool = True,
    ) -> bool:
        payload = dict(runtime_config or {})
        with self._runtime_write_lock, self._runtime_transaction():
            if preserve_redmine_auth and 'redmine_auth' not in payload:
                existing = self._load_runtime_config()
                if existing and 'redmine_auth' in existing:
                    payload['redmine_auth'] = existing['redmine_auth']
            if self._uses_runtime_store():
                try:
                    self._runtime_store.write(payload)
                    self.invalidate_cache()
                    return True
                except Exception as exc:
                    logger.error('Error writing partitioned runtime config: %s', type(exc).__name__)
                    return False
            return self._write_config_json(
                self.runtime_config_path,
                payload,
                'runtime config',
            )

    def _write_config_json(
        self,
        path: str,
        payload: dict[str, Any],
        label: str,
    ) -> bool:
        try:
            with self._runtime_write_lock:
                write_private_json(Path(path), payload)
            logger.info('Saved %s to %s', label, path)
            self.invalidate_cache()
            return True
        except Exception as exc:
            logger.error('Error writing %s: %s', label, exc)
            return False

    def _runtime_transaction(self):
        return self._runtime_store.locked() if self._uses_runtime_store() else nullcontext()

    def get_runtime_config(self) -> dict[str, Any]:
        """Public read-only access to the runtime configuration."""
        return self._load_runtime_config() or {}

    @contextmanager
    def runtime_config_transaction(self):
        """Hold the runtime store lock across a caller's read and section update."""
        with self._runtime_write_lock, self._runtime_transaction():
            yield

    def configure_section_normalizer(
        self,
        key: str,
        *,
        normalizer: Callable[[dict[str, Any]], dict[str, Any]],
        denormalizer: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self._section_normalizers[key] = normalizer
        if denormalizer is not None:
            self._section_denormalizers[key] = denormalizer

    def _normalize_section(self, key: str, raw: dict[str, Any]) -> dict[str, Any]:
        normalizer = self._section_normalizers.get(key)
        return normalizer(raw) if normalizer else dict(raw)

    def _denormalize_section(self, key: str, raw: dict[str, Any]) -> dict[str, Any]:
        denormalizer = self._section_denormalizers.get(key)
        return denormalizer(raw) if denormalizer else dict(raw)

    def _get_section(self, key: str) -> dict[str, Any]:
        """读取并规范化配置中的某个区段（如 redmine_dashboard / redmine_stats）。"""
        return self._normalize_section(key, self.load_config().get(key) or {})

    def _save_section(self, key: str, payload: dict[str, Any], *, merge_from_runtime: bool = False) -> bool:
        """合并并持久化某个配置区段到运行时配置文件。

        merge_from_runtime=True 时优先从已加载的 runtime 取 current（用于 stats 这类
        只在 runtime 维护、静态配置不持有的区段），否则从合并后的 load_config 取。
        """
        try:
            with self._runtime_write_lock, self._runtime_transaction():
                runtime = self._load_runtime_config() or {}
                current = (
                    (runtime.get(key) if merge_from_runtime else None)
                    or self.load_config().get(key)
                    or {}
                )
                runtime[key] = self._denormalize_section(
                    key,
                    {**current, **(payload or {})},
                )
                return self._write_runtime_config_file(
                    runtime,
                    preserve_redmine_auth=False,
                )
        except Exception as e:
            logger.error(f"Error saving {key} config: {e}")
            return False

    def get_redmine_stats_config(self) -> dict[str, int]:
        """Return normalized Redmine stats settings after static/runtime merge."""
        return self._get_section('redmine_stats')

    def save_redmine_stats_config(self, stats_config: dict[str, Any]) -> bool:
        """Save Redmine stats settings to runtime config so UI changes take effect immediately."""
        # redmine_stats 仅由运行配置维护。
        return self._save_section('redmine_stats', stats_config, merge_from_runtime=True)

    def get_redmine_dashboard_config(self) -> dict[str, Any]:
        """Return normalized Redmine dashboard profile configuration."""
        return self._get_section('redmine_dashboard')

    def save_redmine_dashboard_config(self, dashboard_config: dict[str, Any]) -> bool:
        """Save Redmine dashboard profiles to runtime config."""
        return self._save_section('redmine_dashboard', dashboard_config)

    def get_device_hosts(self, config: dict[str, Any] = None) -> list:
        """Return the device-host list, reloading config when *config* is omitted."""
        if config is None:
            config = self.load_config()
        return config.get('device_hosts', [])

    def get_device_host_config(self, host: str, config: dict[str, Any] = None) -> dict[str, Any] | None:
        """Return the config block for *host* (or None), reloading config when *config* is omitted."""
        device_hosts = self.get_device_hosts(config)
        for device_host in device_hosts:
            if device_host.get('host') == host:
                return device_host
        return None

    def get_ubuntu_user(self, config: dict[str, Any] = None) -> str:
        """Return the Ubuntu username, reloading config when *config* is omitted."""
        if config is None:
            config = self.load_config()
        return config.get('ubuntu_user') or get_ubuntu_user()

    @staticmethod
    def _decrypt_wifi_password(
        entry: dict[str, Any],
        *,
        is_default: bool = False,
        strict: bool = False,
    ) -> str:
        password = env_get("GMS_WIFI_PASSWORD", "") if is_default else ""
        if not password:
            password = str(entry.get("password") or "")
        encrypted_password = str(entry.get("encrypted_password") or "")
        if not password and encrypted_password:
            from foundation.security.secrets import decrypt_secret

            try:
                password = decrypt_secret(encrypted_password)
            except RuntimeError:
                if strict:
                    raise ValueError("Configured Wi-Fi credential is unavailable") from None
                logger.warning("Stored Wi-Fi credential cannot be decrypted; rotate it")
        return password

    def _collect_wifi_profile_records(
        self,
        config: dict[str, Any] | None = None,
        *,
        strict_ssid: str | None = None,
    ) -> list[dict[str, Any]]:
        if config is None:
            static_cfg = self._load_static_config()
            runtime_cfg = self._load_runtime_config() or {}
            wifi_cfg = static_cfg.get("wifi") if isinstance(static_cfg.get("wifi"), dict) else {}
            static_profiles = static_cfg.get("wifi_profiles") if isinstance(static_cfg.get("wifi_profiles"), list) else []
            runtime_profiles = runtime_cfg.get("wifi_profiles") if isinstance(runtime_cfg.get("wifi_profiles"), list) else []
        else:
            wifi_cfg = config.get("wifi") if isinstance(config.get("wifi"), dict) else {}
            static_profiles = config.get("wifi_profiles") if isinstance(config.get("wifi_profiles"), list) else []
            runtime_profiles = []

        merged: dict[str, dict[str, Any]] = {}

        default_ssid = str(wifi_cfg.get("ssid") or "").strip()
        if default_ssid:
            default_password = self._decrypt_wifi_password(
                wifi_cfg,
                is_default=True,
                strict=(strict_ssid is not None and default_ssid == strict_ssid),
            )
            merged[default_ssid] = {
                "ssid": default_ssid,
                "password": default_password,
                "has_password": bool(default_password),
                "is_default": True,
                "source": "config",
                "removable": False,
                "last_used_at": "",
            }

        for entry in static_profiles:
            if not isinstance(entry, dict):
                continue
            ssid = str(entry.get("ssid") or "").strip()
            if not ssid:
                continue
            is_default = ssid == default_ssid
            entry_password = self._decrypt_wifi_password(
                entry,
                is_default=is_default,
                strict=(strict_ssid is not None and ssid == strict_ssid),
            )
            existing = merged.get(ssid)
            if existing is None:
                merged[ssid] = {
                    "ssid": ssid,
                    "password": entry_password,
                    "has_password": bool(entry_password),
                    "is_default": is_default,
                    "source": str(entry.get("source") or "config"),
                    "removable": False,
                    "last_used_at": str(entry.get("last_used_at") or ""),
                }
            else:
                if entry_password and not existing["password"]:
                    existing["password"] = entry_password
                    existing["has_password"] = True
                if entry.get("last_used_at") and not existing["last_used_at"]:
                    existing["last_used_at"] = str(entry.get("last_used_at") or "")

        for entry in runtime_profiles:
            if not isinstance(entry, dict):
                continue
            ssid = str(entry.get("ssid") or "").strip()
            if not ssid:
                continue
            is_default = ssid == default_ssid
            runtime_password = self._decrypt_wifi_password(
                entry,
                is_default=False,
                strict=(strict_ssid is not None and ssid == strict_ssid),
            )
            last_used_at = str(entry.get("last_used_at") or "")
            source = str(entry.get("source") or "history")
            existing = merged.get(ssid)
            if existing is None:
                merged[ssid] = {
                    "ssid": ssid,
                    "password": runtime_password,
                    "has_password": bool(runtime_password),
                    "is_default": is_default,
                    "source": source,
                    "removable": True,
                    "last_used_at": last_used_at,
                }
            else:
                if runtime_password:
                    existing["password"] = runtime_password
                    existing["has_password"] = True
                if last_used_at:
                    existing["last_used_at"] = last_used_at
                existing["removable"] = True

        records = list(merged.values())
        used_records = sorted(
            [item for item in records if item.get("last_used_at")],
            key=lambda item: (item["last_used_at"], 1 if item.get("is_default") else 0),
            reverse=True,
        )
        unused_records = sorted(
            [item for item in records if not item.get("last_used_at")],
            key=lambda item: (0 if item.get("is_default") else 1, item["ssid"].lower()),
        )
        return used_records + unused_records

    def list_wifi_profiles(
        self,
        config: dict[str, Any] = None,
        *,
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        """Return merged static and runtime Wi-Fi profiles (sanitized by default)."""
        records = self._collect_wifi_profile_records(config, strict_ssid=None)
        if include_secrets:
            return records
        return [
            {
                "ssid": item["ssid"],
                "has_password": bool(item["has_password"]),
                "is_default": bool(item["is_default"]),
                "source": item["source"],
                "removable": bool(item["removable"]),
                "last_used_at": item["last_used_at"],
            }
            for item in records
        ]

    def resolve_wifi_credentials(
        self,
        ssid: str = "",
        password: str = "",
        config: dict[str, Any] = None,
    ) -> dict[str, str]:
        """Resolve Wi-Fi credentials from explicit input, saved profiles, or defaults."""
        target_ssid = str(ssid or "").strip()
        target_password = str(password or "")
        if not target_ssid:
            defaults = self.get_wifi_defaults(config)
            return {
                "ssid": defaults["ssid"],
                "password": target_password or defaults["password"],
            }
        if not target_password:
            for item in self._collect_wifi_profile_records(config, strict_ssid=None):
                if item["ssid"] == target_ssid and item["password"]:
                    target_password = item["password"]
                    break
        return {"ssid": target_ssid, "password": target_password}

    def upsert_wifi_profile(
        self,
        ssid: str,
        password: str | None = None,
        *,
        mark_used: bool = True,
        source: str = "history",
        max_entries: int = 50,
    ) -> dict[str, Any]:
        """Insert or update a runtime Wi-Fi profile with an encrypted password."""
        from foundation.security.secrets import encrypt_secret

        clean_ssid = str(ssid or "").strip()
        if not clean_ssid:
            raise ValueError("Wi-Fi SSID cannot be empty")
        if len(clean_ssid) > 128:
            raise ValueError("Wi-Fi SSID is too long")

        raw_password = str(password) if password is not None else ""
        now = utc_iso()
        encrypted = encrypt_secret(raw_password) if raw_password else ""

        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            profiles = runtime.get("wifi_profiles") or []
            if not isinstance(profiles, list):
                profiles = []

            updated = False
            next_profiles: list[dict[str, Any]] = []
            for item in profiles:
                if not isinstance(item, dict):
                    continue
                item_ssid = str(item.get("ssid") or "").strip()
                if not item_ssid:
                    continue
                if item_ssid == clean_ssid:
                    entry = dict(item)
                    entry["ssid"] = clean_ssid
                    if encrypted:
                        entry["encrypted_password"] = encrypted
                    entry.pop("password", None)
                    if mark_used:
                        entry["last_used_at"] = now
                    entry["updated_at"] = now
                    if not entry.get("source") or source == "saved":
                        entry["source"] = source
                    next_profiles.append(entry)
                    updated = True
                else:
                    next_profiles.append(item)

            if not updated:
                entry = {
                    "ssid": clean_ssid,
                    "source": source,
                    "updated_at": now,
                    "last_used_at": now if mark_used else "",
                }
                if encrypted:
                    entry["encrypted_password"] = encrypted
                next_profiles.append(entry)

            if len(next_profiles) > max_entries:
                next_profiles.sort(
                    key=lambda item: (str(item.get("last_used_at") or ""), str(item.get("updated_at") or "")),
                    reverse=True,
                )
                next_profiles = next_profiles[:max_entries]

            ok = self.update_runtime_config({"wifi_profiles": next_profiles})
            if not ok:
                raise RuntimeError("Failed to persist Wi-Fi profile")

        for profile in self.list_wifi_profiles():
            if profile["ssid"] == clean_ssid:
                return profile
        return {
            "ssid": clean_ssid,
            "has_password": bool(raw_password),
            "is_default": False,
            "source": source,
            "removable": True,
            "last_used_at": now if mark_used else "",
        }

    def delete_wifi_profile(self, ssid: str) -> bool:
        """Delete one Wi-Fi profile from runtime storage (does not modify static config.json)."""
        clean_ssid = str(ssid or "").strip()
        if not clean_ssid:
            return False

        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            profiles = runtime.get("wifi_profiles") or []
            if not isinstance(profiles, list):
                return False
            next_profiles = [
                item for item in profiles
                if isinstance(item, dict) and str(item.get("ssid") or "").strip() != clean_ssid
            ]
            if len(next_profiles) == len(profiles):
                return False
            if next_profiles:
                return self.update_runtime_config({"wifi_profiles": next_profiles})
            return self.update_runtime_config({}, remove_keys={"wifi_profiles"})

    def get_wifi_defaults(self, config: dict[str, Any] = None, *, strict_ssid: str | None = None) -> dict[str, str]:
        """Read Wi-Fi settings from config/saved profiles, with an env override for the default."""
        if strict_ssid is not None:
            requested_ssid = str(strict_ssid or "").strip()
            if not requested_ssid:
                raise ValueError("Requested Wi-Fi SSID does not match the configured network")
            for record in self._collect_wifi_profile_records(config, strict_ssid=requested_ssid):
                if record["ssid"] == requested_ssid:
                    return {
                        "ssid": record["ssid"],
                        "password": record["password"],
                    }
            raise ValueError("Requested Wi-Fi SSID does not match the configured network")

        if config is None:
            config = self.load_config()
        wifi_cfg = config.get("wifi") or {}
        password = self._decrypt_wifi_password(wifi_cfg, is_default=True, strict=False)
        return {
            "ssid": str(wifi_cfg.get("ssid") or DEFAULT_WIFI_SSID),
            "password": password or DEFAULT_WIFI_PASSWORD,
        }

    def get_ubuntu_host(self, config: dict[str, Any] = None) -> str:
        """Return the Ubuntu host address, reloading config when *config* is omitted."""
        if config is None:
            config = self.load_config()
        return config.get('ubuntu_host') or get_ubuntu_host()

    def is_config_host_local(self, config: dict[str, Any] = None) -> bool:
        """Return whether the configured Ubuntu host resolves to this machine."""
        if config is None:
            config = self.load_config()
        return is_local_host(self.get_ubuntu_host(config))

    def _split_device_host(self, device_host: str) -> tuple[str, str]:
        if not device_host or '@' not in device_host:
            return "", ""
        username, hostname = device_host.split('@', 1)
        return username.strip(), hostname.strip()

    def find_device_host_password(self, device_host: str, config: dict[str, Any] | None = None) -> str | None:
        """Return an exact host-scoped SSH secret decrypted at use time."""
        return find_device_host_password(device_host, self.load_config() if config is None else config)

    def upsert_device_host_password(self, device_host: str, password: str) -> bool:
        """Insert or update one Windows client SSH password in runtime config."""
        from foundation.security.secrets import encrypt_secret

        device_host = str(device_host or '').strip()
        password = str(password or '')
        username, hostname = self._split_device_host(device_host)
        if not username or not hostname or not password:
            return False

        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            credentials = runtime.get('client_ssh_credentials') or []
            if not isinstance(credentials, list):
                credentials = []

            updated = False
            next_credentials = []
            for cred in credentials:
                if not isinstance(cred, dict):
                    continue
                cred_device_host = str(cred.get('device_host') or '').strip()
                cred_host = str(cred.get('host') or cred.get('hostname') or '').strip()
                cred_username = str(cred.get('username') or '').strip()
                is_same_host = cred_device_host == device_host or (
                    cred_username == username and cred_host == hostname
                )
                if is_same_host:
                    cred = {
                        **{k: v for k, v in cred.items() if k != "password"},
                        "device_host": device_host,
                        "username": username,
                        "host": hostname,
                        "encrypted_password": encrypt_secret(password),
                    }
                    updated = True
                next_credentials.append(cred)

            if not updated:
                next_credentials.append({
                    "device_host": device_host,
                    "username": username,
                    "host": hostname,
                    "encrypted_password": encrypt_secret(password),
                })

            runtime['client_ssh_credentials'] = next_credentials
            return self._write_runtime_config_file(
                runtime,
                preserve_redmine_auth=False,
            )

    def delete_client_ssh_credential(self, device_host: str) -> bool:
        """Delete one client SSH credential (read-modify-write in one lock).

        过滤+落盘必须共用 ``_runtime_write_lock``：路由层“锁外读 → 锁内写”
        的两步窗口曾可与并发 upsert 交错，用旧列表覆盖刚保存的新凭据。
        """
        device_host = str(device_host or '').strip()
        username, hostname = self._split_device_host(device_host)
        if not username or not hostname:
            return False

        with self._runtime_write_lock, self._runtime_transaction():
            runtime = self._load_runtime_config() or {}
            credentials = runtime.get('client_ssh_credentials') or []
            if not isinstance(credentials, list):
                credentials = []

            remaining = []
            for cred in credentials:
                if not isinstance(cred, dict):
                    continue
                cred_device_host = str(cred.get('device_host') or '').strip()
                cred_username = str(cred.get('username') or '').strip()
                cred_host = str(cred.get('host') or cred.get('hostname') or '').strip()
                is_same = (
                    (cred_device_host and cred_device_host == device_host)
                    or (cred_username == username and cred_host == hostname)
                )
                if not is_same:
                    remaining.append(cred)

            runtime['client_ssh_credentials'] = remaining
            return self._write_runtime_config_file(
                runtime,
                preserve_redmine_auth=False,
            )

    def save_redmine_credentials(self, username: str, password: str) -> bool:
        """Encrypt Redmine credentials with the deployment-managed key."""
        try:
            from foundation.security.secrets import encrypt_secret

            encrypted_password = encrypt_secret(password)

            with self._runtime_write_lock, self._runtime_transaction():
                runtime = self._load_runtime_config() or {}
                runtime['redmine_auth'] = {
                    'username': username,
                    'encrypted_password': encrypted_password,
                    'updated_at': utc_iso()
                }
                if self._write_runtime_config_file(runtime, preserve_redmine_auth=False):
                    logger.info(f"[Redmine Auth] Saved credentials for {username}")
                    return True
                return False
        except Exception as e:
            logger.error(f"[Redmine Auth] Failed to save credentials: {e}")
            return False

    def load_redmine_credentials(self) -> dict[str, str] | None:
        """从运行时配置加载并解密 Redmine 凭证（runtime store 凭证分片或显式用户配置）。"""
        try:
            runtime = self._load_runtime_config()
            if not runtime:
                return None
            data = runtime.get('redmine_auth')
            if not data or 'encrypted_password' not in data:
                return None

            from foundation.security.secrets import decrypt_secret

            decrypted_password = decrypt_secret(data['encrypted_password'])
            return {
                'username': data['username'],
                'password': decrypted_password
            }
        except Exception as e:
            logger.warning(f"[Redmine Auth] Failed to load credentials: {e}")
            return None


config_manager = ConfigManager()


_cached_ubuntu_user: str | None = None
_cached_ubuntu_host: str | None = None

def get_ubuntu_user() -> str:
    """自动获取 Ubuntu 用户名（带缓存）"""
    global _cached_ubuntu_user
    if _cached_ubuntu_user is None:
        _cached_ubuntu_user = os.environ.get('UBUNTU_USER') or os.environ.get('USER') or getpass.getuser() or 'gms'
    return _cached_ubuntu_user


def get_ubuntu_host() -> str:
    """自动获取 Ubuntu 主机 IP 地址（带缓存）"""
    global _cached_ubuntu_host
    if _cached_ubuntu_host is None:
        env_host = os.environ.get('UBUNTU_HOST')
        if env_host:
            _cached_ubuntu_host = env_host
        else:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.settimeout(2)
                    s.connect(('8.8.8.8', 53))
                    _cached_ubuntu_host = s.getsockname()[0]
            except Exception as exc:
                logger.debug("Could not detect local ubuntu host via UDP probe: %s", exc)
                _cached_ubuntu_host = ''
    return _cached_ubuntu_host
