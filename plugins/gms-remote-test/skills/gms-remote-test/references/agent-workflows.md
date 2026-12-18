# Agent workflows — verified playbooks

Every flow here was exercised end to end (MCP adapter → CLI → HTTP → JSON
envelope) against a stub Controller mirroring the real response shapes, plus
the elevation matrix below. Keep this file updated only with verified flows;
annotate the context when adding new ones.

Two integration surfaces exist:

- **Typed MCP plugin** (`gms_rt_*` tools) — preferred inside Codex, Kimi,
  or kkagent; token-optimized envelopes, typed tools, safety gate. See the
  mapping table in `agent-integration.md`.
- **Standalone CLI** (`gms-rt-*` with `--json --non-interactive`) — for any
  other agent or shell.

## 1. Health-check bootstrap (no side effects)

```
gms_rt_context()                     # profile + controller + auth + devices
gms_rt_run(system-doctor, ["test"])  # binaries + auth + devices + suites
gms_rt_auth_status                   # session + elevation window
```

`doctor` scopes: `read` (cheapest), `device`, `test`, `firmware`, `gsi`.
Blockers come back as a list with a matching exit code (3 auth, 4 elevation,
5 no devices, 7 binaries).

## 2. Session bootstrap

Agents authenticate with an Agent Service Token only — never a password:

```
GMS_RT_PROFILE=<agent-host-user> gms_rt_agent_enroll(code="<one-shot code>")
gms_rt_auth_status               # authenticated via GMS_AUTH_TOKEN_FILE
```

The enrollment code is minted by an admin in the web UI (5-minute TTL);
the token lands in a 0600 file referenced by `GMS_AUTH_TOKEN_FILE`. After
that, every protected call authenticates without any password. If
`GMS_AUTH_TOKEN_FILE` is missing or expired, ask the user for a new
one-shot code — never fall back to `gms_rt_auth_login`.

Wrong/no session → every protected call returns `exit_code:3` with a hint
pointing at enrollment (`gms_rt_agent_enroll`). The human user, in their
own shell, may instead run `gms-rt-auth-login` (password via stdin); one
login persists in the cookie jar for the process lifetime (default
`${XDG_STATE_HOME:-$HOME/.local/state}/gms-remote-test/session.cookies`).
An agent never performs that call.

## 3. Run a test (full lifecycle)

```
gms_rt_test_start(device="RK3572", type="CTS", suite="android-cts-17_r1")
# → data.cluster_job_id; device prefixes and short suite names auto-resolve
gms_rt_jobs_events(job_id, after=-1, limit=500)   # incremental; use next_after
gms_rt_jobs_events(job_id, after=<next_after>)    # poll only new events
gms_rt_jobs_wait(job_id, max_wait=21600)          # or test_start(wait=true)
gms_rt_jobs_list(limit=5)                         # cheap busy check
gms_rt_reports_list()                             # finished runs
```

Verified behaviors:

- Starting on a busy device → `exit_code:5`, hint
  `conflict/busy: check gms_rt_jobs_list, retry when free`.
- Retry mode: `gms_rt_test_start(retry="<report_timestamp>", device=..., type=...)`
  maps to `--retry`; module/case are ignored in retry mode.
- `jobs-wait` on an unknown job surfaces the server error body
  (`data.error: "job X not found"`) — do not retry blindly.
- Event polling is incremental: pass the previous `next_after` to avoid
  re-reading history.

### Report lookup boundaries

`gms_rt_reports_list` lists saved and cluster reports visible to the account.
`has_more=false` means that collection is exhausted, not that a timestamp is
absent from the Controller/Worker's suite results. Do not infer that a run was
manual or untracked from this list alone, or search the build client's home
directory for paths that belong to the suite host.

Use `gms_rt_test_suites_list` to discover configured suite names and host-side
paths. Describe `gms-rt-test-suites-result` before attempting suite results;
its current route requires human elevation. An Agent must report this access
boundary and request that the human use the platform's test-results page to
locate/export the result, rather than attempt password elevation or raw SSH.
Once the result is available as an owned saved report or a local exported
ZIP/XML, `gms-rt-reports-analyze` can analyze that artifact. A remote suite path
is not a local file path on the build client.

