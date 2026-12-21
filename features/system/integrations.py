"""Integrations router - SSH, VPN, Redmine, ADB forward, and USB/IP APIs."""

import asyncio
import ipaddress
import logging
import re
import shlex

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse

from features.auth import (
    require_authenticated_user_when_auth_required,
    require_human_principal_when_auth_required,
)
from features.devices import DeviceSSHConnection
from features.system.host.ssh import SSHD_INSTALL_GUIDE, ssh_manager
from features.system.models import VPNConnectRequest
from features.system.network import (
    _extract_network,
    _generate_route_commands,
    _parse_ping_output,
    _validate_ip_address,
    are_same_network,
    check_local_vpn_connected,
    configure_network_dependencies,
    execute_config_host_command,
    get_primary_vpn_target,
    has_active_vpn_connection,
    parse_vpn_connection_names,
    resolve_vpn_connection_name,
)
from features.users import (
    get_client_display_id_from_request,
    get_client_id_from_request,
    get_client_ip,
    resolve_tailscale_device_host,
)
from foundation.common_utils import CommonUtils
from foundation.config import config_manager
from foundation.error_model import ApiError, record_internal_error
from foundation.errors import handle_api_errors
from foundation.processes import run_checked_command
from foundation.responses import error_response
from foundation.ssh_connection import acquire_ssh_async


logger = logging.getLogger(__name__)

router = APIRouter()

# VPN 连接/断开、SSH ping 是登录用户的日常操作，只需认证无需管理员权限。
_AUTH_REQUIRED = [Depends(require_authenticated_user_when_auth_required)]
# VPN 隧道直接影响 build 集群的可达性——Agent Token（哪怕带全
# scope）一律拒绝，保持 human-only；MCP 侧不暴露这些端点，此处是兜底边界。
# /api/ssh/sshd、/api/ssh/route 同理：它们会以服务端存储的凭据对调用者
# 指定的 user@ip 发起 SSH 连接，属人类运维面（与 /api/ssh/ping、/api/vpn/* 一致）。
_HUMAN_ONLY = [Depends(require_human_principal_when_auth_required)]

configure_network_dependencies(
    ssh_manager=ssh_manager,
    is_config_host_local=config_manager.is_config_host_local,
)


@router.get("/api/ssh/sshd", dependencies=_HUMAN_ONLY)
@handle_api_errors
async def check_ssh_sshd(request: Request, device_host: str | None = Query(None, description="设备主机地址 (user@ip 格式，如 user@192.168.1.100)")):
    """检查SSH服务状态（如未安装则返回安装指南）

    通过SSH连接到Windows客户端检查SSHD服务状态。
    支持查询参数 device_host 来检查指定主机的状态。
    注意：device_host 必须是 user@ip 格式，例如 user@192.168.1.100
    """
    def exec_ssh_cmd(ssh, cmd):
        # 统一走 SSHExecutor 执行层（并发 drain，防双流互锁）
        return ssh_manager.execute_command(ssh, cmd, timeout=10).stdout.strip()

    config = config_manager.load_config()
    # 优先使用查询参数中的 device_host，否则尝试 Tailscale/配置/当前客户端 IP。
    # client_id 是用户安全边界，不能作为连接主机。
    # 可连接主机由 client_hosts 映射的 username@client_ip 构造。
    if not device_host:
        client_id = get_client_id_from_request(request)
        tunnel_host, _ = resolve_tailscale_device_host(request, client_id)
        if tunnel_host:
            # Tailscale 直连模式：device_host 为 Tailscale 路径下的 user@ip
            device_host = tunnel_host
        else:
            device_host = (
                config.get("usbip_device_host")
                or config.get("device_host")
                or get_client_display_id_from_request(request)
                or ""
            )

    # 未配置任何主机地址
    if not device_host:
        return JSONResponse(content={
            'success': False,
            'error': '未配置设备主机地址。请在「配置」中设置 device_host（格式 user@ip，例如 gms@192.168.1.100）。',
            'installed': False,
            'running': False
        }, status_code=400)

    # 验证 device_host 格式
    if '@' not in device_host:
        return JSONResponse(content={
            'success': False,
            'error': f'设备主机格式错误："{device_host}"。正确格式应为 user@ip，例如 user@192.168.1.100',
            'installed': False,
            'running': False
        }, status_code=400)

    config['device_host'] = device_host
    configured_device_password = str(config.get('device_pswd') or '')
    found_pwd = config_manager.find_device_host_password(device_host, config)
    config['device_pswd'] = found_pwd or configured_device_password

    # 提前检查：如果没密码则明确提示，而非让连接失败后报通用错误
    if not config.get('device_pswd'):
        return error_response(
            f'未找到 {device_host} 的 SSH 密码，请先在客户端管理中添加该主机的凭据，或在配置中设置设备主机密码',
            status_code=401,
            installed=False,
            running=False,
            need_password=True,
            device_host=device_host,
        )

    def _probe_sshd():
        with DeviceSSHConnection(config) as ssh:
            # 检查是否已安装（先找文件，再查服务）
            is_installed = bool(exec_ssh_cmd(ssh, "where sshd.exe 2>nul"))
            if not is_installed:
                is_installed = bool(exec_ssh_cmd(ssh, "sc query sshd 2>nul | findstr /C:\"RUNNING\" /C:\"STOPPED\""))

            is_running = bool(exec_ssh_cmd(ssh, "sc query sshd | findstr /C:\"RUNNING\" 2>nul"))
            return is_installed, is_running

    try:
        installed, running = await asyncio.to_thread(_probe_sshd)

        logger.info(f"[SSHD Check] {device_host}: installed={installed}, running={running}")

        return JSONResponse(content={
            'success': True,
            'installed': installed,
            'running': running,
            'install_guide': SSHD_INSTALL_GUIDE if not installed else None
        })
    except Exception as _exc:
        import traceback
        logger.warning(f"[SSHD Check] Cannot connect to {device_host}: {traceback.format_exc()}")
        return JSONResponse(content={
            "success": False,
            "installed": None,
            "running": None,
            "install_guide": None,
            "error": f"无法通过 SSH 连接到 {device_host}，请检查网络连接和目标主机状态"
        })


