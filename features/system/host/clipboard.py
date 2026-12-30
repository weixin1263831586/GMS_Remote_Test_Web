"""Host X11/Wayland UTF-8 clipboard bridge for local and remote noVNC desktops.

Ubuntu 22.04/24.04 ship TigerVNC x0vncserver 1.12/1.13 which lacks RFB
clipboard redirection (added in TigerVNC 1.15.0), while x11vnc only supports
ISO-8859-1 Latin-1 CutText and corrupts Chinese/UTF-8 characters. This module
provides a bounded, UTF-8-clean out-of-band clipboard bridge over local X11 or
authorized SSH so copy/paste works seamlessly on every supported VNC engine.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Any

from features.system.host.vnc import VNC_DISPLAY, is_local_host
from foundation.proc.processes import run_local_command


MAX_CLIPBOARD_BYTES = 262_144  # 256 KiB, aligned with TigerVNC MaxCutText default
_CLIPBOARD_TIMEOUT_SECONDS = 3.0
_X11_ERROR_MARKERS = (
    "can't open display",
    "cannot open display",
    "unable to open display",
    "authorization required",
    "no protocol specified",
    "invalid mit-magic-cookie",
    "connection refused",
)
_X11_SESSION_PROCESSES = (
    "X0tigervnc",
    "x0vncserver",
    "x11vnc",
    "gnome-shell",
    "xfce4-session",
    "mate-session",
    "kwin_x11",
)
_TERMINAL_WM_CLASS_MARKERS = (
    "gnome-terminal",
    "terminal",
    "xterm",
    "uxterm",
    "konsole",
    "tilix",
    "terminator",
    "alacritty",
    "kitty",
    "wezterm",
    "urxvt",
    "rxvt",
    "foot",
    "ghostty",
    "kgx",
    "qterminal",
    "sakura",
    "guake",
    "yakuake",
    "tilda",
)
_X11_WINDOW_ID_RE = re.compile(r"0x[0-9a-fA-F]+")


def _probe_proc_x11_env() -> tuple[str, str]:
    """Read DISPLAY and XAUTHORITY from a live desktop/VNC process owned by current UID."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return "", ""
    uid = os.getuid()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            if comm not in _X11_SESSION_PROCESSES:
                continue
            raw_env = (entry / "environ").read_bytes()
        except OSError:
            continue
        found_display = ""
        found_auth = ""
        for item in raw_env.split(b"\x00"):
            if item.startswith(b"DISPLAY="):
                found_display = item[8:].decode("utf-8", errors="ignore").strip()
            elif item.startswith(b"XAUTHORITY="):
                found_auth = item[11:].decode("utf-8", errors="ignore").strip()
        if found_auth and Path(found_auth).is_file():
            return found_display, found_auth
    return "", ""


def _local_x11_env(display: str = VNC_DISPLAY) -> dict[str, str]:
    env = dict(os.environ)
    resolved_display = display or env.get("DISPLAY") or VNC_DISPLAY
    auth = env.get("XAUTHORITY") or ""
    if not auth or not Path(auth).is_file():
        uid = os.getuid()
        candidates = [
            Path.home() / ".Xauthority",
            Path(f"/run/user/{uid}/gdm/Xauthority"),
        ]
        run_user = Path(f"/run/user/{uid}")
        if run_user.is_dir():
            try:
                candidates.extend(sorted(run_user.glob(".mutter-Xwaylandauth.*")))
            except OSError:
                pass
        auth = ""
        for candidate in candidates:
            if candidate.is_file():
                auth = str(candidate)
                break
        if not auth:
            proc_display, proc_auth = _probe_proc_x11_env()
            if proc_auth:
                auth = proc_auth
            if proc_display and not display:
                resolved_display = proc_display
    env["DISPLAY"] = resolved_display
    if auth:
        env["XAUTHORITY"] = auth
    return env


def _select_local_tool() -> str:
    """Prefer xsel (clean background daemonize), then xclip, then wl-clipboard."""
    for tool in ("xsel", "xclip", "wl-paste"):
        if shutil.which(tool):
            return tool
    return ""