Generic MCP calls use actual arrays, e.g.
`{"command":"reports-analyze","args":["2026.10.13_17.21.15.621_7814"]}`.
Do not retry variations of a shell string when the tool requests an array.

## 4. Human administrator authority

| Principal | Sensitive operations |
|---|---|
| Administrator cookie session | Administrator authority after login |
| Ordinary cookie session | Requires a temporary administrator grant |
| Ordinary cookie session after grant reset or expiry | Requires a new grant |
| Agent Service Token or machine capability | Only the permissions and scopes of that credential |

Human elevation (run by the user outside the agent, never inside):

```bash
printf '%s\n' "$ADMIN_PASSWORD" |
  gms-rt-auth-elevate "$ADMIN_USERNAME" --password-stdin --non-interactive --json
```

The elevation window is visible via `gms_rt_auth_status`
(`elevated`, `elevated_until`).

### 4.1 ATS firmware preparation (GSI partition / Bootloader)

ATS runs with a firmware plan execute one sealed preparation chain; each step
is dispatched only after the previous verified receipt, and the device
reservation stays fenced throughout:

1. Preflight (`/api/automation/runs/preflight`) validates the Worker, suite,
   device reservation and firmware source. An Agent can request a preflight
   and read its receipt, but cannot start a GSI or Bootloader run itself.
2. `update.img` flash, then AOA USB recovery must confirm ADB is online
   (`aoa_result.adb_recovered = true`, `adb_state = device`).
3. GSI partition flashing (`gsi_flashing` → `gsi_verifying`) writes the
   `system.img` / `vendor_boot-debug.img` hashes sealed at plan creation and
   verifies the expected system fingerprint and GKI flag (`gsi_receipt`,
   `gsi_verified`).
4. Bootloader state changes (`bootloader_preparing` → `bootloader_verifying`,
   `lock` / `unlock`; `keep` performs no transition) require AOA recovery and a
   verified boot identity before the next step (`bootloader_receipt`,
   `bootloader_verified`).
5. Only after the verified Wi-Fi check and the GMS test may artifacts and the
   device claim be cleaned up. A missing or mismatched receipt fails the step
   with `reconcile_required` instead of releasing the device.

Authorization boundary: GSI flashing and Bootloader lock/unlock are
human/administrator actions. The Agent must not create, elevate for, or force
these runs; it reports the required preflight evidence and lets an
administrator authorize them.

## 5. Device inspection

```
gms_rt_devices()                                  # inventory
gms_rt_device_console()                           # list retained serial ports
gms_rt_device_console(device="<serial>", worker_id="<worker>") # assess availability
gms_rt_device_console(port_key="<port>", tail=500)
gms_rt_device_info(devices=["<serial>"])          # per-device detail
gms_rt_run(devices-bootloader-status, ["<serial>"])
gms_rt_device_wait(devices="<prefix>", state="online", max_wait=300)
```

Device list entries use `status` + `protocol` (`adb`/`fastboot`);
`devices-wait` matches on those fields.

Serial availability is authoritative only after a human explicitly binds the
USB-UART adapter to a device. Android ADB serials and external FTDI/CH340 USB
serials do not share a reliable machine-readable identity. The assessment
returns `confidence=explicit_binding`, `open_verified`, or `output_verified`
(in increasing order); unbound online ports are candidates, never automatic
matches. For a non-local `worker_id`,
`unsupported_worker` means that Worker still needs its own serial capture
deployment; do not substitute a Controller-local port.

`devices-info` may transiently fail with exit_code 6 (curl cannot connect)
right after a Controller restart — retry once after a few seconds before
escalating to `system-health`.

### 5.1 Read-only device shell (`gms_rt_shell`, plugin >= 0.5.0)

For unattended device diagnosis, the plugin exposes a typed tool backed by
`gms-rt-devices-shell` with a strict read-only allowlist:

```
gms_rt_shell(device="RK3562GMS7", command="getprop ro.build.fingerprint")
gms_rt_shell(device="RK3562GMS7", command="logcat -d -b crash -v threadtime")
gms_rt_shell(device="RK3562GMS7", command="ls /data/anr/")
gms_rt_shell(device="RK3562GMS7", command="cat /data/anr/anr_2026-09-05-12-56-34-035")
gms_rt_shell(device="RK3562GMS7", command="dumpsys window")
gms_rt_shell(device="RK3562GMS7", command="settings get secure user_setup_complete")
```

- Allowlisted binaries: `getprop dumpsys logcat ls cat ps pidof settings stat uptime vmstat df wm`.
- Denied: any chaining (`|`, `;`, `&&`), redirection, globs, quoting,
  mutating binaries (`am pm cmd input svc reboot`), `logcat` without dump
  flags (`-d/-t/-T`), `settings` subcommands other than `get`,
  `wm` other than `size`/`density` (read), mutating `dumpsys` args
  (`unplug reset disable enable kill force-stop ...`).
- Typical agent diagnosis loop: `gms_rt_devices` -> `gms_rt_shell(getprop...)`
  -> `gms_rt_shell(logcat -d -b events -v threadtime)` -> `gms_rt_shell(ls /data/anr/)`
  -> `gms_rt_shell(cat /data/anr/<file>)`.
- Everything else (reboot, push, Wi-Fi, remount, log clear) still requires a
  human-run `gms-rt-devices-*` CLI command — do not attempt to bypass.
- CLI equivalent (`gms-rt-devices-diag`, plugin >= 0.22.28): agents driving
  the bare CLI (no MCP client attached) get the same read-only allowlist via
  `gms-rt-devices-diag <device> '<command>'`; every invocation appends a
  local audit line to
  `~/.local/state/gms-remote-test/<profile>.diag-audit.log`.

### 5.1.1 Evidence availability matrix

Where each class of diagnostic evidence can be obtained, per layer. Use the
first available path; do not conclude "evidence unavailable" before checking
both.

| evidence | MCP (agent tools) | CLI (agent-safe) | notes |
|---|---|---|---|
| props (ro.build.*/ro.boot.*/system) | `gms_rt_shell(getprop ...)` | `gms-rt-devices-diag <dev> 'getprop ...'` | bundle: `gms_rt_devices_snapshot` |
| kernel cmdline | `gms_rt_shell(cat /proc/cmdline)` | `gms-rt-devices-diag <dev> 'cat /proc/cmdline'` | also in snapshot `kernel_cmdline` |
| storage / battery | `gms_rt_shell(df ...)` / `gms_rt_shell(dumpsys battery)` | `gms-rt-devices-diag` | also in snapshot `storage`/`battery` |
| logcat (dump mode) | `gms_rt_logcat` or `gms_rt_shell(logcat -d ...)` | `gms-rt-devices-logcat <dev>` | clearing is human-only |
| boot/u-boot serial prints | `gms_rt_device_console(device=..., worker_id=...)` then `gms_rt_device_console(port_key=..., tail=...)` | `gms-rt-devices-console --device <serial> [--worker <id>]`, then `gms-rt-devices-console <port_key>` | empty result -> read `data.capture_status.hint` (bound? online? capture on?) |
| one-shot overview | `gms_rt_devices_snapshot` | `gms-rt-devices-snapshot <dev>` | envelope has `collected/total` + `errors[]` per probe |
| screenshot | `gms_rt_devices_screencap` | human-only (returns base64 payload) | |
| state-changing command | `gms_rt_shell_exec` + approval token | `gms-rt-devices-shell <device_id> --approval-token TOKEN <command>` | human mints token via `gms-rt-approval-create` |

### 5.3 Approved one-shot shell (`gms_rt_shell_exec`, plugin >= 0.9.0)

For repeated app debugging prefer a finite grant (ADR 0018):

