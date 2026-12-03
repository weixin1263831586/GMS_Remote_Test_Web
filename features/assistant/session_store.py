"""私人助理 会话持久化：恢复锚点 + 脱敏对话记录。

两层持久化职责不同：
- 锚点（``agent_sessions.json``）：会话元数据 + 活跃运行关联，供
  Controller 重启后续接监控，不含消息正文；
- 对话记录（``agent_transcripts/<session_id>.json``）：每会话一文件的
  脱敏 messages/steps 历史，供重启后恢复对话正文。消息进入会话时
  已经 ``display_record`` 脱敏，落盘不新增敏感面；不落盘
  asyncio.Task、pending_plan 或凭据。两者都原子替换、0600、按 TTL
  清扫，量级 = 会话数，与 ``data/security_audit.json`` 等既有运行时
  文件同级。
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any

from foundation.private_config import write_atomic_bytes, write_atomic_text


_LOCK = threading.Lock()
_MAX_RECORDS = 256
# 对话记录裁剪上限：记录是恢复用途的 UI 历史，不是审计日志，超限裁最旧。
_MAX_TRANSCRIPT_MESSAGES = 200
_MAX_TRANSCRIPT_STEPS = 300
# 会话 ID 一律是 uuid4；落盘文件名只接受该形态，阻断路径注入。
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# 恢复锚点只保留运行关联；消息与步骤由独立脱敏记录恢复，待确认计划不恢复。
_SESSION_ANCHOR_FIELDS = (
    "session_id",
    "client_id",
    "owner_id",
    "title",
    "status",
    "created_at",
    "updated_at",
    "active_run",
    "workspace_context",
)


def default_sessions_path() -> Path:
    from foundation.config import settings

    data_dir = settings.data_root / "assistant"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "agent_sessions.json"


def default_transcripts_dir() -> Path:
    from foundation.config import settings

    data_dir = settings.data_root / "assistant" / "agent_transcripts"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def _normalize_active_run(active_run: Any) -> dict[str, Any] | None:
    if not isinstance(active_run, dict):
        return None
    # 恢复锚点只需要关联 ID 与阶段；plan 里可能带 pre_actions 密码，
    # 明确剥离，不落盘。
    return {
        key: active_run.get(key)
        for key in (
            "cluster_job_id",
            "automation_run_id",
            "redmine_run_id",
            "redmine_issue_id",
            "redmine_step_id",
            "monitor_token",
            "attempt_id",
            "worker_id",
            "baseline_report_timestamp",
            "started_at",
        )
        if active_run.get(key)
    } or None


def session_anchor(session: dict[str, Any]) -> dict[str, Any]:
    """Extract the persistence anchor from a live session dict."""
    anchor: dict[str, Any] = {}
    for key in _SESSION_ANCHOR_FIELDS:
        if key == "active_run":
            anchor[key] = _normalize_active_run(session.get("active_run"))
        elif key == "workspace_context":
            workspace = session.get("workspace_context")
            anchor[key] = {k: v for k, v in (workspace or {}).items() if isinstance(v, (str, int, float, bool))}
        elif session.get(key):
            anchor[key] = session[key]
    return anchor


def load_anchors(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load persisted anchors; tolerate truncation/corruption (best effort)."""
    target = Path(path) if path else default_sessions_path()
    anchors = _read_store_unlocked(target)
    return {
        str(sid): anchor
        for sid, anchor in anchors.items()
        if isinstance(anchor, dict) and anchor.get("session_id")
    }


def save_anchor(session: dict[str, Any], path: Path | str | None = None) -> None:
    """Merge one session's anchor into the store atomically."""
    if session.get("discarded"):
        return
    anchor = session_anchor(session)
    session_id = str(anchor.get("session_id") or "")
    owner = anchor.get("owner_id")
    if not session_id or not owner:
        raise ValueError("Missing session or anchor owner")
    target = Path(path) if path else default_sessions_path()
    with _LOCK, _store_file_lock(target):
        anchors = _read_store_unlocked(target)
        if session_id in anchors:
            existing = anchors[session_id]
            if not isinstance(existing, dict) or existing.get("owner_id") != owner:
                raise ValueError("Session anchor owner mismatch")
        anchors[session_id] = anchor
        _write_store_unlocked(target, anchors)