def _get_network_address(ip: str) -> str:
    """Extract the /24 network address for an IP, with fallback."""
    try:
        return str(ipaddress.IPv4Network(f"{ip}/24", strict=False).network_address)
    except (ipaddress.AddressValueError, ValueError):
        return '.'.join(ip.split('.')[:3]) + '.0'


@router.get("/api/ssh/route", dependencies=_HUMAN_ONLY)
@handle_api_errors
async def check_ssh_route(request: Request):
    """检查网络路由 - 检查测试主机和设备主机是否在同一网段"""
    config = config_manager.load_config()

    ubuntu_host = config.get("ubuntu_host", "")
    client_ip = get_client_ip(request)

    if not ubuntu_host or client_ip == 'unknown':
        return error_response(
            '无法获取主机IP地址',
            status_code=400,
        )

    ubuntu_ip = CommonUtils.extract_ip_from_host(ubuntu_host)
    device_ip = CommonUtils.extract_ip_from_host(client_ip)

    same_network = are_same_network(ubuntu_ip, device_ip)
    need_route = not same_network

    # 先测试实际连通性
    connectivity_ok = False
    latency = None
    try:
        result = await asyncio.to_thread(
            run_checked_command, ['ping', '-c', '1', '-W', '2', ubuntu_ip], timeout=5,
        )
        if result.code == 0:
            connectivity_ok = True
            # 提取延迟时间
            match = re.search(r'time=([\d.]+)', result.stdout)
            if match:
                latency = f"{match.group(1)}ms"
    except Exception as e:
        logger.warning(f"Ping test failed: {e}")

    # 只有网段不同且实际不通时才提示添加路由
    if need_route and not connectivity_ok:
        ubuntu_network = _get_network_address(ubuntu_ip)
        device_network = _get_network_address(device_ip)

        route_commands = {
            'windows': [
                f"route add {ubuntu_network} mask 255.255.255.0 {device_ip}",
                f"route add {device_network} mask 255.255.255.0 {ubuntu_ip}",
                "# 检查路由表: route print",
                f"# 删除路由表: route delete {ubuntu_network}",
                f"# 删除路由表: route delete {device_network}"
            ],
            'linux': [
                f"sudo ip route add {ubuntu_network}/24 via {device_ip}",
                f"sudo ip route add {device_network}/24 via {ubuntu_ip}",
                "# 检查路由表: ip route show",
                f"# 删除路由表: sudo ip route del {ubuntu_network}/24",
                f"# 删除路由表: sudo ip route del {device_network}/24"
            ]
        }

        return JSONResponse(content={
            'success': True,
            'same_network': False,
            'need_route': True,
            'connectivity_ok': False,
            'message': f'⚠️ 网段不同且无法连通: {ubuntu_ip} (网段: {ubuntu_network}/24) ↔ {device_ip} (网段: {device_network}/24)',
            'ubuntu_ip': ubuntu_ip,
            'device_ip': device_ip,
            'ubuntu_network': ubuntu_network,
            'device_network': device_network,
            'route_commands': route_commands,
            'warning': '测试主机和设备主机不在同一网段且无法连通，建议添加路由表'
        })
    elif need_route and connectivity_ok:
        # 网段不同但已连通，路由已配置
        ubuntu_network = _get_network_address(ubuntu_ip)

        return JSONResponse(content={
            'success': True,
            'same_network': False,
            'need_route': False,
            'connectivity_ok': True,
            'latency': latency,
            'message': f'✅ 网段不同但已连通: {ubuntu_ip} (延迟: {latency}) ↔ {device_ip}',
            'ubuntu_ip': ubuntu_ip,
            'device_ip': device_ip,
            'network': ubuntu_network,
            'note': '网段不同但路由已配置，网络通信正常'
        })
    else:
        # 同网段
        ubuntu_network = _get_network_address(ubuntu_ip)

        return JSONResponse(content={
            'success': True,
            'same_network': True,
            'need_route': False,
            'connectivity_ok': connectivity_ok,
            'latency': latency,
            'message': f'✅ 网段相同: {ubuntu_ip} ↔ {device_ip}' + (f' (延迟: {latency})' if latency else ''),
            'ubuntu_ip': ubuntu_ip,
            'device_ip': device_ip,
            'network': ubuntu_network
        })


