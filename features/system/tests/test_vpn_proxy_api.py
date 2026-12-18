"""Contract and security regression checks for local vpn-proxy integration."""
from __future__ import annotations

import ast
import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from features.system import vpn_proxy_api as mod


def test_only_predeclared_control_actions_are_accepted():
    with pytest.raises(ValidationError):
        mod.ProxyControlRequest(action="restart")
    with pytest.raises(ValidationError):
        mod.ProxyControlRequest(action="start; reboot")


def test_installer_commands_require_signed_deployment_and_pinned_scripts():
    cfg = {'advertise_host': 'proxy.internal', 'installer_port': 8089,
           'installer_enabled': True, 'routing_policy': {'mode': 'smart'}}
    routing = {'policy_version': '7', 'available': True, 'revision': 'a' * 64,
               'signed_policy_url': 'http://proxy.internal:8089/policy.json'}
    hashes = {'linux': 'b' * 64, 'windows': 'c' * 64}
    result = mod._install_scripts(cfg, routing, hashes)
    assert 'http://proxy.internal:8089/install.sh' in result['linux']
    assert 'http://proxy.internal:8089/install.ps1' in result['windows']
    assert hashes['linux'] in result['linux']
    assert 'sha256sum --check --status' in result['linux']
    assert 'curl.exe --noproxy "*" -fsSL' in result['windows']
    assert hashes['windows'] in result['windows']
    assert 'Get-FileHash' in result['windows']
    assert '\n' not in result['linux'] and '\n' not in result['windows']
    empty = {'linux': '', 'windows': ''}
    with patch.object(mod, '_install_script_hashes', return_value={}):
        assert mod._install_scripts(cfg) == empty
    assert mod._install_scripts(cfg, routing, {}) == empty
    assert mod._install_scripts(cfg, routing, {'linux': 'b' * 64}) == empty
    assert mod._install_scripts(cfg, routing, {'linux': 'x' * 64, 'windows': 'c' * 64}) == empty
    for override in ({'signed_policy_url': 'http://other.invalid/policy.json'},
                     {'policy_version': '0'}, {'revision': ''}, {'available': False}):
        assert mod._install_scripts(cfg, {**routing, **override}, hashes) == empty
    assert mod._install_scripts({**cfg, 'routing_policy': None}, routing, hashes) == empty
    assert mod._install_scripts({**cfg, 'advertise_host': 'evil; reboot'}, routing, hashes) == empty
    assert mod._install_scripts({**cfg, 'installer_enabled': False}, routing, hashes) == empty


def test_state_is_read_from_deployed_config_only():
    with tempfile.TemporaryDirectory() as tmpdir:
        config = Path(tmpdir) / "config.json"
        config.write_text(json.dumps({"advertise_host": "proxy.internal"}),
                          encoding="utf-8")
        with patch.object(mod, "DEPLOYED_CONFIG", config):
            assert mod._deployed_config()["advertise_host"] == "proxy.internal"
        config.write_text('{"broken":', encoding="utf-8")
        with patch.object(mod, "DEPLOYED_CONFIG", config):
            assert mod._deployed_config() == {}


def test_start_and_stop_use_only_the_control_socket():
    """No sudo path may exist: the socket handler owns firewall ordering.

    A Controller account with NOPASSWD systemctl rights can stop the production
    proxy from any process it spawns, so the module must never shell out.
    """
    cfg = {"advertise_host": "proxy.internal"}
    actions = []
    with patch.object(mod, "_deployed_config", return_value=cfg), patch.object(
        mod, "_run_proxy_socket", side_effect=actions.append
    ), patch.object(mod, "_service_state", side_effect=["active", "inactive"]), patch.object(
        mod, "run_checked_command"
    ) as commands:
        start = mod.proxy_control(mod.ProxyControlRequest(action="start"), _admin=MagicMock())
        stop = mod.proxy_control(mod.ProxyControlRequest(action="stop"), _admin=MagicMock())
    assert start["data"]["state"] == "active"
    assert stop["data"]["state"] == "inactive"
    assert actions == ["start", "stop"]
    commands.assert_not_called()