def _run_read_cmd(cmd: list[str], env: dict[str, str], timeout: float) -> tuple[bool, bytes, str]:
    """Run one clipboard read command and return (ok, stdout, error_text)."""
    result = run_local_command(
        cmd,
        timeout=timeout,
        env=env,
        text=False,
        max_output_chars=MAX_CLIPBOARD_BYTES,
    )
    if result.timed_out:
        return False, b"", "timeout"
    if not result.ok:
        err_text = (result.stderr_bytes or b"").decode("utf-8", errors="replace").strip() or result.stderr
        return False, b"", err_text
    return True, result.stdout_bytes[:MAX_CLIPBOARD_BYTES], ""


def _is_x11_error(err_text: str) -> bool:
    lowered = err_text.lower()
    return any(marker in lowered for marker in _X11_ERROR_MARKERS)


def _read_local_selection(tool: str, env: dict[str, str], selection: str, timeout: float) -> tuple[bool, str, str]:
    """Read UTF-8 text from an X11/Wayland selection ('clipboard' or 'primary')."""
    if tool == "xsel":
        cmds = [["xsel", "-ob" if selection == "clipboard" else "-op"]]
    elif tool == "xclip":
        cmds = [
            ["xclip", "-selection", selection, "-t", "UTF8_STRING", "-o"],
            ["xclip", "-selection", selection, "-o"],
        ]
    else:
        cmds = [
            ["wl-paste", "--no-newline"]
            if selection == "clipboard"
            else ["wl-paste", "--primary", "--no-newline"]
        ]
    last_err = ""
    for cmd in cmds:
        ok, raw, err_text = _run_read_cmd(cmd, env, timeout)
        if ok:
            return True, raw.decode("utf-8", errors="replace"), ""
        last_err = err_text
        if err_text == "timeout" or _is_x11_error(err_text):
            return False, "", err_text
    return True, "", last_err


def _is_local_active_window_terminal(env: dict[str, str]) -> bool:
    """Return True when the focused X11 window is a terminal emulator."""
    if not shutil.which("xprop"):
        return False
    ok, root_out, _ = _run_read_cmd(["xprop", "-root", "_NET_ACTIVE_WINDOW"], env, 0.8)
    if not ok:
        return False
    match = _X11_WINDOW_ID_RE.search(root_out.decode("utf-8", errors="ignore"))
    if not match:
        return False
    wid = match.group(0)
    if wid.lower() in {"0x0", "0x00"}:
        return False
    ok, cls_out, _ = _run_read_cmd(["xprop", "-id", wid, "WM_CLASS"], env, 0.8)
    if not ok:
        return False
    lowered = cls_out.decode("utf-8", errors="ignore").lower()
    return any(marker in lowered for marker in _TERMINAL_WM_CLASS_MARKERS)


def _write_local_selection(
    tool: str,
    env: dict[str, str],
    selection: str,
    raw: bytes,
    timeout: float,
) -> tuple[bool, int | None, str]:
    """Write UTF-8 bytes into a local X11/Wayland selection ('clipboard' or 'primary')."""
    if tool == "xsel":
        cmd = ["xsel", "-ib" if selection == "clipboard" else "-ip"]
    elif tool == "xclip":
        # Redirect stdout/stderr to DEVNULL so xclip's background selection
        # owner does not inherit open pipes and stall subprocess.run().
        cmd = ["xclip", "-selection", selection, "-i"]
    else:
        cmd = ["wl-copy"] if selection == "clipboard" else ["wl-copy", "--primary"]
    # Redirect stdout/stderr to DEVNULL so xclip's background selection
    # owner does not inherit open pipes and stall bounded command completion.
    result = run_local_command(
        cmd,
        timeout=timeout,
        env=env,
        input_data=raw,
        text=False,
        discard_output=True,
    )
    if result.timed_out:
        return False, None, "timeout"
    if result.code < 0 and result.stderr:
        return False, None, result.stderr
    return result.ok, result.code, ""


