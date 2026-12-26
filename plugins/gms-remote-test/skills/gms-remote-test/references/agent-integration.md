# AI agent integration

The CLI is the portable integration surface for Codex, Claude Code, Kimi, and
other agents that can execute local processes. Agent-specific prompt systems
may load `SKILL.md`, but automation must rely on the CLI contract instead of
prompt text.

## Controller-native Streamable HTTP MCP (all 8 Agents, zero local install)

The Controller exposes a stateless Streamable HTTP MCP gateway (`POST /mcp`,
`/mcp/readonly`, `/mcp/x/{toolsets}`, `/mcp/x/{toolsets}/readonly`) with
default `core` toolset slicing (<= 12 tools, < 4K tokens), dynamic discovery
(`mcp_search_tools`), async `tasks/*`, and URL elicitation. Fetch ready-to-paste
configurations for `claude`, `codex`, `gemini`, `agy`, `kimi`, `kkagent`,
`grok`, `deepseek`, or `generic` via `GET /api/mcp/client-config` or locally via
`gms-agent mcp-config --client <name> --server https://CONTROLLER:5001`.

The Python SDK (`gms_agent.GmsAgentSdk`) also exposes `sdk.build` (`BuildApi`)
and `sdk.knowledge` (`KnowledgeApi`) alongside `devices`, `jobs`, `tests`,
`reports`, `apk`, `redmine`, `firmware`, and `sdk_source`.

## Typed stdio MCP plugin (local CLI runtime)

The repository ships a self-contained plugin in `plugins/gms-remote-test`
that wraps this CLI as typed MCP tools. It injects `--json
--non-interactive` into every subprocess, compacts envelopes (drops
`command`/`exit_code:0`, prunes empty fields, adds a next-action `hint` on
errors), caches the safety catalog, and denies non-agent-safe commands at the
tool boundary.

| MCP tool | CLI equivalent |
|---|---|
| `gms_rt_context()` | `gms-rt-system-selfcheck` (call first; `minimal` = `--minimal`) |
| `gms_rt_run(command, args)` | any agent-safe `gms-rt-*` command |
| `gms_rt_commands(group?, query?)` | `gms-rt-system-commands` (compact MCP discovery; same `--group`/`--query` matching) |
| `gms_rt_describe(command)` | `gms-rt-system-command-describe` for CLI risk and usage; a visible MCP name returns its typed schema |
| `gms_rt_devices()` | `gms-rt-devices-list` |
| `gms_rt_device_console(port_key?, tail?, date?, device?, worker_id?)` | `gms-rt-devices-console` |
| `gms_rt_device_info(devices)` | `gms-rt-devices-info` |
| `gms_rt_device_wait(devices, state?, interval?, max_wait?)` | `gms-rt-devices-wait` |
| `gms_rt_auth_status()` | `gms-rt-auth-status` |
| `gms_rt_agent_enroll(code)` | `gms-rt-agent-enroll` (service token — the agent auth path; `gms_rt_auth_login`/`gms_rt_auth_elevate` are human-session tools only) |
| `gms_rt_test_start(device, type, module?, case?, suite?, retry?, wait?, max_wait?)` | `gms-rt-test-start` (incl. `--retry`) |
| `gms_rt_jobs_list(limit?)` | `gms-rt-jobs-list` |
| `gms_rt_jobs_status(job_id)` | `gms-rt-jobs-status` |
| `gms_rt_jobs_wait(job_id, max_wait?)` | `gms-rt-jobs-wait` |
| `gms_rt_jobs_events(job_id, after?, limit?)` | `gms-rt-jobs-events` |
| `gms_rt_jobs_cancel(job_id)` | `gms-rt-jobs-cancel` |
| `gms_rt_reports_list()` | `gms-rt-reports-list` |
| `gms_rt_apk_resolve(query, suite_types?, prefer?)` | `gms-rt-apk-resolve` |
| `gms_rt_apk_analyze(query, suite_types?, prefer?, wait?, max_wait?)` | `gms-rt-apk-analyze` (module artifact → jadx) |
| `gms_rt_apk_status(task_id)` | `gms-rt-apk-status` (no task id → task list) |
| `gms_rt_apk_manifest(task_id, permissions?)` | `gms-rt-apk-manifest [--permissions]` |
| `gms_rt_apk_search(task_id, query, mode?, limit?, path?, line?)` | `gms-rt-apk-search [--mode name\|content\|symbol]` |
| `gms_rt_apk_source(task_id, path?, view?)` | `gms-rt-apk-source` (view=true → `gms-rt-apk-source-read`) |

