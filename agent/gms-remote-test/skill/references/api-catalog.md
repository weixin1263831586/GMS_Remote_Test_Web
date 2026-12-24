# GMS Remote Test CLI catalog

Use the current helper's `gms-rt-system-help` output as the authoritative CLI
list. The web application exposes additional APIs that intentionally have no
CLI wrapper (such as `GET /api/automation/runs/{run_id}/system-events` for
bounded, redacted run-scoped Controller/Worker diagnostics).

## Naming layers

The two public naming styles are intentional:

- Shell commands use hyphens and normally name an action, for example
  `gms-rt-devices-list` and `gms-rt-devices-console`.
- MCP tool identifiers use underscores because they are API/function names,
  for example `gms_rt_devices` and `gms_rt_device_console`.

Do not expect a bare “gms-rt-devices” executable: device operations are a
command family, and tab completion lists their action suffixes. Use
`gms-rt-devices-list` for inventory. The stable MCP inventory tool remains
`gms_rt_devices`; its description names the CLI equivalent.

Run `python tools/scripts/agent/audit_contract.py` from the repository root to
detect drift among implementations, the CLI catalog, these docs, and MCP
schemas/handlers.

## Authentication

| Command | Purpose | Context |
|---|---|---|
| `gms-rt-auth-status` | Inspect authentication requirement and current session | agent + human |
| `gms-rt-auth-credential-mode` | Inspect whether the local CLI uses an Agent Token file or session cookie | agent + human |
| `gms-rt-agent-enroll CODE` | Exchange a one-shot code for a 0600 Agent Service Token file | **agent** |
| `gms-rt-auth-login [username]` | Create and save a server session (password via stdin) | **human only** |
| `gms-rt-auth-logout` | Revoke and remove the saved session | agent + human |
| `gms-rt-auth-elevate [username]` | Re-authenticate an administrator for sensitive operations (password via stdin) | **human only** |
| `gms-rt-auth-elevation-reset` | Clear temporary elevation | **human only** |

The backend authenticates normal API calls with the `gms_session` cookie or
an Agent Service Token (`GMS_AUTH_TOKEN_FILE`). The helper sends the saved
cookie / token through every HTTP path, including uploads, downloads, DELETE
requests, and log streams. AI agents must never hold or type platform or
admin passwords: `gms-rt-auth-login` and `gms-rt-auth-elevate` are run by the
human user in their own shell.

## Command groups