def read_local_clipboard(
    display: str = VNC_DISPLAY,
    *,
    include_primary: bool = False,
    sync_terminal_primary: bool = False,
) -> dict[str, Any]:
    """Read UTF-8 text from the local desktop CLIPBOARD (and optionally PRIMARY) selection."""
    tool = _select_local_tool()
    if not tool:
        return {
            "success": False,
            "error": "主机未安装 xsel 或 xclip，无法读取桌面剪贴板（请安装: sudo apt-get install -y xclip）",
        }
    env = _local_x11_env(display)
    ok, text, err_text = _read_local_selection(tool, env, "clipboard", _CLIPBOARD_TIMEOUT_SECONDS)
    if not ok:
        if err_text == "timeout":
            return {"success": False, "error": "读取主机桌面剪贴板超时"}
        if _is_x11_error(err_text):
            return {
                "success": False,
                "error": f"无法连接主机 X11 桌面 ({env.get('DISPLAY', '')}): {err_text}",
            }
        return {"success": False, "error": f"读取主机桌面剪贴板失败: {err_text}"}
    result: dict[str, Any] = {
        "success": True,
        "text": text,
        "engine": tool,
    }
    promoted = False
    if sync_terminal_primary and _is_local_active_window_terminal(env):
        p_ok, primary_text, _ = _read_local_selection(tool, env, "primary", 1.0)
        if p_ok and primary_text and primary_text != text:
            _write_local_selection(tool, env, "clipboard", primary_text.encode("utf-8"), 1.5)
            result["text"] = primary_text
            result["primary"] = primary_text
            result["promoted_from_primary"] = True
            promoted = True
        elif include_primary:
            result["primary"] = primary_text if p_ok else ""
    if include_primary and not promoted and "primary" not in result:
        p_ok, primary_text, _ = _read_local_selection(tool, env, "primary", 1.0)
        result["primary"] = primary_text if p_ok else ""
    return result


def write_local_clipboard(text: str, display: str = VNC_DISPLAY) -> dict[str, Any]:
    """Write UTF-8 text into the local desktop CLIPBOARD selection."""
    raw = str(text or "").encode("utf-8")
    if len(raw) > MAX_CLIPBOARD_BYTES:
        return {
            "success": False,
            "error": f"剪贴板内容超过上限（{MAX_CLIPBOARD_BYTES // 1024} KiB）",
        }
    tool = _select_local_tool()
    if not tool:
        return {
            "success": False,
            "error": "主机未安装 xsel 或 xclip，无法写入桌面剪贴板（请安装: sudo apt-get install -y xclip）",
        }
    env = _local_x11_env(display)
    ok, returncode, err_text = _write_local_selection(
        tool, env, "clipboard", raw, _CLIPBOARD_TIMEOUT_SECONDS
    )
    if not ok:
        if err_text == "timeout":
            return {"success": False, "error": "写入主机桌面剪贴板超时"}
        if err_text:
            return {"success": False, "error": f"写入主机桌面剪贴板失败: {err_text}"}
        return {
            "success": False,
            "error": (
                f"写入主机桌面剪贴板失败 (exit={returncode}, "
                f"DISPLAY={env.get('DISPLAY', '')})"
            ),
        }
    # Best-effort mirror to X11 PRIMARY selection so middle-click and legacy terminals also paste.
    if tool in {"xsel", "xclip"}:
        _write_local_selection(tool, env, "primary", raw, 1.0)
    return {"success": True, "bytes": len(raw), "engine": tool}


def _parse_ssh_host(host: str) -> tuple[str, str]:
    raw = str(host or "").strip()
    if "@" in raw:
        user, hostname = raw.split("@", 1)
        return user.strip(), hostname.strip()
    return "", raw


def _remote_x11_prefix(ubuntu_user: str, display: str = VNC_DISPLAY) -> str:
    quoted_display = shlex.quote(display or VNC_DISPLAY)
    auth_probe = (
        'if [ -z "${XAUTHORITY:-}" ] || [ ! -f "${XAUTHORITY:-}" ]; then '
        'if [ -f "$HOME/.Xauthority" ]; then export XAUTHORITY="$HOME/.Xauthority"; '
        'elif [ -f "/run/user/$(id -u)/gdm/Xauthority" ]; then '
        'export XAUTHORITY="/run/user/$(id -u)/gdm/Xauthority"; fi; fi; '
    )
    if ubuntu_user:
        quoted_auth = shlex.quote(f"/home/{ubuntu_user}/.Xauthority")
        return (
            f"export DISPLAY={quoted_display}; "
            f"[ -f {quoted_auth} ] && export XAUTHORITY={quoted_auth}; "
            + auth_probe
        )
    return f"export DISPLAY={quoted_display}; " + auth_probe


