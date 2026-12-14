"""The Controller control unit must grant exactly the paths its helpers write.

vpn-proxy's privileged helper publishes signed policy by reserving a monotonic
version counter in ``/var/lib/rk-vpn-proxy-deploy`` (temp file plus rename) and
by reading the root-owned signing material beside it.  The unit runs under
``ProtectSystem=strict``, so a missing grant turns every routing or
custom-domain publish into EROFS while the proxy itself keeps running.  These
checks keep the grant precise: the state directory only, never ``/var/lib``,
and only when vpn-proxy provisioned it safely.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[3]
INSTALLER = ROOT / "scripts/deployment/install_vpn_proxy_control.sh"
UNSAFE_DIR_BRANCH = re.compile(
    r'if \[\[ -L "\$policy_state_dir" \|\| ! -d "\$policy_state_dir" \]\] \|\|\n'
    r'\s*\[\[ "\$\(stat -c \'%u:%a\' -- "\$policy_state_dir"\)" != 0:700 \]\]; then'
)


@pytest.fixture(scope="module")
def installer_text():
    return INSTALLER.read_text(encoding="utf-8")


def test_policy_state_directory_is_granted_to_the_control_unit(installer_text):
    assert "policy_state_dir=/var/lib/rk-vpn-proxy-deploy" in installer_text
    # The grant reaches the generated unit through the ReadWritePaths line.
    read_write = next(line for line in installer_text.splitlines()
                      if line.startswith("ReadWritePaths="))
    assert "${policy_state_grants[*]}" in read_write
    assert "${firewall_locks[*]}" in read_write


def test_policy_state_grant_never_widens_to_shared_state_roots(installer_text):
    read_write = next(line for line in installer_text.splitlines()
                      if line.startswith("ReadWritePaths="))
    granted = set(read_write.split("=", 1)[1].split())
    assert "/var/lib" not in granted
    assert "/var" not in granted
    assert "/" not in granted
    # Every entry is either an explicit helper-operated path or a bounded array.
    for entry in granted:
        assert entry.startswith(("/", "-/", "${")), entry


def test_policy_state_grant_is_conditional_on_safe_ownership(installer_text):
    # A missing directory keeps the array empty (fresh host without signing
    # material); an unsafe one aborts the install instead of widening the unit.
    assert re.search(r"policy_state_grants=\(\)", installer_text)
    assert UNSAFE_DIR_BRANCH.search(installer_text), "ownership check missing"
    assert "Unsafe signed policy state directory" in installer_text
    assert "0:700" in installer_text


def test_empty_policy_state_array_expands_to_nothing(tmp_path):
    """`bash -u` must accept the empty array expansion inside the heredoc."""
    import subprocess

    script = tmp_path / "grant.sh"
    script.write_text("set -euo pipefail\ngrants=()\ncat <<EOF\n"
                      "ReadWritePaths=/etc/rk-vpn-proxy ${grants[*]}\nEOF\n",
                      encoding="utf-8")
    result = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                            timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ReadWritePaths=/etc/rk-vpn-proxy"


def test_installer_still_rejects_unsafe_handler_and_lock(installer_text):
    # Precision grants must not have replaced the existing trust checks.
    assert "vpn-proxy control handler missing or unsafe" in installer_text
    assert "Proxy shared deployment lock missing or unsafe" in installer_text
    assert "ProtectSystem=strict" in installer_text
    assert "NoNewPrivileges=true" in installer_text
