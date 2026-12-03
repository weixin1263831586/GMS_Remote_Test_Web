#!/usr/bin/env bash
# Install the isolated local PDF decoder as the Web service account.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${GMS_PDF_BASE_PYTHON:-}"
if [[ -z "$python" ]]; then
    for candidate in python3.11 python3.12 python3.13 python3; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            python="$candidate"
            break
        fi
    done
fi
if [[ -z "$python" ]] || ! "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    printf '%s\n' 'PDF 解析需要 Python 3.11+ 和对应的 venv 系统包；安装后重新执行本脚本。' >&2
    exit 1
fi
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
if [[ ! -x "$target/bin/python" ]]; then
    "$python" -m venv "$target"
fi
"$target/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'
"$target/bin/python" -m pip install --disable-pip-version-check -r "$root/requirements.txt"
"$target/bin/python" -m pip check
(cd "$root" && GMS_PDF_PYTHON="$target/bin/python" "$target/bin/python" -m tools.scripts.testing.audit_pdf_decoder)
printf 'PDF decoder environment ready: %s\n' "$target/bin/python"