For a repository checkout, use `python tools/scripts/agent/dev.py install
--client codex --server https://CONTROLLER:5001`; then run `python
tools/scripts/agent/dev.py doctor --client codex --json`. The shipped
`gms-agent install --client auto` path supports all three clients. Restart
the client or open a new session after changing its MCP registration.

Set `GMS_MCP_TOOLSETS=light` for a catalog with context, command discovery,
description and the read-only runner. For a session that needs typed tools,
select `core,test,evidence,device_evidence,admin` as needed in the registration
environment. A call to a tool outside the selected sets is rejected.

## Recommended bootstrap (raw CLI)

```bash
gms-rt-system-capabilities --json
gms-rt-system-commands --json
gms-rt-auth-status --json --non-interactive
gms-rt-system-selfcheck --json --non-interactive
```

Bare `gms-rt-*` commands need no MCP server; on a CLI-only host they are the
whole integration surface.

Local discovery and completion stay on the installed package and never call a
Controller:

```bash
gms-rt-system-commands --group devices --query wait --json
gms-rt-system-command-describe devices-list --json   # bare, gms-rt-, underscored
eval "$(gms-rt-system-help --bash-completion)"       # Bash; re-run after update
eval "$(gms-rt-system-help --zsh-completion)"        # Zsh; after compinit
```

`--group` matches a command name or category substring, every `--query` term
must appear in the registered metadata, and `gms-rt-system-command-describe`
accepts the same spellings as `gms_rt_describe`. Both completions are generated
from the command registry and the runtime's global option table; neither is a
second command list. Zsh registers one `gms-rt-*` pattern, so new commands need
no per-command entries; Bash registers the emitted names.

`gms-rt-system-selfcheck` reports identity,
credential mode, TLS trust, profile, server health, device/serial inventory,
local suites and recovery hints. Its opt-in `--minimal` variant is the cheaper
readiness check for evidence-only work: it queries only `/auth/status` and
`/system/health`, omits `devices`, `serial_console` and `local_suites` from
`data`, and neither hints about nor fails on the skipped inventory. Use the
full report before device, suite, or burn work. Both variants keep the same
exit codes — `3` authentication, `6` network/health, `7` other operation
failure in full mode — and never print a token or cookie value.

Authenticate outside the agent when practical. **Agents use an Agent
Service Token, never a password**: mint a one-shot enrollment code in the
web UI and run:

```bash
GMS_RT_PROFILE=<agent-host-user> gms-rt-agent-enroll "$CODE" --json --non-interactive
gms-rt-system-doctor test --json --non-interactive
gms-rt-devices-list --json --non-interactive
```

The human user, in their own shell, may authenticate a session with a
password when interactivity is genuinely needed:

```bash
printf '%s\n' "$PASSWORD" |
  gms-rt-auth-login "$USERNAME" --password-stdin --non-interactive --json
```

For an explicitly authorized sensitive operation, the human runs the
elevation in their own session:

```bash
printf '%s\n' "$ADMIN_PASSWORD" |
  gms-rt-auth-elevate "$ADMIN_USERNAME" \
    --password-stdin --non-interactive --json
```

Never put passwords directly in prompts, command arguments, or AI-agent
context.

## Execution rules

1. Inspect the runtime contract with `gms-rt-system-capabilities --json`, then
   discover commands through `gms-rt-system-commands --json`; do not scrape help.
2. Use `--json --non-interactive` for every unattended command.
3. Treat `ok` and the process exit code as authoritative.
4. Retry only exit code `6`, and only with a bounded retry count.
5. Do not automatically retry exit codes `4` or `5`; inspect elevation, locks,
   ownership, and running work first.
6. Require explicit user authorization before commands marked `mutating`.
7. Do not launch commands marked `interactive` in an unattended workflow.
8. Use a trusted CA through `GMS_CURL_CA_CERT`; reserve
   `GMS_CURL_INSECURE=1` for throwaway test environments.
9. After `gms-rt-test-start`, read `data.data.cluster_job_id` from the JSON
   envelope and use `gms-rt-jobs-wait`; do not scrape progress text.

## Build server workflow

Install from the Controller while logged in to the build server:

Production path (CA distributed out-of-band; strict from the first byte):

```bash
# <CONTROLLER_HOST> 换成 Controller 的真实 IP/主机名（不要照抄占位符）。
export GMS_INSTALL_CA_CERT=/etc/gms/controller-ca.pem
curl --cacert "$GMS_INSTALL_CA_CERT" -fsSL \
  "https://<CONTROLLER_HOST>:5001/api/agent/install.sh" | \
  bash -s -- --paircode-prompt --client auto
export PATH="$HOME/.local/bin:$PATH"
gms-rt-system-health --json --non-interactive
gms-rt-auth-status --json --non-interactive
```

Trusted-lab TOFU fallback:

```bash
curl -k -fsSL "https://<CONTROLLER_HOST>:5001/api/agent/install.sh" | \
  bash -s -- --paircode-prompt --client auto
```

`--paircode-prompt` reads the Web-UI one-shot enrollment code from `/dev/tty`
and exchanges it for a 0600 Agent Service Token in the same run. Automation
may use `--paircode-file` with a protected file. `-k` is acceptable only for fetching the installer script
itself — trust-on-first-use on a trusted LAN: the installer immediately
re-establishes strict TLS via `GET /api/agent/ca.crt`, and the package is
integrity-pinned by SHA-256 + Ed25519 manifest signature. Never use `-k`
for anything beyond this first fetch; against an active first-contact MITM,
use the strict CA path instead.

When no supported client is installed, `--client auto --paircode-prompt` fails
before changing the runtime so the pairing code is not silently ignored.
Specify the intended owner with `--client codex`, `--client kimi`, or
`--client kkagent`; omit the paircode only for a CLI-only installation.
After a multi-client install, direct CLI calls must select one of the printed
profiles with `GMS_RT_PROFILE=<PROFILE>`. This explicit selection is required
even when every profile currently points to the same Controller.

For a human terminal, select once and reuse the exact identity until that
terminal closes:

```bash
eval "$(gms-agent profile env)"
gms-rt-devices-list
gms-agent update
```

The numbered picker shows profile/client/Controller metadata. It emits only
a quoted `export GMS_RT_PROFILE=...` on stdout, never a token, and does not
rewrite shell startup files or client registrations. Pass a name to switch:
`eval "$(gms-agent profile env NAME)"`. For a single call, use
`gms-rt-devices-list --profile NAME`. Interactive ambiguous CLI calls may also
ask for an explicit numbered choice for that invocation; JSON, MCP and
`--non-interactive` calls never prompt or silently choose an identity.

Bare `gms-rt` / `gms-agent`, help, versions and command catalogs are local
discovery and do not require credentials. Bare entries show a short quickstart;
`gms-rt --help` (or `gms-rt-system-help`) lists all commands, and
`gms-agent --help` lists lifecycle commands. Append `--help` to a command for
its parameters. Full CLI help prints document URLs only when a Controller URL
is supplied; discovery never guesses a profile to populate those links.
`gms-rt-system-update` delegates to
`gms-agent update` without requiring a business API token; the package
lifecycle still resolves the Controller and verifies TLS/package integrity.
Profile selection cannot renew a revoked or expired token. If selfcheck
reports `auth.ok=false`, follow its re-enrollment hint for that exact profile;
an HTTP error containing valid JSON is still a failed check.

`--client auto` additionally installs the self-contained Skill+MCP plugin
for every detected agent (Codex/Kimi/kkagent), reconciles each client's MCP
registration (update-in-place; corrupt client configs fail with a backup
rather than being overwritten), and writes per-agent TOML profiles under
`~/.config/gms-agent/profiles/`. Explicit client registrations point to the
single active launcher at
`~/.local/share/gms-remote-test/current/scripts/mcp_launcher.py`; repository
checkouts, `dist/`, caches, historical `versions/`, and kkagent's copied plugin
payload are not runtime selectors. The profiles are loaded automatically by
the launcher, which is also bundled behind relative paths in portable plugin
manifests — nothing to `source`.
Agents authenticate with an Agent Service
Token instead of a password: mint a one-shot enrollment code in the web UI
(and run `gms-rt-agent-enroll CODE` once, or `python3 gms-agent enroll CODE`
after a registry install); the token file (0600) is referenced
by `GMS_AUTH_TOKEN_FILE` and no platform password ever reaches the agent.

Enterprise deployment path (Agent Package Registry): the Controller also
serves the runtime itself — `curl ... /api/agent/install -o gms-agent &&
python3 gms-agent install --server https://CONTROLLER:5001`, then
`gms-agent update` / `gms-agent rollback <version>` / `gms-agent status`
for upgrades with instant rollback (`versions/<ver>/` + `current` symlink).
After a successful update and client re-activation, the lifecycle keeps the
current runtime, its immediate predecessor, and any older version still used
by a live MCP process. Older inactive versions are pruned automatically.
Failed activation compensates first and never runs cleanup. On Linux,
`gms-agent doctor --json` includes `mcp_processes` and `warnings` for stale
connections, even when a previous updater already removed their files.
Reconnect the client's GMS MCP or restart/resume the client to load the new
runtime; updating a package does not replace an already running process.

Admins can drive the whole enrollment lifecycle from a terminal:
`gms-rt-agent-enroll-code` mints a one-shot pairing code (admin + elevation),
`gms-rt-agent-tokens` lists issued tokens (metadata only — raw tokens are
never stored server-side), and `gms-rt-agent-token-revoke <ID>` instantly
cuts an agent off.

