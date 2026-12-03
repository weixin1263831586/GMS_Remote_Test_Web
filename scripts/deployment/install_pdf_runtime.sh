#!/usr/bin/env bash
# Install the isolated, locally executed PDF decoder without changing controller Python.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${GMS_PDF_BASE_PYTHON:-python3.11}"
"$python" -c 'import sys; assert sys.version_info >= (3, 11), "PDF decoder requires Python 3.11+"'
target="${GMS_PDF_VENV:-$root/.venv-pdf}"
"$python" -m venv "$target"
"$target/bin/python" -m pip install --disable-pip-version-check -r "$root/requirements.txt"
"$target/bin/python" -m pip check
(cd "$root" && "$target/bin/python" -m tools.scripts.testing.audit_pdf_decoder)
printf '%s\n' 'PDF decoder environment ready.'
