# Fixed command domain; sourced by gms-remote-test.sh.
# ==============================================================================
# Autonomous Convergence Commands
# ==============================================================================

_convergence_session_id() {
    local sid="$1"
    if [ -z "$sid" ] || [[ "$sid" == */* ]] || [[ "$sid" == *..* ]]; then
        error "Invalid convergence session_id"
        return "$GMS_RT_EXIT_USAGE"
    fi
    jq -rn --arg v "$sid" '$v|@uri'
}

gms-rt-convergence-list() {
    local status="" limit=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --status)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                status="$2"; shift 2 ;;
            --limit)
                [ "$#" -ge 2 ] && [[ "$2" =~ ^[0-9]+$ ]] || return "$GMS_RT_EXIT_USAGE"
                limit="$2"; shift 2 ;;
            *)
                error "Usage: gms-rt-convergence-list [--status STATUS] [--limit N]"
                return "$GMS_RT_EXIT_USAGE" ;;
        esac
    done
    local qs="" sep="?"
    if [ -n "$status" ]; then
        qs="${qs}${sep}status=$(jq -rn --arg v "$status" '$v|@uri')"
        sep="&"
    fi
    if [ -n "$limit" ]; then
        qs="${qs}${sep}limit=${limit}"
    fi
    api_call "/automation/convergence/sessions${qs}" GET
}

gms-rt-convergence-status() {
    [ "$#" -ge 1 ] || {
        error "Usage: gms-rt-convergence-status <session_id> [--no-sync]"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    shift
    local sync_flag="true"
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --no-sync) sync_flag="false"; shift ;;
            --sync) sync_flag="true"; shift ;;
            *)
                error "Usage: gms-rt-convergence-status <session_id> [--no-sync]"
                return "$GMS_RT_EXIT_USAGE" ;;
        esac
    done
    api_call "/automation/convergence/sessions/${sid}?sync=${sync_flag}" GET
}

gms-rt-convergence-evidence() {
    [ "$#" -ge 1 ] || {
        error "Usage: gms-rt-convergence-evidence <session_id> [--cluster-id ID]"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    shift
    local cluster_id=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --cluster-id)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                cluster_id="$2"; shift 2 ;;
            *)
                error "Usage: gms-rt-convergence-evidence <session_id> [--cluster-id ID]"
                return "$GMS_RT_EXIT_USAGE" ;;
        esac
    done
    local qs=""
    if [ -n "$cluster_id" ]; then
        qs="?cluster_id=$(jq -rn --arg v "$cluster_id" '$v|@uri')"
    fi
    api_call "/automation/convergence/sessions/${sid}/evidence${qs}" GET
}

gms-rt-convergence-propose-patch() {
    [ "$#" -ge 1 ] || {
        error "Usage: gms-rt-convergence-propose-patch <session_id> --summary TEXT (--diff FILE | --gerrit-json JSON) [--phase targeted|full] [--rationale TEXT] [--clusters C1,C2]"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    shift
    local summary="" diff_file="" gerrit_json="" phase="targeted" rationale="" clusters=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --summary)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                summary="$2"; shift 2 ;;
            --diff)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                diff_file="$2"; shift 2 ;;
            --gerrit-json)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                gerrit_json="$2"; shift 2 ;;
            --phase)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                phase="$2"; shift 2 ;;
            --rationale)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                rationale="$2"; shift 2 ;;
            --clusters)
                [ "$#" -ge 2 ] || return "$GMS_RT_EXIT_USAGE"
                clusters="$2"; shift 2 ;;
            *)
                error "Unknown option: $1"
                return "$GMS_RT_EXIT_USAGE" ;;
        esac
    done
    [ -n "$summary" ] || { error "--summary is required"; return "$GMS_RT_EXIT_USAGE"; }
    local unified_diff=""
    if [ -n "$diff_file" ]; then
        [ -f "$diff_file" ] || { error "Diff file not found: $diff_file"; return "$GMS_RT_EXIT_USAGE"; }
        unified_diff=$(cat -- "$diff_file")
    fi
    if [ -z "$unified_diff" ] && [ -z "$gerrit_json" ]; then
        error "Either --diff or --gerrit-json is required"
        return "$GMS_RT_EXIT_USAGE"
    fi
    local data
    data=$(jq -cn \
        --arg summary "$summary" \
        --arg unified_diff "$unified_diff" \
        --arg phase "$phase" \
        --arg rationale "$rationale" \
        --arg clusters "$clusters" \
        --arg gerrit_json "$gerrit_json" \
        '{summary:$summary,unified_diff:$unified_diff,verification_phase:$phase,rationale:$rationale}
         + (if ($clusters|length)>0 then {target_cluster_ids:($clusters|split(",")|map(select(length>0)))} else {} end)
         + (if ($gerrit_json|length)>0 then {gerrit_patch:($gerrit_json|fromjson)} else {} end)'
    ) || return "$GMS_RT_EXIT_USAGE"
    api_call "/automation/convergence/sessions/${sid}/proposals" POST "$data"
}

gms-rt-convergence-full-regression() {
    [ "$#" -eq 1 ] || {
        error "Usage: gms-rt-convergence-full-regression <session_id>"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    api_call "/automation/convergence/sessions/${sid}/full-regression" POST "{}"
}

gms-rt-convergence-export-patches() {
    [ "$#" -eq 1 ] || {
        error "Usage: gms-rt-convergence-export-patches <session_id>"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    api_call "/automation/convergence/sessions/${sid}/export-patches" GET
}

gms-rt-convergence-read-source() {
    [ "$#" -ge 2 ] || {
        error "Usage: gms-rt-convergence-read-source <session_id> <path> [--start-line N] [--end-line N]"
        return "$GMS_RT_EXIT_USAGE"
    }
    local sid
    sid=$(_convergence_session_id "$1") || return $?
    local rel_path="$2"
    shift 2
    local start_line="" end_line=""
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --start-line)
                [ "$#" -ge 2 ] && [[ "$2" =~ ^[0-9]+$ ]] || return "$GMS_RT_EXIT_USAGE"
                start_line="$2"; shift 2 ;;
            --end-line)
                [ "$#" -ge 2 ] && [[ "$2" =~ ^[0-9]+$ ]] || return "$GMS_RT_EXIT_USAGE"
                end_line="$2"; shift 2 ;;
            *)
                error "Usage: gms-rt-convergence-read-source <session_id> <path> [--start-line N] [--end-line N]"
                return "$GMS_RT_EXIT_USAGE" ;;
        esac
    done
    local qs="?path=$(jq -rn --arg v "$rel_path" '$v|@uri')"
    if [ -n "$start_line" ]; then
        qs="${qs}&start_line=${start_line}"
    fi
    if [ -n "$end_line" ]; then
        qs="${qs}&end_line=${end_line}"
    fi
    api_call "/automation/convergence/sessions/${sid}/source${qs}" GET
}