| Group | Commands |
|---|---|
| Agent credentials and approval | `gms-rt-agent-tokens`, `gms-rt-agent-enroll-code`, `gms-rt-agent-token-revoke`, `gms-rt-auth-scopes-check`, `gms-rt-approval-create` |
| Cluster inventory | `gms-rt-cluster-workers`, `gms-rt-cluster-devices`, `gms-rt-cluster-resolve`, `gms-rt-cluster-command-status`, `gms-rt-cluster-command-events` |
| Test | `gms-rt-test-start`, `gms-rt-test-clean`, `gms-rt-test-suites`, `gms-rt-test-modules`, `gms-rt-test-suites-result`, `gms-rt-test-logs-stream`, `gms-rt-test-logs-list` |
| Devices | `gms-rt-devices-list`, `gms-rt-devices-info`, `gms-rt-devices-console`, `gms-rt-devices-wait`, `gms-rt-devices-reboot`, `gms-rt-devices-wake`, `gms-rt-devices-factory-reset`, `gms-rt-devices-remount`, `gms-rt-devices-shell`, `gms-rt-devices-diag`, `gms-rt-devices-logcat`, `gms-rt-devices-push`, `gms-rt-devices-wifi`, `gms-rt-devices-scrcpy`, `gms-rt-devices-screencap`, `gms-rt-devices-ui-dump`, `gms-rt-devices-snapshot`, `gms-rt-devices-user-locked` |
| Bootloader | `gms-rt-devices-bootloader-lock`, `gms-rt-devices-bootloader-unlock`, `gms-rt-devices-bootloader-status` |
| Reports | `gms-rt-reports-list`, `gms-rt-reports-analyze`, `gms-rt-reports-download`, `gms-rt-reports-delete` |
| APK analysis | `gms-rt-apk-resolve`, `gms-rt-apk-analyze`, `gms-rt-apk-status`, `gms-rt-apk-manifest`, `gms-rt-apk-source`, `gms-rt-apk-search`, `gms-rt-apk-download`, `gms-rt-apk-analyze-attachment`, `gms-rt-apk-source-read` |
| Desktop and terminal | `gms-rt-desktop-validate`, `gms-rt-desktop-vnc-start`, `gms-rt-desktop-vnc-status`, `gms-rt-desktop-vnc-stop`, `gms-rt-terminal-open`, `gms-rt-terminal-push` |
| Firmware | `gms-rt-burn-firmware`, `gms-rt-burn-status`, `gms-rt-burn-gsi` |
| Connectivity | `gms-rt-ssh-ping`, `gms-rt-ssh-route`, `gms-rt-ssh-sshd`, `gms-rt-vpn-connect`, `gms-rt-vpn-disconnect`, `gms-rt-vpn-status`, `gms-rt-usbip-install`, `gms-rt-usbip-connect`, `gms-rt-usbip-disconnect`, `gms-rt-usbip-status`, `gms-rt-adb-forward-status`, `gms-rt-adb-forward-start`, `gms-rt-adb-forward-stop` |
| Users | `gms-rt-users-current`, `gms-rt-users-list` |
| Durable jobs | `gms-rt-jobs-list`, `gms-rt-jobs-status`, `gms-rt-jobs-events`, `gms-rt-jobs-follow`, `gms-rt-jobs-wait`, `gms-rt-jobs-cancel` |
| Config and files | `gms-rt-config-read`, `gms-rt-config-update` |
| System | `gms-rt-system-capabilities`, `gms-rt-system-command-describe`, `gms-rt-system-commands`, `gms-rt-system-docs`, `gms-rt-system-doctor`, `gms-rt-system-health`, `gms-rt-system-help`, `gms-rt-system-selfcheck`, `gms-rt-system-skills`, `gms-rt-system-update`, `gms-rt-system-version` |
| Redmine evidence | `gms-rt-redmine-credentials-status`, `gms-rt-redmine-triage`, `gms-rt-redmine-issue-fetch`, `gms-rt-redmine-issue-show`, `gms-rt-redmine-journals`, `gms-rt-redmine-attachments`, `gms-rt-redmine-attachment-download`, `gms-rt-redmine-artifact-failures`, `gms-rt-redmine-artifact-image`, `gms-rt-redmine-history-search`, `gms-rt-artifact-read`, `gms-rt-artifact-search`, `gms-rt-artifact-search-batch` |
| SDK sources | `gms-rt-sdk-sources`, `gms-rt-sdk-search`, `gms-rt-sdk-read` |
| AOA, report diagnosis and domain resource queries | `gms-rt-aoa-profiles`, `gms-rt-aoa-profile-show`, `gms-rt-aoa-certifications`, `gms-rt-aoa-probe`, `gms-rt-aoa-recover`, `gms-rt-reports-diagnose`, `gms-rt-reports-diagnosis-show`, `gms-rt-suites-files`, `gms-rt-suites-search`, `gms-rt-knowledge-spaces`, `gms-rt-knowledge-documents`, `gms-rt-knowledge-read`, `gms-rt-knowledge-versions`, `gms-rt-firmware-shares`, `gms-rt-gerrit-search`, `gms-rt-gerrit-review-queue` |
| Additional resource management and audit | `gms-rt-devices-packages`, `gms-rt-devices-review-release`, `gms-rt-suites-list`, `gms-rt-suites-archives`, `gms-rt-suites-download`, `gms-rt-suites-extract`, `gms-rt-suites-verify`, `gms-rt-firmware-info`, `gms-rt-firmware-download`, `gms-rt-sdk-revision`, `gms-rt-knowledge-ask`, `gms-rt-knowledge-import`, `gms-rt-knowledge-sources`, `gms-rt-knowledge-sync`, `gms-rt-audit-logs`, `gms-rt-audit-detail` |
| External knowledge (background only, ADR 0014) | `gms-rt-knowledge-search` |
| Autonomous convergence | `gms-rt-convergence-list`, `gms-rt-convergence-status`, `gms-rt-convergence-evidence`, `gms-rt-convergence-read-source`, `gms-rt-convergence-propose-patch`, `gms-rt-convergence-full-regression`, `gms-rt-convergence-export-patches` |

Resource mutation previews (`--dry-run` where advertised) are local only.
They do not send a request, acquire a device claim, or validate server permissions.
Worker command receipts can be polled with `gms-rt-cluster-command-status COMMAND_ID --wait`;
a wait timeout does not imply the operation was cancelled. Supply an independently
trusted SHA-256 for suite verification and firmware downloads.