@router.post("/api/ssh/ping", dependencies=_HUMAN_ONLY)
async def ping_route_test(request: Request):
    """测试测试主机和客户端的网络连通性"""
    try:
        # 获取请求数据
        try:
            data = await request.json()
        except ValueError:
            return error_response('Invalid JSON body', status_code=400)
        if not isinstance(data, dict):
            return error_response('Invalid request body', status_code=400)
        test_host_ip = str(data.get('test_host_ip') or '').strip()
        client_ip = str(data.get('client_ip') or '').strip()

        # 验证IP格式
        if not _validate_ip_address(test_host_ip) or not _validate_ip_address(client_ip):
            return error_response(
                'IP地址格式不正确',
                status_code=400,
            )

        # 检查是否在同一网段
        test_network = _extract_network(test_host_ip)
        client_network = _extract_network(client_ip)
        same_network = (test_network == client_network)

        # 尝试真正的ping测试（从测试主机ping客户端）
        reachable = False
        latency = None

        if same_network:
            # 同一网段，理论上可达
            reachable = True
            latency = '<1ms (同一网段)'
        else:
            # 不同网段，需要从测试主机执行ping来验证连通性
            try:
                config = config_manager.load_config()
                async with ssh_manager.async_optional_connection(config) as ssh:
                    if ssh:
                        # 从测试主机ping客户端IP（统一 SSHExecutor 执行层）
                        from foundation.ssh_executor import ssh_executor

                        ping_result = await ssh_executor.run_async(
                            ssh, f"ping -c 3 -W 2 {client_ip}", timeout=10,
                        )

                        # 解析ping结果
                        reachable, latency = _parse_ping_output(
                            ping_result.stdout[:8192], ping_result.code,
                        )

                        logger.info(f"Ping test from {test_host_ip} to {client_ip}: reachable={reachable}, latency={latency}")

            except Exception as e:
                logger.warning(f"Ping test failed: {e}")
                reachable = False
                latency = 'N/A'

        # 准备路由命令（检查测试主机是否需要添加路由到客户端网段）
        route_commands = None
        test_client_different = (test_network != client_network)

        if test_client_different:
            # 测试主机和客户端不在同一网段，需要添加路由
            route_commands = _generate_route_commands(test_network, client_network, test_host_ip)

        return JSONResponse(content={
            'success': True,
            'reachable': reachable,
            'latency': latency,
            'same_network': same_network,
            'test_host_ip': test_host_ip,
            'client_ip': client_ip,
            'test_network': test_network,
            'client_network': client_network,
            'test_client_different': test_client_different,
            'route_commands': route_commands
        })

    except Exception:
        # str(e) 可能内嵌 SSH 命令/主机名/网络路径，只进日志不回显。
        message = record_internal_error(logger, "Ping 路由测试", "Error in ping route test")
        return error_response(message, status_code=500)