The installer binds the standalone commands to that Controller. Use
`--server https://OTHER-CONTROLLER:5001` for a one-off override. A local
firmware artifact can be transferred directly to the test host with SSH/rsync;
if direct transfer is unavailable, `gms-rt-burn-firmware` falls back to the
authenticated HTTP upload path. After authenticating, run
`gms-rt-system-doctor test --json --non-interactive` before starting work.
For unattended direct transfer, provision an SSH key and trusted host key in
advance; non-interactive mode does not prompt for passwords or accept a new
host key. GSI has no HTTP fallback.

Typical Agent-safe observation flow:

```bash
gms-rt-devices-list --json --non-interactive
gms-rt-devices-wait DEVICE --state online --max-wait 300 --json --non-interactive
gms-rt-test-start DEVICE CTS MODULE /path/to/tools --json --non-interactive
gms-rt-jobs-wait JOB_ID --max-wait 21600 --json --non-interactive
gms-rt-jobs-events JOB_ID -1 500 --json --non-interactive
```

Firmware burning is destructive and mutating. Agents never hold admin
passwords: the burn path is gated by a server-side one-shot approval token
bound to tool + device + burn command (5-minute TTL, single use), minted by
the user under their own session:

```bash
# 1. User (human session) mints the approval — the agent only learns the token.
#    On a host with agent profiles enter the human session first:
#    gms-rt-approval-create prompts in a human terminal (see agent-workflows 5.3)
gms-rt-approval-create --tool gms_rt_burn_firmware --device RK3572GMS1 \
  --firmware-sha256 <sha256> --json --non-interactive
# 2. Agent executes the burn with that approval token; without it the
#    server rejects any agent burn with 403.
#    --async: the Controller registers the burn in its task registry and
#    answers at once, so no tool call has to survive the whole flash:
gms-rt-burn-firmware /path/to/update.img RK3572GMS1 true \
  --approval-token "$APPROVAL_TOKEN" --async --json --non-interactive
gms-rt-burn-status <operation_id> --json --non-interactive
#    Without --async the same command blocks until the flash finishes.
# GSI requires direct SSH transfer to the test host (no HTTP fallback):
gms-rt-system-doctor gsi --json --non-interactive
gms-rt-burn-gsi /path/to/system.img DEVICE true --json --non-interactive
```

Over MCP, prefer the asynchronous model (single tool calls stay short for
clients that cap them at 60s, e.g. Kimi):
`gms_rt_burn_firmware(wait=false)` submits `gms-rt-burn-firmware --async`, so
the Controller accepts the burn and returns an `operation_id` immediately; the
flash itself runs under the Controller's task registry, not in a detached
local process. Poll `gms_rt_burn_status(operation_id=...)` every 20-30s; it
reports the durable record (`requested` → `flashing` → `succeeded`/`partial`/
`failed`, with the per-device rows and the failure reason). `wait=true` keeps
the synchronous wait in one tool call.

The asynchronous form needs the image to outlive the request: either a
Controller/test-host `firmware_path` (direct SSH transfer) or a completed
chunk upload submitted with `finalize_upload`. A streaming
`firmware_file` upload is synchronous-only, because its stream closes when the
accepting response returns.

## JSON envelope

```json
{
  "ok": true,
  "command": "gms-rt-system-health",
  "exit_code": 0,
  "data": {
    "success": true
  }
}
```

When a command does not produce JSON, `output` contains its text. Error details
written by the CLI are returned as `diagnostics`.

## Installation locations

The installer defaults to the Codex skill directory for backward
compatibility. Set `GMS_SKILLS_DIR` to an agent-managed skills directory when
the target agent supports the same Skill package. The standalone `gms-rt-*`
commands are always the compatibility layer and do not require Skill loading.

## Automatic package updates on Linux

`gms-agent auto-update enable --profile <exact-profile>` installs and enables
a systemd user timer that checks the selected Controller hourly (up to five
minutes of random delay). It invokes `gms-agent update`, retaining TLS and
SHA256/signature verification, profile selection, cross-process lifecycle
locking and rollback. Every configured Codex/Kimi/kkagent is reactivated.
The acceptance path runs `gms-agent doctor --client auto --json` followed by
`gms-rt-system-selfcheck --json` using the selected profile.

Inspect with `gms-agent auto-update status`; stop future checks with
`gms-agent auto-update disable`. The user manager must be running. A host
administrator can enable user lingering for checks while the user is logged
out. Active clients are preserved; reconnect MCP or restart the client to
load the updated runtime and schemas. This updates the GMS plugin, not the
Kimi/Codex application itself.