Related commands intentionally have different contracts:

- `gms-rt-jobs-cancel` always targets one explicit durable job id. Use `gms-rt-jobs-list` and `gms-rt-jobs-status` to select and inspect an owned job.
- `gms-rt-system-doctor` performs strict, scope-specific readiness checks;
  `gms-rt-system-selfcheck` is a best-effort Agent bootstrap report whose
  sections degrade independently and return recovery hints.
- `gms-rt-devices-list` is the Controller device view;
  `gms-rt-cluster-devices` is the authoritative cross-Worker inventory, and
  `gms-rt-cluster-resolve` resolves an exact serial to its owning Worker.
- `gms-rt-jobs-events` returns raw incremental events,
  `gms-rt-jobs-follow` combines status/events/failure summary, and
  `gms-rt-jobs-wait` blocks until a terminal state.
- `gms-rt-apk-search` is the single lookup surface: `--mode name` searches
  filenames, `--mode content` searches decompiled file contents, and
  `--mode symbol` locates a Java symbol definition.
- `gms-rt-apk-status` without a task id lists all analysis tasks;
  `gms-rt-apk-manifest --permissions` returns only declared permissions.

## Redmine evidence workflow (read-only)

`gms-rt-redmine-references SNAPSHOT_ID [--query IDENTIFIERS]` (MCP:
`gms_rt_redmine_references`) recalls official Mainline CVE/security-patch
releases, test exemptions and GMS Critical Fix bulletins from the owner's
snapshot description, journals and retained attachment/OCR text. It requires
both `redmine.read` and `artifacts.read_own`. Each source reports `matched`,
`no_match`, `not_applicable` or `unavailable`; `coverage_complete=false` means
some input was not scanned, so absence is not negative evidence. Hits include
stable `ref:mainline:*` citations, official URLs, release metadata and content
SHA-256. A release containing a fix does not prove the target build installed it.

```bash
gms-rt-redmine-references SNAPSHOT_ID --query CVE-2026-58835 --json --non-interactive
```

The Controller performs this recall before Redmine single-issue and daily-brief
analysis; use the tool to supplement identifiers discovered later. Official
references supplement Redmine history and commit-pinned source evidence.

Pre-flight checklist (run both before the first fetch; ~10 seconds to
discover a scope or credential gap instead of failing at step 4):

```bash
gms-rt-auth-scopes-check --json --non-interactive   # required: redmine.read, artifacts.read_own, apk.analyze_own, sdk.read
gms-rt-redmine-credentials-status --json --non-interactive  # configured must be true
```

The evidence chain is read-only against Redmine and owner-scoped on the
Controller. Snapshots keep raw issue JSON (SHA-256 pinned), full journals
(no truncation), and attachment originals with per-artifact audit status.