def _decode_clipboard_b64(encoded: str) -> tuple[bool, str]:
    """Decode bounded UTF-8 clipboard text from ASCII base64 without crashing on noise."""
    cleaned = encoded.strip()
    if not cleaned:
        return True, ""
    try:
        decoded = base64.b64decode(cleaned.encode("ascii"), validate=False)[:MAX_CLIPBOARD_BYTES]
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False, ""
    return True, decoded.decode("utf-8", errors="replace")


def read_host_clipboard(
    ssh_manager: Any,
    host: str,
    password: str = "",
    *,
    display: str = VNC_DISPLAY,
    include_primary: bool = False,
    sync_terminal_primary: bool = False,
) -> dict[str, Any]:
    """Read UTF-8 clipboard from either the local host or an authorized SSH host."""
    user, hostname = _parse_ssh_host(host)
    if is_local_host(hostname):
        return read_local_clipboard(
            display=display,
            include_primary=include_primary,
            sync_terminal_primary=sync_terminal_primary,
        )
    ssh_cfg = {"hostname": hostname, "username": user, "password": password}
    ssh = ssh_manager.get_connection(ssh_cfg)
    if not ssh:
        return {"success": False, "error": "SSH连接失败"}
    try:
        prefix = _remote_x11_prefix(user, display=display)
        if sync_terminal_primary:
            prefix += (
                "if command -v xprop >/dev/null 2>&1; then "
                "wid=$(xprop -root _NET_ACTIVE_WINDOW 2>/dev/null | grep -oE '0x[0-9a-fA-F]+' | head -n1); "
                "if [ -n \"$wid\" ] && [ \"$wid\" != \"0x0\" ]; then "
                "cls=$(xprop -id \"$wid\" WM_CLASS 2>/dev/null | tr '[:upper:]' '[:lower:]'); "
                "case \"$cls\" in *terminal*|*xterm*|*konsole*|*tilix*|*alacritty*|*kitty*|*wezterm*|*rxvt*|*ghostty*|*kgx*) "
                "if command -v xsel >/dev/null 2>&1; then "
                "if [ -n \"$(xsel -op 2>/dev/null | head -c 1)\" ]; then xsel -op 2>/dev/null | xsel -ib >/dev/null 2>&1 || true; fi; "
                "elif command -v xclip >/dev/null 2>&1; then "
                "if [ -n \"$( (xclip -selection primary -t UTF8_STRING -o 2>/dev/null || xclip -selection primary -o 2>/dev/null) | head -c 1)\" ]; then "
                "(xclip -selection primary -t UTF8_STRING -o 2>/dev/null || xclip -selection primary -o 2>/dev/null) | xclip -selection clipboard -i >/dev/null 2>&1 || true; fi; "
                "fi ;; esac; "
                "fi; fi; "
            )
        if include_primary:
            cmd = (
                prefix
                + "if command -v xsel >/dev/null 2>&1; then "
                + "(xsel -ob 2>/dev/null || true) | base64 -w0; "
                + "printf '\\n__PRIMARY__\\n'; "
                + "(xsel -op 2>/dev/null || true) | base64 -w0; "
                + "elif command -v xclip >/dev/null 2>&1; then "
                + "(xclip -selection clipboard -t UTF8_STRING -o 2>/dev/null || xclip -selection clipboard -o 2>/dev/null || true) | base64 -w0; "
                + "printf '\\n__PRIMARY__\\n'; "
                + "(xclip -selection primary -t UTF8_STRING -o 2>/dev/null || xclip -selection primary -o 2>/dev/null || true) | base64 -w0; "
                + "else echo '__NO_CLIPBOARD_TOOL__'; fi"
            )
        else:
            cmd = (
                prefix
                + "if command -v xsel >/dev/null 2>&1; then "
                + "(xsel -ob 2>/dev/null || true) | base64 -w0; "
                + "elif command -v xclip >/dev/null 2>&1; then "
                + "(xclip -selection clipboard -t UTF8_STRING -o 2>/dev/null || xclip -selection clipboard -o 2>/dev/null || true) | base64 -w0; "
                + "else echo '__NO_CLIPBOARD_TOOL__'; fi"
            )
        res = ssh_manager.execute_command(ssh, cmd, timeout=5)
        if not res.ok:
            return {"success": False, "error": res.stderr or "读取远端桌面剪贴板失败"}
        out = (res.stdout or "").strip()
        if out == "__NO_CLIPBOARD_TOOL__":
            return {
                "success": False,
                "error": "远端主机未安装 xsel 或 xclip，无法读取桌面剪贴板",
            }
        if include_primary and "__PRIMARY__" in out:
            clip_b64, primary_b64 = out.split("__PRIMARY__", 1)
            clip_ok, clip_text = _decode_clipboard_b64(clip_b64)
            primary_ok, primary_text = _decode_clipboard_b64(primary_b64)
            if not clip_ok or not primary_ok:
                return {"success": False, "error": "远端桌面剪贴板返回了无法解析的数据"}
            return {
                "success": True,
                "text": clip_text,
                "primary": primary_text,
                "engine": "ssh",
            }
        if not out:
            result: dict[str, Any] = {"success": True, "text": "", "engine": "ssh"}
            if include_primary:
                result["primary"] = ""
            return result
        ok_dec, text_dec = _decode_clipboard_b64(out)
        if not ok_dec:
            return {"success": False, "error": "远端桌面剪贴板返回了无法解析的数据"}
        result = {
            "success": True,
            "text": text_dec,
            "engine": "ssh",
        }
        if include_primary:
            result["primary"] = ""
        return result
    finally:
        ssh_manager.return_connection(ssh)


