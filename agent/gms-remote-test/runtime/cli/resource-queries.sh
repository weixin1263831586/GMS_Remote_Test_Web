#!/usr/bin/env bash
# Read domain resources through their existing authenticated API boundaries.

gms-rt-suites-files() {
    [ "$#" -ge 2 ] && [ "$#" -le 3 ] && [ -n "$1" ] && [ -n "$2" ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/cluster/suites/files?worker_id=$(_urlencode "$1")&suite_path=$(_urlencode "$2")&path=$(_urlencode "${3:-}")"
}
gms-rt-suites-search() {
    [ "$#" -ge 3 ] && [ "$#" -le 4 ] && [ -n "$1" ] && [ -n "$2" ] && [ -n "$3" ] || return "$GMS_RT_EXIT_USAGE"
    local limit="${4:-30}"
    [[ "$limit" =~ ^[1-9][0-9]{0,2}$ ]] && [ "$limit" -le 200 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/cluster/suites/search?worker_id=$(_urlencode "$1")&suite_path=$(_urlencode "$2")&query=$(_urlencode "$3")&limit=$limit"
}
gms-rt-knowledge-spaces() {
    [ "$#" -eq 0 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/knowledge/spaces"
}
gms-rt-knowledge-documents() {
    [ "$#" -le 2 ] || return "$GMS_RT_EXIT_USAGE"
    local limit="${2:-100}"
    [[ "$limit" =~ ^[1-9][0-9]{0,2}$ ]] && [ "$limit" -le 500 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/knowledge/docs?space_id=$(_urlencode "${1:-}")&limit=$limit"
}
gms-rt-knowledge-read() {
    [ -n "${1:-}" ] || return "$GMS_RT_EXIT_USAGE"
    local doc_id="$1" revision="" offset="" limit="" option
    shift
    if [ "$#" -ne 0 ] && [[ "$1" != --* ]]; then
        revision="$1"
        shift
    fi
    while [ "$#" -gt 0 ]; do
        option="$1"
        shift
        [ "$#" -gt 0 ] || return "$GMS_RT_EXIT_USAGE"
        case "$option" in
            --byte-offset) offset="$1" ;;
            --byte-limit) limit="$1" ;;
            *) return "$GMS_RT_EXIT_USAGE" ;;
        esac
        shift
    done
    local url="/knowledge/docs/$(_urlencode "$doc_id")?revision=$(_urlencode "$revision")"
    if [ -n "$offset$limit" ]; then
        url+="&byte_offset=$(_urlencode "${offset:-0}")&byte_limit=$(_urlencode "${limit:-65536}")"
    fi
    api_call "$url"
}
gms-rt-knowledge-versions() {
    [ "$#" -ge 1 ] && [ "$#" -le 2 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    local limit="${2:-100}"
    [[ "$limit" =~ ^[1-9][0-9]{0,2}$ ]] && [ "$limit" -le 500 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/knowledge/docs/$(_urlencode "$1")/versions?limit=$limit"
}
gms-rt-firmware-shares() {
    [ "$#" -eq 0 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/firmware-shares"
}
gms-rt-gerrit-search() {
    [ "$#" -eq 1 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/gerrit-dashboard/changes?query=$(_urlencode "$1")"
}
gms-rt-gerrit-review-queue() {
    [ "$#" -le 1 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/gerrit-dashboard/review-queue?owner=$(_urlencode "${1:-}")"
}

# Typed resource requests preserve the HTTP failure code and distinguish an
# accepted Worker command from a completed operation. No automatic retries.
_gms_rt_resource_submit() {
    local endpoint="$1" payload="$2" response rc
    if [ "${GMS_RT_RESOURCE_DRY_RUN:-0}" = 1 ]; then
        jq -cn --arg endpoint "$endpoint" '{dry_run:true,request_sent:false,method:"POST",endpoint:$endpoint,server_validation:false}'
        return $?
    fi
    [ "${GMS_RT_ASSUME_YES:-0}" = 1 ] || { error "Explicit --yes required"; return "$GMS_RT_EXIT_USAGE"; }
    response=$(api_call "$endpoint" POST "$payload") || {
        rc=$?; printf '%s\n' "$response"; return "$rc"
    }
    printf '%s\n' "$response"
    if printf '%s\n' "$response" | jq -e '.accepted == true' >/dev/null; then
        diagnostic "Accepted; use gms-rt-cluster-command-status with command_id, not a second submission."
        return "$GMS_RT_EXIT_CONFLICT"
    fi
    printf '%s\n' "$response" | jq -e '.success == true' >/dev/null || return "$GMS_RT_EXIT_OPERATION"
}

gms-rt-devices-packages() {
    [ "$#" -ge 1 ] && [ "$#" -le 3 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    local endpoint=/config-explorer/packages/all query
    query="device_id=$(_urlencode "$1")"
    case "${2:-all}" in
        all) [ "$#" -le 2 ] || return "$GMS_RT_EXIT_USAGE" ;;
        paths)
            [ "$#" -eq 2 ] || return "$GMS_RT_EXIT_USAGE"
            endpoint=/config-explorer/packages-with-path ;;
        detail)
            [ "$#" -eq 3 ] && [[ "$3" =~ ^[A-Za-z0-9._]+$ ]] || return "$GMS_RT_EXIT_USAGE"
            endpoint=/config-explorer/packages-with-path
            query="$query&package=$(_urlencode "$3")" ;;
        *) return "$GMS_RT_EXIT_USAGE" ;;
    esac
    api_call "$endpoint?$query"
}

gms-rt-devices-review-release() {
    # Three arguments preview the current group; five submit only the
    # exact group explicitly reviewed by the human operator.
    { [ "$#" -eq 3 ] || [ "$#" -eq 5 ]; } && [ -n "$1" ] && [ -n "$2" ] &&
        [[ "$3" =~ ^[1-9][0-9]*$ ]] || return "$GMS_RT_EXIT_USAGE"
    local payload
    if [ "$#" -eq 3 ]; then
        payload=$(jq -cn --arg device "$1" --arg claim "$2" --argjson generation "$3" \
            '{device_id:$device,claim_id:$claim,claim_generation:$generation,preview_only:true}') ||
            return "$GMS_RT_EXIT_OPERATION"
    else
        [ -n "$4" ] || return "$GMS_RT_EXIT_USAGE"
        jq -e 'type=="array" and length>0 and all(.[]; type=="object" and (.id|type=="string") and (.generation|type=="number"))' \
            <<< "$5" >/dev/null || return "$GMS_RT_EXIT_USAGE"
        payload=$(jq -cn --arg device "$1" --arg claim "$2" --argjson generation "$3" \
            --arg reason "$4" --argjson group "$5" \
            '{device_id:$device,claim_id:$claim,claim_generation:$generation,reason:$reason,expected_group:$group,acknowledge_unconfirmed:true}') ||
            return "$GMS_RT_EXIT_OPERATION"
    fi
    _gms_rt_resource_submit /devices/review-release "$payload"
}

gms-rt-suites-list() {
    [ "$#" -le 1 ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/cluster/suites?worker_id=$(_urlencode "${1:-}")"
}

gms-rt-suites-archives() {
    [ "$#" -eq 1 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/cluster/suites/archives?worker_id=$(_urlencode "$1")"
}

gms-rt-suites-download() {
    [ "$#" -eq 4 ] && [ -n "$1" ] && [ -n "$2" ] && [ -n "$4" ] || return "$GMS_RT_EXIT_USAGE"
    [[ "$3" =~ ^[a-f0-9]{64}$ ]] || { error "A trusted SHA-256 digest is required"; return "$GMS_RT_EXIT_USAGE"; }
    local payload
    payload=$(jq -cn --arg worker "$1" --arg url "$2" --arg sha "$3" --arg file "$4"         '{worker_id:$worker,url:$url,sha256:$sha,filename:$file}') || return "$GMS_RT_EXIT_OPERATION"
    _gms_rt_resource_submit /cluster/suites/download "$payload"
}

gms-rt-suites-extract() {
    [ "$#" -eq 3 ] && [ -n "$1" ] && [ -n "$2" ] && [ -n "$3" ] || return "$GMS_RT_EXIT_USAGE"
    local payload
    payload=$(jq -cn --arg worker "$1" --arg archive "$2" --arg target "$3"         '{worker_id:$worker,archive_path:$archive,target_dir_name:$target}') || return "$GMS_RT_EXIT_OPERATION"
    _gms_rt_resource_submit /cluster/suites/extract "$payload"
}

gms-rt-firmware-info() {
    [ "$#" -eq 1 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/firmware-shares/$(_urlencode "$1")/check"
}

gms-rt-sdk-revision() {
    [ -n "${1:-}" ] || return "$GMS_RT_EXIT_USAGE"
    local source="$1" revision="" scope=""
    shift
    if [ "$#" -ne 0 ] && [[ "$1" != --* ]]; then
        revision="$1"
        shift
    fi
    if [ "$#" -ne 0 ]; then
        [ "$#" -eq 2 ] && [ "$1" = "--repo-scope" ] && [ -n "$2" ] || return "$GMS_RT_EXIT_USAGE"
        scope="$2"
    fi
    local url="/sdk/revision?source=$(_urlencode "$source")&revision=$(_urlencode "$revision")"
    [ -z "$scope" ] || url+="&repo_scope=$(_urlencode "$scope")"
    api_call "$url"
}

gms-rt-knowledge-ask() {
    [ "$#" -ge 1 ] && [ "$#" -le 2 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    local payload
    payload=$(jq -cn --arg question "$1" --arg space "${2:-}"         '{question:$question,space_id:$space}') || return "$GMS_RT_EXIT_OPERATION"
    _gms_rt_resource_submit /knowledge/ask "$payload"
}

gms-rt-knowledge-import() {
    [ "$#" -ge 2 ] && [ "$#" -le 3 ] && [ -f "$1" ] && [ -r "$1" ] && [ -n "$2" ] || return "$GMS_RT_EXIT_USAGE"
    [ "${GMS_RT_ASSUME_YES:-0}" = 1 ] || { error "Explicit --yes required"; return "$GMS_RT_EXIT_USAGE"; }
    local path response rc
    path=$(realpath -- "$1") || return "$GMS_RT_EXIT_USAGE"
    # Quote multipart paths instead of letting curl interpret separators.
    path=${path//\\/\\\\}
    path=${path//\"/\\\"}
    response=$(api_call /knowledge/upload POST "" --form "file=@\"$path\""         --form-string "space_id=$2" --form-string "parent_id=${3:-}") || {
        rc=$?; printf '%s\n' "$response"; return "$rc"
    }
    printf '%s\n' "$response"
    printf '%s\n' "$response" | jq -e '.success == true' >/dev/null || return "$GMS_RT_EXIT_OPERATION"
}

gms-rt-knowledge-sources() {
    [ "$#" -eq 0 ] || return "$GMS_RT_EXIT_USAGE"
    api_call /knowledge/external/web-sources
}

gms-rt-knowledge-sync() {
    [ "$#" -eq 1 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    _gms_rt_resource_submit "/knowledge/external/web-sources/$(_urlencode "$1")/sync" '{}'
}

gms-rt-audit-logs() {
    [ "$#" -le 3 ] || return "$GMS_RT_EXIT_USAGE"
    local limit="${1:-200}" offset="${2:-0}"
    [[ "$limit" =~ ^[1-9][0-9]{0,3}$ ]] && [ "$limit" -le 1000 ] && [[ "$offset" =~ ^[0-9]{1,9}$ ]] || return "$GMS_RT_EXIT_USAGE"
    api_call "/security-audit/logs?limit=$limit&offset=$offset&q=$(_urlencode "${3:-}")"
}

gms-rt-audit-detail() {
    [ "$#" -eq 1 ] && [ -n "$1" ] || return "$GMS_RT_EXIT_USAGE"
    api_call "/security-audit/detail/$(_urlencode "$1")"
}

# Compare an archive fingerprint to an independently supplied trusted digest.
gms-rt-suites-verify() {
    [ "$#" -eq 2 ] && [ -n "$1" ] && [[ "$2" =~ ^[a-f0-9]{64}$ ]] || return "$GMS_RT_EXIT_USAGE"
    local response rc
    response=$(api_call "/cluster/suite-library/$(_urlencode "$1")/fingerprint" POST '{}') || {
        rc=$?; printf '%s\n' "$response"; return "$rc"
    }
    printf '%s\n' "$response" | jq --arg expected "$2" '. + {expected_sha256:$expected,verified:(.success == true and .data.sha256 == $expected)}' || return "$GMS_RT_EXIT_OPERATION"
    printf '%s\n' "$response" | jq -e --arg expected "$2" '.success == true and .data.sha256 == $expected' >/dev/null || return "$GMS_RT_EXIT_OPERATION"
}

# Verify before publishing an output; never overwrite an existing destination.
# A failed transfer or digest mismatch cannot become an apparently valid image.
gms-rt-firmware-download() {
    [ "$#" -eq 3 ] && [ -n "$1" ] && [ -n "$2" ] && [[ "$3" =~ ^[a-f0-9]{64}$ ]] || return "$GMS_RT_EXIT_USAGE"
    [ "${GMS_RT_ASSUME_YES:-0}" = 1 ] || { error "Explicit --yes required"; return "$GMS_RT_EXIT_USAGE"; }
    command -v sha256sum >/dev/null || return "$GMS_RT_EXIT_OPERATION"
    local output="$2" tmp actual rc size
    [ ! -e "$output" ] && [ ! -L "$output" ] || return "$GMS_RT_EXIT_CONFLICT"
    tmp=$(mktemp "$(dirname -- "$output")/.gms-firmware-download.XXXXXX") || return "$GMS_RT_EXIT_OPERATION"
    # The subshell owns cleanup even on an interrupted download.
    (
        trap 'rm -f -- "$tmp"' EXIT
        trap 'exit 6' HUP INT TERM
        api_call "/firmware-shares/$(_urlencode "$1")/download" GET "" -o "$tmp" -sS
        rc=$?
        [ "$rc" -eq 0 ] || exit "$rc"
        [ -s "$tmp" ] || exit "$GMS_RT_EXIT_OPERATION"
        actual=$(sha256sum < "$tmp") || exit "$GMS_RT_EXIT_OPERATION"
        actual=${actual%% *}
        if [ "$actual" != "$3" ]; then
            diagnostic "Firmware SHA-256 mismatch; output discarded"
            exit "$GMS_RT_EXIT_OPERATION"
        fi
        size=$(stat -c '%s' -- "$tmp") || exit "$GMS_RT_EXIT_OPERATION"
        ln -T -- "$tmp" "$output" || exit "$GMS_RT_EXIT_CONFLICT"
        jq -cn --arg path "$output" --arg sha "$actual" --argjson size "$size"             '{success:true,saved_path:$path,sha256:$sha,size_bytes:$size,verified:true}'
    )
}