```bash
# 1. Create/refresh a full snapshot (refresh always contacts Redmine)
gms-rt-redmine-issue-fetch 648526 --refresh --download all --wait --json --non-interactive
#    (--refresh is the default; --no-refresh may reuse a fresh ready snapshot;
#     --dry-run only validates preconditions — base_url + credentials — without
#     creating a snapshot)

# 2. Inspect completeness (complete=false means gaps — check errors[])
#    The first argument accepts a snapshot_id OR a plain issue_id (the
#    latest snapshot for that issue is resolved server-side; use --issue /
#    --snapshot to disambiguate explicitly)
gms-rt-redmine-issue-show SNAP --json --non-interactive
gms-rt-redmine-issue-show 648526 --json --non-interactive

# 3. Read journals in pages (limit<=100, follow next_cursor)
gms-rt-redmine-journals SNAP --limit 50 --json --non-interactive

# 4. List artifacts (kind/size/sha256/status per attachment)
gms-rt-redmine-attachments SNAP --json --non-interactive

# 5. Search across description/journals/artifact text. Text members inside
#    .zip attachments (logcat, test_result.xml, ...) are extracted at fetch
#    time and searchable too; zip hits are cited as
#    attachment:<file>.zip!/<member> with a line number.
gms-rt-artifact-search SNAP --query 'AssertionError' --json --non-interactive

# 5a. Structured failure table for test reports (server-side one pass —
#     prefer this over scraping test_result.xml / summary HTML manually):
gms-rt-redmine-artifact-failures ART --json --non-interactive
#    → module / test / result / failure_message / first_stack_line / source

# 5b. Multi-keyword one-pass search: one server-side scan matches every
#     keyword (per-query totals/truncation + coverage report); prefer it
#     over repeated single-query scans on large logs. Filter to one
#     attachment, widen snippets, or fold repeated stack traces:
gms-rt-artifact-search-batch SNAP 'AssertionError' 'Process died' --json --non-interactive
gms-rt-artifact-search SNAP 'LoadSdkException' --artifact logcat.zip --member main --collapse --json --non-interactive
#    Every response carries artifact_hits (per-artifact hit counts), so a
#    truncated result still shows WHICH attachment holds the hits.

# 5c. WORKED EXAMPLE — two-index continuation (search hit → read on):
#    search matches carry member-relative `char_index` AND global
#    `artifact_char_index` (zip: body_offset + member offset). Feed the
#    GLOBAL index into artifact_read to continue reading from the hit; the
#    read response header then names the member and its global range:
#      matches[].artifact_char_index = 4143310  (member logcat-main.log)
#      gms-rt-artifact-read ART --offset 4143310 --limit 40000
#      → offset=4143310 zip_member=logcat-main.log
#        member_char_index=523xx member_char_range=[4091xxx, 42xxxxx]
#    No manual arithmetic. Negative offset reads the log TAIL without
#    knowing its length (-1 = last char; whole file streamed once,
#    total_chars exact — also how you probe total length cheaply for
#    very large logs: read --offset -1 --limit 1 → total_chars).
gms-rt-artifact-read ART --offset -65536 --json --non-interactive

# 5d. Big attachment? Download the ORIGINAL once and grep locally instead
#     of paging windows (35MB xml, 800k-char logs):
gms-rt-redmine-attachment-download ART --json --non-interactive
#    → saved_path (default ~/.local/state/gms-remote-test/artifacts/, 0600)

# 6. Read long text by window (offset/limit chars)
gms-rt-artifact-read ART --offset 0 --limit 65536 --json --non-interactive

# 7. Optional: import an .apk artifact into JADX, then search its source
gms-rt-apk-analyze-attachment SNAP ART --json --non-interactive
gms-rt-apk-status TASK --json --non-interactive
gms-rt-apk-search TASK 'testMethod' --mode content --json --non-interactive
gms-rt-apk-source-read TASK com/example/Test.java --offset 0 --limit 400 --json --non-interactive

# 8. Bind SDK conclusions to an exact commit (admin-configured sources)
#    provider=local_git: revision 解析为 commit，result_id 绑定 commit+path
#    provider=ssh_git: 编译服务器上的只读远端 git 检索（SSH 执行层）。
#    单仓模式：repo_root 本身是 git 仓；repo_manifest 多仓模式：配置
#    repos 子仓清单，检索按仓 HEAD 聚合、路径带子仓前缀、read 绑定子仓
#    commit（multi_repo: true），语义与 local_git 的可复现性一致
#    provider=codesearch: OpenGrok /api/v1 动态索引（AOSP 等大项目树），
#    revision 仅作请求标签，read 直接按项目路径取文件内容
#    WORKED EXAMPLE — 超大 Android 树（AOSP/repo manifest）里对本地/远端
#    文件树跑 Glob **/*.java 会超时（实测两次）；一律先用本节 SDK
#    codesearch 检索（commit 绑定、可引用），必须看文件树时把 path 收窄
#    到具体子系统目录（如 frameworks/base/services）再 Glob。
gms-rt-sdk-sources --json --non-interactive
# Resolve one child repository revision without scanning the entire workspace.
gms-rt-sdk-revision SRC HEAD --repo-scope frameworks/base --json --non-interactive
#    Omitting --revision resolves the source's default_revision automatically:
gms-rt-sdk-search --source SRC --query SYMBOL --json --non-interactive
gms-rt-sdk-search --source SRC --revision REV --query SYMBOL --json --non-interactive
gms-rt-sdk-search --source SRC --revision REV --query SYMBOL \
  --repo-scope frameworks/base --path frameworks/base/core/java/Example.java --exact-path --json --non-interactive
gms-rt-sdk-read --result-id RID --json --non-interactive
#    For byte-exact Git evidence, continue at data.coverage.next_offset and
#    pass the first page's blob_sha256 on subsequent reads.
gms-rt-sdk-read RID --unit bytes --limit 65536 --json --non-interactive

# 9. Search ALL historical issues (local archive + Redmine site search) for
#    same/similar problems and reusable fixes before writing a new analysis
gms-rt-redmine-history-search 'camera bind failure' --limit 20 --json --non-interactive
gms-rt-redmine-history-search 'mediaserver crash' --exclude-issue-id 648526 --resolved-only --json --non-interactive

# 10. Optional: Android system-mechanism and public policy background (ADR 0014).
gms-rt-knowledge-search 'LMKD PRESSURE_AFTER_KILL' --limit 5 \
  --android-api-level 34 --json --non-interactive
```