def test_missing_control_socket_fails_closed_with_install_hint():
    socket_factory = MagicMock()
    socket_factory.return_value.__enter__.return_value.connect.side_effect = FileNotFoundError(
        "missing socket")
    with patch.object(mod, "_deployed_config", return_value={"advertise_host": "proxy.internal"}), patch.object(
        mod.socket, "socket", socket_factory,
    ), patch.object(mod, "run_checked_command") as commands:
        response = mod.proxy_control(mod.ProxyControlRequest(action="stop"), _admin=MagicMock())
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload["code"] == "DEPENDENCY_UNAVAILABLE"
    assert "控制套接字" in payload["error"]
    assert payload["next_actions"]
    assert str(mod.CONTROL_SOCKET) not in str(payload)
    commands.assert_not_called()


@pytest.mark.parametrize("reply, expected_status", [(b"OK\n", None), (b"", 503)])
def test_deployed_control_socket_handles_stop_without_sudo(reply, expected_status):
    socket_factory = MagicMock()
    connection = socket_factory.return_value.__enter__.return_value
    connection.makefile.return_value.__enter__.return_value.readline.return_value = reply
    with patch.object(mod, "_deployed_config", return_value={"advertise_host": "proxy.internal"}), patch.object(
        mod.socket, "socket", socket_factory,
    ), patch.object(mod, "_service_state", return_value="inactive"):
        body = mod.ProxyControlRequest(action="stop")
        if expected_status:
            response = mod.proxy_control(body, _admin=MagicMock())
            assert response.status_code == expected_status
        else:
            assert mod.proxy_control(body, _admin=MagicMock())["data"]["state"] == "inactive"
    connection.connect.assert_called_once_with(str(mod.CONTROL_SOCKET))
    connection.sendall.assert_called_once_with(b"stop\n")


@pytest.mark.parametrize("code, status", [("busy", 409), ("helper_failed", 503), ("operation_failed", 503)])
def test_structured_handler_failure_is_not_success_or_retried(code, status):
    factory = MagicMock()
    connection = factory.return_value.__enter__.return_value
    connection.makefile.return_value.__enter__.return_value.readline.return_value = (
        json.dumps({"ok": False, "action": "stop", "error_code": code, "detail": "private host detail"}) + "\n"
    ).encode()
    with patch.object(mod, "_deployed_config", return_value={"advertise_host": "proxy.internal"}), patch.object(
        mod.socket, "socket", factory
    ):
        response = mod.proxy_control(mod.ProxyControlRequest(action="stop"), _admin=MagicMock())
    assert response.status_code == status
    assert "private host detail" not in response.body.decode()
    connection.sendall.assert_called_once_with(b"stop\n")


def test_control_transport_reset_is_not_retried(caplog):
    factory = MagicMock()
    connection = factory.return_value.__enter__.return_value
    connection.makefile.return_value.__enter__.return_value.readline.side_effect = ConnectionResetError(
        104, "private host detail")
    with patch.object(mod.socket, "socket", factory), pytest.raises(mod.ApiError):
        mod._run_proxy_socket("allow-add", "172.16.14.129/32")
    connection.sendall.assert_called_once_with(b"allow-add 172.16.14.129/32\n")
    assert "action=allow-add phase=receive" in caplog.text
    assert "private host detail" not in caplog.text


def test_control_socket_accept_limit_allows_concurrent_probes():
    root = Path(__file__).resolve().parents[3]
    installer = (root / "scripts/deployment/install_vpn_proxy_control.sh").read_text()
    restart = (root / "restart_services.sh").read_text()
    assert "MaxConnections=16" in installer
    assert "SocketMode=0600" in installer
    assert "NoNewPrivileges=true" in installer
    assert "MaxConnections=16" in restart
    assert "--property=MaxConnections" in restart


def test_control_unit_grants_native_firewall_locks():
    root = Path(__file__).resolve().parents[3]
    installer = (root / "scripts/deployment/install_vpn_proxy_control.sh").read_text()
    restart = (root / "restart_services.sh").read_text()
    # The helper runs ufw and iptables inside the unit sandbox, so their native
    # lock files must be writable; otherwise every allowlist change fails with a
    # read-only file system error while the UI only reports a generic 503.
    for lock in ("/run/ufw.lock", "/run/xtables.lock"):
        assert lock in installer
        assert lock in restart
    # The drift check derives the required paths from the running unit instead
    # of pinning its text, which would reinstall the unit on every start once
    # that list changes.
    assert "ReadWritePaths=/etc/rk-vpn-proxy" not in restart