@router.get("/api/vpn/connections", dependencies=_HUMAN_ONLY)
@handle_api_errors
async def get_vpn_connections():
    """获取系统中所有可用的 VPN 连接"""
    config = config_manager.load_config()
    ssh = None
    try:
        if not config_manager.is_config_host_local(config):
            # 阻塞建连移出事件循环（对齐 get_vpn_status 的
            # async_optional_connection 语义，此处保留手工归还结构）。
            ssh = await acquire_ssh_async(ssh_manager.get_connection, config)
        if not config_manager.is_config_host_local(config) and not ssh:
            return ApiError.upstream_failure(
                "VPN 主机 SSH 连接失败",
                service="ssh",
                next_actions=({"action": "检查 VPN 主机 SSH 配置与连通性"},),
            ).to_response()

        cmd = "nmcli -t -f NAME,TYPE connection show 2>/dev/null"
        result = await execute_config_host_command(config, ssh, cmd, timeout=5)
        vpn_names = parse_vpn_connection_names(result.stdout)

        if ssh:
            ssh_manager.return_connection(ssh)
        return JSONResponse(content={"success": True, "connections": vpn_names})
    except Exception:
        if ssh:
            ssh_manager.return_connection(ssh)
        message = record_internal_error(logger, "列出 VPN 连接", "Error listing VPN connections")
        return ApiError.internal(message).to_response()

@router.get("/api/vpn/status", dependencies=_HUMAN_ONLY)
@handle_api_errors
async def get_vpn_status():
    """获取VPN连接状态

    以"是否存在活跃的 VPN 类型连接"为权威判据（与 connect/disconnect 用的
    nmcli 信号一致），ping 仅作为可达性补充信息——避免手动断开后因 ping 目标
    仍可达而误报"已连接"。
    """
    config = config_manager.load_config()
    vpn_target = get_primary_vpn_target(config)

    if config_manager.is_config_host_local(config):
        connected = await asyncio.to_thread(check_local_vpn_connected)
        return JSONResponse(content={
            "success": True,
            "connected": connected,
            "source": "local"
        })

    async with ssh_manager.async_optional_connection(config) as ssh:
        if not ssh:
            return JSONResponse(
                content={
                    "success": False,
                    "connected": False,
                    "source": "ssh",
                    "error": "SSH连接失败",
                    "warning": "VPN 状态主机 SSH 连接失败，请检查主机、账号、密码或密钥配置。",
                }
            )

        # 权威判据：查询活跃连接，按 TYPE 列判断是否存在 VPN 类型连接，
        # 与本地 check_local_vpn_connected 使用同一信号（has_active_vpn_connection）。
        # 不能用 resolve_vpn_connection_name(active_only=True)——当配置了
        # vpn_connection_name 时它会直接返回配置名而无视 active_only，导致
        # connected 恒为 True（即使 VPN 已断开）。
        active_cmd = "nmcli -t -f NAME,TYPE,STATE connection show --active 2>/dev/null"
        active_result = await execute_config_host_command(
            config, ssh, active_cmd, timeout=5
        )
        connected = has_active_vpn_connection(active_result.stdout)
        active_vpn_names = parse_vpn_connection_names(active_result.stdout)
        active_vpn = active_vpn_names[0] if active_vpn_names else ""

        # 可达性补充：ping 目标是否可达（仅作信息，不单独决定 connected）。
        ping_reachable = False
        try:
            ping_result = await asyncio.to_thread(
                ssh_manager.execute_command,
                ssh,
                f"ping -c 1 -W 1 -- {shlex.quote(vpn_target)} 2>&1",
                timeout=3,
            )
            ping_reachable = (
                '1 packets transmitted, 1 received' in ping_result.stdout
                or '1 received' in ping_result.stdout
                or 'bytes from' in ping_result.stdout
            )
        except Exception as e:
            logger.warning(f"[VPN Status] ping check failed: {e}")

        logger.info(
            f"[VPN Status] active_vpn={active_vpn!r}, ping={ping_reachable} -> connected={connected}"
        )
        return JSONResponse(content={
            "success": True,
            "connected": connected,
            "vpn_connection_name": active_vpn,
            "ping_reachable": ping_reachable,
        })