def drop_anchor(session_id: str, path: Path | str | None = None, *, owner_id: str) -> None:
    """Remove an anchor after the session is cancelled/expired cleanly."""
    target = Path(path) if path else default_sessions_path()
    with _LOCK, _store_file_lock(target):
        anchors = _read_store_unlocked(target)
        existing = anchors.get(session_id)
        if not owner_id or not isinstance(existing, dict) or existing.get("owner_id") != owner_id:
            return
        anchors.pop(session_id, None)
        _write_store_unlocked(target, anchors)


@contextlib.contextmanager
def _store_file_lock(target: Path):
    """Cross-process advisory lock for the anchor store.

    ``_LOCK`` 只保证单进程内互斥；多 Uvicorn Worker 进程并发执行
    「读入 → 更新 → 替换」时会发生后写覆盖先写。
    与 ``foundation/security_audit.py`` 同款 ``fcntl.flock`` 侧车锁，
    使读改写序列在部署内的多个进程之间串行化。文件锁本身不保护
    ``load_anchors()`` 的纯读路径——``os.replace`` 原子替换保证读者
    看到完整的新旧文件之一。
    """
    lock_path = target.with_suffix(".json.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_store_unlocked(target: Path | str) -> dict[str, dict[str, Any]]:
    target = Path(target)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    sessions = raw.get("sessions") if isinstance(raw, dict) else None
    if not isinstance(sessions, dict):
        return {}
    return sessions
def _write_store_unlocked(target: Path, anchors: dict[str, dict[str, Any]]) -> None:
    # 超量时按 updated_at 淘汰最旧的锚点，防止长期运行无限增长。
    if len(anchors) > _MAX_RECORDS:
        ranked = sorted(
            anchors.items(),
            key=lambda item: str(item[1].get("updated_at") or ""),
            reverse=True,
        )
        anchors = dict(ranked[:_MAX_RECORDS])
    payload = json.dumps(
        {"version": 1, "sessions": anchors},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    write_atomic_text(target, payload)



def save_transcript(session: dict[str, Any], directory: Path | str | None = None) -> None:
    """Persist one session's redacted chat history (messages + steps)."""
    if session.get("discarded"):
        return
    session_id = str(session.get("session_id") or "")
    # 未注册到客户端的临时会话（纯计算/测试裸字典）没有属主，不落盘。
    if not session.get("client_id") or not session.get("owner_id") or not _SESSION_ID_RE.match(session_id):
        return
    messages = session.get("messages") or []
    steps = session.get("steps") or []
    if not messages and not steps:
        return
    workspace = session.get("workspace_context")
    record = {
        "version": 1,
        "session_id": session_id,
        "client_id": session.get("client_id") or "",
        "owner_id": session.get("owner_id") or "",
        "title": session.get("title") or "",
        "status": session.get("status") or "idle",
        # pending_plan 含 pre_actions 密码，明确不落盘；重启后待确认计划失效。
        "workspace_context": {
            k: v for k, v in (workspace or {}).items()
            if isinstance(v, (str, int, float, bool))
        },
        "created_at": session.get("created_at") or "",
        "updated_at": session.get("updated_at") or "",
        "messages": messages[-_MAX_TRANSCRIPT_MESSAGES:],
        "steps": steps[-_MAX_TRANSCRIPT_STEPS:],
    }
    target = (Path(directory) if directory else default_transcripts_dir()) / f"{session_id}.json"
    with _LOCK, _store_file_lock(target.parent / "transcripts.json"):
        previous = load_transcript(session_id, target.parent) or {}
        # Never overwrite a different owner's transcript, including legacy
        # records without a verified owner. Keep such data for offline audit.
        if previous and (not record["owner_id"] or previous.get("owner_id") != record["owner_id"]):
            return
        if previous and record["owner_id"] == previous.get("owner_id"):
            feedback = {item.get("id"): flag for item in previous.get("messages", [])
                        if (flag := (item.get("data") or {}).get("answer_feedback"))}
            record["messages"] = [
                {**item, "data": {**(item.get("data") or {}), "answer_feedback": feedback[item.get("id")]}}
                if item.get("id") in feedback else item for item in record["messages"]]
        write_atomic_text(target, json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def load_transcripts(directory: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load all persisted transcripts (best effort; corrupt files skipped)."""
    root = Path(directory) if directory else default_transcripts_dir()
    transcripts: dict[str, dict[str, Any]] = {}
    try:
        files = list(root.glob("*.json"))
    except OSError:
        return transcripts
    for path in files:
        if not _SESSION_ID_RE.match(path.stem):
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and record.get("session_id"):
            transcripts[str(record["session_id"])] = record
    return transcripts


def load_transcript(session_id: str, directory: Path | str | None = None) -> dict[str, Any] | None:
    if not _SESSION_ID_RE.match(session_id or ""):
        return None
    root = Path(directory) if directory else default_transcripts_dir()
    try:
        record = json.loads((root / f"{session_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("session_id") else None


def save_answer_feedback(session_id, message_id, *, owner, feedback):
    """Update only a visible answer's review label under the transcript lock."""
    if not _SESSION_ID_RE.fullmatch(session_id or ""):
        return None
    root = default_transcripts_dir()
    with _LOCK, _store_file_lock(root / "transcripts.json"):
        record = load_transcript(session_id, root)
        if not record:
            return None
        if not owner or record.get("owner_id") != owner:
            return None
        for message in record.get("messages") or []:
            if message.get("id") != message_id or message.get("role") != "assistant":
                continue
            data = message.get("data") or {}
            if not (data.get("knowledge_route") or data.get("gms_policy_lookup") or data.get("redmine_analysis_final")):
                return None
            retained = data.get("answer_feedback") or {}
            if retained.get("reason") == feedback["reason"]:
                return retained
            message["data"] = {**data, "answer_feedback": feedback}
            write_atomic_text(root / f"{session_id}.json", json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            return feedback
    return None


_IMAGE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_SESSION_IMAGE_BYTES = 64 * 1024 * 1024


def _image_directory(session_id: str, directory=None) -> Path:
    if not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("Invalid session ID")
    root = Path(directory) if directory else default_transcripts_dir()
    return root / session_id


def _image_owner_key(owner: str) -> str:
    return hashlib.sha256(owner.encode("utf-8")).hexdigest()


def save_session_images(session: dict, images: list[str]) -> list[dict]:
    """Store normalized images privately; transcript contains references only."""
    owner = str(session.get("owner_id") or "")
    if not owner:
        raise ValueError("Missing image owner")
    root = _image_directory(session["session_id"])
    decoded = []
    for value in images:
        prefix, payload = value.split(",", 1)
        mime = {"data:image/png;base64": "image/png", "data:image/jpeg;base64": "image/jpeg"}[prefix]
        decoded.append((mime, base64.b64decode(payload, validate=True)))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sum(p.stat().st_size for p in root.iterdir() if p.is_file()) + sum(
            len(raw) for _, raw in decoded) > _MAX_SESSION_IMAGE_BYTES:
        raise ValueError("会话图片存储已达 64 MB 上限，请新建会话")
    result = []
    created = []
    try:
        for mime, raw in decoded:
            image_id = uuid.uuid4().hex
            extension = "png" if mime == "image/png" else "jpg"
            target = root / f"{_image_owner_key(owner)}-{image_id}.{extension}"
            write_atomic_bytes(target, raw)
            created.append(target)
            result.append({"id": image_id, "mime": mime})
    except BaseException:
        for target in created:
            with contextlib.suppress(OSError):
                target.unlink()
        raise
    return result


def read_session_image(session: dict, image_id: str, owner: str) -> tuple[bytes, str] | None:
    """Read only images referenced by the requested owner's user messages."""
    if not owner or not _IMAGE_ID_RE.fullmatch(image_id):
        return None
    if owner != str(session.get("owner_id") or ""):
        return None
    for message in session.get("messages", []):
        if message.get("role") != "user":
            continue
        for image in (message.get("data") or {}).get("image_attachments", []):
            if image.get("id") != image_id:
                continue
            mime = image.get("mime")
            if mime not in {"image/png", "image/jpeg"}:
                return None
            extension = "png" if mime == "image/png" else "jpg"
            try:
                path = _image_directory(session["session_id"]) / f"{_image_owner_key(owner)}-{image_id}.{extension}"
                return path.read_bytes(), mime
            except (OSError, ValueError):
                return None
    return None


def drop_transcript(session_id: str, directory: Path | str | None = None, *, owner_id: str) -> None:
    """Remove the retained record only for its verified owner."""
    if not owner_id or not _SESSION_ID_RE.fullmatch(session_id or ""):
        return
    root = Path(directory) if directory else default_transcripts_dir()
    with _LOCK, _store_file_lock(root / "transcripts.json"):
        record = load_transcript(session_id, root)
        if not record or record.get("owner_id") != owner_id:
            return
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(_image_directory(session_id, root))
        (root / f"{session_id}.json").unlink(missing_ok=True)
