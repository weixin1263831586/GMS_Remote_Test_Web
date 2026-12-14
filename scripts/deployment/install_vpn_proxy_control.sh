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

# Signed policy publication state owned by vpn-proxy's privileged helper
# (scripts/client_control.py).  The handler reserves the monotonic version
# counter with a temp-file write plus rename inside this directory, and reads
# the root-owned signing material next to it.  ProtectSystem=strict makes every
# path read-only, so without this grant a routing or custom-domain publish fails
# with EROFS while the proxy keeps running.  Grant only this directory (never
# /var/lib) and only when vpn-proxy created it safely; the deployment and
# rollback snapshot trees under it are already root-only.
policy_state_dir=/var/lib/rk-vpn-proxy-deploy
policy_state_grants=()
if [[ -e "$policy_state_dir" || -L "$policy_state_dir" ]]; then
    if [[ -L "$policy_state_dir" || ! -d "$policy_state_dir" ]] ||
        [[ "$(stat -c '%u:%a' -- "$policy_state_dir")" != 0:700 ]]; then
        printf 'Unsafe signed policy state directory: %s\n' "$policy_state_dir" >&2
        exit 1
    fi
    policy_state_grants=("$policy_state_dir")
fi

firewall_locks=()
tmpfiles_rule="$stage/$control_name.conf"
for firewall_command in ufw iptables; do
    command -v "$firewall_command" >/dev/null || continue
    case "$firewall_command" in
        ufw) firewall_lock=/run/ufw.lock; lock_mode=0644 ;;
        iptables) firewall_lock=/run/xtables.lock; lock_mode=0600 ;;
    esac
    if [[ -L "$firewall_lock" ]] ||
        [[ -e "$firewall_lock" && ( ! -f "$firewall_lock" || "$(stat -c '%u' -- "$firewall_lock")" != 0 ) ]]; then
        printf 'Unsafe firewall lock: %s\n' "$firewall_lock" >&2
        exit 1
    fi
    # Keep the native lock inode shared with firewall commands outside the unit.
    printf 'f %s %s root root -\n' "$firewall_lock" "$lock_mode" >> "$tmpfiles_rule"
    firewall_locks+=("$firewall_lock")
done
if (("${#firewall_locks[@]}")); then
    tmpfiles_config="/etc/tmpfiles.d/$control_name.conf"
    install -T -o root -g root -m 0644 "$tmpfiles_rule" "$tmpfiles_config"
    systemd-tmpfiles --create "$tmpfiles_config"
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
# Writable paths are enumerated per operation the helper performs: proxy config
# and disabled-client state, ufw runtime, access log, the shared deployment
# lock, the native firewall locks and the signed policy publication state
# directory.  ${policy_state_grants[*]} stays empty when vpn-proxy has not yet
# provisioned signing material.
ReadWritePaths=/etc/rk-vpn-proxy -/etc/ufw -/var/log/rk-vpn-proxy /run/lock/rk-vpn-proxy-deploy.lock ${firewall_locks[*]} ${policy_state_grants[*]}
EOF

install -T -o root -g root -m 0644 "$stage/$control_name@.service" "/etc/systemd/system/$control_name@.service"
install -T -o root -g root -m 0644 "$stage/$control_name.socket" "/etc/systemd/system/$control_name.socket"
systemctl daemon-reload
systemctl enable "$control_name.socket" >/dev/null
systemctl restart "$control_name.socket"
printf 'Enabled %s.socket for %s.\n' "$control_name" "$run_user"
