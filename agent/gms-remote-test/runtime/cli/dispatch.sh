# Fixed dispatch command domain; sourced by gms-remote-test.sh.
# ==============================================================================
# Help Function
# ==============================================================================

_gms_rt_command_names() {
    declare -F | awk '$3 ~ /^gms-rt-/ {print $3}' | LC_ALL=C sort -u
}

_gms_rt_command_usage() {
    jq -er --arg name "$1" '.[] | select(.name == $name) | .usage' "$_gms_runtime_dir/cli/command-registry.json"
}

# Suggest the closest known commands for a mistyped name (git-style
# "did you mean"). Reads the command catalog on stdin (name<TAB>usage<TAB>summary)
# and prints a comma-separated suggestion list; empty output means no close
# match. Pure local name-distance heuristic, no network access. The program
# is passed via -c so the piped catalog keeps owning stdin (a heredoc would
# replace it and yield zero names).
_gms_rt_closest_commands() {
    local requested="$1"
    [ -n "$requested" ] || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    python3 -c '
import difflib
import sys

requested = sys.argv[1]
names = [line.split("\t")[0] for line in sys.stdin.read().splitlines() if line]
matches = difflib.get_close_matches(requested, names, n=3, cutoff=0.5)
if matches:
    print(", ".join(matches))
' "$requested" 2>/dev/null || return 0
}

_gms_rt_command_summary() {
    jq -er --arg name "$1" '.[] | select(.name == $name) | .summary' "$_gms_runtime_dir/cli/command-registry.json"
}

_gms_rt_command_catalog() {
    jq -r '.[] | [.name,.usage,.summary] | @tsv' "$_gms_runtime_dir/cli/command-registry.json"
}

gms-rt-system-commands() {
    check_jq || return "$GMS_RT_EXIT_OPERATION"
    local registry="$_gms_runtime_dir/cli/command-registry.json" registered implemented group="" query=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --group|--query)
                local option="$1"
                shift
                [ "$#" -gt 0 ] || { error "$option requires a value"; return "$GMS_RT_EXIT_USAGE"; }
                if [ "$option" = "--group" ]; then group="$1"; else query="$1"; fi
                ;;
            *) error "Unexpected argument: $1"; return "$GMS_RT_EXIT_USAGE";;
        esac
        shift
    done
    registered=$(jq -er '[.[].name] | sort | join("\n")' "$registry") || return "$GMS_RT_EXIT_OPERATION"
    implemented=$(_gms_rt_command_names) || return "$GMS_RT_EXIT_OPERATION"
    if [ "$registered" != "$implemented" ]; then
        error "Command registry differs from the installed CLI; update the package"
        return "$GMS_RT_EXIT_OPERATION"
    fi
    if [ -n "$group$query" ]; then
        jq -e --arg version "$GMS_RT_VERSION" '{schema_version:3,cli_version:$version,commands:.}' "$registry" |
            python3 "$_gms_runtime_dir/gms_agent/cli_inventory.py" "$group" "$query"
    else
        jq -e --arg version "$GMS_RT_VERSION" '{schema_version:3,cli_version:$version,commands:.}' "$registry"
    fi
}

gms-rt-system-command-describe() {
    local requested="${1:-}"
    [ -n "$requested" ] || {
        error "Usage: gms-rt-system-command-describe <command>"
        return "$GMS_RT_EXIT_USAGE"
    }
    check_jq || return "$GMS_RT_EXIT_OPERATION"
    local commands description
    commands=$(gms-rt-system-commands) || return "$GMS_RT_EXIT_OPERATION"
    description=$(echo "$commands" | jq -c --arg name "$requested" '.commands[] | select(.name == $name)')
    [ -n "$description" ] || {
        error "Unknown command: $requested"
        return "$GMS_RT_EXIT_USAGE"
    }
    echo "$description" | jq '.'
}

gms-rt-system-version() {
    if [ "$GMS_RT_OUTPUT" = "json" ]; then
        jq -cn --arg version "$GMS_RT_VERSION" '{name: "gms-remote-test", version: $version}'
    else
        printf 'gms-remote-test %s\n' "$GMS_RT_VERSION"
    fi
}

