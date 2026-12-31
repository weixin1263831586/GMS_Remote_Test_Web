#!/bin/bash
# GMS Auto Test 服务管理脚本

set -euo pipefail

RESTART_STARTED=$SECONDS
CLEAN_CACHE=false
INSTALL_PDF_RUNTIME=false
for argument in "$@"; do
    case "$argument" in
        --clean-cache) CLEAN_CACHE=true ;;
        --install-pdf-runtime) INSTALL_PDF_RUNTIME=true ;;
        -h|--help)
            echo "用法: $0 [--clean-cache] [--install-pdf-runtime]"
            echo "默认保留 Python 缓存；--clean-cache 清理项目源码缓存。"
            echo "--install-pdf-runtime 在停止服务前安装并实测 Docling / RapidOCR。"
            exit 0
            ;;
        *) echo "未知参数: $argument" >&2; exit 2 ;;
    esac
done

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

STAGE_STARTED=$SECONDS
finish_stage() {
    echo -e "${BLUE}  耗时: $((SECONDS - STAGE_STARTED)) 秒${NC}"
    STAGE_STARTED=$SECONDS
}

PROJECT_DIR="${GMS_WEB_APP_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
cd "$PROJECT_DIR"
PROJECT_DIR="$PWD"
source "${PROJECT_DIR}/scripts/deployment/python_runtime.sh"
PYTHON_BIN="$(gms_project_python "${PROJECT_DIR}")" || {
    printf '找不到 Python 解释器，请检查 GMS_PYTHON_BIN 或安装 python3。\n' >&2
    exit 1
}
if [[ ! -x "$PYTHON_BIN" ]]; then
    gms_check_controller_python "$PYTHON_BIN" "$(id -un)" "${PROJECT_DIR}"
    exit 1
fi
if ! gms_is_supported_python "$PYTHON_BIN"; then
    printf '管理脚本需要 Python 3.10+，请检查 GMS_PYTHON_BIN 或项目虚拟环境（%s）。\n' "$PYTHON_BIN" >&2
    exit 1
fi

