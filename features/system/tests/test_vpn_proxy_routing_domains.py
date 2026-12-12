"""Routing mutations must use the existing privileged publisher contract."""
from unittest.mock import MagicMock, patch

from features.system import vpn_proxy_api as mod


def test_domain_edit_requires_capability_and_confirmed_result():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    request = mod.ProxyRoutingRequest(action="routing-domain-add", domain="Example.COM")
    reply = {"action": "routing-domain-add", "client": "example.com",
             "policy": {"mode": "smart", "proxy_domains": ["example.com"]},
             "revision": "a" * 64}
    with patch.object(mod, "_deployed_config", return_value=cfg), \
            patch.object(mod, "_control_capabilities", return_value={"routing-set", "routing-domain-add"}), \
            patch.object(mod, "_run_proxy_socket", return_value=reply) as call:
        assert mod.proxy_routing_control(request, _admin=MagicMock())["success"]
        call.assert_called_once_with("routing-domain-add", "example.com")
        reply["policy"]["proxy_domains"] = []
        assert mod.proxy_routing_control(request, _admin=MagicMock()).status_code == 503
        call.reset_mock()
        invalid = mod.ProxyRoutingRequest(action="routing-domain-add", domain="example.com,DIRECT")
        assert mod.proxy_routing_control(invalid, _admin=MagicMock()).status_code == 400
        mixed = mod.ProxyRoutingRequest(mode="smart", action="routing-domain-add", domain="example.com")
        assert mod.proxy_routing_control(mixed, _admin=MagicMock()).status_code == 400
        call.assert_not_called()
    with patch.object(mod, "_deployed_config", return_value=cfg), \
            patch.object(mod, "_control_capabilities", return_value={"routing-set"}), \
            patch.object(mod, "_run_proxy_socket") as call:
        assert mod.proxy_routing_control(request, _admin=MagicMock()).status_code == 503
        call.assert_not_called()


def test_history_and_domain_capability_are_bound_to_publication_evidence():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    entry = {"version": "2", "revision": "b" * 64}
    reply = {"action": "routing-get", "policy": {"mode": "smart", "proxy_domains": ["example.com"]},
             "revision": "b" * 64, "policy_version": "2",
             "history": [entry, {"version": "invalid", "revision": "c" * 64}]}
    actions = {"routing-get", "routing-set", "routing-domain-add", "routing-domain-remove"}
    with patch.object(mod, "_run_proxy_socket", return_value=reply):
        state = mod._routing_status(cfg, actions)
        assert state["domain_edit_available"] is True
        assert state["history"] == [entry]
        assert state["client_applied"] is None
        reply["revision"] = ""
        state = mod._routing_status(cfg, actions)
        assert state["domain_edit_available"] is False
        assert state["history"] == []


def test_managed_install_is_default_only_with_verified_signed_release():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    assert mod._install_scripts(cfg, {}) == {"linux": "", "windows": ""}
    with patch.object(mod, "_run_proxy_socket", return_value={
            "action": "routing-get", "policy": {"mode": "smart"},
            "revision": "a" * 64, "policy_version": "7"}):
        routing = mod._routing_status(cfg, {"routing-get", "routing-set"})
    commands = mod._install_scripts(cfg, routing)
    for command in commands.values():
        assert "client/mihomo-client.py service-install" in command
        assert "trusted-public.pem" in command
        assert "http://proxy.internal:8089/policy.json" in command
        assert "curl" not in command


def test_signed_receipt_summary_never_claims_actual_application():
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    reply = {"action": "routing-get", "policy": {"mode": "smart"}, "revision": "a" * 64,
             "policy_version": "7", "receipt_summary": {
                 "registered": 3, "observed_current": 2, "evidence": "owned-child-listener-observed"}}
    with patch.object(mod, "_run_proxy_socket", return_value=reply):
        status = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert status["receipt_summary"] == {"registered": 3, "observed_current": 2}
        assert status["client_applied"] is None
        # The evidence type and its scope travel with the counts so no caller
        # can present listener observation as network-policy verification.
        assert status["receipt_evidence"] == "owned-child-listener-observed"
        assert status["receipt_scope"] == "controlled-listener-observation"
        reply["receipt_summary"]["observed_current"] = 4
        rejected = mod._routing_status(cfg, {"routing-get", "routing-set"})
        assert rejected["receipt_summary"] is None
        assert rejected["receipt_evidence"] is None
        assert rejected["receipt_scope"] is None
        # An unknown evidence type is never trusted.
        reply["receipt_summary"].update(observed_current=2, evidence="policy-applied")
        assert mod._routing_status(
            cfg, {"routing-get", "routing-set"})["receipt_summary"] is None


def test_install_commands_never_reintroduce_remote_script_execution():
    """The generated command must stay a signed-policy client invocation."""
    cfg = {"advertise_host": "proxy.internal", "installer_enabled": True,
           "routing_policy": {"mode": "smart"}}
    routing = {"available": True, "revision": "a" * 64, "policy_version": "7",
               "signed_policy_url": "http://proxy.internal:8089/policy.json"}
    commands = mod._install_scripts(cfg, routing)
    assert set(commands) == {"linux", "windows"}
    for command in commands.values():
        # Only the policy document is fetched, by the signed client runtime.
        assert "/policy.json" in command
        for retired in ("install.sh", "install.ps1", "/mihomo.json", "| sh", "| bash",
                        "Invoke-Expression", "iex "):
            assert retired not in command
        assert command.count("curl") == 0 and command.count("wget") == 0
