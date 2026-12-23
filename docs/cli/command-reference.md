# gms-rt 命令参考

> 此文件由 `tools/scripts/docs/generate_cli_docs.py` 生成，请勿手工编辑。
> 真源：`agent/gms-remote-test/runtime/cli/command-registry.json`
> 与命令帮助、机器可读清单和执行模式元数据同源。

| 命令 | 用途 | 用法 |
|---|---|---|
| `gms-rt-adb-forward-start` | Forward selected device serials from one Worker to another through adbproxy-rs | gms-rt-adb-forward-start <source_worker_id> <target_worker_id> <serial> [serial...] |
| `gms-rt-adb-forward-status` | List ADB proxy Workers and active source-to-target assignments | gms-rt-adb-forward-status |
| `gms-rt-adb-forward-stop` | Stop one ADB proxy source-to-target Worker assignment | gms-rt-adb-forward-stop <source_worker_id> <target_worker_id> |
| `gms-rt-agent-enroll` | Exchange a one-shot enrollment code for an Agent Service Token stored as a 0600 file | gms-rt-agent-enroll <ENROLLMENT_CODE> [--out FILE] [--profile NAME] |
| `gms-rt-agent-enroll-code` | Mint a one-shot enrollment code for a build server agent (admin + elevation) | gms-rt-agent-enroll-code --name <NAME> [--scopes s1,s2] [--workers w1,w2\|*] [--devices d1,d2\|*] [--expires-days N] [--ttl-minutes N] |
| `gms-rt-agent-token-revoke` | Revoke an Agent Service Token by id (admin + elevation) | gms-rt-agent-token-revoke <TOKEN_ID> |
| `gms-rt-agent-tokens` | List Agent Service Tokens (admin; metadata only, raw tokens are never stored) | gms-rt-agent-tokens |
| `gms-rt-aoa-certifications` | List AOA certifications owned by the human principal | gms-rt-aoa-certifications |
| `gms-rt-aoa-probe` | Probe the selected device AOA capability with explicit authorization | gms-rt-aoa-probe <worker_id> <device_id> --yes |
| `gms-rt-aoa-profile-show` | Read one owned AOA profile | gms-rt-aoa-profile-show <profile_id> |
| `gms-rt-aoa-profiles` | List AOA profiles visible to the human principal | gms-rt-aoa-profiles |
| `gms-rt-aoa-recover` | Run an owned AOA profile and verify ADB recovery | gms-rt-aoa-recover <worker_id> <device_id> <profile_id> --yes |
| `gms-rt-apk-analyze` | Resolve a module artifact, copy it from the suite, and start jadx decompilation | gms-rt-apk-analyze <module_query> [--types cts,cts-v,vts,gts,sts] [--prefer apk\|jar] [--suite-path PATH] [--wait] [--max-wait SECONDS] |
| `gms-rt-apk-analyze-attachment` | Import a Redmine .apk artifact into the JADX analysis pipeline (owner-scoped) | gms-rt-apk-analyze-attachment <snapshot_id> <artifact_id> |
| `gms-rt-apk-deploy` | Upload one APK and return a human approval URL for transfer and installation | gms-rt-apk-deploy <worker_id> <device> <apk_file> [--no-replace] [--debug-session ID] |
| `gms-rt-apk-deployment-status` | Read one APK deployment approval and installation status | gms-rt-apk-deployment-status <request_id> |
| `gms-rt-apk-download` | Download the decompiled source ZIP of an analysis task | gms-rt-apk-download <task_id> [output.zip] |
| `gms-rt-apk-manifest` | Show the parsed AndroidManifest.xml, or its declared permissions with --permissions | gms-rt-apk-manifest <task_id> [--permissions] |
| `gms-rt-apk-resolve` | Resolve a test module keyword to its APK/JAR artifact in the latest suites | gms-rt-apk-resolve <module_query> [--types cts,cts-v,vts,gts,sts] [--prefer apk\|jar] [--suite-path PATH] |
| `gms-rt-apk-search` | Search decompiled sources by filename (name), file content (content), or Java symbol definition (symbol) | gms-rt-apk-search <task_id> <query> [--mode name\|content\|symbol] [--limit N] [--path FILTER] [--line N] |
| `gms-rt-apk-source` | Browse the decompiled source tree (read file windows with gms-rt-apk-source-read) | gms-rt-apk-source <task_id> [path] |
| `gms-rt-apk-source-read` | Read a window of one decompiled source file by task-relative path | gms-rt-apk-source-read <task_id> <path> [--offset N] [--limit N] [--unit lines\|bytes] [--expected-sha256 SHA256] |
| `gms-rt-apk-status` | Get one APK analysis task status, or list all tasks when no task id is given | gms-rt-apk-status [task_id] |
| `gms-rt-approval-create` | Create a one-shot approval token (human terminal: auto-login/session reuse; scripts: GMS_RT_HUMAN_SESSION=1) | gms-rt-approval-create --tool <gms_rt_burn_firmware\|gms_rt_shell_exec> --device <serial>[,<serial>...] [--command <command>\|--firmware-sha256 <sha256> [--wipe-data true\|false] [--burn-mode auto\|uf]] |
| `gms-rt-artifact-read` | Read a text/log artifact derived text by char window (--offset N, negative = count from tail; --limit) | gms-rt-artifact-read <artifact_id> [--offset N\|-N] [--limit N] |
| `gms-rt-artifact-search` | Search description, journals, and artifact text for a fixed query with evidence refs; filter by --artifact/--member, widen snippets with --context, fold repeats with --collapse | gms-rt-artifact-search <snapshot_id> <query> [--limit N] [--offset N] [--artifact ID\|NAME] [--member NAME] [--context N] [--collapse] |
| `gms-rt-artifact-search-batch` | Multi-keyword one-pass search across description/journals/artifact text; per-query totals and truncation with coverage report; same --artifact/--member/--context/--collapse filters | gms-rt-artifact-search-batch <snapshot_id> <query...> [--per-query-limit N] [--per-query-offset N] [--artifact ID\|NAME] [--member NAME] [--context N] [--collapse] |
| `gms-rt-audit-detail` | Read one security audit event and related logs | gms-rt-audit-detail <event_id> |
| `gms-rt-audit-logs` | Read security audit events with pagination and an optional query | gms-rt-audit-logs [limit] [offset] [query] |
| `gms-rt-auth-credential-mode` | Show whether this CLI invocation uses an Agent Token file or a session cookie | gms-rt-auth-credential-mode |
| `gms-rt-auth-elevate` | Activate administrator elevation for the current human session | gms-rt-auth-elevate [admin_username] [--password-stdin] |
| `gms-rt-auth-elevation-reset` | Clear temporary elevation from the current human session | gms-rt-auth-elevation-reset |
| `gms-rt-auth-login` | Create and save a human API session (password prompt or --password-stdin) | gms-rt-auth-login [username] [--password-stdin] |
| `gms-rt-auth-logout` | Revoke the current human API session and remove its local cookie jar | gms-rt-auth-logout |
| `gms-rt-auth-scopes-check` | Pre-flight check that the current credential carries required agent scopes (default: Redmine evidence chain) | gms-rt-auth-scopes-check [--requires s1,s2] |
| `gms-rt-auth-status` | Show whether authentication is required and describe the current principal/session | gms-rt-auth-status |
| `gms-rt-burn-firmware` | Transfer and burn a firmware image, synchronously or as an accepted background burn | gms-rt-burn-firmware <firmware_path> <devices> [wipe_data] [--approval-token TOKEN \| env GMS_RT_BURN_APPROVAL_TOKEN] [--burn-mode auto\|uf] [--wait-online[=SECONDS] \| --async] |
| `gms-rt-burn-gsi` | Transfer and burn a GSI image, with optional online wait | gms-rt-burn-gsi <gsi_path> <devices> [wipe_data] [--wait-online[=SECONDS]] |
| `gms-rt-burn-status` | Read one accepted asynchronous firmware burn from the Controller task record | gms-rt-burn-status <operation_id> |
| `gms-rt-cluster-command-events` | Read incremental Worker command events | gms-rt-cluster-command-events <command_id> [after_sequence] [limit] |
| `gms-rt-cluster-command-status` | Read an accepted Worker command and its authoritative status | gms-rt-cluster-command-status <command_id> [--wait [--interval SECONDS] [--max-wait SECONDS]] |
| `gms-rt-cluster-devices` | List the authoritative cross-Worker device inventory, optionally filtered by Worker or serial | gms-rt-cluster-devices [--worker WORKER_ID] [--query REGEX] |
| `gms-rt-cluster-resolve` | Resolve an exact device serial to its owning Worker without guessing ambiguous matches | gms-rt-cluster-resolve --device <serial> [--worker <worker_id>] |
| `gms-rt-cluster-workers` | List registered Cluster Workers and their current availability | gms-rt-cluster-workers |
| `gms-rt-config-read` | Read the Controller configuration visible to the current principal | gms-rt-config-read |
| `gms-rt-config-update` | Update one Controller configuration key | gms-rt-config-update <key> <value> |
| `gms-rt-convergence-evidence` | Fetch structured failure clusters and rollback feedback for a convergence session | gms-rt-convergence-evidence <session_id> [--cluster-id ID] |
| `gms-rt-convergence-export-patches` | Export the verified patch series of a convergence session | gms-rt-convergence-export-patches <session_id> |
| `gms-rt-convergence-full-regression` | Trigger final full-suite regression for a convergence session | gms-rt-convergence-full-regression <session_id> |
| `gms-rt-convergence-list` | List autonomous test-fix-verify convergence sessions | gms-rt-convergence-list [--status STATUS] [--limit N] |
| `gms-rt-convergence-propose-patch` | Submit a validated patch proposal for a convergence session | gms-rt-convergence-propose-patch <session_id> --summary TEXT (--diff FILE \| --gerrit-json JSON) [--phase targeted\|full] [--rationale TEXT] [--clusters C1,C2] |
| `gms-rt-convergence-read-source` | Read a bounded slice of an SDK source file for a convergence session | gms-rt-convergence-read-source <session_id> <path> [--start-line N] [--end-line N] |
| `gms-rt-convergence-status` | Read detailed status and iteration history of a convergence session | gms-rt-convergence-status <session_id> [--no-sync] |
| `gms-rt-debug-action` | Run a typed app or UI operation within an approved debugging grant | gms-rt-debug-action <session_id> <action> [--activity CLASS] [--x N] [--y N] [--end-x N] [--end-y N] [--duration-ms N] [--text VALUE] [--key KEY] |
| `gms-rt-debug-session-request` | Request a finite app-scoped debugging grant for one Agent and device | gms-rt-debug-session-request <worker_id> <device> <package> <apk_file\|--installed> [--minutes N] [--operations install,launch,stop,tap,swipe,text,keyevent] |
| `gms-rt-debug-session-revoke` | Revoke this Agent debugging grant | gms-rt-debug-session-revoke <session_id> |
| `gms-rt-debug-session-status` | Read one debugging grant and its recent operations | gms-rt-debug-session-status <session_id> |
| `gms-rt-desktop-validate` | Validate SSH access to a desktop host | gms-rt-desktop-validate <user@ip> |
| `gms-rt-desktop-vnc-start` | Start the configured VNC service on a desktop host | gms-rt-desktop-vnc-start [host] (密码优先用 env GMS_REMOTE_DEVICE_PASSWORD / GMS_REMOTE_VNC_PASSWORD；位置参数密码进入 argv，仅限本机可信场景) |
| `gms-rt-desktop-vnc-status` | Read the configured desktop VNC service status | gms-rt-desktop-vnc-status |
| `gms-rt-desktop-vnc-stop` | Stop the configured desktop VNC service | gms-rt-desktop-vnc-stop |
| `gms-rt-devices-bootloader-lock` | Lock the bootloader on one or more devices | gms-rt-devices-bootloader-lock <devices> |
| `gms-rt-devices-bootloader-status` | Read bootloader lock status for one or more devices | gms-rt-devices-bootloader-status <devices> |
| `gms-rt-devices-bootloader-unlock` | Unlock the bootloader on one or more devices | gms-rt-devices-bootloader-unlock <devices> |
| `gms-rt-devices-console` | List Controller serial ports, assess a device binding, or read retained logs | gms-rt-devices-console [port_key] [--tail N] [--date YYYYMMDD] [--device SERIAL [--worker WORKER_ID]] |
| `gms-rt-devices-db-query` | Read bounded app database rows with sqlite3 -readonly | gms-rt-devices-db-query <worker_id> <device> <package> <database> [table] --debug-session ID [--columns a,b] [--limit N] [--offset N] |
| `gms-rt-devices-diag` | Run one read-only diagnostic device command (shared typed-readonly allowlist, locally audited) | gms-rt-devices-diag <device_id> <command> |
| `gms-rt-devices-factory-reset` | Factory reset selected devices (irreversible; elevated human authorization required) | gms-rt-devices-factory-reset <device_id> [device_id...] [--worker WORKER_ID] [--yes] |
| `gms-rt-devices-info` | Read detailed properties for one or more devices | gms-rt-devices-info <devices> |
| `gms-rt-devices-list` | List devices visible through the Controller device inventory | gms-rt-devices-list |
| `gms-rt-devices-logcat` | Capture device logcat via adb shell logcat -v time (-c clears the buffer first; dump mode in non-interactive sessions) | gms-rt-devices-logcat <device_id> [-c] [logcat args] |
| `gms-rt-devices-packages` | List installed packages, paths or exact package version and permissions on a Controller device | gms-rt-devices-packages <device_id> [all\|paths\|detail <package>] |
| `gms-rt-devices-push` | Push one local file to a device through ADB | gms-rt-devices-push <device_id> <local_file> <remote_path> |
| `gms-rt-devices-reboot` | Reboot selected devices in the requested mode and report per-device results | gms-rt-devices-reboot <device_id> [device_id...] [--mode system\|bootloader\|recovery\|fastbootd] [--worker WORKER_ID] |
| `gms-rt-devices-remount` | Remount one or more devices read-write and optionally reboot when required | gms-rt-devices-remount <devices> |
| `gms-rt-devices-review-release` | Review release of an isolated claim after verifying remote exit | gms-rt-devices-review-release <device_id> <claim_id> <generation> [<review_reason> <expected_group_json>] --yes [--dry-run] |
| `gms-rt-devices-scrcpy` | Start human interactive screen mirroring for one or more devices | gms-rt-devices-scrcpy DEVICE1 [DEVICE2 ...] |
| `gms-rt-devices-screencap` | Capture one device screenshot as a base64 PNG payload | gms-rt-devices-screencap <device_id> |
| `gms-rt-devices-shell` | Open a human ADB shell or run one approved device command | gms-rt-devices-shell <device_id> [--approval-token TOKEN \| env GMS_RT_APPROVAL_TOKEN] [command] |
| `gms-rt-devices-snapshot` | Collect a fixed read-only device diagnostic snapshot (build, activity, lock and owners) | gms-rt-devices-snapshot <device_id> |
| `gms-rt-devices-ui-dump` | Read one device UI hierarchy as structured elements | gms-rt-devices-ui-dump <device_id> |
| `gms-rt-devices-user-locked` | List devices currently locked by a platform user | gms-rt-devices-user-locked |
| `gms-rt-devices-wait` | Wait for selected devices to become visible in the requested state | gms-rt-devices-wait <devices> [--state online\|fastboot\|any] [--interval SECONDS] [--max-wait SECONDS] |
| `gms-rt-devices-wake` | Wake selected device screens and verify screen and keyguard state | gms-rt-devices-wake <device_id> [device_id...] [--worker WORKER_ID] |
| `gms-rt-devices-wifi` | Connect one or more devices to a Wi-Fi network | gms-rt-devices-wifi <devices> <ssid> (密码优先用 env GMS_REMOTE_WIFI_PASSWORD；位置参数密码进入 argv，仅限本机可信场景) |
| `gms-rt-firmware-download` | Download shared firmware and publish only a verified digest match | gms-rt-firmware-download <share_id> <output_file> <sha256> --yes |
| `gms-rt-firmware-info` | Read shared firmware file metadata and availability | gms-rt-firmware-info <share_id> |
| `gms-rt-firmware-shares` | List shared firmware resources as an elevated administrator | gms-rt-firmware-shares |
| `gms-rt-gerrit-review-queue` | Read the configured Gerrit review queue | gms-rt-gerrit-review-queue [owner] |
| `gms-rt-gerrit-search` | Search Gerrit changes using the current configured identity | gms-rt-gerrit-search <query> |
| `gms-rt-jobs-cancel` | Request cancellation of a durable test job | gms-rt-jobs-cancel <job_id> |
| `gms-rt-jobs-events` | Read incremental durable test job events | gms-rt-jobs-events <job_id> [after_sequence] [limit] |
| `gms-rt-jobs-follow` | Return job status, incremental events and a terminal failure summary in one call | gms-rt-jobs-follow <job_id> [--after SEQUENCE] [--limit N] |
| `gms-rt-jobs-list` | List durable test jobs visible to the current session | gms-rt-jobs-list [limit:1..500] |
| `gms-rt-jobs-status` | Get authoritative durable test job state | gms-rt-jobs-status <job_id> |
| `gms-rt-jobs-wait` | Wait for a durable test job to reach a terminal state | gms-rt-jobs-wait <job_id> [--interval SECONDS] [--max-wait SECONDS] |
| `gms-rt-knowledge-ask` | Ask a question within the authorized knowledge space | gms-rt-knowledge-ask <question> [space_id] --yes [--dry-run] |
| `gms-rt-knowledge-documents` | List accessible knowledge documents | gms-rt-knowledge-documents [space_id] [limit] |
| `gms-rt-knowledge-import` | Import a local document into an explicit authorized space | gms-rt-knowledge-import <file> <space_id> [parent_id] --yes |
| `gms-rt-knowledge-read` | Read an accessible knowledge document or cited revision | gms-rt-knowledge-read <doc_id> [revision] [--byte-offset N] [--byte-limit N] |
| `gms-rt-knowledge-search` | Search Android Wiki and public policy documents, or read retained POL- citations (read-only, ADR 0014) | gms-rt-knowledge-search QUERY [--limit N] [--android-api-level N] |
| `gms-rt-knowledge-sources` | List configured web knowledge sources | gms-rt-knowledge-sources |
| `gms-rt-knowledge-spaces` | List personal and shared knowledge spaces visible to the human principal | gms-rt-knowledge-spaces |
| `gms-rt-knowledge-sync` | Synchronize an authorized configured web knowledge source | gms-rt-knowledge-sync <source_id> --yes [--dry-run] |
| `gms-rt-knowledge-versions` | List accessible document revisions | gms-rt-knowledge-versions <doc_id> [limit] |
| `gms-rt-redmine-artifact-failures` | Parse test_result.xml / summary HTML / zip archive into a structured failure-case table (module/test/result/message/first stack line/source) | gms-rt-redmine-artifact-failures <artifact_id> [--offset N] [--limit N] |
| `gms-rt-redmine-artifact-image` | Return an image artifact as JSON with base64 payload and metadata (for MCP image tooling) | gms-rt-redmine-artifact-image <artifact_id> |
| `gms-rt-redmine-attachment-download` | Stream one evidence artifact original to a client path (reports saved path/bytes/sha256) | gms-rt-redmine-attachment-download <artifact_id> [output_path] |
| `gms-rt-redmine-attachments` | List evidence artifacts with kind, size, sha256, and per-attachment status | gms-rt-redmine-attachments <snapshot_id> |
| `gms-rt-redmine-credentials-status` | Pre-flight check that the owner account has Redmine credentials configured (no secret material returned) | gms-rt-redmine-credentials-status |
| `gms-rt-redmine-history-search` | Search all historical Redmine issues (local archive + site search) for similar problems and reusable fixes (read-only) | gms-rt-redmine-history-search <query> [--limit N] [--exclude-issue-id N] [--resolved-only] |
| `gms-rt-redmine-issue-fetch` | Create/refresh a full Redmine evidence snapshot (raw JSON, journals, attachments) | gms-rt-redmine-issue-fetch <issue_id_or_url> [--download none\|analyzable\|all] [--refresh\|--no-refresh] [--wait] [--max-wait SECONDS] [--dry-run] |
| `gms-rt-redmine-issue-show` | Show snapshot completeness plus issue fields and description head; accepts snapshot_id or issue_id (resolves the latest snapshot) | gms-rt-redmine-issue-show <snapshot_id \| issue_id> [--issue\|--snapshot] |
| `gms-rt-redmine-journals` | Read full (untruncated) issue journals with cursor pagination | gms-rt-redmine-journals <snapshot_id> [--limit N] [--cursor C] |
| `gms-rt-redmine-references` | Recall official Mainline CVE fixes, test exemptions and Critical Fix bulletins from an owner-scoped evidence snapshot (read-only) | gms-rt-redmine-references <snapshot_id> [--query IDENTIFIERS] |
| `gms-rt-redmine-triage` | List today's pending Redmine issues (waiting_my_reply + no_reply_3_days, deduped; read-only) | gms-rt-redmine-triage [--stale-days N] [--list-limit N] [--refresh] |
| `gms-rt-reports-analyze` | Analyze a local report file or a uniquely resolved saved report | gms-rt-reports-analyze <local_report.zip\|test_result.xml\|report_timestamp\|keyword> |
| `gms-rt-reports-delete` | Delete one saved report by timestamp | gms-rt-reports-delete <report_timestamp> |
| `gms-rt-reports-diagnose` | Submit a report failure to the shared diagnosis pipeline | gms-rt-reports-diagnose <failure.json> |
| `gms-rt-reports-diagnosis-show` | Read a saved diagnosis receipt and its evidence | gms-rt-reports-diagnosis-show <diagnosis_id> |
| `gms-rt-reports-download` | Download a saved report tree into a local output directory | gms-rt-reports-download <report_timestamp> [output_dir] |
| `gms-rt-reports-list` | List test reports visible to the current principal | gms-rt-reports-list |
| `gms-rt-sdk-read` | Read a commit-pinned SDK source window by signed result id (returns commit and blob sha256) | gms-rt-sdk-read SDK_RESULT_ID [--offset N] [--limit N] [--unit lines\|bytes] [--expected-sha256 SHA256] |
| `gms-rt-sdk-revision` | Resolve a configured source revision or the commit of one Android SDK child repository | gms-rt-sdk-revision <source> [revision] [--repo-scope PATH] |
| `gms-rt-sdk-search` | Search an SDK source at a pinned revision; matches carry commit-bound result ids | gms-rt-sdk-search --source ID [--revision REV] --query TEXT [--path FILTER] [--repo-scope SUBREPO] [--exact-path] [--budget-seconds N] [--limit N] |
| `gms-rt-sdk-sources` | List admin-configured SDK source providers and default revisions | gms-rt-sdk-sources |
| `gms-rt-ssh-ping` | Test network reachability between a test host and client address | gms-rt-ssh-ping <test_host_ip> <client_ip> |
| `gms-rt-ssh-route` | Read the configured SSH route information | gms-rt-ssh-route |
| `gms-rt-ssh-sshd` | Inspect SSHD status locally or on a user@host target and show setup guidance | gms-rt-ssh-sshd [user@ip] |
| `gms-rt-suites-archives` | List archives on an explicit Worker | gms-rt-suites-archives <worker_id> |
| `gms-rt-suites-download` | Submit a Worker suite download with a trusted SHA-256 digest | gms-rt-suites-download <worker_id> <url> <sha256> <filename> --yes [--dry-run] |
| `gms-rt-suites-extract` | Submit a Worker archive extraction | gms-rt-suites-extract <worker_id> <archive_path> <target_dir_name> --yes [--dry-run] |
| `gms-rt-suites-files` | Browse files within a Worker test suite | gms-rt-suites-files <worker_id> <suite_path> [path] |
| `gms-rt-suites-list` | List suites in the authoritative cluster inventory | gms-rt-suites-list [worker_id] |
| `gms-rt-suites-search` | Search filenames within a Worker test suite | gms-rt-suites-search <worker_id> <suite_path> <query> [limit] |
| `gms-rt-suites-verify` | Compare a Controller suite archive with a trusted SHA-256 | gms-rt-suites-verify <filename> <sha256> |
| `gms-rt-system-capabilities` | Print the CLI contract, global options, and exit codes | gms-rt-system-capabilities |
| `gms-rt-system-command-describe` | Describe one CLI command by any accepted spelling (bare, gms-rt-, underscored) | gms-rt-system-command-describe <command> |
| `gms-rt-system-commands` | List registered CLI commands with safety metadata, optionally filtered by --group/--query | gms-rt-system-commands [--group CATEGORY] [--query KEYWORDS] |
| `gms-rt-system-docs` | Read the Controller API documentation catalog | gms-rt-system-docs |
| `gms-rt-system-doctor` | Check controller, session, tools, devices, and suites for an operation scope | gms-rt-system-doctor [read\|device\|firmware\|gsi\|test] |
| `gms-rt-system-health` | Check Controller service liveness and version | gms-rt-system-health |
| `gms-rt-system-help` | Show the human-readable CLI command list, or emit local Bash/Zsh completion | gms-rt-system-help [--bash-completion [bash] \| --zsh-completion [zsh]] |
| `gms-rt-system-selfcheck` | One-shot read-only agent environment report (auth, health, devices, suites, hints) | gms-rt-system-selfcheck [--minimal] |
| `gms-rt-system-skills` | Download a Controller-hosted Skill archive to the current directory | gms-rt-system-skills [skill_name] |
| `gms-rt-system-update` | Reinstall the latest Skill and CLI command links | gms-rt-system-update |
| `gms-rt-system-version` | Print the local CLI version | gms-rt-system-version |
| `gms-rt-terminal-open` | Open a human interactive SSH terminal on the test host | gms-rt-terminal-open [host] [user] [port] |
| `gms-rt-terminal-push` | Upload a local file into a test-host directory | gms-rt-terminal-push <file_path> [target_path] |
| `gms-rt-test-clean` | Clean the test execution environment | gms-rt-test-clean |
| `gms-rt-test-logs-list` | List saved test logs visible to the current principal | gms-rt-test-logs-list |
| `gms-rt-test-logs-stream` | Stream live test logs until interrupted | gms-rt-test-logs-stream |
| `gms-rt-test-modules` | List available tradefed modules for a suite (testcases/ directory) | gms-rt-test-modules <tools_path\|suite_name> [--filter PATTERN] |
| `gms-rt-test-start` | Start an explicitly authorized manual single Cluster test (not an ATS build/flash/Wi-Fi workflow); optionally wait for its durable job | gms-rt-test-start <device> [type] [module] [case] <suite> [--worker ID] [--wait[=SECONDS]] [--max-wait SECONDS] \| --retry <timestamp> [device] [type] <suite> [options] |
| `gms-rt-test-suites` | List available test suite installations and tools paths | gms-rt-test-suites [base_path] |
| `gms-rt-test-suites-result` | List tradefed results for a suite path or short suite name | gms-rt-test-suites-result <tools_path\|suite_name> [--force-refresh] |
| `gms-rt-usbip-connect` | Start a USB/IP connection to a specified device host | gms-rt-usbip-connect <user@ip> [password] |
| `gms-rt-usbip-disconnect` | Stop a USB/IP connection to a specified device host | gms-rt-usbip-disconnect <user@ip> |
| `gms-rt-usbip-install` | Install USB/IP prerequisites on a specified device host | gms-rt-usbip-install <user@ip> |
| `gms-rt-usbip-status` | Read USB/IP status for a specified device host | gms-rt-usbip-status <user@ip> |
| `gms-rt-users-current` | Read the current platform user identity | gms-rt-users-current |
| `gms-rt-users-list` | List platform users | gms-rt-users-list |
| `gms-rt-vpn-connect` | Connect the configured VPN | gms-rt-vpn-connect |
| `gms-rt-vpn-disconnect` | Disconnect the configured VPN | gms-rt-vpn-disconnect |
| `gms-rt-vpn-status` | Read configured VPN connection status | gms-rt-vpn-status |