# Use the same environment precedence and placeholder expansion as app.py.
# Check the producer's exit status before exporting anything or stopping
# services. Process substitution alone hides a failed Python loader.
exec {runtime_env_fd}< <("${PYTHON_BIN}" -c '
import sys
from bootstrap.env_loader import load_runtime_env
for key, value in load_runtime_env().items():
    sys.stdout.write(key + "\0" + value + "\0")
')
runtime_env_pid=$!
mapfile -d '' -t runtime_env <&"$runtime_env_fd"
exec {runtime_env_fd}<&-
if ! wait "$runtime_env_pid"; then
    echo "运行环境配置读取失败，未停止现有服务" >&2
    exit 1
fi
if (( ${#runtime_env[@]} % 2 != 0 )); then
    echo "运行环境配置输出不完整，未停止现有服务" >&2
    exit 1
fi
for ((i=0; i<${#runtime_env[@]}; i+=2)); do
    export "${runtime_env[i]}=${runtime_env[i+1]}"
done
unset runtime_env runtime_env_pid

CERT_DIR="$("${PYTHON_BIN}" -c 'from foundation.config.paths import certificates_path; print(certificates_path("."))')"
CERT_KEY="${CERT_DIR}/gms-local.key"
CERT_CRT="${CERT_DIR}/gms-local.crt"
PORT="${GMS_PORT:-5001}"
CONFIGURED_SERVER_HOSTNAME="$(
    "${PYTHON_BIN}" -c '
from pathlib import Path
from foundation.config.paths import config_root, static_config_path
from foundation.config.private import read_json_object
root = Path(".")
host = ""
for path in (config_root(root) / "local/deployment.json", static_config_path(root)):
    try:
        data = read_json_object(path)
    except Exception:
        continue
    value = str(data.get("ubuntu_host") or "").strip()
    if value and not value.startswith("${"):
        host = value
        break
print(host)
' 2>/dev/null || true
)"
SERVER_HOSTNAME="${GMS_SERVER_HOSTNAME:-${CONFIGURED_SERVER_HOSTNAME:-127.0.0.1}}"

SYSTEMD_SERVICE="${GMS_SERVICE_NAME:-gms-web-app}.service"
WORKER_SERVICE="gms-worker-agent"
DAILY_BRIEF_SERVICE="gms-redmine-daily-brief-worker.service"
SYSTEMD_UNIT_DIR="/etc/systemd/system"
SYSTEMD_UNIT_FILE="${SYSTEMD_UNIT_DIR}/${SYSTEMD_SERVICE}"
LOCAL_WORKER_SERVICE="${SYSTEMD_SERVICE%.service}-local-worker.service"
WORKER_UNIT_FILE="${HOME}/.config/systemd/user/${WORKER_SERVICE}.service"
VPN_PROXY_CONFIG="/etc/rk-vpn-proxy/config.json"
VPN_PROXY_RUNTIME_DIR="/run"

fail_service_action() {
    echo -e "${RED}  ✗ $*${NC}" >&2
    exit 1
}

systemctl_admin() {
    if [[ "${EUID}" -eq 0 ]]; then
        systemctl "$@"
    else
        # 先只校验 sudo 凭据（sudo -n true / sudo -v 不执行目标命令），
        # 凭据可用才让 systemctl 通过 sudo 执行且仅执行一次。sudo 会把
        # 目标命令自身的退出码原样返回：若直接探测 `sudo -n systemctl`，
        # "命令已执行但失败"（如 restart 撞端口）与 "sudo 无权执行" 无法
        # 区分，会再跑 sudo/polkit 通道把同一操作重复执行最多三次。
        if sudo -n true 2>/dev/null; then
            sudo -n systemctl "$@"
        elif [[ -t 0 ]] && sudo -v; then
            sudo systemctl "$@"
        else
            systemctl --no-ask-password "$@"
        fi
    fi
}

update_systemd_unit() {
    local unit="$1" entrypoint="$2" scope="${3:-system}"
    [[ -f "${unit}" ]] || return 0
    local updater="${PROJECT_DIR}/scripts/deployment/update_systemd_tls.py"
    local -a update_command=(
        "${PYTHON_BIN}" "${updater}" --project-root "${PROJECT_DIR}"
        --unit "${unit}" --cert-dir "${CERT_DIR}" --entrypoint "${entrypoint}"
    )
    if [[ "${entrypoint}" == "controller" ]]; then
        update_command+=(--ensure-kill-mode-process)
    fi
    local -a manager=(systemctl)
    [[ "${scope}" != user ]] || manager+=(--user)
    local check_status=0
    "${update_command[@]}" || check_status=$?
    [[ "${check_status}" -eq 0 || "${check_status}" -eq 3 ]] \
        || fail_service_action "无法检查 systemd 服务配置 (${unit##*/})"

    if [[ "${check_status}" -eq 3 ]]; then
        if [[ "${scope}" == user || "${EUID}" -eq 0 ]]; then
            "${update_command[@]}" --apply \
                || fail_service_action "无法更新 systemd 服务配置 (${unit##*/})"
        else
            sudo -- "${update_command[@]}" --apply \
                || fail_service_action "无法更新 systemd 服务配置 (${unit##*/})"
        fi
    elif [[ "$("${manager[@]}" show "${unit##*/}" --property=NeedDaemonReload --value 2>/dev/null || true)" != yes ]]; then
        return 0
    fi
    if [[ "${scope}" == user ]]; then
        user_units_changed=true
    else
        system_units_changed=true
    fi
}

update_systemd_units() {
    local system_units_changed=false user_units_changed=false
    update_systemd_unit "${SYSTEMD_UNIT_FILE}" controller
    update_systemd_unit "${SYSTEMD_UNIT_DIR}/${LOCAL_WORKER_SERVICE}" worker
    update_systemd_unit "${SYSTEMD_UNIT_DIR}/gms-redmine-daily-brief.service" daily-brief
    update_systemd_unit "${SYSTEMD_UNIT_DIR}/gms-redmine-daily-brief-delta.service" daily-brief
    update_systemd_unit "${SYSTEMD_UNIT_DIR}/${SYSTEMD_SERVICE%.service}-local-software.service" worker-software
    update_systemd_unit "${SYSTEMD_UNIT_DIR}/${SYSTEMD_SERVICE%.service}-backup.service" backup
    update_systemd_unit "${WORKER_UNIT_FILE}" worker user
    if [[ "${system_units_changed}" == true ]]; then
        systemctl_admin daemon-reload || fail_service_action "无法重新加载 systemd 服务配置"
    fi
    if [[ "${user_units_changed}" == true ]]; then
        systemctl --user daemon-reload || fail_service_action "无法重新加载用户级 systemd 服务配置"
    fi
}

check_controller_python() {
    local python="${PYTHON_BIN}" service_user="$(id -un)" project="${PROJECT_DIR}"
    if [[ -f "${SYSTEMD_UNIT_FILE}" ]]; then
        python="$(gms_systemd_executable "${SYSTEMD_SERVICE}")" \
            || fail_service_action "无法读取 Web 服务启动命令"
        if [[ "${python##*/}" == gms-runtime ]]; then
            [[ -x "$python" ]] || fail_service_action "编译版 Web 启动文件不可执行（${python}），尚未停止任何服务"
            return 0
        fi
        service_user="$(systemctl show "${SYSTEMD_SERVICE}" --property=User --value)" \
            || fail_service_action "无法读取 Web 服务运行账号"
        service_user="${service_user:-root}"
        project="$(systemctl show "${SYSTEMD_SERVICE}" --property=WorkingDirectory --value)" \
            || fail_service_action "无法读取 Web 服务工作目录"
    fi
    gms_check_controller_python "$python" "$service_user" "${project:-${PROJECT_DIR}}" \
        || fail_service_action "Web Python 启动检查失败，尚未停止任何服务"
}

prepare_pdf_runtime() {
    local service_user="$(id -un)"
    if [[ -f "$SYSTEMD_UNIT_FILE" ]]; then
        service_user="$(systemctl show "$SYSTEMD_SERVICE" --property=User --value)" \
            || fail_service_action "无法读取 PDF 解析服务账号"
        service_user="${service_user:-root}"
    fi
    local -a as_user=()
    if [[ "$service_user" != "$(id -un)" ]]; then
        as_user=(sudo -H -u "$service_user" --)
    fi
    if [[ "$INSTALL_PDF_RUNTIME" == true ]]; then
        "${as_user[@]}" env \
            "GMS_PDF_BASE_PYTHON=${GMS_PDF_BASE_PYTHON:-}" \
            "GMS_PDF_PYTHON=${GMS_PDF_PYTHON:-}" \
            "GMS_PDF_VENV=${GMS_PDF_VENV:-}" \
            bash "${PROJECT_DIR}/scripts/deployment/install_pdf_runtime.sh" \
            || fail_service_action "PDF 解析环境安装失败，尚未停止现有服务"
    else
        # A plain restart never installs; report the gap before an upload returns 503.
        local status python="${PYTHON_BIN}"
        if [[ -f "$SYSTEMD_UNIT_FILE" ]]; then
            python="$(gms_systemd_executable "$SYSTEMD_SERVICE")" || python="${PYTHON_BIN}"
        fi
        status="$(gms_pdf_runtime_status "$python" "$service_user" "${PROJECT_DIR}")" || status=unknown
        if [[ "$status" == missing ]]; then
            echo -e "${YELLOW}  ⚠ PDF 解析环境未就绪：知识空间 PDF 上传/版本更新将返回 503。安装 Python 3.11+ 与 python3-venv 后执行 $0 --install-pdf-runtime${NC}"
        fi
    fi
}

# The control unit may only write the paths its helper needs. The helper runs
# ufw and iptables inside the sandbox, so their native lock files must be
# granted; a missing one makes every allowlist change fail with a read-only
# file system error. Signed policy publication also needs the existing
# vpn-proxy state directory, otherwise routing publishes fail with EROFS while
# the proxy itself keeps serving.
proxy_control_unit_grants_firewall_locks() {
    local unit="$1" paths entry granted=" "
    local -a required=(/etc/rk-vpn-proxy /run/lock/rk-vpn-proxy-deploy.lock)
    paths="$(sed -n 's/^ReadWritePaths=//p' "$unit" 2>/dev/null)"
    [[ -n "$paths" ]] || return 1
    for entry in $paths; do
        granted+="${entry#-} "
    done
    if command -v ufw >/dev/null; then
        required+=(/etc/ufw /run/ufw.lock)
    fi
    if command -v iptables >/dev/null; then
        required+=(/run/xtables.lock)
    fi
    if [[ -d /var/lib/rk-vpn-proxy-deploy && ! -L /var/lib/rk-vpn-proxy-deploy ]]; then
        required+=(/var/lib/rk-vpn-proxy-deploy)
    fi
    for entry in "${required[@]}"; do
        [[ "$granted" == *" $entry "* ]] || return 1
    done
}

ensure_vpn_proxy_control() {
    [[ -f "$VPN_PROXY_CONFIG" && -f "$SYSTEMD_UNIT_FILE" ]] || return 0

    local service="${SYSTEMD_SERVICE%.service}" account
    local control="${SYSTEMD_SERVICE%.service}-vpn-proxy-control"
    local socket="${VPN_PROXY_RUNTIME_DIR}/${control}.sock"
    account="$(systemctl show "$SYSTEMD_SERVICE" --property=User --value)" \
        || fail_service_action "无法读取代理控制所需的 Web 服务运行账号"
    account="${account:-root}"

    if [[ -S "$socket" && "$(stat -c '%U:%a' "$socket" 2>/dev/null)" == "${account}:600" ]] \
        && [[ "$(systemctl show "${control}.socket" --property=UnitFileState --value)" == enabled ]] \
        && systemctl is-active --quiet "${control}.socket" \
        && grep -Fxq "MaxConnections=16" "/etc/systemd/system/${control}.socket" \
        && [[ "$(systemctl show "${control}.socket" --property=MaxConnections --value)" == 16 ]] \
        && proxy_control_unit_grants_firewall_locks "/etc/systemd/system/${control}@.service" \
        && [[ -f /run/lock/rk-vpn-proxy-deploy.lock && ! -L /run/lock/rk-vpn-proxy-deploy.lock ]] \
        && grep -Fxq "RuntimeMaxSec=infinity" "/etc/systemd/system/${control}@.service"; then
        return 0
    fi

    local -a installer=(bash "${PROJECT_DIR}/scripts/deployment/install_vpn_proxy_control.sh" "$account" "$service")
    if [[ "$EUID" -ne 0 ]]; then
        installer=(sudo -- "${installer[@]}")
    fi
    "${installer[@]}" || fail_service_action "无法安装代理控制套接字，尚未停止任何服务"
}

restart_local_vnc() {
    # x11vnc/websockify are application-managed processes rather than systemd
    # units.  Reuse the canonical VNC manager so this script cannot drift from
    # the Web UI's display, keyboard, and loopback-binding settings.  The Web
    # service starts VNC during its own startup; force-killing here races with
    # that lifecycle hook and can leave only websockify running.
    if [[ ! -f "${PROJECT_DIR}/features/system/host/vnc.py" ]]; then
        echo -e "${YELLOW}  ℹ VNC 运行时未随当前部署提供，跳过本地 VNC 重启${NC}"
        return 0
    fi

    local vnc_user vnc_home
    vnc_user="$(systemctl show "${SYSTEMD_SERVICE}" --property=User --value 2>/dev/null || true)"
    vnc_user="${vnc_user:-${SUDO_USER:-$(id -un)}}"
    vnc_home="$(getent passwd "${vnc_user}" | awk -F: '{print $6}' || true)"
    vnc_home="${vnc_home:-${HOME}}"

    local -a vnc_command=(
        "${PYTHON_BIN}" -c '
import sys
from features.system.host.vnc import vnc_manager

result = vnc_manager._start_local_vnc(force_restart=False)
message = result.get("message") if result.get("success") else result.get("error")
print(message or "VNC restart returned no status")
raise SystemExit(0 if result.get("success") else 1)
'
    )
    if [[ "${EUID}" -eq 0 && "${vnc_user}" != "root" ]]; then
        runuser -u "${vnc_user}" -- env "HOME=${vnc_home}" "${vnc_command[@]}"
    else
        "${vnc_command[@]}"
    fi
}

DAILY_BRIEF_INSTALLED=false
if [[ "$(systemctl show "${DAILY_BRIEF_SERVICE}" --property=LoadState --value 2>/dev/null || true)" == "loaded" ]]; then
    DAILY_BRIEF_INSTALLED=true
fi
RESTART_LOCAL_WORKER=false
if [[ -f "${SYSTEMD_UNIT_DIR}/${LOCAL_WORKER_SERVICE}" ]] &&
    { systemctl is-active --quiet "${LOCAL_WORKER_SERVICE}" ||
      systemctl is-enabled --quiet "${LOCAL_WORKER_SERVICE}"; }; then
    RESTART_LOCAL_WORKER=true
fi

ensure_https_cert() {
    mkdir -p "${CERT_DIR}"

    if [[ -s "${CERT_KEY}" && -s "${CERT_CRT}" ]]; then
        return 0
    fi

    # An IP SAN accepts only an IP literal. A configured DNS/SSH hostname
    # must be emitted as DNS, otherwise OpenSSL rejects the first cert build.
    local server_san_type="DNS"
    if "${PYTHON_BIN}" -c \
        'import ipaddress, sys; ipaddress.ip_address(sys.argv[1])' \
        "${SERVER_HOSTNAME}" >/dev/null 2>&1; then
        server_san_type="IP"
    fi
    local san_list="DNS:localhost,IP:127.0.0.1,${server_san_type}:${SERVER_HOSTNAME}"
    if command -v hostname >/dev/null 2>&1; then
        local host_ips
        host_ips="$(hostname -I 2>/dev/null || true)"
        for ip in ${host_ips}; do
            [[ -n "${ip}" ]] && san_list="${san_list},IP:${ip}"
        done
    fi

    local tmp_conf
    tmp_conf="$(mktemp)"
    cat > "${tmp_conf}" <<EOF
[req]
default_bits = 2048
prompt = no
default_md = sha256
distinguished_name = dn
x509_extensions = v3_req

[dn]
CN = GMS Remote Test Local

[v3_req]
subjectAltName = ${san_list}
keyUsage = keyEncipherment, dataEncipherment, digitalSignature
extendedKeyUsage = serverAuth
EOF

    openssl req -x509 -nodes -newkey rsa:2048 \
        -days 825 \
        -keyout "${CERT_KEY}" \
        -out "${CERT_CRT}" \
        -config "${tmp_conf}" >/dev/null 2>&1
    rm -f "${tmp_conf}"
}

echo -e "${BLUE}========================================${NC}"
echo -e "${BLUE}  GMS Auto Test 服务管理${NC}"
echo -e "${BLUE}========================================${NC}"
echo ""

# Prepare TLS and installed service paths before stopping a working service.
update_systemd_units
check_controller_python
prepare_pdf_runtime
ensure_vpn_proxy_control
ensure_https_cert
echo -e "${BLUE}配置与证书准备耗时: $((SECONDS - RESTART_STARTED)) 秒${NC}"
STAGE_STARTED=$SECONDS

# 1. Python 会校验字节码的新鲜度，正常重启无需全仓遍历或清缓存。
echo -e "${YELLOW}[1/6] 准备 Python 缓存...${NC}"
if [[ "${CLEAN_CACHE}" == "true" ]]; then
    cache_roots=()
    for cache_root in bootstrap features foundation worker web tests scripts tools/scripts __pycache__ .pytest_cache; do
        [[ ! -d "${cache_root}" ]] || cache_roots+=("${cache_root}")
    done
    if (( ${#cache_roots[@]} )); then
        find "${cache_roots[@]}" \
            \( -type d \( -name '__pycache__' -o -name '.pytest_cache' \) -prune -exec rm -rf -- {} + \) \
            -o \( -type f \( -name '*.pyc' -o -name '*.pyo' \) -exec rm -f -- {} + \)
    fi
    echo -e "${GREEN}✓ 项目源码缓存已清理${NC}"
else
    echo -e "${GREEN}✓ 保留 Python 缓存（需要清理时使用 --clean-cache）${NC}"
fi
finish_stage
echo ""

# 2. 备份旧日志
echo -e "${YELLOW}[2/6] 备份日志...${NC}"
for log in fastapi.log; do
    [[ -f "$log" ]] && mv "$log" "${log}.backup.$(date +%Y%m%d_%H%M%S)"
done
echo -e "${GREEN}✓ 日志已备份${NC}"
finish_stage
echo ""

# 3. 停止旧服务
echo -e "${YELLOW}[3/6] 停止旧服务...${NC}"

# Environment loading is handled above; there is no single ENV_FILE anymore.
echo -e "${BLUE}  ℹ 环境配置由统一配置加载器处理${NC}"
if [[ "${DAILY_BRIEF_INSTALLED}" == "true" ]]; then
    systemctl_admin stop "${DAILY_BRIEF_SERVICE}" \
        || fail_service_action "无法停止晨报 Worker (${DAILY_BRIEF_SERVICE})"
    echo -e "${GREEN}  ✓ 晨报 Worker 已停止${NC}"
fi
if [[ -f "${SYSTEMD_UNIT_FILE}" ]]; then
    web_stop_started=$SECONDS
    systemctl_admin stop "${SYSTEMD_SERVICE}" \
        || fail_service_action "无法停止 Web (${SYSTEMD_SERVICE})"
    echo -e "${GREEN}  ✓ systemd ${SYSTEMD_SERVICE} 已停止 ($((SECONDS - web_stop_started)) 秒)${NC}"
else
    echo -e "${BLUE}  ℹ systemd ${SYSTEMD_SERVICE} 未安装${NC}"
fi

# 确保端口释放（清理 nohup 残留进程）
for port in "${PORT}"; do
    if lsof -i :"$port" >/dev/null 2>&1; then
        fuser -k "$port/tcp" 2>/dev/null || true
        sleep 1
        echo -e "${GREEN}  ✓ 端口 ${port} 残留进程已清理${NC}"
    fi
done
finish_stage
echo ""

# 4. 启动新服务
echo -e "${YELLOW}[4/6] 启动新服务...${NC}"

# 优先通过 systemd 启动（应用加载配置，systemd 管理自动重启）
# 直接检测 unit 文件是否存在，避免非交互式 shell 中 systemctl 连不上 D-Bus
USE_SYSTEMD=false
if [[ -f "${SYSTEMD_UNIT_FILE}" ]]; then
    USE_SYSTEMD=true
fi

if [[ "${USE_SYSTEMD}" == "true" ]]; then
    echo -e "  通过 systemd 启动 ${SYSTEMD_SERVICE}..."
    WEB_RESTART_OK=true
    systemctl_admin restart "${SYSTEMD_SERVICE}" || WEB_RESTART_OK=false
    # systemd 启动时如果端口仍被占用，清理残留后重试一次
    if lsof -i :"${PORT}" >/dev/null 2>&1 && ! systemctl is-active --quiet "${SYSTEMD_SERVICE}" 2>/dev/null; then
        echo -e "${YELLOW}  端口 ${PORT} 仍被占用，清理残留进程后重试...${NC}"
        fuser -k "${PORT}/tcp" 2>/dev/null || true
        sleep 2
        systemctl_admin restart "${SYSTEMD_SERVICE}" \
            || fail_service_action "无法重启 Web (${SYSTEMD_SERVICE})"
        WEB_RESTART_OK=true
    fi
    [[ "${WEB_RESTART_OK}" == "true" ]] \
        || fail_service_action "无法重启 Web (${SYSTEMD_SERVICE})。查看: journalctl -u ${SYSTEMD_SERVICE} -n 30"
else
    echo -e "${YELLOW}  systemd 服务未安装，使用 nohup 方式启动...${NC}"

    # Worker tokens are separate from cluster configuration.
    if ! "${PYTHON_BIN}" -c 'import sys; from features.cluster.worker_auth import worker_tokens; sys.exit(0 if worker_tokens() else 1)' 2>/dev/null; then
        echo -e "${YELLOW}  ⚠ 尚未配置远程 Worker token，远程 Worker 接口暂不可用${NC}"
    fi

    echo -e "  启动 FastAPI (${PORT})..."
    # APE_API_KEY 与 tools/GMS-Host-Tools/env.sh 统一从 GMS_SOFTWARE_ROOT
    # 解析，避免两处路径约定漂移导致静默取错凭据文件。
    nohup setsid --wait env \
        GMS_ENV="${GMS_ENV:-production}" \
        GMS_DATA_ROOT="${GMS_DATA_ROOT:-${PROJECT_DIR}/data}" \
        PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-${PROJECT_DIR}/data/pycache}" \
        GMS_SOFTWARE_ROOT="${GMS_SOFTWARE_ROOT:-${HOME}/Software}" \
        APE_API_KEY="${APE_API_KEY:-${GMS_SOFTWARE_ROOT:-${HOME}/Software}/gts-rockchip.json}" \
        "${PYTHON_BIN}" -m bootstrap.server app:app \
        --host 0.0.0.0 --port "${PORT}" --limit-concurrency 512 \
        --timeout-keep-alive 120 --ws-per-message-deflate false --log-level info --access-log \
        --ssl-keyfile "${CERT_KEY}" --ssl-certfile "${CERT_CRT}" \
        >> fastapi.log 2>&1 < /dev/null &
    WEB_PID=$!
    echo "$WEB_PID" > fastapi.pid
fi

check_web_startup() {
    if [[ "${USE_SYSTEMD}" != true ]]; then
        kill -0 "${WEB_PID}" 2>/dev/null \
            || fail_service_action "Web 启动进程已退出。查看: tail -30 fastapi.log"
        return
    fi

    local status key value active='' substate='' result='' restarts=''
    status="$(systemctl show "${SYSTEMD_SERVICE}" --property=ActiveState,SubState,Result,NRestarts)" || return 0
    while IFS='=' read -r key value; do
        case "$key" in
            ActiveState) active="$value" ;;
            SubState) substate="$value" ;;
            Result) result="$value" ;;
            NRestarts) restarts="$value" ;;
        esac
    done <<< "$status"
    case "$active/$substate" in
        failed/*|inactive/*|*/auto-restart|*/auto-restart-queued)
            fail_service_action "Web 启动进程已退出（${active}/${substate}，${result}）。查看: journalctl -u ${SYSTEMD_SERVICE} -n 30"
            ;;
    esac
    if [[ "$restarts" =~ ^[0-9]+$ ]]; then
        if [[ -n "$HEALTH_WEB_RESTARTS" ]] && (( restarts > HEALTH_WEB_RESTARTS )); then
            fail_service_action "Web 启动期间发生自动重启。查看: journalctl -u ${SYSTEMD_SERVICE} -n 30"
        fi
        HEALTH_WEB_RESTARTS="$restarts"
    fi
}

# 先探测再等待；使用总时限，连接和单次请求也各有超时。
# 本机回环 + 自签证书场景：优先使用 GMS_CURL_CA_CERT 校验，仅在未配置时
# 退化为 -k（与 gms-remote-test.sh 的 GMS_CURL_* 口径一致，-k 仅限本机回环）。
if [[ -n "${GMS_CURL_CA_CERT:-}" ]]; then
    CURL_TLS_ARGS=(--cacert "${GMS_CURL_CA_CERT}")
else
    CURL_TLS_ARGS=(-k)
fi
wait_for_web_health() {
    local endpoint="$1" HEALTH_WEB_RESTARTS='' started=$SECONDS deadline=$((SECONDS + 60)) attempt=0
    while (( SECONDS < deadline )); do
        if curl --noproxy '*' --connect-timeout 1 --max-time 2 -s -f "${CURL_TLS_ARGS[@]}" \
            "https://localhost:${PORT}/api/system/health/${endpoint}" >/dev/null 2>&1; then
            return 0
        fi
        check_web_startup
        attempt=$((attempt + 1))
        if (( attempt == 1 || attempt % 5 == 0 )); then
            echo -e "${BLUE}  等待服务就绪... (已等待 $((SECONDS - started)) 秒)${NC}"
        fi
        (( SECONDS < deadline )) || break
        sleep 1
    done
    return 1
}

echo -e "${BLUE}  进行健康检查...${NC}"
if wait_for_web_health live; then
    echo -e "${GREEN}  ✓ ${PORT} 启动成功${NC}"
else
    echo -e "${RED}  ✗ ${PORT} 健康检查失败${NC}"
    if [[ "${USE_SYSTEMD}" == "true" ]]; then
        echo -e "${YELLOW}  查看: journalctl -u ${SYSTEMD_SERVICE} -n 30${NC}"
    else
        echo -e "${YELLOW}  查看: tail -30 fastapi.log${NC}"
    fi
    exit 1
fi
finish_stage

# 5. Web 启动钩子已经拉起 VNC；这里只确认状态或补启动，避免并发强制重启。
echo -e "${YELLOW}[5/6] 确认本机 VNC（x11vnc / websockify）...${NC}"
restart_local_vnc || fail_service_action "无法确认本机 VNC（x11vnc / websockify）"
echo -e "${GREEN}  ✓ 本机 VNC（x11vnc / websockify）已就绪${NC}"
finish_stage

# 6. 重启本地 Worker Agent
echo -e "${YELLOW}[6/6] 重启本地 Worker Agent...${NC}"
if [[ "${DAILY_BRIEF_INSTALLED}" == "true" ]]; then
    echo -e "${YELLOW}  重启晨报 Worker (${DAILY_BRIEF_SERVICE})...${NC}"
    systemctl_admin restart "${DAILY_BRIEF_SERVICE}" \
        || fail_service_action "无法重启晨报 Worker (${DAILY_BRIEF_SERVICE})"
    systemctl is-active --quiet "${DAILY_BRIEF_SERVICE}" \
        || fail_service_action "晨报 Worker 未进入 active 状态 (${DAILY_BRIEF_SERVICE})"
    echo -e "${GREEN}  ✓ 晨报 Worker 已重启${NC}"
else
    echo -e "${YELLOW}  ℹ 晨报 Worker 未安装；单号分析与晨报任务无法在后台执行${NC}"
fi
if [[ "${RESTART_LOCAL_WORKER}" == true ]]; then
    systemctl_admin restart "${LOCAL_WORKER_SERVICE}" \
        || fail_service_action "无法重启本地设备 Worker (${LOCAL_WORKER_SERVICE})"
    systemctl is-active --quiet "${LOCAL_WORKER_SERVICE}" \
        || fail_service_action "本地设备 Worker 未进入 active 状态 (${LOCAL_WORKER_SERVICE})"
    echo -e "${GREEN}  ✓ 本地设备 Worker 已重启${NC}"
fi
if [[ -f "${WORKER_UNIT_FILE}" ]]; then
    echo ""
    echo -e "${YELLOW}  重启 Worker Agent (${WORKER_SERVICE})...${NC}"
    systemctl --user restart "${WORKER_SERVICE}" \
        || fail_service_action "无法重启设备 Worker (${WORKER_SERVICE})"
    systemctl --user is-active --quiet "${WORKER_SERVICE}" \
        || fail_service_action "设备 Worker 未进入 active 状态 (${WORKER_SERVICE})"
    echo -e "${GREEN}  ✓ Worker Agent 已重启${NC}"
fi
echo -e "${BLUE}  验证 Controller 和 Worker 就绪状态...${NC}"
wait_for_web_health ready || fail_service_action "Controller 或必需依赖尚未就绪，请检查系统健康详情"
finish_stage
echo ""

echo -e "${BLUE}========================================${NC}"
echo -e "${GREEN}  ✓ 服务管理完成！${NC}"
echo -e "${BLUE}  总耗时: $((SECONDS - RESTART_STARTED)) 秒${NC}"
echo -e "${BLUE}========================================${NC}"
echo ""
echo -e "📋 服务状态："
if [[ "${USE_SYSTEMD}" == "true" ]]; then
    echo -e "  FastAPI: ${GREEN}https://localhost:${PORT}${NC} (systemd: ${SYSTEMD_SERVICE})"
    echo -e "  日志: journalctl -u ${SYSTEMD_SERVICE} -f"
else
    echo -e "  FastAPI: ${GREEN}https://localhost:${PORT}${NC} (nohup, PID: $(cat fastapi.pid 2>/dev/null || echo '?'))"
    echo -e "  日志: tail -f fastapi.log"
fi
echo -e "  局域网: ${GREEN}https://${SERVER_HOSTNAME}:${PORT}${NC}"
echo ""
echo -e "🔍 检查端口："
echo -e "  lsof -i :${PORT}"
echo ""
