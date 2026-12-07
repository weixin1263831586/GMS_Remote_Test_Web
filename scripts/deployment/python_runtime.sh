#!/usr/bin/env bash
# Shared Python environment selection and checks for host deployment scripts.

gms_venv_python() {
    printf '%s/.venv/bin/python\n' "$1"
}

gms_base_python() {
    local python
    python="$(type -P -- "${GMS_PYTHON_BIN:-python3}")" || return 1
    [[ "$python" == /* ]] || python="$PWD/$python"
    printf '%s\n' "$python"
}

gms_project_python() {
    if [[ -n "${GMS_PYTHON_BIN:-}" || ( ! -e "$1/.venv" && ! -L "$1/.venv" ) ]]; then
        gms_base_python
    else
        gms_venv_python "$1"
    fi
}

gms_is_supported_python() {
    local version_check
    version_check="$("$1" -c 'import sys; print("gms-python" if sys.version_info >= (3, 10) else "")')" || return 1
    [[ "$version_check" == gms-python ]]
}

gms_systemd_executable() {
    local command_line executable system_path
    command_line="$(systemctl show "$1" --property=ExecStart --value)" || return 1
    executable="${command_line#\{ path=}"
    executable="${executable%% ;*}"
    [[ "$command_line" == '{ path='* && -n "$executable" ]] || return 1
    if [[ "$executable" != /* ]]; then
        system_path="$(systemd-path search-binaries-default)" || return 1
        PATH="$system_path" type -P -- "$executable"
        return
    fi
    printf '%s\n' "$executable"
}

gms_print_command() {
    printf '  ' >&2
    printf '%q ' "$@" >&2
    printf '\n' >&2
}

gms_check_controller_python() {
    local python="$1" service_user="$2" project="$3" result
    local -a as_user=() pip_args=()
    if [[ "$service_user" != "$(id -un)" ]]; then
        as_user=(sudo -H -u "$service_user" --)
    fi

    if ! "${as_user[@]}" test -x "$python"; then
        printf 'Python 解释器不存在或服务账号无法执行（%s，%s）。\n' "$service_user" "$python" >&2
        if [[ "$python" == */.venv/bin/python* ]]; then
            gms_print_command "${as_user[@]}" python3 -m venv "${python%/bin/*}"
        else
            printf '请将服务的 ExecStart 指向可执行的 Python 3.10+。\n' >&2
            return 1
        fi
    elif [[ "${python##*/}" =~ ^python(3(\.[0-9]+)?)?$ ]]; then
        result="$(cd / && "${as_user[@]}" "$python" - <<'PY'
import importlib
import sys

if sys.version_info < (3, 10):
    print("Python 版本过低：" + sys.version.split()[0])
    raise SystemExit

checks = (
    ("uvicorn", "uvicorn.config", "HTTP_PROTOCOLS"),
    ("fastapi", "fastapi", "FastAPI"),
    ("starlette", "starlette.responses", "Response"),
    ("pydantic", "pydantic", "BaseModel"),
    ("jinja2", "jinja2", "Environment"),
    ("python-multipart", "python_multipart", "MultipartParser"),
    ("cryptography", "cryptography.fernet", "Fernet"),
    ("aiohttp", "aiohttp", "ClientSession"),
    ("requests", "requests", "Session"),
    ("paramiko", "paramiko", "SSHClient"),
    ("lxml", "lxml.etree", "parse"),
    ("Pillow", "PIL.Image", "open"),
)
failures = []
for package, module, symbol in checks:
    try:
        getattr(importlib.import_module(module), symbol)
    except Exception as error:
        failures.append(f"{package}: {error}")

if failures:
    print("缺失或无法导入的 Python 依赖：\n  " + "\n  ".join(failures))
else:
    print("gms-controller-python-ok")
PY
        )" || {
            printf '无法运行 Python 依赖检查，请检查服务的 ExecStart（%s）。\n' "$python" >&2
            return 1
        }
        [[ "$result" != gms-controller-python-ok ]] || return 0
        if [[ -n "$result" ]]; then
            printf '%s\n' "$result" >&2
        fi
        if [[ "$result" != 缺失或无法导入的* ]]; then
            printf '请将服务的 ExecStart 指向可用的 Python 3.10+（%s）。\n' "$python" >&2
            return 1
        fi
    else
        printf '服务启动解释器不是受支持的 Python（%s）。请检查 ExecStart。\n' "$python" >&2
        return 1
    fi

    [[ "$python" == */.venv/bin/* || -f "${python%/bin/*}/pyvenv.cfg" ]] || pip_args=(--user)
    printf '安装项目依赖后重新执行部署或重启：\n' >&2
    gms_print_command "${as_user[@]}" "$python" -m pip install "${pip_args[@]}" -r "$project/requirements.txt"
    return 1
}

gms_probe_pdf_python() {
    "$@" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) and sys.version_info.releaselevel == "final" and hasattr(sys, "get_int_max_str_digits") else 3)'
}

# Read-only PDF decoder preflight mirroring foundation/document_parser.py:
# GMS_PDF_PYTHON, then <project>/.venv-pdf/bin/python, else the Web service
# interpreter itself, which must be Python 3.11+ with Docling. Prints
# ready|missing|unknown and never installs or changes anything.
gms_pdf_runtime_status() {
    local service_python="$1" service_user="$2" project="$3" decoder configured rc=0
    local -a as_user=()
    if [[ -n "$service_user" && "$service_user" != "$(id -un)" ]]; then
        as_user=(sudo -H -u "$service_user" --)
    fi
    configured="${GMS_PDF_PYTHON:-}"
    [[ -z "$configured" || "$configured" == /* ]] || { printf 'missing\n'; return 0; }
    decoder="${configured:-${project}/.venv-pdf/bin/python}"
    if [[ -z "$configured" && ! -e "$decoder" ]]; then
        # A compiled gms-runtime embeds the parser; its decoder wiring is not in place.
        [[ -n "$service_python" && "${service_python##*/}" != gms-runtime ]] || { printf 'unknown\n'; return 0; }
        decoder="$service_python"
    fi
    "${as_user[@]}" test -x "$decoder" || { printf 'missing\n'; return 0; }
    gms_probe_pdf_python "${as_user[@]}" "$decoder" 2>/dev/null || rc=$?
    case "$rc" in
        0) ;;
        3) printf 'missing\n'; return 0 ;;
        *) printf 'unknown\n'; return 0 ;;
    esac
    if "${as_user[@]}" "$decoder" -c 'import docling.document_converter, rapidocr, onnxruntime; from transformers import AutoImageProcessor' 2>/dev/null; then
        printf 'ready\n'
    else
        printf 'missing\n'
    fi
}