1. Request `gms_rt_debug_session_request(worker_id=..., device=...,
   package=..., apk_file=...)` after the baseline build finishes. Default
   duration is 60 minutes; request only the typed operations the task needs.
   `apk_file` is a readable file on the **Agent host**, not a device path.
   For an already installed app such as Play Store, omit `apk_file` and use
   `installed=true` with `operations=["launch","tap","swipe","text","keyevent"]`.
   CLI: `gms-rt-debug-session-request <worker_id> <device> com.android.vending
   --installed --operations launch,tap,swipe,text,keyevent`. Controller reads
   and verifies the installed APK over audited SSH; this mode cannot grant
   installation. Do not pull APKs through a separate raw ADB connection or
   change ADB server settings to bypass the selected Worker.
2. Present the returned approval URL once. The human reviews the Agent,
   Worker, serial, package, verified signers, operations and duration.
   Installed-app sessions also show the observed APK hash; approval rechecks
   the installed signers before any UI operation is allowed.
3. Poll `gms_rt_debug_session_status(session_id=...)` until active and not
   busy. Approval starts the first APK installation when install is allowed.
4. Use `gms_rt_debug_action` for launch/stop/tap/swipe/text/keyevent, and
   `gms_rt_apk_deploy(..., debug_session_id=...)` for subsequent builds. New
   APK hashes are audited and real package/signers must still match.
5. Read DB coordinates and UI evidence using existing read-only tools.
   Revoke the exact session when debugging finishes. A busy operation after
   a Controller crash is not automatically replayed: revoke, check actual
   device state, and request a fresh grant after its device claim expires.

This grant neither accepts arbitrary commands nor changes the single-use
shell/firmware approval contract below. It expires without automatic renewal;
only the requesting Agent can use it. Handling another app/system dialog,
changing settings, clearing app data or flashing is outside its scope.

When a task genuinely needs a state-changing device command (`am`, `pm`,
`cmd`, `input`, `settings put`, ...), `gms_rt_run` denies `gms-rt-devices-shell`
forever (interactive/manual by catalog). The approval path:

1. Tell the user the exact command and device, and get their approval.
2. The user runs the exact approval command in their own interactive terminal.
   Human-only commands automatically use a separate human session for the
   selected Controller. A valid session is reused; otherwise the CLI prompts
   for login (username defaults to gms). Agent profiles provide Controller/TLS
   settings without supplying their service tokens to this operation. Multiple
   Controllers require an explicit choice or `--profile NAME` / `--server URL`.

```bash
gms-rt-approval-create --tool gms_rt_shell_exec \
    --device RK3562GMS7 \
    --command 'am broadcast -a android.intent.action.BOOT_COMPLETED'
```

   Human scripts can opt into cookie mode explicitly with
   `export GMS_RT_HUMAN_SESSION=1` before login and approval. Prefixing only the
   login command does not carry the mode into subsequent commands. JSON,
   non-interactive and Agent invocations never automatically switch identity
   or prompt for passwords. Agents must never perform the human login step.

3. Pass the returned token within its 5-minute TTL:

```
gms_rt_shell_exec(device="RK3562GMS7",
                  command="am broadcast -a android.intent.action.BOOT_COMPLETED",
                  approval_token="<one-shot token>")
```

- The SERVER validates tool+device+SHA256(command), 5-minute TTL and single
  use; the token cannot be reused or redirected to another command/device.
- A client-declared `authorized=true` was never a security boundary (any MCP
  client could pass true itself) and is no longer accepted.
- Without the token the tool denies with guidance (read-only
  `gms_rt_shell` needs no approval).
- The interactive shell itself stays human-only; `gms_rt_shell_exec` is
  strictly one-shot.

### 5.2 Device logcat capture (`gms_rt_logcat`, plugin >= 0.7.0)

Typed wrapper over `gms-rt-devices-logcat`, which runs
`adb shell logcat -v time` on the device (local adb on the test host, or SSH
fallback to it):