@router.post("/api/vpn/connect", dependencies=_HUMAN_ONLY)
async def connect_vpn(
    req: VPNConnectRequest | None = Body(default=None)
):
    """连接VPN（使用nmcli），账号密码由 Ubuntu 主机 NetworkManager 管理"""
    try:
        config = config_manager.load_config()
        ssh = None
        is_local = config_manager.is_config_host_local(config)
        if not is_local:
            ssh = await acquire_ssh_async(ssh_manager.get_connection, config)

        if not is_local and not ssh:
            return ApiError.upstream_failure(
                "VPN 主机 SSH 连接失败",
                service="ssh",
                next_actions=({"action": "检查 VPN 主机 SSH 配置与连通性"},),
            ).to_response()

        try:
            # 优先使用前端指定的 VPN 名称，否则自动发现
            vpn_name = (req.vpn_name if req else None) or await resolve_vpn_connection_name(config, ssh, active_only=False)
            if not vpn_name:
                if ssh:
                    ssh_manager.return_connection(ssh)
                return error_response(
                    "未发现 VPN 连接。请在 Ubuntu 主机 NetworkManager 中配置 VPN 账号。",
                    status_code=400,
                )
            if str(vpn_name).startswith("-"):
                if ssh:
                    ssh_manager.return_connection(ssh)
                return error_response("VPN 名称格式无效", status_code=400)

            # The web process runs with NoNewPrivileges and must never invoke
            # sudo.  The connection must be provisioned by the host
            # administrator and grant this service account permission to
            # activate it through NetworkManager.
            vpn_cmd = f"nmcli connection up {shlex.quote(vpn_name)}"
            connect_result = await execute_config_host_command(
                config,
                ssh,
                vpn_cmd,
                20
            )

            await asyncio.sleep(2)

            # A successful activation command only means NetworkManager
            # accepted the request. Confirm that the selected VPN profile is
            # actually active before reporting a connected state.
            active_cmd = "nmcli -t -f NAME,TYPE,STATE connection show --active 2>/dev/null"
            active_result = await execute_config_host_command(
                config,
                ssh,
                active_cmd,
                5,
            )
            active_vpn_names = parse_vpn_connection_names(active_result.stdout)
            is_connected = vpn_name in active_vpn_names

            detail = connect_result.stderr or connect_result.stdout
            if is_connected:
                message = 'VPN 已连接' if 'already active' in detail.lower() else 'VPN 连接成功'
            elif 'unknown connection' in detail.lower():
                if ssh:
                    ssh_manager.return_connection(ssh)
                return error_response(
                    f"VPN 连接 {vpn_name} 不存在，请先在 NetworkManager 中配置",
                    status_code=404,
                )
            else:
                if 'not authorized' in detail.lower() or 'permission' in detail.lower():
                    service_user = config_manager.get_ubuntu_user(config)
                    detail = (
                        f'NetworkManager 未授权后台服务用户 {service_user} 控制连接；'
                        '请在测试主机执行：sudo bash '
                        'scripts/deployment/install_networkmanager_policy.sh '
                        f'{service_user} gms-web-app'
                    )
                elif connect_result.ok:
                    detail = (
                        active_result.stderr
                        or f'{vpn_name} 未出现在活动 VPN 列表中'
                    )
                message = f'VPN 连接失败: {detail or "未检测到活动连接"}'

            if ssh:
                ssh_manager.return_connection(ssh)
            return JSONResponse(content={
                "success": is_connected,
                "connected": is_connected,
                "message": message,
                "vpn_connection_name": vpn_name,
                "output": (connect_result.stdout[:500] if connect_result.stdout else '')
            })
        except Exception:
            if ssh:
                ssh_manager.return_connection(ssh)
            raise

    except Exception:
        message = record_internal_error(logger, "连接 VPN", "Error connecting VPN")
        return ApiError.internal(message).to_response()


@router.post("/api/vpn/disconnect", dependencies=_HUMAN_ONLY)
async def disconnect_vpn():
    """断开VPN（使用nmcli）"""
    try:
        config = config_manager.load_config()
        ssh = None
        is_local = config_manager.is_config_host_local(config)
        if not is_local:
            ssh = await acquire_ssh_async(ssh_manager.get_connection, config)

        if not is_local and not ssh:
            return ApiError.upstream_failure(
                "VPN 主机 SSH 连接失败",
                service="ssh",
                next_actions=({"action": "检查 VPN 主机 SSH 配置与连通性"},),
            ).to_response()

        try:
            vpn_name = await resolve_vpn_connection_name(config, ssh, active_only=True)
            if not vpn_name:
                if ssh:
                    ssh_manager.return_connection(ssh)
                return JSONResponse(
                    content={"success": True, "message": "未发现正在连接的 VPN"},
                    status_code=200
                )

            disconnect_cmd = f"nmcli connection down {shlex.quote(vpn_name)}"
            disconnect_result = await execute_config_host_command(
                config,
                ssh,
                disconnect_cmd,
                10
            )

            if ssh:
                ssh_manager.return_connection(ssh)
            return JSONResponse(content={
                "success": disconnect_result.ok,
                "message": "VPN 已断开" if disconnect_result.ok else (
                    f"VPN 断开失败: "
                    f"{disconnect_result.stderr or disconnect_result.stdout}"
                ),
                "vpn_connection_name": vpn_name
            })
        except Exception:
            if ssh:
                ssh_manager.return_connection(ssh)
            raise

    except Exception:
        message = record_internal_error(logger, "断开 VPN", "Error disconnecting VPN")
        return ApiError.internal(message).to_response()