Use a returned `POL-` citation to read a retained revision, or
`compare:SECTION|ID` to compare current CDD revisions. Validate the device's
version and applicability with issue evidence and use SDK/APK tools for
source-level diagnosis.

Citation format for analysis output:

```text
[redmine:648526/journal:912345]
[redmine:648526/attachment:776655#sha256=<prefix>]
[apk:TASK/sources/com/example/Test.java:L120]
[sdk:SRC@<commit>/path/to/File.java:L88]
[wiki:android-internals/<chapter> <source_path>@<source_revision prefix> verified:<last_verified>]
```

Agent scopes: `redmine.read`, `artifacts.read_own`, `apk.analyze_own`,
`sdk.read`, `knowledge.read` (public background knowledge). Missing
credentials, private issues, partial downloads, or
unknown SDK revisions surface as explicit errors — never as
`complete=true`.

## Examples

```bash
gms-rt-system-doctor device --json --non-interactive
gms-rt-devices-list --json
gms-rt-devices-console --json
gms-rt-devices-console --device DEVICE-1 --worker worker-a --json
gms-rt-devices-console usb-FTDI_FT232R_USB_UART_A6022883-if00-port0 --tail 500
gms-rt-devices-wait DEVICE-1 --state online --max-wait 300 --json --non-interactive
gms-rt-devices-info 'DEVICE-1 DEVICE-2'
gms-rt-jobs-list
gms-rt-test-start DEVICE-1 CTS CtsPermissionTestCases /path/to/android-cts/tools
gms-rt-test-start DEVICE-1 CTS android-cts-17_r1 --wait
gms-rt-test-start DEVICE-1 GTS-INTERACTIVE /path/to/android-gts/tools
gms-rt-test-start --retry REPORT_TIMESTAMP DEVICE-1 GTS-INTERACTIVE /path/to/android-gts/tools
gms-rt-test-suites-result android-cts-17_r1
gms-rt-jobs-wait JOB_ID --max-wait 21600 --json --non-interactive
gms-rt-reports-list
gms-rt-reports-analyze REPORT_TIMESTAMP
gms-rt-apk-resolve CtsCamera
gms-rt-apk-analyze CtsCamera --wait --max-wait 600 --json --non-interactive
gms-rt-apk-source-read TASK_ID com/example/Foo.java
gms-rt-apk-search TASK_ID Permission --limit 20
```

Install the command first with the Controller-hosted installer described in
`SKILL.md`. Run `gms-rt-system-update` to refresh both the Skill and standalone CLI
command links.

Unattended (agent) authentication uses the Agent Service Token, never a
password:

```bash
GMS_RT_PROFILE=<agent-host-user> gms-rt-agent-enroll "$CODE" --json --non-interactive
```

## Agent contract

All commands accept these global options after the command name:

| Option | Behavior |
|---|---|
| `--json` | Emit one JSON envelope on stdout |
| `--quiet` | Suppress supported progress messages |
| `--no-color` | Disable ANSI output |
| `--non-interactive` | Never prompt |
| `--yes` | Accept supported confirmations |
| `--timeout SECONDS` | Override the API timeout |
| `--server URL` | Use another Controller for one invocation |
| `--ca-cert PATH` | Verify the Controller with a trusted CA file |
| `--insecure` | Skip TLS verification in a throwaway test environment |

The JSON envelope always includes `ok`, `command`, and `exit_code`. It includes
`data` when the command produced a JSON response, otherwise `output`; stderr is
returned as `diagnostics`.

| Exit | Meaning |
|---:|---|
| 0 | Success |
| 2 | Invalid invocation |
| 3 | Authentication required or failed |
| 4 | Permission denied or administrator elevation required |
| 5 | Conflict, busy resource, lock, or rate limit |
| 6 | Network, server, TLS, or timeout failure |
| 7 | Operation failed |