gms-rt-system-capabilities() {
    check_jq || return 1
    local command_count
    command_count=$(gms-rt-system-commands | jq '.commands | length') || return 1
    jq -cn \
        --arg version "$GMS_RT_VERSION" \
        --arg server "$SERVER_URL" \
        --argjson command_count "$command_count" \
        '{
            schema_version: 3,
            name: "gms-remote-test",
            version: $version,
            server: $server,
            transport: "authenticated HTTPS API",
            output_modes: ["human", "json"],
            global_options: [
                "--json",
                "--quiet",
                "--no-color",
                "--non-interactive",
                "--yes",
                "--timeout SECONDS",
                "--server URL",
                "--profile NAME",
                "--ca-cert PATH",
                "--insecure"
            ],
            authentication: {
                cookie_session: true,
                password_stdin: true,
                elevation_command: "gms-rt-auth-elevate"
            },
            exit_codes: {
                success: 0,
                usage: 2,
                authentication_required: 3,
                permission_or_elevation_required: 4,
                conflict_or_busy: 5,
                network_or_timeout: 6,
                operation_failed: 7
            },
            command_count: $command_count,
            command_inventory: {
                list_command: "gms-rt-system-commands",
                describe_command: "gms-rt-system-command-describe"
            }
        }'
}

_gms_rt_quick_help() {
    cat << EOF
GMS Remote Test ${GMS_RT_VERSION}

接入与维护：
  gms-agent update                  更新 Agent 包
  gms-agent profile list            查看接入身份
  eval "\$(gms-agent profile env)"    选择身份，当前终端复用
  gms-agent doctor --json           检查安装与接入状态

常用操作：
  gms-rt-devices-list               查看设备
  gms-rt-reports-list               查看测试报告
  gms-rt-system-selfcheck --json    检查认证与服务连接

完整命令：gms-rt --help
命令参数：gms-rt-devices-list --help
临时指定身份：命令后加 --profile NAME
EOF
}

gms-rt-system-help() {
    printf '%s\n\n' "GMS Remote Test ${GMS_RT_VERSION}"
    check_jq || return "$GMS_RT_EXIT_OPERATION"
    jq -r 'group_by(.category)[] | "\n" + (.[0].category | ascii_upcase) + ":", (.[] | "  " + .name + " - " + .summary)' "$_gms_runtime_dir/cli/command-registry.json" || return "$GMS_RT_EXIT_OPERATION"
    printf '\n%s\n' 'Use gms-rt-<command> --help for arguments; gms-agent update to refresh the installed package.'
    if [ -n "$SERVER_URL" ]; then
        printf 'Server: %s\nDocs:   %s/docs\nHelp:   %s/api/system/help\n' \
            "$SERVER_URL" "${SERVER_URL%/}" "${SERVER_URL%/}"
    else
        printf '%s\n' 'Controller：尚未选择；使用 --server URL 查看对应的文档地址。'
    fi
    cat << EOF

Global options:
  --json                 Emit exactly one JSON envelope on stdout
  --quiet                Suppress helper progress messages where supported
  --no-color             Disable ANSI colors
  --non-interactive      Never prompt for input
  --yes                  Accept supported confirmations
  --timeout SECONDS      Override the API timeout for this invocation
  --dry-run              Local request preview on commands that advertise it
  --server URL           Use another Controller for this invocation
  --profile NAME         Explicitly select one Agent identity for this invocation
  --ca-cert PATH         Verify HTTPS with a trusted CA certificate
  --insecure             Skip TLS verification (throwaway environments only)

Exit codes: 0 success, 2 usage, 3 authentication, 4 permission/elevation,
            5 conflict/busy, 6 network/timeout, 7 operation failure
EOF
}

_gms_rt_dispatch_usage_error() {
    local command="$1"
    local message="$2"
    if [ "$GMS_RT_OUTPUT" = "json" ] && command -v jq >/dev/null 2>&1; then
        jq -cn --arg command "$command" --arg message "$message" \
            --argjson exit_code "$GMS_RT_EXIT_USAGE" \
            '{ok: false, command: $command, exit_code: $exit_code, error: $message}'
    else
        error "$message"
    fi
    return "$GMS_RT_EXIT_USAGE"
}

