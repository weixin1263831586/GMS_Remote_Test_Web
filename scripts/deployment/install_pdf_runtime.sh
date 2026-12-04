#!/usr/bin/env bash
# Install the isolated local PDF decoder as the Web service account.
#
# Layout:
#   <base>                           reference symlink to the active version
#   <base>.versions/v.<id>           one complete environment per installation
#   <base>.versions/.managed-python  uv-managed base interpreters shared by versions
#
# Every installation builds a candidate beside the active version and verifies
# it (pip check + Docling/RapidOCR decode self-test) before the reference is
# switched with one rename. The active version is never modified in place, so a
# failed installation (dependency conflict, network loss, failed self-test)
# leaves the previous environment usable; the previous version is retained one
# generation for inspection and manual rollback. A venv directory is never
# relocated while it is the active one: its scripts and interpreter links hold
# absolute paths. A legacy venv directory at <base> is adopted into this layout
# on the first installation.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$root/scripts/deployment/python_runtime.sh"
base="${GMS_PDF_VENV:-$root/.venv-pdf}"
base="${base%/}"
if [[ -n "${GMS_PDF_PYTHON:-}" ]]; then
    if [[ "$GMS_PDF_PYTHON" != /*/bin/python ]]; then
        printf '%s\n' 'GMS_PDF_PYTHON 必须指向独立虚拟环境的绝对路径 bin/python。' >&2
        exit 1
    fi
    if [[ -n "${GMS_PDF_VENV:-}" && "$GMS_PDF_PYTHON" != "$base/bin/python" ]]; then
        printf '%s\n' 'GMS_PDF_VENV 与 GMS_PDF_PYTHON 不一致。' >&2
        exit 1
    fi
    base="${GMS_PDF_PYTHON%/bin/python}"
fi
[[ "$base" == /* ]] || { echo 'PDF 虚拟环境路径必须为绝对路径。' >&2; exit 1; }
versions="$base.versions"
managed="$versions/.managed-python"
stamp_name=.gms-requirements.sha256

usable_python() {
    gms_probe_pdf_python "$1" >/dev/null 2>&1 &&
        "$1" -c 'import venv, ensurepip' >/dev/null 2>&1
}

decoder_ready() {
    "$1" -c 'import docling.document_converter, rapidocr, onnxruntime; from transformers import AutoImageProcessor' >/dev/null 2>&1
}

# Newest interpreter under a uv-managed directory.
managed_python() {
    local directory candidate
    for candidate in "$1"/*/bin/python3; do
        [[ -x "$candidate" ]] || continue
        directory="${candidate%/bin/python3}"
        printf '%s\n' "${directory##*/}"
    done | sort -V | tail -n 1 | while read -r directory; do
        [[ -n "$directory" ]] && printf '%s/%s/bin/python3\n' "$1" "$directory"
    done
}

# Point a venv's interpreter links at a base interpreter of the same version.
relink_venv_base() {
    local venv="$1" base_root="$2" base bin version name
    version="$(sed -n 's/^version = //p' "$venv/pyvenv.cfg" 2>/dev/null | head -n 1)"
    [[ "$version" == 3.* ]] || return 1
    base="$(managed_python "$base_root")" || return 1
    [[ -n "$base" && -x "$base" ]] || return 1
    bin="${base%/bin/*}"
    awk -v home="$bin" '/^home = / { print "home = " home; next } { print }' "$venv/pyvenv.cfg" > "$venv/pyvenv.cfg.tmp" &&
        mv -T -- "$venv/pyvenv.cfg.tmp" "$venv/pyvenv.cfg" || return 1
    for name in python python3 "python${version%.*}"; do
        ln -sfn -- "$base" "$venv/bin/$name" || return 1
    done
}

bootstrap=""
legacy=""
active=""
detached=""
candidate=""
link=""
activated=""

cleanup() {
    local status=$?
    if [[ -n "$candidate" && -z "$activated" && -d "$candidate" ]]; then
        rm -rf -- "$candidate"
    fi
    if [[ -n "$detached" && "$status" != 0 && ! -e "$base" && ! -L "$base" ]]; then
        # Switch interrupted between the two renames: put the old environment back.
        mv -T -- "$detached" "$base"
    fi
    if [[ -n "$link" && -L "$link" ]]; then
        rm -f -- "$link"
    fi
    if [[ -n "$bootstrap" ]]; then
        rm -rf -- "$bootstrap"
    fi
}
trap cleanup EXIT

if [[ -L "$base" ]]; then
    active="$(readlink -f -- "$base")"
    if [[ "$active" != "$versions"/v.* || ! -f "$active/pyvenv.cfg" ]]; then
        echo '现有 PDF 环境引用不指向本安装器管理的版本目录，请为独立虚拟环境指定新目录。' >&2
        exit 1
    fi
elif [[ -d "$base" ]]; then
    if [[ ! -f "$base/pyvenv.cfg" ]]; then
        echo '现有 PDF 解释器不可用，请为独立虚拟环境指定新目录。' >&2
        exit 1
    fi
    legacy="$base"
elif [[ -e "$base" ]]; then
    echo '现有 PDF 解释器不可用，请为独立虚拟环境指定新目录。' >&2
    exit 1
fi

# The active environment already satisfies the current requirements and decodes.
requirements_sha="$(sha256sum -- "$root/requirements.txt" | cut -d' ' -f 1)"
if [[ -n "$active" && -z "$legacy" && -f "$active/$stamp_name" &&
      "$(cat -- "$active/$stamp_name")" == "$requirements_sha" ]] &&
    usable_python "$active/bin/python" && decoder_ready "$active/bin/python" &&
    "$active/bin/python" -m pip check --disable-pip-version-check >/dev/null 2>&1; then
    "$active/bin/python" --version
    printf 'PDF decoder environment is current: %s\n' "$base/bin/python"
    exit 0
fi

mkdir -p -- "$versions"

# Base interpreter for the candidate. An existing environment keeps its own
# interpreter family when that is stable; otherwise a managed interpreter is
# reused or installed; a system Python 3.11+ is the last resort before uv.
python="${GMS_PDF_BASE_PYTHON:-}"
if [[ "$python" == managed ]]; then
    python=""
elif [[ -n "$python" ]]; then
    usable_python "$python" || {
        echo 'GMS_PDF_BASE_PYTHON 不可用：需要正式发布的 Python 3.11+、venv 和 ensurepip。' >&2
        exit 1
    }
else
    if [[ -n "$active$legacy" ]]; then
        python="$(readlink -f -- "${legacy:-$active}/bin/python" || true)"
        if [[ -z "$python" || ! -x "$python" ]] ||
            { [[ -n "$legacy" && "$python" == "$legacy/"* ]]; } ||
            ! usable_python "$python"; then
            python=""
        fi
    fi
    if [[ -z "$python" ]]; then
        python="$(managed_python "$managed" || true)"
        if [[ -n "$python" ]] && ! usable_python "$python"; then
            python=""
        fi
    fi
    if [[ -z "$python" && -d "$legacy/.managed-python" && ! -e "$managed" ]]; then
        # The legacy layout kept its managed interpreter inside the venv; move
        # that copy to the shared location before the venv is relocated.
        cp -a -- "$legacy/.managed-python" "$managed"
        python="$(managed_python "$managed" || true)"
        [[ -z "$python" ]] || usable_python "$python" || python=""
    fi
    if [[ -z "$python" ]]; then
        for candidate_python in python3.13 python3.12 python3.11 python3; do
            if command -v "$candidate_python" >/dev/null 2>&1 && usable_python "$(command -v "$candidate_python")"; then
                python="$(command -v "$candidate_python")"
                break
            fi
        done
    fi
fi
if [[ -z "$python" ]]; then
    echo '未找到可用的系统 Python 3.11+，正在准备项目独立 Python 3.11（不修改系统 Python）。'
    # Install a pinned uv wheel in a disposable bootstrap environment, as
    # the service account. Do not use sudo, curl|sh or system pip.
    bootstrap="$(mktemp -d)"
    bootstrap_python="$(command -v python3 || true)"
    if [[ -z "$bootstrap_python" ]] || ! "$bootstrap_python" -m venv "$bootstrap/venv"; then
        echo '无法创建引导环境，请先安装系统 python3-venv，或通过 GMS_PDF_BASE_PYTHON 指定可用解释器。' >&2
        exit 1
    fi
    "$bootstrap/venv/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: 'uv==0.13.12'
    uv="$bootstrap/venv/bin/uv"
    export UV_PYTHON_INSTALL_DIR="$managed"
    "$uv" --no-config python install --no-bin 3.11
    python="$("$uv" --no-config python find --managed-python --no-python-downloads 3.11)"
    usable_python "$python" || { echo '独立 Python 3.11 安装不完整。' >&2; exit 1; }
fi

# Build and verify the candidate without touching the active environment.
candidate="$versions/v.$(date +%Y%m%d%H%M%S).$$"
"$python" -m venv "$candidate"
usable_python "$candidate/bin/python" || { echo 'PDF 虚拟环境不可用。' >&2; exit 1; }
"$candidate/bin/python" --version
"$candidate/bin/python" -m pip install --disable-pip-version-check -r "$root/requirements.txt"
"$candidate/bin/python" -m pip check --disable-pip-version-check
(cd "$root" && GMS_PDF_PYTHON="$candidate/bin/python" "$candidate/bin/python" -m tools.scripts.testing.audit_pdf_decoder)
printf '%s\n' "$requirements_sha" > "$candidate/$stamp_name"

# Activate: the reference becomes a symlink with one rename. A legacy directory
# is moved into the version store first; if its interpreter lived inside it,
# the retained copy is re-pointed at the shared managed interpreter.
link="$base.linking.$$"
ln -s -- "$candidate" "$link"
retained=""
if [[ -n "$legacy" ]]; then
    retained="$versions/v.previous.$(date +%Y%m%d%H%M%S).$$"
    mv -T -- "$legacy" "$retained"
    detached="$retained"
    if [[ "$(sed -n 's/^home = //p' "$retained/pyvenv.cfg" 2>/dev/null | head -n 1)" == "$legacy/"* ]]; then
        relink_venv_base "$retained" "$managed" ||
            printf '旧 PDF 环境已保留在 %s，但其独立解释器路径已失效，仅作参考。\n' "$retained" >&2
    fi
fi
mv -T -- "$link" "$base"
activated=1
link=""
detached=""
if [[ -n "$retained" ]]; then
    printf '已保留旧 PDF 环境：%s\n' "$retained"
fi

# Keep the active version and the most recent other one; drop older versions.
keep_other="$(find -- "$versions" -maxdepth 1 -mindepth 1 -type d -name 'v.*' ! -path "$candidate" -printf '%T@ %p\n' |
    sort -rn | head -n 1 | cut -d' ' -f 2- || true)"
while read -r old; do
    [[ -z "$old" || "$old" == "$keep_other" ]] || rm -rf -- "$old" || true
done < <(find -- "$versions" -maxdepth 1 -mindepth 1 -type d -name 'v.*' ! -path "$candidate")

printf 'PDF decoder environment ready: %s\n' "$base/bin/python"