def write_host_clipboard(
    ssh_manager: Any,
    host: str,
    password: str,
    text: str,
    *,
    display: str = VNC_DISPLAY,
) -> dict[str, Any]:
    """Write UTF-8 clipboard to either the local host or an authorized SSH host."""
    raw = str(text or "").encode("utf-8")
    if len(raw) > MAX_CLIPBOARD_BYTES:
        return {
            "success": False,
            "error": f"剪贴板内容超过上限（{MAX_CLIPBOARD_BYTES // 1024} KiB）",
        }
    user, hostname = _parse_ssh_host(host)
    if is_local_host(hostname):
        return write_local_clipboard(text, display=display)
    ssh_cfg = {"hostname": hostname, "username": user, "password": password}
    ssh = ssh_manager.get_connection(ssh_cfg)
    if not ssh:
        return {"success": False, "error": "SSH连接失败"}
    try:
        prefix = _remote_x11_prefix(user, display=display)
        encoded = base64.b64encode(raw).decode("ascii")
        cmd = (
            prefix
            + "if command -v xsel >/dev/null 2>&1; then "
            + f"printf %s {shlex.quote(encoded)} | base64 -d | xsel -ib >/dev/null 2>&1 && "
            + f"(printf %s {shlex.quote(encoded)} | base64 -d | xsel -ip >/dev/null 2>&1 || true); "
            + "elif command -v xclip >/dev/null 2>&1; then "
            + f"printf %s {shlex.quote(encoded)} | base64 -d | xclip -selection clipboard -i >/dev/null 2>&1 && "
            + f"(printf %s {shlex.quote(encoded)} | base64 -d | xclip -selection primary -i >/dev/null 2>&1 || true); "
            + "else exit 127; fi"
        )
        res = ssh_manager.execute_command(ssh, cmd, timeout=5)
        if not res.ok:
            if res.code == 127:
                return {
                    "success": False,
                    "error": "远端主机未安装 xsel 或 xclip，无法写入桌面剪贴板",
                }
            return {"success": False, "error": res.stderr or "写入远端桌面剪贴板失败"}
        return {"success": True, "bytes": len(raw), "engine": "ssh"}
    finally:
        ssh_manager.return_connection(ssh)