Run `gms-rt-system-capabilities --json` for runtime discovery,
`gms-rt-system-commands --json` for the current command inventory, and
`gms-rt-system-command-describe COMMAND --json` for exact usage and risk metadata.
Capabilities reference the inventory commands instead of embedding a duplicate
copy of the full inventory.
Exact backend payload fields can still change; inspect the current route when
individual fields are used programmatically.

## Short names and blocking waits

Suite commands accept short suite names; device commands accept unique serial
prefixes. Both resolve through the live inventory (`/api/test/suites`,
`/api/devices/list`) and fall back to the raw value with a precise server
error when the reference is ambiguous or unknown.

```bash
gms-rt-test-suites-result android-cts-17_r1
gms-rt-test-start RK3572 CTS CtsPermissionTestCases /path/to/android-cts/tools --wait --max-wait 3600
gms-rt-burn-firmware firmware.zip RK3572 --wait-online
gms-rt-burn-firmware firmware.zip RK3572 --async   # accepted + operation_id; no --wait-online
gms-rt-burn-status <operation_id>
gms-rt-burn-gsi system.img RK3572 --wait-online=900
```

`/api/test/parse-args` also resolves `android-*` short names server-side, so
API callers get the same behavior without the CLI.

## Reviewed APK deployment and database reads

- `gms-rt-apk-deploy <worker_id> <device> <apk_file> [--no-replace] [--debug-session ID]`
  uploads to `POST /api/devices/deployments` and returns an approval URL.
  One human click approves SHA256 + Worker + device + replacement mode and
  executes transfer and install; no approval-token copying is needed.
  With `--debug-session ID`, a valid grant executes the same-package,
  same-signer installation without another click; scope mismatch fails closed.
- `gms-rt-apk-deployment-status <request_id>` reads
  `GET /api/devices/deployments/{request_id}`; completion/failure is authoritative.
- `gms-rt-devices-db-query <worker_id> <device> <package> <database> [table]
  --debug-session ID [--columns a,b] [--limit N] [--offset N]` uses
  `POST /api/devices/db/query`. Requires `devices.database.read` and an active,
  human-approved debug session explicitly granting `database_read` for the same
  Agent, Worker, device and signed package. The device lease must remain valid;
  accesses are audited without recording query results. This is a bounded SELECT under
  `run-as` and `sqlite3 -readonly`, with fallback to existing device-shell
  permissions for user 0. It never runs `adb root`/`su`, or accepts raw SQL.

## Finite app debugging

- `gms-rt-debug-session-request <worker_id> <device> <package> <apk_file|--installed>
  [--minutes N] [--operations install,launch,stop,tap,swipe,text,keyevent]`
  uploads a signed baseline to `POST /api/devices/debug-sessions`. The
  requesting Agent owns the grant; a human approves via its review URL.
  Duration defaults to 60 minutes, is bounded to 15–120, and starts at
  approval. Including install starts the baseline deployment after approval.
  `apk_file` must be readable on the Agent host; Android device paths cannot
  be uploaded. `--installed` (MCP: `installed=true`, omit `apk_file`) instead
  verifies the installed user-0 APK through Controller→Worker SSH, binds its
  package/signers/hash for human review, and excludes `install`. Approval
  rechecks the installed signer set. For feature diagnostics use the existing
  read-only `gms_rt_shell` command `pm list features`.
- `gms-rt-debug-session-status <session_id>` reads
  `GET /api/devices/debug-sessions/{session_id}`, including recent operations.
- `gms-rt-debug-session-revoke <session_id>` posts
  `/api/devices/debug-sessions/{session_id}/revoke`. No later operations are
  allowed; an already-dispatched command may finish. Call when the debugging
  task ends or the user requests revocation of that exact session.
- `gms-rt-debug-action <session_id> <action> [--activity CLASS] [--x N]
  [--y N] [--end-x N] [--end-y N] [--duration-ms N] [--text VALUE] [--key KEY]`
  posts typed JSON to `/api/devices/debug-sessions/{session_id}/actions`.
  launch/stop bind user 0 and the granted package. tap/swipe/text/keyevent
  require that app's foreground window; coordinates are 0–10000, swipe
  duration 1–2000 ms, text at most 200 ASCII characters. Allowed keys are
  BACK/ENTER/DEL/TAB/DPAD_UP/DOWN/LEFT/RIGHT/CENTER. No shell or SQL arguments.

