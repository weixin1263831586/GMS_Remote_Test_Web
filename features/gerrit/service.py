"""Gerrit query and aggregation helpers."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import ssl
from typing import Any
from urllib.parse import quote, urlencode

import aiohttp

from features.gerrit.config import MAX_QUERY_PAGE_SIZE
from foundation.outbound import ResolvedOutboundTarget, UnsafeOutboundURL, resolve_outbound_target
from foundation.outbound_aiohttp import pinned_http_session
from foundation.runtime_env import env_get


def resolve_gerrit_target(url: str) -> ResolvedOutboundTarget:
    """Resolve an outbound target using the operator's private-host allowlist."""
    return resolve_outbound_target(
        url,
        allowed_private_hosts={
            host.strip().lower().rstrip('.')
            for host in env_get('GMS_GERRIT_ALLOWED_HOSTS', '').split(',')
            if host.strip()
        },
    )


# Immutable identity of a Gerrit patch set. Only a full commit object id may
# bind a patch set to source code; a branch name, a "current" alias or a short
# SHA is not provenance.
PATCHSET_EVIDENCE_KIND = "gerrit_patchset"
_COMMIT_RE = re.compile(r"\A(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
_PATCHSET_RE = re.compile(r"\A[0-9]{1,9}\Z")


class GerritSourceError(Exception):
    """A patch set cannot be resolved to an immutable source identity.

    ``status_code`` follows the shared error table: 422 for a request that
    cannot name a patch set, 409 for an identity that contradicts itself, 502
    for a transport that could not answer.
    """

    def __init__(self, message: str, *, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


def _patchset_number(value: Any) -> str:
    text = str(value or "").strip()
    return text if _PATCHSET_RE.fullmatch(text) else ""


def _change_identity(change: dict[str, Any]) -> dict[str, str]:
    """Project/branch/change of one change row, or fail closed."""
    number = str(change.get("_number") or change.get("number") or "").strip()
    project = str(change.get("project") or "").strip()
    branch = str(change.get("branch") or "").strip()
    if not number or not number.isdigit() or not project or not branch:
        raise GerritSourceError(
            "Gerrit 变更缺少 number/project/branch，无法作为可信来源", status_code=502
        )
    return {
        "change_id": number,
        "change_key": str(change.get("change_id") or change.get("id") or "").strip()[:120],
        "project": project[:255],
        "branch": branch[:255],
        "status": str(change.get("status") or "").strip()[:32],
    }


def _revisions_by_patchset(change: dict[str, Any]) -> dict[str, str]:
    """Map patch set number -> commit for every revision the answer carries."""
    revisions: dict[str, str] = {}
    for sha, revision in (change.get("revisions") or {}).items():
        if not isinstance(revision, dict):
            continue
        number = _patchset_number(revision.get("_number"))
        commit = str(sha or revision.get("commit") or "")
        if number and _COMMIT_RE.match(commit):
            revisions[number] = commit.lower()
    for item in change.get("allPatchSets") or []:
        if not isinstance(item, dict):
            continue
        number = _patchset_number(item.get("number"))
        commit = str(item.get("revision") or "")
        if number and _COMMIT_RE.match(commit):
            revisions.setdefault(number, commit.lower())
    return revisions


def patchset_source_payload(
    change: dict[str, Any], *, patchset: str = "", source: str = ""
) -> dict[str, Any]:
    """Resolve one patch set of a Gerrit change answer to an immutable identity.

    ``patchset`` empty means "the change's current patch set": that is still
    resolved to a commit, but the payload records ``patchset_explicit: false``
    so a consumer can tell a pinned review from a moving one.
    """
    identity = _change_identity(change)
    wanted = _patchset_number(patchset)
    revisions = _revisions_by_patchset(change)
    current = str(change.get("current_revision") or "").strip().lower()
    current_item = change.get("currentPatchSet") or {}
    if isinstance(current_item, dict) and not current:
        current = str(current_item.get("revision") or "").strip().lower()
    if not wanted:
        wanted = _patchset_number(
            current_item.get("number") if isinstance(current_item, dict) else ""
        )
    if not wanted and current:
        # REST answers name the current revision rather than a patch set
        # number; the number is the revision entry the same answer carries.
        wanted = _patchset_number(((change.get("revisions") or {}).get(current) or {}).get("_number"))
    if not wanted:
        # A change without a current patch set (draft/abandoned) has no source
        # identity to hand out.
        raise GerritSourceError(
            f"Gerrit 变更 {identity['change_id']} 没有可解析的 patch set", status_code=422
        )
    commit = revisions.get(wanted, "")
    if not commit and wanted and current and current_item:
        if _patchset_number(current_item.get("number")) == wanted:
            commit = current
    if not _COMMIT_RE.match(commit or ""):
        raise GerritSourceError(
            f"Gerrit 变更 {identity['change_id']} 的 patch set {wanted} 未返回完整 commit",
            status_code=422,
        )
    return {
        "evidence_kind": PATCHSET_EVIDENCE_KIND,
        **identity,
        "patchset": wanted,
        "patchset_explicit": bool(_patchset_number(patchset)),
        "commit": commit.lower(),
        "commit_is_current": commit.lower() == current if current else False,
        "source": source,
        "reproducible": True,
        "coverage_complete": True,
    }


def compare_patchset_source(payload: dict[str, Any], *, commit: str = "", change_id: str = "") -> dict[str, Any]:
    """Check a claimed commit/change against a resolved patch set identity.

    A claimed commit that differs is a conflict; a claim that is absent is not
    evidence of anything, so it simply does not confirm the binding.
    """
    if str(payload.get("evidence_kind") or "") != PATCHSET_EVIDENCE_KIND:
        raise GerritSourceError("不是 Gerrit patch set 证据", status_code=422)
    claimed_commit = str(commit or "").strip().lower()
    claimed_change = str(change_id or "").strip()
    if claimed_change and claimed_change != str(payload.get("change_id") or ""):
        raise GerritSourceError(
            f"Gerrit 变更不一致（请求 {claimed_change}，来源 {payload.get('change_id')}）",
            status_code=409,
        )
    if claimed_commit and claimed_commit != str(payload.get("commit") or ""):
        raise GerritSourceError(
            f"Gerrit patch set {payload.get('patchset')} 的 commit 与请求不一致"
            f"（来源 {payload.get('commit')}，请求 {claimed_commit}）",
            status_code=409,
        )
    return {
        "verified": bool(claimed_commit) or bool(claimed_change),
        "change_id": payload.get("change_id", ""),
        "patchset": payload.get("patchset", ""),
        "commit": payload.get("commit", ""),
        "missing": [] if claimed_commit else ["claimed commit"],
    }


async def post_gerrit_review(
    cfg: dict[str, Any],
    *,
    change_id: str,
    patchset: str = "",
    message: str = "",
    verified: int | None = None,
    expected_commit: str = "",
) -> dict[str, Any]:
    """Publish one ATS review using configured REST, then SSH fallback.

    When the caller names a patch set, it is resolved to its commit first: a
    review (and in particular a Verified vote) must land on a revision the
    Controller can identify afterwards. An unresolvable patch set returns
    ``sent: false`` with the reason instead of voting on a moving target.
    """
    if not str(change_id or "").strip():
        return {"sent": False, "error": "Gerrit change id is missing"}
    if expected_commit and not str(patchset or "").strip():
        return {"sent": False, "error": "Gerrit review with a pinned commit requires a Patchset"}
    pinned: dict[str, Any] = {}
    revision = str(patchset or "current")
    if str(patchset or "").strip():
        try:
            pinned = await resolve_patchset_source(
                cfg, change_id=str(change_id), patchset=str(patchset),
            )
            if expected_commit:
                compare_patchset_source(pinned, commit=expected_commit)
        except GerritSourceError as exc:
            return {"sent": False, "error": f"Gerrit patch set 来源不可信：{exc}"}
        revision = str(pinned["patchset"])
    rest_error = ""
    if cfg.get("base_url") and cfg.get("rest_username") and cfg.get("rest_password"):
        result = await _post_gerrit_review_rest(
            cfg,
            change_id=str(change_id),
            revision=revision,
            message=message,
            verified=verified,
        )
        if result.get("sent"):
            return {**result, **_patchset_fields(pinned)}
        rest_error = str(result.get("error") or "")
    if cfg.get("ssh_host"):
        result = await _post_gerrit_review_ssh(
            cfg,
            change_id=str(change_id),
            patchset=revision if str(patchset or "").strip() else "",
            message=message,
            verified=verified,
        )
        if rest_error:
            result["rest_error"] = rest_error
        return {**result, **_patchset_fields(pinned)}
    return {
        "sent": False,
        "error": rest_error or "Gerrit review transport is not configured",
    }


def _patchset_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Source identity of the patch set a review was published to."""
    if not payload:
        return {}
    return {
        "patchset": payload.get("patchset", ""),
        "patchset_commit": payload.get("commit", ""),
        "patchset_source": payload.get("source", ""),
    }


def _rest_ssl(cfg: dict[str, Any]):
    """REST outbound TLS 策略。

    默认校验证书（与 Basic Auth 配套，防 MITM 凭据泄露）；自签内网
    Gerrit 经 ``rest_ca_cert`` 提供私有 CA。仅当已保存配置显式写
    ``rest_verify_ssl=false`` 时才兼容关闭（新配置默认 True）。
    """
    if not bool(cfg.get("rest_verify_ssl", True)):
        return False
    ca_cert = str(cfg.get("rest_ca_cert") or "").strip()
    if ca_cert:
        return ssl.create_default_context(cafile=ca_cert)
    return True


async def _post_gerrit_review_rest(
    cfg: dict[str, Any],
    *,
    change_id: str,
    revision: str,
    message: str,
    verified: int | None,
) -> dict[str, Any]:
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    url = (
        f"{base_url}/a/changes/{quote(change_id, safe='')}/revisions/"
        f"{quote(revision, safe='')}/review"
    )
    payload: dict[str, Any] = {"message": message}
    if verified is not None:
        payload["labels"] = {"Verified": int(verified)}
    try:
        target = await asyncio.to_thread(resolve_gerrit_target, url)
    except UnsafeOutboundURL:
        return {"sent": False, "source": "rest", "error": "Gerrit target is not authorized for outbound access"}
    auth = aiohttp.BasicAuth(
        str(cfg.get("rest_username") or ""),
        str(cfg.get("rest_password") or ""),
    )
    try:
        async with pinned_http_session(
            target, timeout=30, ssl=_rest_ssl(cfg), auth=auth,
        ) as session, session.post(url, json=payload, allow_redirects=False) as response:
            if response.status >= 300:
                return {
                    "sent": False,
                    "source": "rest",
                    "error": f"REST {response.status}",
                }
        return {"sent": True, "source": "rest", "change_id": change_id}
    except Exception as exc:
        return {"sent": False, "source": "rest", "error": str(exc)}


async def _post_gerrit_review_ssh(
    cfg: dict[str, Any],
    *,
    change_id: str,
    patchset: str,
    message: str,
    verified: int | None,
) -> dict[str, Any]:
    try:
        command = await asyncio.to_thread(_gerrit_ssh_prefix, cfg)
    except UnsafeOutboundURL as exc:
        return {"sent": False, "source": "ssh", "error": str(exc)}
    command.extend(["gerrit", "review"])
    if message:
        command.extend(["--message", shlex.quote(message)])
    if verified is not None:
        command.extend(["--label", f"Verified={int(verified):+d}"])
    revision = f"{change_id},{patchset}" if patchset else change_id
    command.extend(["--", shlex.quote(revision)])
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        return {"sent": False, "source": "ssh", "error": "Gerrit review timed out"}
    except OSError:
        return {"sent": False, "source": "ssh", "error": "Gerrit SSH 无法启动"}
    if process.returncode != 0:
        return {
            "sent": False,
            "source": "ssh",
            "error": stderr.decode("utf-8", errors="replace").strip(),
        }
    return {
        "sent": True,
        "source": "ssh",
        "change_id": change_id,
        "output": stdout.decode("utf-8", errors="replace").strip(),
    }


def _select_profile(cfg: dict[str, Any], profile_id: str) -> dict[str, Any]:
    profiles = cfg.get("dashboard_profiles") or []
    for profile in profiles:
        if profile.get("id") == profile_id:
            return profile
    return profiles[0] if profiles else {"id": "open", "name": "打开的变更", "query": "status:open"}


def _owners_for_department_profile(cfg: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    owners = [str(owner or "").strip() for owner in profile.get("owners") or [] if str(owner or "").strip()]
    if profile.get("id") == "all":
        for department in cfg.get("department_profiles") or []:
            if department.get("id") == "all":
                continue
            owners.extend(str(owner or "").strip() for owner in department.get("owners") or [] if str(owner or "").strip())
    return list(dict.fromkeys(owners))


async def _query_gerrit_via_ssh(
    cfg: dict[str, Any],
    query: str,
    max_changes: int | None = None,
    page_size: int = 500,
    *,
    commit_message: bool = False,
) -> dict[str, Any]:
    page_size = max(1, min(int(page_size or 500), MAX_QUERY_PAGE_SIZE))
    max_total = None if max_changes is None else max(1, int(max_changes))
    start = 0
    all_items: list[dict[str, Any]] = []
    last_stats: dict[str, Any] = {}
    while True:
        remaining = page_size if max_total is None else min(page_size, max_total - len(all_items))
        if remaining <= 0:
            break
        result = await _query_gerrit_via_ssh_once(
            cfg, _query_for_ssh(query, remaining), start=start, commit_message=commit_message,
        )
        if result.get("error"):
            return {**result, "items": all_items, "stats": result.get("stats") or last_stats}
        items = result.get("items") or []
        stats = result.get("stats") or {}
        all_items.extend(items)
        last_stats = stats
        if not items or not stats.get("moreChanges"):
            break
        start += len(items)
    return {"items": all_items, "stats": {**last_stats, "rowCount": len(all_items)}, "error": "", "source": "ssh"}


def _gerrit_ssh_prefix(cfg: dict[str, Any]) -> list[str]:
    host = str(cfg.get("ssh_host") or "").strip()
    port = int(cfg.get("ssh_port") or 29418)
    if not host or any(char in host for char in "/@?#[]") or any(char.isspace() for char in host):
        raise UnsafeOutboundURL("Gerrit SSH 主机无效")
    literal = f"[{host}]" if ":" in host else host
    try:
        target = resolve_gerrit_target(f"https://{literal}:{port}/")
    except UnsafeOutboundURL as exc:
        raise UnsafeOutboundURL("Gerrit SSH 目标未获出站授权，请配置 GMS_GERRIT_ALLOWED_HOSTS") from exc
    host_key_alias = target.hostname if port == 22 else f"[{target.hostname}]:{port}"
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", f"HostName={target.addresses[0]}", "-o", f"HostKeyAlias={host_key_alias}",
        "-o", "ProxyCommand=none", "-o", "ProxyJump=none", "-o", "ControlPath=none",
        "-p", str(port),
    ]
    if cfg.get("ssh_user"):
        cmd.extend(["-l", str(cfg["ssh_user"])])
    identity_file = str(cfg.get("ssh_identity_file") or "").strip()
    if identity_file:
        cmd.extend(["-o", "IdentitiesOnly=yes", "-i", os.path.expanduser(identity_file)])
    cmd.extend(["--", target.hostname])
    return cmd


async def _query_gerrit_via_ssh_once(
    cfg: dict[str, Any], query: str, *, start: int = 0, commit_message: bool = False,
) -> dict[str, Any]:
    try:
        cmd = await asyncio.to_thread(_gerrit_ssh_prefix, cfg)
    except UnsafeOutboundURL as exc:
        return {"items": [], "stats": {}, "error": str(exc), "source": "ssh"}
    # OpenSSH joins remote arguments into a command string. Protect the
    # Gerrit query's own quotes from the server's SSH argv parser.
    remote_args = _ssh_gerrit_query_args(query, start=start, commit_message=commit_message)
    cmd.extend([*remote_args[:-1], shlex.quote(remote_args[-1])])
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        return {"items": [], "stats": {}, "error": "Gerrit SSH 无法启动", "source": "ssh"}
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=120)
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()
        raise
    except asyncio.TimeoutError:
        proc.kill()
        stdout, stderr = await proc.communicate()
        return {"items": [], "stats": {}, "error": "Gerrit SSH query timed out", "source": "ssh"}
    if proc.returncode != 0:
        return {
            "items": [],
            "stats": {},
            "error": (
                stderr.decode("utf-8", errors="ignore").strip()
                or f"Gerrit SSH query failed (rc={proc.returncode})"
            ),
            "source": "ssh",
        }
    items: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}
    error = ""
    for line in stdout.decode("utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "stats":
            stats = obj
        elif obj.get("type") == "error":
            error = str(obj.get("message") or "Gerrit query failed")
        else:
            items.append(obj)
    return {"items": items, "stats": stats, "error": error, "source": "ssh"}


async def query_gerrit_dual_mode(
    cfg: dict[str, Any],
    query: str,
    max_changes: int | None = None,
    page_size: int | None = None,
    *,
    commit_message: bool = False,
) -> dict[str, Any]:
    rest_error = ""
    effective_page_size = int(page_size or cfg.get("query_page_size") or cfg.get("defaults", {}).get("query_page_size") or 500)
    # 仅当配置了 REST 凭据时才尝试 REST；否则匿名请求对带 nginx HTTP 认证的实例
    # 每次都 401，徒增往返再 fallback SSH。
    if cfg.get("base_url") and cfg.get("rest_username") and cfg.get("rest_password"):
        result = await _query_gerrit_via_rest(
            cfg, query, max_changes=max_changes, page_size=effective_page_size,
            commit_message=commit_message,
        )
        if not result.get("error"):
            return result
        rest_error = result.get("error") or ""
    if cfg.get("ssh_host"):
        result = await _query_gerrit_via_ssh(
            cfg, query, max_changes=max_changes, page_size=effective_page_size,
            commit_message=commit_message,
        )
        if rest_error:
            result["rest_error"] = rest_error
        return result
    if rest_error:
        rest_error = f"{rest_error}; 未配置 SSH fallback，请配置 REST 账号/HTTP Password 或 ssh_host/ssh_user"
    return {"items": [], "stats": {}, "error": rest_error or "Gerrit REST/SSH 未配置", "rest_error": rest_error, "source": ""}


async def resolve_patchset_source(
    cfg: dict[str, Any], *, change_id: str, patchset: str = "",
) -> dict[str, Any]:
    """Resolve one Gerrit patch set to an immutable commit (read-only).

    REST is tried when credentials exist, then SSH, mirroring
    :func:`query_gerrit_dual_mode`. Every failure path raises
    :class:`GerritSourceError`: a patch set that cannot be resolved is never
    reported as an identity, because a review or a build attributed to the wrong
    revision is worse than an explicit "unknown".
    """
    change = str(change_id or "").strip()
    if not change or len(change) > 255:
        raise GerritSourceError("Gerrit change id is missing", status_code=422)
    errors: list[str] = []
    if cfg.get("base_url") and cfg.get("rest_username") and cfg.get("rest_password"):
        try:
            answer = await _fetch_change_detail_rest(cfg, change)
        except Exception as exc:  # transport, parsing, outbound policy
            errors.append(f"REST: {exc}")
        else:
            return patchset_source_payload(answer, patchset=patchset, source="rest")
    if cfg.get("ssh_host"):
        try:
            answer = await _fetch_change_detail_ssh(cfg, change)
        except Exception as exc:
            errors.append(f"SSH: {exc}")
        else:
            return patchset_source_payload(answer, patchset=patchset, source="ssh")
    detail = "; ".join(errors) or "Gerrit REST/SSH 未配置"
    raise GerritSourceError(f"无法解析 Gerrit patch set 来源（{detail}）", status_code=502)


async def _fetch_change_detail_rest(cfg: dict[str, Any], change_id: str) -> dict[str, Any]:
    """Fetch one change with every revision, using the pinned REST session."""
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    url = (
        f"{base_url}/a/changes/{quote(change_id, safe='')}/detail"
        "?o=ALL_REVISIONS&o=CURRENT_REVISION"
    )
    try:
        target = await asyncio.to_thread(resolve_gerrit_target, url)
    except UnsafeOutboundURL as exc:
        raise GerritSourceError(
            "Gerrit target is not authorized for outbound access", status_code=502
        ) from exc
    auth = aiohttp.BasicAuth(
        str(cfg.get("rest_username") or ""), str(cfg.get("rest_password") or ""),
    )
    async with pinned_http_session(
        target, timeout=30, ssl=_rest_ssl(cfg), auth=auth,
        headers={"Accept": "application/json"},
    ) as session, session.get(url, allow_redirects=False) as response:
        if response.status >= 300:
            raise GerritSourceError(f"REST {response.status}", status_code=502)
        answer = _decode_gerrit_rest_json(await response.text())
    if not isinstance(answer, dict):
        raise GerritSourceError("REST change detail is not an object", status_code=502)
    return answer


async def _fetch_change_detail_ssh(cfg: dict[str, Any], change_id: str) -> dict[str, Any]:
    """Fetch one change with all patch sets over the Gerrit SSH API."""
    try:
        cmd = await asyncio.to_thread(_gerrit_ssh_prefix, cfg)
    except UnsafeOutboundURL as exc:
        raise GerritSourceError(str(exc), status_code=502) from exc
    remote_args = [
        "gerrit", "query", "--format=JSON", "--patch-sets", "--current-patch-set",
        "--", f"change:{change_id}",
    ]
    cmd.extend([*remote_args[:-1], shlex.quote(remote_args[-1])])
    try:
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise GerritSourceError("Gerrit SSH 无法启动", status_code=502) from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise GerritSourceError("Gerrit SSH query timed out", status_code=504) from exc
    if process.returncode != 0:
        raise GerritSourceError(
            stderr.decode("utf-8", errors="replace").strip() or "Gerrit SSH query failed",
            status_code=502,
        )
    changes: list[dict[str, Any]] = []
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") in {"stats", "error"}:
            if obj.get("type") == "error":
                raise GerritSourceError(
                    str(obj.get("message") or "Gerrit query failed"), status_code=502
                )
            continue
        changes.append(obj)
    if not changes:
        raise GerritSourceError(f"Gerrit 未返回变更 {change_id}", status_code=404)
    if len(changes) > 1:
        # Several changes for one query means the requested id was not exact.
        raise GerritSourceError(
            f"Gerrit 变更 {change_id} 的解析结果不唯一（{len(changes)} 条）", status_code=409
        )
    return changes[0]


async def _query_gerrit_via_rest(
    cfg: dict[str, Any],
    query: str,
    max_changes: int | None = None,
    page_size: int = 500,
    *,
    commit_message: bool = False,
) -> dict[str, Any]:
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    max_total = None if max_changes is None else max(1, int(max_changes))
    page_size = max(1, min(int(page_size or 500), MAX_QUERY_PAGE_SIZE))
    api_prefix = "/a" if cfg.get("rest_username") and cfg.get("rest_password") else ""
    auth = None
    if api_prefix:
        auth = aiohttp.BasicAuth(str(cfg["rest_username"]), str(cfg["rest_password"]))
    try:
        target = await asyncio.to_thread(resolve_gerrit_target, base_url)
    except UnsafeOutboundURL:
        return {"items": [], "stats": {}, "source": "rest", "error": "Gerrit target is not authorized for outbound access"}
    headers = {"Accept": "application/json"}
    items: list[dict[str, Any]] = []
    start = 0
    more_changes = False
    try:
        async with pinned_http_session(
            target, timeout=60, ssl=_rest_ssl(cfg), auth=auth, headers=headers,
        ) as session:
            while max_total is None or len(items) < max_total:
                remaining = page_size if max_total is None else min(page_size, max_total - len(items))
                if remaining <= 0:
                    break
                params = [
                    ("q", _query_without_limit(query)),
                    ("n", str(remaining)),
                    ("S", str(start)),
                    ("o", "DETAILED_ACCOUNTS"),
                    ("o", "LABELS"),
                    ("o", "SUBMITTABLE"),
                ]
                if commit_message:
                    params.extend((("o", "CURRENT_REVISION"), ("o", "CURRENT_COMMIT")))
                url = f"{base_url}{api_prefix}/changes/?{urlencode(params)}"
                async with session.get(url, allow_redirects=False) as response:
                    if response.status >= 300:
                        return {"items": [], "stats": {}, "error": f"REST {response.status}", "source": "rest"}
                    text = await response.text()
                    rows = _decode_gerrit_rest_json(text)
                if not isinstance(rows, list):
                    return {"items": [], "stats": {}, "error": "REST response is not a list", "source": "rest"}
                items.extend(rows)
                more_changes = bool(rows and rows[-1].get("_more_changes"))
                if not more_changes:
                    break
                start += len(rows)
    except Exception as exc:
        return {"items": [], "stats": {}, "error": str(exc), "source": "rest"}
    return {
        "items": items, "stats": {"rowCount": len(items), "moreChanges": more_changes},
        "error": "", "source": "rest",
    }


def _decode_gerrit_rest_json(text: str) -> Any:
    clean = text.lstrip()
    if clean.startswith(")]}'"):
        clean = clean.split("\n", 1)[1] if "\n" in clean else ""
    return json.loads(clean or "[]")


def _query_without_limit(query: str) -> str:
    return " ".join(part for part in str(query or "").split() if not part.lower().startswith("limit:")).strip()


def _query_with_limit(query: str, limit: int) -> str:
    clean = _query_without_limit(query)
    return f"{clean} limit:{max(1, min(int(limit or 100), 5000))}".strip()


def _query_for_ssh(query: str, limit: int) -> str:
    parts = [
        part for part in str(query or "").split()
        if part.lower() != "status:any"
    ]
    return _query_with_limit(" ".join(parts), limit)


def _ssh_gerrit_query_args(
    query: str, *, start: int = 0, commit_message: bool = False,
) -> list[str]:
    """Build the remote argv after the SSH target.

    ``--start`` is a gerrit flag. Putting it inside the query string makes
    later pages search for the literal text instead of paginating.
    ``commit_message`` asks for the current patch set body so callers can
    attribute a hit to a specific upstream SHA or bug number.
    """
    args = ["gerrit", "query", "--format=JSON", "--submit-records"]
    if commit_message:
        args.extend(["--current-patch-set", "--commit-message"])
    if start > 0:
        args.extend(["--start", str(int(start))])
    args.extend(["--", query])
    return args


def _effective_history_limit(profile: dict[str, Any], defaults: dict[str, Any]) -> int | None:
    raw = profile.get("max_history_changes")
    if raw in (None, ""):
        raw = defaults.get("max_history_changes")
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        parsed = int(profile.get("query_limit") or defaults.get("query_limit") or 500)
    if parsed <= 0:
        return None
    return parsed


def _extract_query_limit(query: str) -> int | None:
    for part in str(query or "").split():
        if part.lower().startswith("limit:"):
            try:
                return max(1, min(int(part.split(":", 1)[1]), 5000))
            except (TypeError, ValueError):
                return None
    return None
