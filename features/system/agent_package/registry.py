"""Agent Package Registry endpoints.

The Controller becomes the single production distribution source for the
GMS Agent Runtime. The GitHub repo stays the development source; enterprise
build servers only ever need:

    curl --cacert ca.pem https://CONTROLLER:5001/api/agent/install -o gms-agent
    python3 gms-agent install --server https://CONTROLLER:5001

and later, from the installed runtime:

    gms-agent update        # manifest -> compare -> download -> verify ->
                            # atomic versions/<ver>/ install + whole-package
                            # re-activation + current flip
    gms-agent rollback <ver>

Serving model: the registry reads the repository's agent package declaration
(agent/gms-remote-test/package.yaml) and the generated plugin payload
(plugins/gms-remote-test/); native distributions carry those same public
package bytes and bootstrap in a compiled build module (ADR 0039).
Archive construction goes through the ONE
canonical builder (features/system/agent_package/builder.py — the same
module tools/scripts/agent/build_package.py uses), so the served zip and the
released artifact share a single layout contract: a single
``gms-remote-test/`` root, never double-wrapped.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import threading
from pathlib import Path

from fastapi import Request
from fastapi.responses import Response

from features.system.agent_package.builder import build_package_bytes, payload_files, read_declared_version
from foundation.config.paths import runtime_data_root
from foundation.config.runtime_env import env_get
from foundation.storage.sqlite_store import SqliteStore
from foundation.storage.store_registry import process_store_registry
from foundation.web.error_model import ApiError, record_internal_error
from foundation.web.responses import error_response


try:
    # Generated only on the trusted native build host, compiled into the binary.
    import _gms_bundled_agent as _bundled_agent
except ImportError:
    _bundled_agent = None


logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
AGENT_PACKAGE_DIR = PROJECT_ROOT / "plugins" / "gms-remote-test"
PACKAGE_YAML = PROJECT_ROOT / "agent" / "gms-remote-test" / "package.yaml"


def _package_version() -> str:
    if _bundled_agent is not None:
        return _bundled_agent.VERSION
    try:
        return read_declared_version(PACKAGE_YAML)
    except (OSError, ValueError):
        return ""


def _build_archive(version: str) -> bytes:
    """Serve exactly what the release builder would have produced."""
    return build_package_bytes(AGENT_PACKAGE_DIR, version, client="universal")


# Same-version content immutability: without this cache the
# registry rebuilds the zip from the live working tree on EVERY request, so
# the same version string could serve different bytes after an edit (and
# installed hosts that already see that version never re-download). The
# First publication records the digest in durable release metadata. The
# in-memory cache only avoids rebuilding bytes; it is not the authority.
# The publication ledger survives restarts and archive cleanup.
_IMMUTABLE_CACHE: dict[str, tuple[str, bytes]] = {}
_SOURCE_STAMPS: dict[str, tuple] = {}
_ARCHIVE_LOCK = threading.Lock()


def _publication_ledger_path() -> Path:
    # Release identities are durable metadata, not reclaimable package bytes.
    return runtime_data_root(PROJECT_ROOT) / "settings" / "agent-publications.sqlite3"


class _PublicationLedgerStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"publications"})

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS publications "
            "(version TEXT PRIMARY KEY, sha256 TEXT NOT NULL)"
        )


_LEDGER_STORES = process_store_registry.register_keyed("features.system.agent_package.publications")


def _pin_publication(version: str, digest: str) -> None:
    """Atomically bind a version to its first digest across worker processes.

    Never replace or prune a binding when package bytes are removed.
    Database errors propagate to the endpoint, which must fail closed.
    """
    path = _publication_ledger_path()
    store = _LEDGER_STORES.get_or_create(
        str(path.resolve()),
        lambda: _PublicationLedgerStore(path),
    )
    with store.write_transaction() as connection:
        connection.execute(
            "INSERT INTO publications(version, sha256) VALUES (?, ?) "
            "ON CONFLICT(version) DO NOTHING",
            (version, digest),
        )
        pinned = connection.execute(
            "SELECT sha256 FROM publications WHERE version = ?", (version,)
        ).fetchone()[0]
        if pinned != digest:
            raise DriftedVersionError(version, pinned, digest)


def _immutable_archive(version: str) -> bytes:
    with _ARCHIVE_LOCK:
        return _archive_for_source(version)


def _archive_for_source(version: str) -> bytes:
    if _bundled_agent is not None:
        if version != _bundled_agent.VERSION:
            raise FileNotFoundError("bundled Agent package version unavailable")
        archive = _bundled_agent.ARCHIVE
        _pin_publication(version, hashlib.sha256(archive).hexdigest())
        return archive
    # Metadata changes trigger a full rebuild/hash; unchanged files reuse bytes.
    stamp = tuple((str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)
                  for path, _ in payload_files(AGENT_PACKAGE_DIR)
                  for st in (path.stat(),))
    cached = _IMMUTABLE_CACHE.get(version)
    if cached is not None:
        pinned_sha, pinned_archive = cached
        # Hot caches may not bypass durable identity checks.
        _pin_publication(version, pinned_sha)
        if _SOURCE_STAMPS.get(version) == stamp:
            return pinned_archive
        fresh = build_package_bytes(AGENT_PACKAGE_DIR, version, client="universal")
        fresh_sha = hashlib.sha256(fresh).hexdigest()
        if fresh_sha != pinned_sha:
            logger.error(
                "agent package drift: version %s already published as %s but "
                "working tree now builds to %s; bump the version and re-sync",
                version, pinned_sha[:16], fresh_sha[:16],
            )
            raise DriftedVersionError(version, pinned_sha, fresh_sha)
        _SOURCE_STAMPS[version] = stamp
        return pinned_archive
    archive = build_package_bytes(AGENT_PACKAGE_DIR, version, client="universal")
    digest = hashlib.sha256(archive).hexdigest()
    _pin_publication(version, digest)
    _IMMUTABLE_CACHE[version] = (digest, archive)
    _SOURCE_STAMPS[version] = stamp
    return archive


class DriftedVersionError(RuntimeError):
    """A version was rebuilt with different content than the pinned serve."""

    def __init__(self, version: str, pinned_sha: str, fresh_sha: str):
        super().__init__(
            f"version {version} content drifted (pinned {pinned_sha[:16]}, "
            f"rebuild {fresh_sha[:16]})"
        )
        self.version = version
        self.pinned_sha = pinned_sha
        self.fresh_sha = fresh_sha


def _artifact_url(request: Request, version: str) -> str:
    return str(request.base_url).rstrip("/") + f"/api/agent/packages/gms-remote-test/{version}"


def _manifest_signature(version: str, sha256_hex: str, size: int) -> str:
    """Optional Ed25519 manifest signature (anti-tamper binding).

    Signed payload = "name|version|sha256|size" — the fields a tamperer
    would need to swap. Returns "" when no signing key is configured
    (signature becomes optional; clients pinning a verify key still reject
    unsigned manifests, fail-closed).
    """
    from features.system.agent_package.signing import sign_skill_archive

    payload = f"gms-remote-test|{version}|{sha256_hex}|{size}".encode()
    return sign_skill_archive(payload)


def _unsigned_in_production() -> bool:
    """Never serve a silent SHA-only fallback in production.

    Startup validation (bootstrap.production_security) already fails fast
    without a signing key; this endpoint-level guard covers a key removed
    or becoming unreadable at runtime. Development keeps SHA-only serving
    (signing stays opt-in until first production enrollment).
    """
    from foundation.config.runtime_settings import is_production_environment

    return is_production_environment()


async def agent_package_manifest(request: Request):
    """GET /api/agent/packages/gms-remote-test/manifest"""
    version = _package_version()
    if not version or (_bundled_agent is None and not AGENT_PACKAGE_DIR.is_dir()):
        return error_response("agent package payload 未生成", status_code=404)
    try:
        archive = await asyncio.to_thread(_immutable_archive, version)
    except (DriftedVersionError, OSError, sqlite3.Error, ValueError):
        message = record_internal_error(
            logger, "Agent package 构建", "agent package manifest build failed"
        )
        return ApiError.internal(message).to_response()
    sha256_hex = hashlib.sha256(archive).hexdigest()
    signature = _manifest_signature(version, sha256_hex, len(archive))
    # Production refuses to publish an unsigned manifest —
    # the trust chain (pinned verify key → signature → artifact) must be
    # complete, not a silent SHA-only downgrade.
    if not signature and _unsigned_in_production():
        return error_response(
            "production 模式必须配置 GMS_SKILL_SIGNING_KEY_FILE 才能发布 agent package 清单",
            status_code=503,
        )
    return {
        "success": True,
        "name": "gms-remote-test",
        "version": version,
        "signature": signature,
        "artifacts": {
            "universal": {
                "url": _artifact_url(request, version),
                "sha256": sha256_hex,
                "size": len(archive),
            }
        },
    }


async def agent_package_download(version: str, request: Request):
    """GET /api/agent/packages/gms-remote-test/{version}"""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version or ""):
        return error_response("非法版本号", status_code=400)
    declared = _package_version()
    if not declared or version != declared:
        return error_response(
            f"版本 {version} 不存在（当前发布版本: {declared or '未知'}）", status_code=404
        )
    try:
        archive = await asyncio.to_thread(_immutable_archive, version)
    except (DriftedVersionError, OSError, sqlite3.Error, ValueError):
        message = record_internal_error(
            logger, "Agent package 构建", "agent package download build failed"
        )
        return ApiError.internal(message).to_response()
    return Response(
        content=archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="gms-remote-test-{version}.zip"',
            "X-GMS-SHA256": hashlib.sha256(archive).hexdigest(),
            "Cache-Control": "no-store",
        },
    )


async def agent_bootstrap_installer(request: Request):
    """GET /api/agent/install — the single one-command bootstrap.

    Serves agent/gms-remote-test/runtime/gms-agent with the Controller URL
    embedded. The downloaded script is STANDALONE (no package around it):
    `install` detects that and bootstraps by downloading the package from
    the registry (gms-agent fetch_registry_package) — a two-layer bootstrap
    lifecycle: standalone script first, full package on top of it. The same
    base-URL validation as /api/agent/install.sh applies.
    """
    from urllib.parse import urlsplit

    installer_path = (
        PROJECT_ROOT / "agent" / "gms-remote-test" / "runtime" / "gms-agent"
    )
    if _bundled_agent is None and not installer_path.is_file():
        return error_response(
            "agent installer 不可用",
            status_code=503,
            code="DEPENDENCY_UNAVAILABLE",
        )
    server_url = str(request.base_url).rstrip("/")
    parsed = urlsplit(server_url)
    base_host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or not re.fullmatch(r"[A-Za-z0-9.\-_:]+", base_host)
        or not (parsed.port is None or 0 < parsed.port < 65536)
    ):
        return error_response("无法从当前请求确定有效的服务地址", status_code=400)
    template = (_bundled_agent.BOOTSTRAP if _bundled_agent is not None
                else installer_path.read_text(encoding="utf-8"))
    content = template.replace(
        "__GMS_AGENT_DEFAULT_SERVER__", server_url
    )
    # Pin the release Ed25519 public key into the downloaded bootstrap so
    # its very first registry download verifies the manifest signature
    # (no trust-on-first-use gap). Empty when signing disabled.
    # Production never hands out a SHA-only bootstrap —
    # without the pinned verify key the first download cannot verify.
    from features.system.agent_package.signing import skill_verify_key_b64
    from foundation.config.runtime_settings import is_production_environment

    verify_key = skill_verify_key_b64()
    if not verify_key and is_production_environment():
        return error_response(
            "production 模式必须配置 GMS_SKILL_SIGNING_KEY_FILE 才能分发 agent installer",
            status_code=503,
        )
    content = content.replace("__GMS_AGENT_VERIFY_KEY_B64__", verify_key)
    return Response(
        content=content,
        media_type="text/x-python",
        headers={
            "Content-Disposition": 'inline; filename="gms-agent"',
            "Cache-Control": "no-store",
        },
    )

# ---------------------------------------------------------------------------
# One-line installer (GET /api/agent/install.sh)
# ---------------------------------------------------------------------------

_INSTALL_SH_TEMPLATE = r'''#!/usr/bin/env bash
# GMS Remote Test agent runtime — one-line installer.
#
# Usage:
#   curl --cacert "$GMS_INSTALL_CA_CERT" -fsSL __SERVER_URL__/api/agent/install.sh | \
#     bash -s -- --paircode-prompt [options...]
#
#   --paircode-prompt     从控制终端静默读取一次性配对码（推荐）。
#   --paircode-file PATH  从仅当前用户可读的文件读取配对码，适合自动化。
#
#   自签名部署的"第一接触": 拉取本脚本这一次无法做服务器校验(还没有 CA),
#   用 -k 获取脚本本身(可先人工核对脚本内容); 脚本随后从
#   /api/agent/ca.crt TOFU 获取 Controller CA 并落盘到
#   ~/.local/state/gms-remote-test/controller-ca.pem, 之后的 bootstrap/
#   manifest/包下载全部走严格 TLS + SHA-256 + Ed25519 签名校验。
#   更严格的替代: 带外分发 CA 后 export GMS_INSTALL_CA_CERT=/path/ca.pem,
#   并用 curl --cacert 拉取本脚本(全程严格校验,无 TOFU)。
#   (受控实验环境可用 GMS_INSTALL_ALLOW_INSECURE=1 显式降级,生产端点拒绝)。
#
#   CODE  (optional) one-shot enrollment code from the Controller web UI;
#         when given, install exchanges it for a 0600 Agent Service Token
#         in the same run (no separate `gms-agent enroll` step).
#   Remaining arguments are forwarded to `gms-agent install`
#   (e.g. --client kkagent / codex / kimi / auto).
#
# After installing: restart the agent client (kkagent / codex / kimi) so the
# gms-* tools load. Later lifecycle:
#   ~/.local/share/gms-remote-test/current/scripts/gms-agent update|rollback <ver>
set -euo pipefail

SERVER='__SERVER_URL__'

PASS_ARGS=()
CODE=""
CODE_FILE=""
PROMPT_FOR_CODE=0
while (( $# )); do
  case "$1" in
    # 选项与其值一起透传（值不能被误认成配对码）。
    --client|--package|--server)
      if (( $# < 2 )); then
        echo "Error: $1 需要一个参数" >&2
        exit 2
      fi
      PASS_ARGS+=("$1" "$2")
      shift 2
      ;;
    --paircode-prompt)
      PROMPT_FOR_CODE=1
      shift
      ;;
    --paircode-file)
      if (( $# < 2 )); then
        echo "Error: $1 需要一个参数" >&2
        exit 2
      fi
      CODE_FILE="$2"
      shift 2
      ;;
    --enroll-code|--paircode|--pairing-code)
      echo "Error: 为避免配对码进入 shell history/进程参数，请改用 --paircode-prompt 或 --paircode-file" >&2
      exit 2
      ;;
    --*)
      PASS_ARGS+=("$1")
      shift
      ;;
    *)
      echo "Error: 不接受位置参数配对码；请使用 --paircode-prompt 或 --paircode-file" >&2
      exit 2
      ;;
  esac
done
if (( PROMPT_FOR_CODE )) && [[ -n "$CODE_FILE" ]]; then
  echo "Error: --paircode-prompt 与 --paircode-file 不能同时使用" >&2
  exit 2
fi
if (( PROMPT_FOR_CODE )); then
  if [[ ! -r /dev/tty ]]; then
    echo "Error: 无可用控制终端；自动化请使用 --paircode-file PATH" >&2
    exit 2
  fi
  if ! IFS= read -r -s -p "Enrollment code: " CODE </dev/tty; then
    echo "Error: 无法从控制终端读取配对码" >&2
    exit 2
  fi
  printf '\n' >/dev/tty
elif [[ -n "$CODE_FILE" ]]; then
  if [[ ! -f "$CODE_FILE" || ! -r "$CODE_FILE" || -L "$CODE_FILE" ]]; then
    echo "Error: 配对码文件不可读: $CODE_FILE" >&2
    exit 2
  fi
  CODE_FILE_OWNER="$(stat -c '%u' -- "$CODE_FILE" 2>/dev/null || true)"
  CODE_FILE_MODE="$(stat -c '%a' -- "$CODE_FILE" 2>/dev/null || true)"
  if [[ "$CODE_FILE_OWNER" != "$(id -u)" || ! "$CODE_FILE_MODE" =~ ^[0-7]+$ ]] || \
     (( (8#$CODE_FILE_MODE & 077) != 0 )); then
    echo "Error: 配对码文件必须归当前用户所有，且组/其他用户不可读写执行（建议 chmod 600）" >&2
    exit 2
  fi
  CODE="$(tr -d '[:space:]' < "$CODE_FILE")"
fi
if (( PROMPT_FOR_CODE )) || [[ -n "$CODE_FILE" ]]; then
  if [[ -z "$CODE" ]]; then
    echo "Error: 配对码不能为空" >&2
    exit 2
  fi
fi
# 配对码只经环境变量传给 gms-agent(不进 argv/ps/shell history)。
# gms-agent 端 GMS_AGENT_ENROLL_CODE 优先于 --enroll-code。
unset GMS_AGENT_ENROLL_CODE
if [[ -n "$CODE" ]]; then
  export GMS_AGENT_ENROLL_CODE="$CODE"
  CODE=""
fi

DOWNLOADER=""
if command -v curl >/dev/null 2>&1; then
  DOWNLOADER=curl
elif command -v wget >/dev/null 2>&1; then
  DOWNLOADER=wget
else
  echo "Error: 需要 curl 或 wget 之一" >&2
  exit 3
fi

# 传输层策略 —— TLS 校验 fail-closed:
#   1) GMS_INSTALL_CA_CERT 指向可读证书 → 显式信任私有 CA 严格校验(推荐);
#   2) GMS_INSTALL_ALLOW_INSECURE=1 且服务端允许(非生产) → 显式降级跳过
#      校验,仅限受控实验环境,并传导给 python 阶段;
#   3) 其余情况 → 使用系统信任链默认校验(自签名证书会失败,这是预期)。
# 服务端在 production 环境渲染 ALLOW_INSECURE=0,insecure 引导被直接拒绝。
ALLOW_INSECURE='__ALLOW_INSECURE__'
if [[ "${GMS_INSTALL_ALLOW_INSECURE:-0}" == "1" && "$ALLOW_INSECURE" != "1" ]]; then
  echo "Error: GMS_INSTALL_ALLOW_INSECURE=1 被生产环境 Controller 拒绝;请通过 GMS_INSTALL_CA_CERT 信任 Controller CA" >&2
  exit 4
fi
# python 阶段(bootstrap 拉 manifest/包)继承同一 TLS 策略: 显式/TOFU CA 传导
# GMS_INSTALL_CA_CERT; insecure 降级传导 GMS_INSTALL_INSECURE=1。

CA_STATE_DIR="${XDG_STATE_HOME:-${HOME}/.local/state}/gms-remote-test"
WORK_DIR="$(mktemp -d /tmp/gms-agent-install.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

fetch_bootstrap() {  # $1 = CA 路径("" = 系统信任链)
  case "$DOWNLOADER" in
    curl)
      if [[ -n "$1" ]]; then
        curl -fsSL --cacert "$1" "$SERVER/api/agent/install" -o "$WORK_DIR/gms-agent"
      else
        curl -fsSL "$SERVER/api/agent/install" -o "$WORK_DIR/gms-agent"
      fi
      ;;
    wget)
      if [[ -n "$1" ]]; then
        wget --ca-certificate="$1" -qO "$WORK_DIR/gms-agent" "$SERVER/api/agent/install"
      else
        wget -qO "$WORK_DIR/gms-agent" "$SERVER/api/agent/install"
      fi
      ;;
  esac
}

echo "Fetching gms-agent bootstrap from $SERVER ..."
if [[ "${GMS_INSTALL_ALLOW_INSECURE:-0}" == "1" ]]; then
  # 显式降级(仅非生产 Controller 渲染允许):跳过校验并传导给 python 阶段。
  export GMS_INSTALL_INSECURE=1
  echo "Warning: GMS_INSTALL_ALLOW_INSECURE=1,跳过 TLS 证书校验(仅限受控实验环境)" >&2
  case "$DOWNLOADER" in
    curl) curl -kfsSL "$SERVER/api/agent/install" -o "$WORK_DIR/gms-agent" ;;
    wget) wget --no-check-certificate -qO "$WORK_DIR/gms-agent" "$SERVER/api/agent/install" ;;
  esac
elif [[ -n "${GMS_INSTALL_CA_CERT:-}" ]]; then
  if [[ ! -r "$GMS_INSTALL_CA_CERT" ]] || ! fetch_bootstrap "$GMS_INSTALL_CA_CERT"; then
    echo "Error: 无法用 GMS_INSTALL_CA_CERT=$GMS_INSTALL_CA_CERT 完成下载(TLS 校验失败或网络不通);请确认该文件是当前 Controller 的 CA" >&2
    exit 5
  fi
elif fetch_bootstrap ""; then
  : # 系统信任链严格校验成功
else
  # 自签名部署的预期路径: TOFU 从 Controller 拉 CA 后严格重试。
  # 内容完整性不依赖此信任: manifest 另有 SHA-256 + Ed25519 签名校验。
  echo "系统信任链无法校验 Controller 证书,尝试 TOFU: $SERVER/api/agent/ca.crt ..." >&2
  case "$DOWNLOADER" in
    curl) curl -kfsSL "$SERVER/api/agent/ca.crt" -o "$WORK_DIR/controller-ca.pem" ;;
    wget) wget --no-check-certificate -qO "$WORK_DIR/controller-ca.pem" "$SERVER/api/agent/ca.crt" ;;
  esac
  if [[ ! -s "$WORK_DIR/controller-ca.pem" ]] || ! grep -q "BEGIN CERTIFICATE" "$WORK_DIR/controller-ca.pem"; then
    echo "Error: 无法获取 Controller CA。请人工核对证书，并设置 GMS_INSTALL_CA_CERT=/path/to/controller-ca.pem 后重试。" >&2
    exit 5
  fi
  # 先落盘到持久路径再导出: profile 会记录这个 ca_cert 路径,
  # 指向 WORK_DIR 会被 EXIT trap 清掉变成悬空引用。
  PERSISTENT_CA="$CA_STATE_DIR/controller-ca.pem"
  if mkdir -p "$CA_STATE_DIR" 2>/dev/null && cp "$WORK_DIR/controller-ca.pem" "$PERSISTENT_CA" 2>/dev/null; then
    chmod 700 "$CA_STATE_DIR" 2>/dev/null || true
    chmod 644 "$PERSISTENT_CA" 2>/dev/null || true
    echo "Controller CA 已保存: $PERSISTENT_CA (可用作 GMS_INSTALL_CA_CERT / GMS_CURL_CA_CERT)" >&2
  else
    PERSISTENT_CA="$WORK_DIR/controller-ca.pem"
    echo "Warning: CA 无法落盘到 $CA_STATE_DIR, 仅本次安装生效" >&2
  fi
  export GMS_INSTALL_CA_CERT="$PERSISTENT_CA"
  if ! fetch_bootstrap "$PERSISTENT_CA"; then
    echo "Error: 使用 TOFU CA 仍无法完成下载;请人工核对 Controller 证书后重试" >&2
    exit 5
  fi
  echo "TLS: 已用 TOFU 获取的 Controller CA 完成严格校验。" >&2
fi

python3 "$WORK_DIR/gms-agent" install --server "$SERVER" \
  "${PASS_ARGS[@]+"${PASS_ARGS[@]}"}"
'''


async def agent_install_sh(request: Request):
    """GET /api/agent/install.sh — one-line `curl | bash` installer.

    Renders a thin bash wrapper bound to this request's base URL: it fetches
    the gms-agent bootstrap (GET /api/agent/install) and runs `install`; a
    enrollment code (when given) is exchanged in the same run, so install +
    token provisioning happen in a single command:

        curl --cacert "$GMS_INSTALL_CA_CERT" -fsSL https://CONTROLLER:5001/api/agent/install.sh | bash -s -- --paircode-prompt

    The installer reads the code from /dev/tty. Automation can use a protected
    file with --paircode-file; plaintext code arguments are rejected.

    TLS is fail-closed: the rendered script verifies certificates by default
    (system trust store, or GMS_INSTALL_CA_CERT). On a fresh host without a
    provisioned CA — the self-signed deployment case — it falls back to
    TOFU: it fetches GET /api/agent/ca.crt once, stores it under
    ~/.local/state/gms-remote-test/ and retries with strict verification.
    Insecure bootstrap via GMS_INSTALL_ALLOW_INSECURE=1 only works while the
    Controller runs in a non-production environment; production renders
    ALLOW_INSECURE=0 and the script rejects the downgrade outright.
    """
    from urllib.parse import urlsplit

    from foundation.config.runtime_settings import is_production_environment

    server_url = str(request.base_url).rstrip("/")
    parsed = urlsplit(server_url)
    base_host = parsed.hostname or ""
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
        or not re.fullmatch(r"[A-Za-z0-9.\-_:]+", base_host)
        or not (parsed.port is None or 0 < parsed.port < 65536)
    ):
        logger.warning("[AGENT_INSTALL_SH] rejected suspicious base_url: %r", server_url)
        return error_response("无法从当前请求确定有效的服务地址", status_code=400)
    allow_insecure = "0" if is_production_environment() else "1"
    content = (
        _INSTALL_SH_TEMPLATE.replace("__SERVER_URL__", server_url)
        .replace("__ALLOW_INSECURE__", allow_insecure)
    )
    return Response(
        content=content,
        media_type="text/x-shellscript",
        headers={
            "Content-Disposition": 'inline; filename="install-gms-remote-test.sh"',
            "Cache-Control": "no-store",
        },
    )


async def agent_ca_cert(request: Request):
    """GET /api/agent/ca.crt — Controller CA 证书分发(TOFU 信任源)。

    one-line installer 在系统信任链校验失败时从这里拉取 CA,再以严格校验
    完成 install.sh 的自动回退。仅分发证书(公开物),绝不涉及私钥。
    解析顺序: GMS_CONTROLLER_CA_FILE > secrets/certs/gms-local-ca.crt
    (正规 CA 部署) > secrets/certs/gms-local.crt(旧叶子自签部署)。
    """

    from foundation.config.paths import certificates_path

    candidates: list[Path] = []
    env_file = env_get("GMS_CONTROLLER_CA_FILE", "")
    if env_file:
        candidates.append(Path(env_file))
    cert_dir = Path(certificates_path(str(PROJECT_ROOT)))
    candidates.append(cert_dir / "gms-local-ca.crt")
    candidates.append(cert_dir / "gms-local.crt")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return Response(
                    content=candidate.read_bytes(),
                    media_type="application/x-pem-file",
                    headers={
                        "Content-Disposition": 'inline; filename="controller-ca.pem"',
                        "Cache-Control": "no-store",
                    },
                )
        except OSError:
            continue
    return error_response("Controller CA 证书不可用", status_code=404)
