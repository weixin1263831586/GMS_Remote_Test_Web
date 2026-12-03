#!/usr/bin/env bash
# Install the isolated local PDF decoder as the Web service account.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
target="${GMS_PDF_VENV:-$root/.venv-pdf}"
if [[ -n "${GMS_PDF_PYTHON:-}" ]]; then
    if [[ "$GMS_PDF_PYTHON" != /*/bin/python ]]; then
        printf '%s\n' 'GMS_PDF_PYTHON 必须指向独立虚拟环境的绝对路径 bin/python。' >&2
        exit 1
    fi
    if [[ -n "${GMS_PDF_VENV:-}" && "$GMS_PDF_PYTHON" != "$target/bin/python" ]]; then
        printf '%s\n' 'GMS_PDF_VENV 与 GMS_PDF_PYTHON 不一致。' >&2
        exit 1
    fi
    target="${GMS_PDF_PYTHON%/bin/python}"
fi
[[ "$target" == /* ]] || { echo 'PDF 虚拟环境路径必须为绝对路径。' >&2; exit 1; }
usable_python() {
    "$1" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

# Reuse the already-installed decoder first, independent of the system PATH.
if ! usable_python "$target/bin/python"; then
    python="${GMS_PDF_BASE_PYTHON:-}"
    if [[ "$python" == managed ]]; then
        python=""
    elif [[ -n "$python" ]]; then
        usable_python "$python" || {
            echo 'GMS_PDF_BASE_PYTHON 不可用：需要 Python 3.11+、venv 和 ensurepip。' >&2
            exit 1
        }
    else
        for candidate in python3.11 python3.12 python3.13 python3; do
            if command -v "$candidate" >/dev/null 2>&1 && usable_python "$candidate"; then
                python="$(command -v "$candidate")"
                break
            fi
        done
    fi
    if [[ -z "$python" ]]; then
        echo '未找到可用的系统 Python 3.11+，正在准备项目独立 Python 3.11（不修改系统 Python）。'
        # Install a pinned uv wheel in a disposable bootstrap environment, as
        # the service account. Do not use sudo, curl|sh or system pip.
        bootstrap="$(mktemp -d)"
        trap 'rm -rf -- "$bootstrap"' EXIT
        bootstrap_python="$(command -v python3 || true)"
        if [[ -z "$bootstrap_python" ]] || ! "$bootstrap_python" -m venv "$bootstrap/venv"; then
            echo '无法创建引导环境，请先安装系统 python3-venv，或通过 GMS_PDF_BASE_PYTHON 指定可用解释器。' >&2
            exit 1
        fi
        "$bootstrap/venv/bin/python" -m pip install --disable-pip-version-check --only-binary=:all: 'uv==0.13.12'
        uv="$bootstrap/venv/bin/uv"
        export UV_PYTHON_INSTALL_DIR="$target/.managed-python"
        "$uv" --no-config python install --no-bin 3.11
        python="$("$uv" --no-config python find --managed-python --no-python-downloads 3.11)"
        usable_python "$python" || { echo '独立 Python 3.11 安装不完整。' >&2; exit 1; }
    fi
    "$python" -m venv "$target"
fi
usable_python "$target/bin/python" || { echo 'PDF 虚拟环境不可用。' >&2; exit 1; }
"$target/bin/python" --version
"$target/bin/python" -m pip install --disable-pip-version-check -r "$root/requirements.txt"
"$target/bin/python" -m pip check
(cd "$root" && GMS_PDF_PYTHON="$target/bin/python" "$target/bin/python" -m tools.scripts.testing.audit_pdf_decoder)
printf 'PDF decoder environment ready: %s\n' "$target/bin/python"