def test_restart_requires_policy_state_grant_once_vpn_proxy_provisioned_it():
    root = Path(__file__).resolve().parents[3]
    restart = (root / "restart_services.sh").read_text()
    # A provisioned state directory that the running control unit cannot write
    # turns every signed policy publish into EROFS, so the drift check must
    # require the same conditional grant the installer emits.
    assert ("if [[ -d /var/lib/rk-vpn-proxy-deploy && "
            "! -L /var/lib/rk-vpn-proxy-deploy ]]; then") in restart
    assert "required+=(/var/lib/rk-vpn-proxy-deploy)" in restart


def test_control_refuses_missing_deployment():
    with patch.object(mod, "_deployed_config", return_value={}):
        response = mod.proxy_control(mod.ProxyControlRequest(action="start"), _admin=MagicMock())
    assert response.status_code == 409


def test_status_does_not_pretend_failed_stats_source_is_empty():
    with patch.object(mod, "_deployed_config", return_value={
        "advertise_host": "proxy.internal", "proxy_port": 7897,
        "stats_enabled": True, "allowed_clients": ["10.1.0.3/32"],
    }), patch.object(mod, "_service_state", return_value="active"), patch.object(
        mod, "_stats", return_value=(None, "统计服务不可用")
    ):
        result = mod.proxy_status(_user=None)["data"]
    assert result["clients"] is None
    assert result["client_summary"]["connected"] is None
    assert result["client_summary"]["recent"] is None
    assert result["stats_error"] == "统计服务不可用"
    assert result["config"]["proxy_url"] == "http://proxy.internal:7897"



def test_upstream_failed_or_stale_snapshot_is_not_reported_as_current_clients():
    now = 1800000000.0
    base = {
        "connected": [{"client": "10.1.0.3", "connections": 2}],
        "recent": [], "sources": {"connections": True, "access_log": True},
        "time": now,
    }
    cases = [
        ({**base, "failed": True, "error": "ss failed"}, "统计采集失败"),
        ({**base, "time": now - 120}, "已过期"),
    ]
    for snapshot, reason in cases:
        response = MagicMock(status=200)
        response.read.return_value = json.dumps(snapshot).encode("utf-8")
        response.__enter__.return_value = response
        with patch("features.system.vpn_proxy_api.open_outbound", return_value=response), patch(
            "features.system.vpn_proxy_api.resolve_outbound_target", return_value=MagicMock()
        ), patch(
            "features.system.vpn_proxy_api.time.time", return_value=now
        ):
            clients, error = mod._stats(17898)
        assert clients is None
        assert reason in error