_gms_rt_dispatch() {
    local command="${1:-gms-rt-system-help}"
    local handler="$command"
    [ "$#" -ne 0 ] || handler="_gms_rt_quick_help"
    [ "$#" -eq 0 ] || shift
    local args=()
    local argument

    # Detect JSON mode before validating other global options so usage errors
    # still honor the one-document stdout contract regardless of option order.
    for argument in "$@"; do
        if [ "$argument" = "--json" ]; then
            GMS_RT_OUTPUT=json
            GMS_RT_QUIET=1
            NO_COLOR=1
            break
        fi
    done

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --json)
                GMS_RT_OUTPUT=json
                GMS_RT_QUIET=1
                NO_COLOR=1
                ;;
            --quiet) GMS_RT_QUIET=1 ;;
            --no-color) NO_COLOR=1 ;;
            --non-interactive) GMS_RT_NON_INTERACTIVE=1 ;;
            --yes) GMS_RT_ASSUME_YES=1 ;;
            --timeout)
                shift
                if [ "$#" -eq 0 ] || ! [[ "$1" =~ ^[1-9][0-9]*$ ]]; then
                    _gms_rt_dispatch_usage_error "$command" "--timeout requires a positive integer"
                    return $?
                fi
                CURL_TIMEOUT="$1"
                ;;
            --timeout=*)
                CURL_TIMEOUT="${1#*=}"
                if ! [[ "$CURL_TIMEOUT" =~ ^[1-9][0-9]*$ ]]; then
                    _gms_rt_dispatch_usage_error "$command" "--timeout requires a positive integer"
                    return $?
                fi
                ;;
            --server)
                shift
                if [ "$#" -eq 0 ] || ! _validate_server_url "$1"; then
                    _gms_rt_dispatch_usage_error "$command" "--server requires an http(s) Controller URL without credentials, query, or fragment"
                    return $?
                fi
                SERVER_URL="$1"
                GMS_REMOTE_TEST_SERVER="$1"
                ;;
            --server=*)
                SERVER_URL="${1#*=}"
                if ! _validate_server_url "$SERVER_URL"; then
                    _gms_rt_dispatch_usage_error "$command" "--server requires an http(s) Controller URL without credentials, query, or fragment"
                    return $?
                fi
                GMS_REMOTE_TEST_SERVER="$SERVER_URL"
                ;;
            --ca-cert)
                shift
                if [ "$#" -eq 0 ] || [ ! -r "$1" ]; then
                    _gms_rt_dispatch_usage_error "$command" "--ca-cert requires a readable certificate file"
                    return $?
                fi
                GMS_CURL_CA_CERT="$1"
                GMS_CURL_INSECURE=0
                ;;
            --ca-cert=*)
                GMS_CURL_CA_CERT="${1#*=}"
                if [ ! -r "$GMS_CURL_CA_CERT" ]; then
                    _gms_rt_dispatch_usage_error "$command" "--ca-cert requires a readable certificate file"
                    return $?
                fi
                GMS_CURL_INSECURE=0
                ;;
            --insecure)
                GMS_CURL_CA_CERT=""
                GMS_CURL_INSECURE=1
                ;;
            *) args+=("$1") ;;
        esac
        shift
    done

    # Only commands whose registry declares the typed local preview may
    # consume this global-looking flag. Other handlers retain their parser.
    local preview_supported
    preview_supported=$(jq -r --arg name "$command" '.[] | select(.name == $name) | .local_request_preview // false' "$_gms_runtime_dir/cli/command-registry.json")
    local GMS_RT_RESOURCE_DRY_RUN=0
    if [ "$preview_supported" = true ]; then
        local -a filtered=()
        for argument in "${args[@]}"; do
            if [ "$argument" = --dry-run ]; then GMS_RT_RESOURCE_DRY_RUN=1
            else filtered+=("$argument")
            fi
        done
        args=("${filtered[@]}")
    fi

    export GMS_REMOTE_TEST_SERVER GMS_CURL_CA_CERT GMS_CURL_INSECURE
    _refresh_transport_config

    if [[ "$command" != gms-rt-* ]] || ! declare -F "$command" >/dev/null; then
        # Mirror the MCP adapter's closest-match hint so agents and humans
        # get an actionable correction instead of a bare "Unknown command".
        local _suggestions
        _suggestions=$(_gms_rt_command_catalog | _gms_rt_closest_commands "$command")
        if [ -n "$_suggestions" ]; then
            _gms_rt_dispatch_usage_error "$command" \
                "Unknown command: $command. Closest matches: $_suggestions"
        else
            _gms_rt_dispatch_usage_error "$command" \
                "Unknown command: $command (run 'gms-rt-system-help' to list commands)"
        fi
        return $?
    fi

    # Implementations without registered metadata are not callable through dispatch.
    local registry_status
    jq -e --arg name "$command" 'any(.[]; .name == $name)' "$_gms_runtime_dir/cli/command-registry.json" >/dev/null
    registry_status=$?
    if [ "$registry_status" -eq 1 ]; then
        _gms_rt_dispatch_usage_error "$command" "Unregistered command: $command"
        return $?
    elif [ "$registry_status" -ne 0 ]; then
        error "Command registry unavailable; repair the installed package"
        return "$GMS_RT_EXIT_OPERATION"
    fi

    # Global --help/-h: every command previously accepted these only if its
    # own parser happened to handle them; otherwise the token was passed to
    # the command as a positional argument (e.g. devices-info "--help" was
    # treated as a device serial). Intercept exactly "--help"/"-h" as the
    # sole remaining argument and print the catalog usage line.
    if [ "${#args[@]}" -eq 1 ] && { [ "${args[0]}" = "--help" ] || [ "${args[0]}" = "-h" ]; }; then
        if [ "$GMS_RT_OUTPUT" = "json" ] && command -v jq >/dev/null 2>&1; then
            jq -cn --arg name "$command" --arg usage "$(_gms_rt_command_usage "$command")" \
                '{ok: true, command: $name, usage: $usage}'
        else
            printf 'Usage: %s\n' "$(_gms_rt_command_usage "$command")"
        fi
        return 0
    fi

    if [ "$GMS_RT_OUTPUT" = "json" ]; then
        RED=""; GREEN=""; YELLOW=""; BLUE=""; NC=""
    elif [ -n "${NO_COLOR:-}" ]; then
        RED=""; GREEN=""; YELLOW=""; BLUE=""; NC=""
    fi

    local status_file stdout_file stderr_file command_status api_status
    status_file=$(mktemp "${TMPDIR:-/tmp}/gms-rt-status.XXXXXX") || return "$GMS_RT_EXIT_OPERATION"
    stdout_file=$(mktemp "${TMPDIR:-/tmp}/gms-rt-stdout.XXXXXX") || {
        rm -f -- "$status_file"
        return "$GMS_RT_EXIT_OPERATION"
    }
    stderr_file=$(mktemp "${TMPDIR:-/tmp}/gms-rt-stderr.XXXXXX") || {
        rm -f -- "$status_file" "$stdout_file"
        return "$GMS_RT_EXIT_OPERATION"
    }
    GMS_RT_STATUS_FILE="$status_file"
    export GMS_RT_STATUS_FILE GMS_RT_OUTPUT GMS_RT_QUIET GMS_RT_NON_INTERACTIVE GMS_RT_ASSUME_YES

    if [ "$GMS_RT_OUTPUT" = "json" ]; then
        "$handler" "${args[@]}" >"$stdout_file" 2>"$stderr_file"
        command_status=$?
    else
        "$handler" "${args[@]}"
        command_status=$?
    fi

    api_status=$(tail -n 1 "$status_file" 2>/dev/null || true)
    if [[ "$api_status" =~ ^[1-9][0-9]*$ ]]; then
        command_status="$api_status"
    fi
    if [ "$command_status" -eq 0 ] && [ "$GMS_RT_ERROR_SEEN" = "1" ]; then
        command_status="$GMS_RT_EXIT_OPERATION"
    fi
    case "$command_status" in
        0|2|3|4|5|6|7) ;;
        *) command_status="$GMS_RT_EXIT_OPERATION" ;;
    esac

    if [ "$GMS_RT_OUTPUT" = "json" ]; then
        # NOTE: 大输出(如 logcat -d / jobs-events)不能经 shell 变量 + jq --arg 传递,
        # 否则超过单参数上限报 "Argument list too long"。改用 --rawfile 直接读临时文件。
        # 同时对未解析为 JSON 的纯文本输出做尾部截断, 保护调用方(如 AI agent)的上下文。
        # jq 自身失败（损坏安装/内存不足）绝不能沿用业务命令的成功码——
        # 之前 stub jq 返回 99 时 CLI 仍退出 0 且 stdout 为空，Agent 把
        # “序列化失败”当成功。序列化失败按操作失败上报。
        local envelope
        envelope=$(jq -cn \
            --arg command "$command" \
            --rawfile stdout "$stdout_file" \
            --rawfile stderr "$stderr_file" \
            --argjson exit_code "$command_status" '
            def json_suffix:
                ([try (
                    capture("(?s)(?<json>[\\[{].*)$").json | fromjson
                ) catch empty][0] // null);
            ($stdout | json_suffix) as $parsed |
            def truncate_text:
                if (length > 200000)
                then "...[output truncated, kept last 200000 of \(length) chars]...\n" + .[-200000:]
                else . end;
            {
                ok: ($exit_code == 0),
                command: $command,
                exit_code: $exit_code
            }
            + (if $parsed == null then {output: ($stdout | truncate_text)} else {data: $parsed} end)
            + (if $stderr == "" then {} else {diagnostics: ($stderr | truncate_text)} end)')
        local jq_status=$?
        if [ "$jq_status" -ne 0 ]; then
            error "输出序列化失败 (jq exit $jq_status)，无法生成 JSON envelope" >&2
            rm -f -- "$status_file" "$stdout_file" "$stderr_file"
            unset GMS_RT_STATUS_FILE
            return "$GMS_RT_EXIT_OPERATION"
        fi
        printf '%s\n' "$envelope"
    fi

    rm -f -- "$status_file" "$stdout_file" "$stderr_file"
    unset GMS_RT_STATUS_FILE
    return "$command_status"
}
