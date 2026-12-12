#!/usr/bin/env bash
set -euo pipefail

run_user="${1:?Controller service user is required}"
service_name="${2:-gms-web-app}"

[[ "$EUID" -eq 0 ]] || { echo 'Run this installer as root.' >&2; exit 1; }

if [[ ! -f /etc/rk-vpn-proxy/config.json ]] || ! command -v systemctl >/dev/null; then
    exit 0
fi
for unit in rk-vpn-proxy.service rk-vpn-proxy-firewall.service; do
    [[ "$(systemctl show "$unit" -p LoadState --value)" == loaded ]] || exit 0
done

[[ "$run_user" =~ ^[A-Za-z_][A-Za-z0-9_.-]*$ ]] && id "$run_user" >/dev/null || {
    echo 'Invalid Controller service user.' >&2
    exit 1
}
[[ "$service_name" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$ ]] || {
    echo 'Invalid Controller service name for local proxy control.' >&2
    exit 1
}

control_name="${service_name}-vpn-proxy-control"
stage="$(mktemp -d)"
trap 'rm -rf -- "$stage"' EXIT

handler_command=/usr/local/libexec/rk-vpn-proxy-control-handler
if [[ ! -x "$handler_command" || -L "$handler_command" ]] ||
    [[ "$(stat -c '%u:%a' "$handler_command")" != 0:755 ]]; then
    echo 'vpn-proxy control handler missing or unsafe; upgrade vpn-proxy before managing it.' >&2
    exit 0
fi

# The upstream tmpfiles entry also recreates the lock after a reboot.
# Never replace the inode while an installer may be holding flock.
lock=/run/lock/rk-vpn-proxy-deploy.lock
if [[ -f /etc/tmpfiles.d/rk-vpn-proxy.conf ]]; then
    systemd-tmpfiles --create /etc/tmpfiles.d/rk-vpn-proxy.conf
fi
if [[ -L "$lock" || ! -f "$lock" || "$(stat -c '%u:%a' "$lock")" != 0:644 ]]; then
    echo 'Proxy shared deployment lock missing or unsafe; deploy the upgraded vpn-proxy first.' >&2
    exit 0
fi

cat > "$stage/$control_name.socket" <<EOF
[Unit]
Description=Local VPN proxy control for $service_name
After=systemd-tmpfiles-setup.service

[Socket]
ListenStream=/run/$control_name.sock
SocketUser=$run_user
SocketMode=0600
Accept=yes
# Bounded concurrent read probes must not reset an in-flight mutation socket.
# The handler and deployment flock, not the accept limit, serialize mutations.
MaxConnections=16
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
EOF

cat > "$stage/$control_name@.service" <<EOF
[Unit]
Description=Handle local VPN proxy control for $service_name

[Service]
Type=exec
ExecStart=$handler_command
StandardInput=socket
StandardOutput=socket
StandardError=journal
RuntimeMaxSec=infinity
# Socket activation owns the request; operation-level helpers own rollback/timeouts.
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=/etc/rk-vpn-proxy -/etc/ufw -/var/log/rk-vpn-proxy /run/lock/rk-vpn-proxy-deploy.lock -/run/xtables.lock
EOF

install -T -o root -g root -m 0644 "$stage/$control_name@.service" "/etc/systemd/system/$control_name@.service"
install -T -o root -g root -m 0644 "$stage/$control_name.socket" "/etc/systemd/system/$control_name.socket"
systemctl daemon-reload
systemctl enable "$control_name.socket" >/dev/null
systemctl restart "$control_name.socket"
printf 'Enabled %s.socket for %s.\n' "$control_name" "$run_user"