def test_vpn_proxy_management_routes_are_registered_in_app_composition():
    # Other test suites clear app/asset router state during lifecycle tests,
    # so inspecting that mutable shared instance is nondeterministic here.
    # The separate frozen API contract checks final runtime route registration.
    from bootstrap.routes import ALL_ROUTERS
    from features.system import assets

    assert assets.router in ALL_ROUTERS
    assert mod.router not in ALL_ROUTERS
    base = Path(__file__).resolve().parents[1]
    assets_source = (base / "assets.py").read_text(encoding="utf-8")
    api_source = (base / "vpn_proxy_api.py").read_text(encoding="utf-8")
    assert assets_source.count("from .vpn_proxy_api import router as vpn_proxy_router") == 1
    assert assets_source.count("router.include_router(vpn_proxy_router)") == 1
    declared = {}
    for node in ast.walk(ast.parse(api_source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                    and isinstance(decorator.func.value, ast.Name) and decorator.func.value.id == "router"
                    and decorator.args and isinstance(decorator.args[0], ast.Constant)):
                declared[(decorator.func.attr, decorator.args[0].value)] = decorator
    assert ("get", "/status") in declared
    assert ("post", "/control") in declared
    internal = declared[("post", "/client-control")]
    assert any(kw.arg == "include_in_schema" and isinstance(kw.value, ast.Constant)
               and kw.value.value is False for kw in internal.keywords)


def test_snapshot_requires_explicit_collection_source_health():
    snapshot = {
        "connected": [], "recent": [], "time": 1800000000.0,
        "sources": {"connections": False, "access_log": True},
    }
    response = MagicMock(status=200)
    response.read.return_value = json.dumps(snapshot).encode("utf-8")
    response.__enter__.return_value = response
    with patch("features.system.vpn_proxy_api.open_outbound", return_value=response), patch(
        "features.system.vpn_proxy_api.resolve_outbound_target", return_value=MagicMock()
    ), patch(
        "features.system.vpn_proxy_api.time.time", return_value=1800000000.0
    ):
        actual, error = mod._stats(17898)
    assert error is None
    assert actual["sources"]["connections"] is False

    del snapshot["sources"]
    response.read.return_value = json.dumps(snapshot).encode("utf-8")
    with patch("features.system.vpn_proxy_api.open_outbound", return_value=response), patch(
        "features.system.vpn_proxy_api.resolve_outbound_target", return_value=MagicMock()
    ), patch(
        "features.system.vpn_proxy_api.time.time", return_value=1800000000.0
    ):
        actual, error = mod._stats(17898)
    assert actual is None
    assert "统计来源状态缺失" in error


def test_client_access_rejects_nonexact_or_unlisted_source_ips():
    config = {"allowed_clients": ["172.16.14.0/24"]}
    assert mod._is_authorized_client("172.16.14.66", config)
    for client in ("127.0.0.1", "172.16.14.0/24", "10.10.10.10",
                   "172.16.14.66; reboot", "172.16.14.066"):
        assert not mod._is_authorized_client(client, config)


def test_disabled_client_state_is_read_from_installed_file_not_stats():
    with tempfile.TemporaryDirectory() as dirname:
        statefile = Path(dirname) / "disabled_clients.json"
        statefile.write_text(json.dumps({
            "version": 1, "disabled_clients": ["172.16.14.66"]
        }), encoding="utf-8")
        with patch.object(mod, "DISABLED_CLIENTS", statefile):
            assert mod._disabled_client_state() == (["172.16.14.66"], None)
            statefile.write_text("{broken", encoding="utf-8")
            items, error = mod._disabled_client_state()
            assert items == []
            assert error


def test_client_access_uses_only_socket_and_rechecks_reply():
    body = mod.ProxyClientAccessRequest(
        action="disable", client="172.16.14.66"
    )
    response = {"action": "disable", "client": "172.16.14.66", "disabled": True}
    with patch.object(mod, "_deployed_config", return_value={
        "allowed_clients": ["172.16.14.0/24"],
    }), patch.object(mod, "_client_control_available", return_value=True), patch.object(
        mod, "_disabled_client_state", return_value=([], None)
    ), patch.object(mod, "_run_proxy_socket", return_value=response) as run:
        actual = mod.proxy_client_control(body, _admin=MagicMock())
    assert actual["data"]["disabled"] is True
    run.assert_called_once_with("disable", "172.16.14.66")

    # No success status from a process that reports a conflicting result.
    response["disabled"] = False
    with patch.object(mod, "_deployed_config", return_value={
        "allowed_clients": ["172.16.14.0/24"],
    }), patch.object(mod, "_client_control_available", return_value=True), patch.object(
        mod, "_disabled_client_state", return_value=([], None)
    ), patch.object(mod, "_run_proxy_socket", return_value=response):
        reply = mod.proxy_client_control(body, _admin=MagicMock())
    assert reply.status_code == 503
    assert json.loads(reply.body)["code"] == "DEPENDENCY_UNAVAILABLE"


def test_client_access_requires_deployed_script_and_authorized_ip():
    body = mod.ProxyClientAccessRequest(action="disable", client="172.16.14.66")
    with patch.object(mod, "_deployed_config", return_value={
        "allowed_clients": ["172.16.14.0/24"],
    }), patch.object(mod, "_client_control_available", return_value=False):
        reply = mod.proxy_client_control(body, _admin=MagicMock())
    assert reply.status_code == 503
    assert json.loads(reply.body)["code"] == "DEPENDENCY_UNAVAILABLE"
    with patch.object(mod, "_deployed_config", return_value={
        "allowed_clients": ["10.0.0.0/8"],
    }), patch.object(mod, "_client_control_available", return_value=True):
        reply = mod.proxy_client_control(body, _admin=MagicMock())
    assert reply.status_code == 400


def test_client_access_timeout_is_504_and_hides_the_os_error():
    body = mod.ProxyClientAccessRequest(action="disable", client="172.16.14.66")
    deployed = {"allowed_clients": ["172.16.14.0/24"]}

    def invoke(error):
        with patch.object(mod, "_deployed_config", return_value=deployed), patch.object(
            mod, "_client_control_available", return_value=True
        ), patch.object(mod, "_disabled_client_state", return_value=([], None)), patch.object(
            mod, "_run_proxy_socket", side_effect=error
        ):
            response = mod.proxy_client_control(body, _admin=MagicMock())
        return response.status_code, json.loads(response.body)

    status, timed_out = invoke(mod.ApiError.dependency_timeout("执行结果未知"))
    assert timed_out["code"] == "DEPENDENCY_TIMEOUT"
    assert status == 504
    status, unavailable = invoke(mod.ApiError.dependency_unavailable("控制不可用"))
    assert unavailable["code"] == "DEPENDENCY_UNAVAILABLE"
    assert status == 503
    assert "socket down" not in unavailable["error"]


def test_unified_client_rows_merge_users_and_preserve_idle_rules():
    stats = {"sources": {"connections": True, "access_log": True},
             "connected": [{"client": "172.16.14.66", "connections": 21}],
             "recent": [{"client": "172.16.14.66", "user": "a", "requests": 2, "bytes": 10, "errors": 1, "last_seen": 5},
                        {"client": "172.16.14.66", "user": "b", "requests": 3, "bytes": 20, "errors": 0, "last_seen": 6},
                        {"client": "127.0.0.1", "requests": 1}]}
    cfg = {"allowed_clients": ["172.16.14.66/32", "172.16.14.129/32", "10.0.0.0/24"]}
    aggregated, summary = mod._aggregate_clients(stats, cfg, ["172.16.14.129"], True)
    rows = {row["client"]: row for row in aggregated}
    assert list(rows) == ["10.0.0.0/24", "172.16.14.66", "172.16.14.129"]
    assert summary == {"connected": 1, "recent": 1, "disabled": 1}
    assert rows["172.16.14.66"]["requests"] == 5
    assert rows["172.16.14.66"]["bytes"] == 30
    assert rows["172.16.14.66"]["connections"] == 21
    assert rows["172.16.14.66"]["last_seen"] == 6
    assert rows["172.16.14.66"]["rule"] == "172.16.14.66/32"
    assert rows["172.16.14.129"]["access"] == "disabled"
    assert "127.0.0.1" not in rows
    assert rows["10.0.0.0/24"]["kind"] == "network"
    assert not rows["10.0.0.0/24"]["can_toggle"]


def test_client_aggregation_numeric_sort_and_loopback_exclusion():
    local = ["127.0.0.1", "127.42.1.9", "::1", "::ffff:127.0.0.2", "0.0.0.0", "::"]
    addresses = ["172.16.14.129", "172.16.14.66", "10.10.10.206", "2001:db8::10", "2001:db8::2"]
    stats = {"sources": {"connections": True, "access_log": True},
             "connected": [{"client": ip, "connections": 1} for ip in local + addresses]
                          + [{"client": addresses[0], "connections": 2}],
             "recent": [{"client": ip, "requests": 1, "last_seen": 9} for ip in local + addresses]
                       + [{"client": "2001:0db8:0:0:0:0:0:2", "requests": 1}]}
    cfg = {"allowed_clients": ["172.16.14.65/32", "10.10.10.0/24", "127.0.0.0/8", "::1/128"]}
    rows, summary = mod._aggregate_clients(stats, cfg, ["172.16.14.65", "127.0.0.2"], True)
    assert [row["client"] for row in rows] == [
        "10.10.10.0/24", "10.10.10.206", "172.16.14.65", "172.16.14.66",
        "172.16.14.129", "2001:db8::2", "2001:db8::10"]
    assert summary == {"connected": 5, "recent": 5, "disabled": 1}
    assert rows[2]["access"] == "disabled"
    assert rows[4]["connections"] == 3
    assert rows[5]["requests"] == 2
    # The raw collection remains intact for service diagnostics.
    assert len(stats["connected"]) == len(local) + len(addresses) + 1
    stats["sources"]["access_log"] = False
    _, summary = mod._aggregate_clients(stats, cfg, [], False)
    assert summary == {"connected": 5, "recent": None, "disabled": None}


def test_missing_statistics_remain_unknown_without_losing_authorized_rules():
    rows, summary = mod._aggregate_clients(None, {"allowed_clients": ["10.1.1.2/32"]}, [], True)
    assert summary == {"connected": None, "recent": None, "disabled": 0}
    assert rows[0]["connections"] is None
    assert rows[0]["requests"] is None
    assert rows[0]["rule"] == "10.1.1.2/32"


def test_allowlist_remove_calls_fixed_helper_with_exact_rule():
    config = {"allowed_clients": ["10.1.1.2/32", "10.1.1.3/32"]}
    reply = {"action": "allow-remove", "client": "10.1.1.2/32", "allowed_clients": ["10.1.1.3/32"]}
    with patch.object(mod, "_deployed_config", return_value=config), patch.object(
        mod, "_allowlist_control_available", return_value=True
    ), patch.object(mod, "_client_control_available", return_value=True), patch.object(
        mod, "_disabled_client_state", return_value=([], None)
    ), patch.object(mod, "_run_proxy_socket", return_value=reply) as run:
        result = mod.proxy_client_control(mod.ProxyClientAccessRequest(action="allow-remove", client="10.1.1.2"), _admin=MagicMock())
    assert result["success"]
    run.assert_called_once_with("allow-remove", "10.1.1.2/32")


def test_allowlist_cannot_remove_last_rule_or_accept_default_route():
    config = {"allowed_clients": ["10.1.1.2/32"]}
    with patch.object(mod, "_deployed_config", return_value=config), patch.object(
        mod, "_allowlist_control_available", return_value=True
    ), patch.object(mod, "_client_control_available", return_value=True), patch.object(
        mod, "_disabled_client_state", return_value=([], None)
    ), patch.object(mod, "run_checked_command") as run:
        result = mod.proxy_client_control(mod.ProxyClientAccessRequest(action="allow-remove", client="10.1.1.2"), _admin=MagicMock())
        assert result.status_code == 409
        result = mod.proxy_client_control(mod.ProxyClientAccessRequest(action="allow-add", client="0.0.0.0/0"), _admin=MagicMock())
        assert result.status_code == 400
        run.assert_not_called()


def test_socket_capability_and_client_frame():
    factory = MagicMock()
    connection = factory.return_value.__enter__.return_value
    reply = connection.makefile.return_value.__enter__.return_value
    reply.readline.return_value = b'{"version":2,"actions":["enable","disable","start","stop","unknown"]}\n'
    with patch.object(mod.socket, "socket", factory):
        assert mod._control_capabilities() == {"start", "stop", "enable", "disable"}
        connection.sendall.assert_called_with(b"capabilities\n")
        reply.readline.return_value = b'{"action":"disable","client":"10.0.0.2","disabled":true}\n'
        assert mod._run_proxy_socket("disable", "10.0.0.2")["disabled"]
        connection.sendall.assert_called_with(b"disable 10.0.0.2\n")
        reply.readline.return_value = b""
        assert not mod._control_capabilities()


def test_status_preserves_bandwidth_and_unknown_capacity():
    snapshot = {"bandwidth": {"state": "ready", "rx_bps": 123, "tx_bps": 456,
                              "utilization_percent": None}, "connected": [], "recent": [],
                "sources": {"connections": True, "access_log": True}}
    with patch.object(mod, "_deployed_config", return_value={"advertise_host": "proxy.internal"}), \
            patch.object(mod, "_stats", return_value=(snapshot, None)), \
            patch.object(mod, "_service_state", return_value="active"), \
            patch.object(mod, "_control_capabilities", return_value=frozenset({"start", "stop"})):
        data = mod.proxy_status(_user=None)["data"]
        assert data["clients"]["bandwidth"] == snapshot["bandwidth"]
        assert data["control_available"] == {"start": True, "stop": True}
        assert not data["client_access"]["available"]


def test_bandwidth_control_uses_only_socket_and_verifies_result():
    request = mod.ProxyBandwidthRequest(action="bandwidth-set", download_mbps=100, upload_mbps=20)
    # default client upload 10 <= measured 20
    policy = {"reserve_percent": 20, "client_down_mbps": 30, "client_up_mbps": 10,
              "max_connections": 128, "clients": {}}
    reply = {"action": "bandwidth-set", "client": "100 20 20 30 10 128",
             "policy": policy, "download_capacity_mbps": 100, "upload_capacity_mbps": 20}
    with patch.object(mod, "_deployed_config", return_value={"allowed_clients": ["10.0.0.0/24"]}), \
            patch.object(mod, "_control_capabilities", return_value={"bandwidth-set"}), \
            patch.object(mod, "_run_proxy_socket", return_value=reply) as socket_call:
        assert mod.proxy_bandwidth_control(request, _admin=MagicMock())["success"]
        socket_call.assert_called_once_with("bandwidth-set", "100 20 20 30 10 128")
        reply["policy"] = {}
        assert mod.proxy_bandwidth_control(request, _admin=MagicMock()).status_code == 503


def test_bandwidth_control_rejects_unauthorized_client_and_invalid_capacities():
    cfg = {"vpn_download_mbps": 100, "vpn_upload_mbps": 20,
           "allowed_clients": ["10.0.0.0/24"], "bandwidth_policy": {"reserve_percent": 20}}
    with patch.object(mod, "_deployed_config", return_value=cfg), \
            patch.object(mod, "_control_capabilities", return_value={"client-limit", "bandwidth-set"}), \
            patch.object(mod, "_run_proxy_socket") as socket_call:
        request = mod.ProxyBandwidthRequest(action="client-limit", client="172.16.0.2",
                                            download_mbps=5, upload_mbps=2)
        assert mod.proxy_bandwidth_control(request, _admin=MagicMock()).status_code == 400
        request = mod.ProxyBandwidthRequest(action="bandwidth-set", download_mbps=0, upload_mbps=20)
        assert mod.proxy_bandwidth_control(request, _admin=MagicMock()).status_code == 400
        socket_call.assert_not_called()


def test_policy_mutations_use_common_security_audit():
    from features.system.security_audit_utils import should_audit_request
    assert should_audit_request('/api/tools/vpn-proxy/bandwidth-control', 'web', 'POST')


def test_routing_status_does_not_claim_remote_application():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart", "geodata": False}}
    assert not mod._routing_status(cfg, set())["available"]
    state = mod._routing_status(cfg, {"routing-set"})
    assert state["available"]
    assert state["signed_policy_url"] == ""
    assert "profile_url" not in state
    assert state["client_applied"] is None


def test_routing_control_uses_fixed_socket_and_verifies_publication():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    request = mod.ProxyRoutingRequest(mode="specified")
    reply = {"action": "routing-set", "client": "specified",
             "policy": {"mode": "specified"}, "revision": "a" * 64}
    with patch.object(mod, "_deployed_config", return_value=cfg), \
            patch.object(mod, "_control_capabilities", return_value={"routing-set"}), \
            patch.object(mod, "_run_proxy_socket", return_value=reply) as run:
        assert mod.proxy_routing_control(request, _admin=MagicMock())["success"]
        run.assert_called_once_with("routing-set", "specified")
        reply["revision"] = ""
        assert mod.proxy_routing_control(request, _admin=MagicMock()).status_code == 503


def test_routing_mutation_uses_common_security_audit():
    from features.system.security_audit_utils import should_audit_request
    assert should_audit_request('/api/tools/vpn-proxy/routing-control', 'web', 'POST')


def test_routing_revision_comes_from_privileged_publisher():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    reported = {"action": "routing-get", "client": None,
                "policy": {"mode": "smart"}, "revision": "a" * 64}
    with patch.object(mod, "_run_proxy_socket", return_value=reported) as run:
        state = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert state["revision"] == "a" * 64
        run.assert_called_once_with("routing-get")
        reported["policy"]["mode"] = "global"
        assert mod._routing_status(cfg, {"routing-get", "routing-set"})["revision"] is None


def test_bandwidth_protection_requires_fresh_matching_guard_attestation():
    import time
    policy = {"reserve_percent": 20}
    config = {"bandwidth_policy": policy, "vpn_download_mbps": 100,
              "vpn_upload_mbps": 20, "vpn_interface": "ppp0"}
    stats = {"bandwidth_policy": policy,
             "bandwidth": {"download_capacity_mbps": 100, "upload_capacity_mbps": 20, "interface": "ppp0"},
             "bandwidth_protection": {"state": "enforced", "revision": "a" * 64, "time": time.time()}}
    assert mod._bandwidth_protection(config, stats, True) == "enforced"
    assert mod._bandwidth_protection(config, stats, False) == "unverified"
    assert mod._bandwidth_protection(config, None, True) == "unverified"
    assert mod._bandwidth_protection({**config, "vpn_download_mbps": 90}, stats, True) == "unverified"
    assert mod._bandwidth_protection({}, stats, True) == "unconfigured"
    stats["bandwidth_protection"]["time"] -= 30
    assert mod._bandwidth_protection(config, stats, True) == "unverified"


def test_routing_status_pairs_published_policy_with_revision():
    cfg = {"server_ip": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart", "geodata": False}}
    published_policy = {"mode": "smart", "geodata": True, "proxy_domains": ["example.com"]}
    reported = {"action": "routing-get", "policy": published_policy, "revision": "b" * 64}
    with patch.object(mod, "_host", return_value="proxy.internal"), \
            patch.object(mod, "_run_proxy_socket", return_value=reported):
        state = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert state["revision"] == "b" * 64
        assert state["policy"] == published_policy
        assert state["client_applied"] is None
        reported["revision"] = ""
        state = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert state["revision"] is None
        assert state["policy"] == cfg["routing_policy"]
        assert state["client_applied"] is None


def test_signed_policy_version_requires_publisher_revision():
    cfg = {"installer_enabled": True, "routing_policy": {"mode": "smart"}}
    published = {"action": "routing-get", "policy": {"mode": "smart"},
                 "revision": "a" * 64, "policy_version": "9007199254740993"}
    with patch.object(mod, "_host", return_value="proxy.internal"), \
            patch.object(mod, "_run_proxy_socket", return_value=published):
        state = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert state["policy_version"] == "9007199254740993"
        assert state["signed_policy_url"] == "http://proxy.internal:8089/policy.json"
        assert state["client_applied"] is None
        for bad in (True, 1, "0", "9223372036854775808", "1e3"):
            published["policy_version"] = bad
            state = mod._routing_status(cfg, {"routing-get", "routing-set"})
            assert state["policy_version"] is None
            assert not state["signed_policy_url"]
        published["policy_version"] = "1"
        published["revision"] = ""
        state = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert state["policy_version"] is None
        assert not state["signed_policy_url"]


def test_identity_review_is_elevated_and_uses_exact_fingerprint():
    for handler in (mod.proxy_identities, mod.review_proxy_identity):
        import inspect
        assert inspect.signature(handler).parameters["_admin"].default.dependency is mod.require_elevated_admin
    with pytest.raises(ValidationError):
        mod.ProxyIdentityReview(action="approve", client_id="192.0.2.1")
    fingerprint = "a" * 64
    row = dict(client_id=fingerprint, status="pending", source_ip="192.0.2.1", current=False, last_seen=100)
    with patch.object(mod, "_control_capabilities", return_value={"identity-list", "identity-approve"}), \
            patch.object(mod, "_run_proxy_socket") as control:
        control.return_value = {"action": "identity-list", "items": [row]}
        assert mod.proxy_identities()["data"]["items"] == [row]
        control.return_value = {"action": "identity-approve", "client": fingerprint}
        body = mod.ProxyIdentityReview(action="approve", client_id=fingerprint)
        assert mod.review_proxy_identity(body)["success"]
        control.assert_called_with("identity-approve", fingerprint)