```
gms_rt_logcat(device="RK3562GMS7")                        # full dump, -v time
gms_rt_logcat(device="RK3562GMS7", args="-b crash")       # crash buffer dump
gms_rt_logcat(device="RK3562GMS7", args=["-t", "500"])    # last 500 lines
gms_rt_logcat(device="RK3562GMS7", args="-s ActivityManager")
```

- Agents always get one-shot dump mode: the tool (and the CLI under
  `--non-interactive`) appends `-d` when no dump flag (`-d/-t/-T/-g/-L/-p`)
  is present, so the call terminates instead of streaming.
- **Clearing the buffer is human-only.** `logcat -c`
  destroys diagnostic evidence (your platform's incident data). The MCP
  tool denies `clear=true`, raw `-c`, `--clear` and combined short forms
  (`-dc`) in args alike. The "clear, reproduce, capture" triage flow is a
  human step: the user runs `gms-rt-devices-logcat DEVICE -c` in their own
  CLI session, then the agent captures the fresh dump. If triage needs the
  old buffer, it is gone — that is exactly why the agent must not clear.
- Denied: `-f`/`--file` (write device files) and any argument containing
  shell metacharacters; exit code 2 usage errors follow.
- Human interactive use (`gms-rt-devices-logcat DEVICE` without flags)
  streams live `logcat -v time` until Ctrl+C.
- Prefer this over `gms_rt_shell(command="logcat ...")` when you want the
  `-v time` timestamped format; `gms_rt_shell` remains the general
  read-only allowlist (threadtime etc.).

- Generic `gms_rt_run` blocks direct mutating firmware, reboot, and test-start calls; ATS pipelines that include firmware/GSI flashing (`vendor_boot-debug.img` / `system.img`) or Bootloader unlock/lock (`keep` / `unlock` / `lock`) require administrator authorization, an explicit preflight receipt, physical `usb_port_path` binding, and active device reservation fencing.
- Always check ATS preflight and run trace summaries (`gsi_receipt`, `bootloader_receipt`, `post_flash`) rather than assuming a flash or bootloader transition completed without verified boot identity.

## 6. Token-cheap discovery

```
gms_rt_commands(group="jobs")      # one line per command, filtered
gms_rt_describe(command="devices-wait")   # risk/usage; close-match suggestions
gms_rt_run(system-docs)            # API endpoints, one line each
```

## 7. Error recovery cheat sheet

| exit_code | meaning | next action |
|---|---|---|
| 2 | usage | `gms_rt_describe` the command; check arg order |
| 3 | auth | agent: `gms_rt_agent_enroll` (service token); human: `gms-rt-auth-login` |
| 4 | permission/elevation | ask the human to elevate; do not self-elevate |
| 5 | conflict/busy | `gms_rt_jobs_list`, wait and retry |
| 6 | network/timeout | safe to retry with backoff (bounded) |
| 7 | operation failed | read `data`/`diagnostics`; do not blind-retry |

Failed envelopes carry a machine-readable `hint` field with exactly this
guidance — prefer it over doc lookups.

## 8. What the plugin gate always denies

Mutating (burn, reboot, usbip, vpn-connect/disconnect, config-update,
test-start via `gms_rt_run`, reports-delete, users-set-username,
system-update, adb-forward start/stop, terminal-push, test-clean/stop,
jobs-cancel) and interactive (terminal-open/push, devices-shell raw /
scrcpy, test-logs-stream). Route these through typed tools where they exist
(`gms_rt_test_start`, exact-id `gms_rt_jobs_cancel`, and the read-only
allowlist wrapper `gms_rt_shell`)
or a human-run CLI. The generic gate was verified as 35/35 denied with
elevation active.

## 9. Install / upgrade

```bash
python tools/scripts/agent/dev.py install --client codex \
  --server https://CONTROLLER:5001 --ca-cert /etc/gms/controller-ca.pem
python tools/scripts/agent/dev.py doctor --client codex --json
gms-agent profile list --client codex
```

Use `plugins/gms-remote-test/scripts/install_local.sh` only for the legacy
kkagent-local development flow. Restart the selected agent client or open a
new session after registration changes.
