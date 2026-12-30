"""Agent token / enrollment / approval API endpoints.

Extracted from api.py so the auth API stays under the
reviewable-size limit. Mounted onto the /api/auth router from api.py.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from foundation.auth.constants import AGENT_SCOPES, CurrentUser
from foundation.web.error_model import ApiError
from foundation.web.responses import error_response

from .access import (
    build_elevation_required_detail,
    get_authenticated_user,
    is_elevated,
    require_authenticated_user_when_auth_required,
    require_elevated_admin,
    require_role,
)
from .service import auth_service


router = APIRouter()  # mounted onto the /api/auth router in api.py

# ---------------------------------------------------------------------------
# Agent Service Tokens (ADR 0006)
# ---------------------------------------------------------------------------

@router.get("/agent-scopes")
async def auth_agent_scopes(
    request: Request,
    user: CurrentUser = Depends(require_authenticated_user_when_auth_required),
):
    """Scope 目录。

    scope 名单本身不敏感（静态字典），对任何已认证 principal 开放只读，
    让 agent 遇到 403 时能自查缺哪个 scope；管理操作（创建/吊销 token）
    仍由下方 admin 端点把关。匿名/开发模式返回全量目录用于 UI 渲染。
    """
    scopes = dict(AGENT_SCOPES)
    # granted 必须来自 request.state（get_authenticated_user 把 token 记录
    # 写在那里），CurrentUser dataclass 上没有该属性——从 user 对象取永远
    # 为空，agent 无法自查实际拥有的 scope。
    record = getattr(request.state, "agent_token_record", None) if user is not None else None
    granted = [
        name for name in str((record or {}).get("scopes") or "").split(",") if name
    ]
    return {"success": True, "scopes": scopes, "granted": granted}


@router.get("/agent-tokens")
async def auth_agent_tokens(
    _admin: CurrentUser = Depends(require_role("admin")),
):
    return {"success": True, "tokens": auth_service.list_agent_tokens()}


@router.post("/agent-tokens")
async def auth_create_agent_token(
    req: dict,
    admin: CurrentUser = Depends(require_elevated_admin),
):
    """Create one agent service token.

    The raw token is returned exactly once; the database keeps only its
    SHA-256 hash. Deploy it to the build server as a 0600 file and point
    GMS_AUTH_TOKEN_FILE at it.
    """
    try:
        record = auth_service.create_agent_token(
            name=str(req.get("name") or ""),
            owner=admin,
            scopes=req.get("scopes") or [],
            allowed_workers=req.get("allowed_workers"),
            allowed_devices=req.get("allowed_devices"),
            expires_days=req.get("expires_days"),
        )
    except (ValueError, TypeError) as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "token": record}


@router.delete("/agent-tokens/{token_id}")
async def auth_revoke_agent_token(
    token_id: str,
    _admin: CurrentUser = Depends(require_elevated_admin),
):
    if not auth_service.revoke_agent_token(token_id):
        return error_response("token 不存在或已吊销", status_code=404)
    return {"success": True, "revoked": token_id}


@router.post("/agent-enrollment-codes")
async def auth_create_agent_enrollment(
    req: dict,
    admin: CurrentUser = Depends(require_elevated_admin),
):
    """Mint a one-shot enrollment code (5-minute TTL).

    The build server runs `gms-rt-agent-enroll <code>` once; the code is
    deleted on use and the returned Service Token is stored 0600 client-side.
    """
    try:
        record = auth_service.create_agent_enrollment(
            name=str(req.get("name") or ""),
            creator=admin,
            scopes=req.get("scopes") or [],
            allowed_workers=req.get("allowed_workers"),
            allowed_devices=req.get("allowed_devices"),
            expires_days=req.get("expires_days"),
            ttl_minutes=req.get("ttl_minutes"),
        )
    except (ValueError, TypeError) as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "enrollment": record}


@router.post("/agent-enroll")
async def auth_agent_enroll(request: Request, req: dict):
    """Exchange an enrollment code for an Agent Service Token.

    Intentionally does not require a session: the build server only holds the
    one-shot code. Scopes/ACLs/expiry come from the enrollment record.
    Anonymous brute-force of the pairing code is throttled per source IP by
    the same persistent limiter the login endpoint uses — TTL and one-shot
    consumption alone are not a brute-force defence.
    """
    # Use the trusted-proxy-aware resolver — behind nginx/Traefik
    # every enrollment would otherwise share the proxy's IP and one build
    # server's failures rate-limit all the others.
    from foundation.net.networking import get_client_ip

    source_ip = get_client_ip(request)
    retry_after = auth_service.auth_retry_after("agent-enroll", "code", source_ip)
    if retry_after:
        response = ApiError.rate_limited('配对码尝试过于频繁，请稍后重试').to_response()
        response.headers["Retry-After"] = str(max(1, retry_after))
        return response
    try:
        record, failure = auth_service.redeem_agent_enrollment(
            str(req.get("code") or "")
        )
    except (ValueError, TypeError):
        record, failure = None, {"reason": "invalid"}
    if record is None:
        auth_service.record_auth_failure("agent-enroll", "code", source_ip)
        # 三态可区分：已使用 / 已过期 / 不存在，
        # 各附机器可读 reason 与时间戳，CLI 据此给人话提示。
        reason = str(failure.get("reason") or "invalid")
        if reason == "expired":
            response = error_response(
                "配对码已过期",
                status_code=410,
            )
            detail = {"reason": "expired", "expires_at": failure.get("expires_at", "")}
        elif reason == "used":
            response = error_response("配对码已被使用", status_code=403)
            detail = {"reason": "used", "used_at": failure.get("used_at", "")}
        else:
            response = error_response("配对码不存在", status_code=403)
            detail = {"reason": "invalid"}
        response_json = json.loads(response.body.decode("utf-8"))
        response_json["detail"] = detail
        return JSONResponse(status_code=response.status_code, content=response_json)
    auth_service.clear_auth_failures("agent-enroll", "code", source_ip)
    return {"success": True, "token": record}


# ---------------------------------------------------------------------------
# One-shot Approval Tokens (ADR 0006)
# ---------------------------------------------------------------------------

_APPROVAL_TOOLS = {
    # tool name -> (required, description)
    "gms_rt_shell_exec": (None, "one-shot device shell command"),
    "gms_rt_burn_firmware": ("elevated_admin", "firmware burn"),
}


@router.post("/approval-tokens")
async def auth_create_approval_token(request: Request, req: dict):
    """Issue a one-shot approval token for a destructive agent action.

    Human-only by whitelist: only an explicit session-cookie principal may
    mint approvals. Every service identity — Agent Service Token (ADR 0006),
    machine capability token (ADR 0012), or any future principal kind —
    fails closed, so no machine principal can mint an approval for itself
    and then consume it. Firmware burn additionally requires a live admin
    elevation on the approving session.
    """
    caller = get_authenticated_user(request)
    if caller is None:
        return error_response("请先登录后再创建审批令牌", status_code=401)
    # Whitelist semantics: "session" is the only auth_method that denotes a
    # human behind a browser session. Anything else (agent_token,
    # machine_authority, ...) is a service identity and must never be able
    # to approve destructive actions such as arbitrary shell commands.
    if getattr(request.state, "auth_method", None) != "session":
        return error_response(
            "审批令牌必须由用户本人会话创建，服务身份不能自批", status_code=403
        )
    tool = str(req.get("tool") or "").strip()
    device = str(req.get("device") or "").strip()
    command = str(req.get("command") or "")
    if tool not in _APPROVAL_TOOLS:
        return error_response(
            f"tool 必须是 {sorted(_APPROVAL_TOOLS)} 之一", status_code=400
        )
    required, _description = _APPROVAL_TOOLS[tool]
    if required == "elevated_admin":
        # 烧录审批必须二次认证（step-up）。admin 角色本身不能
        # 绕过提权——必须存在活的提权会话才能签发烧录审批。
        if not is_elevated(request):
            # detail.elevation_required 与 require_elevated_admin 对齐，
            # CLI 据此给出准确的 step-up 指引（403 兜底提示不够具体）。
            return error_response(
                "烧录审批需要管理员提权会话：请先执行 gms-rt-auth-elevate [用户名]（输入管理员密码），"
                "提权后 2 小时内重新运行本命令",
                status_code=403,
                detail=build_elevation_required_detail("Elevation required", action_label="签发烧录审批"),
            )
    try:
        if tool == auth_service.BURN_TOOL:
            # 精确绑定：烧录审批绑定 固件SHA256 + wipe_data +
            # burn_mode + 规范化设备列表，命令串由服务端派生，客户端传入
            # 的 command 字段被忽略。
            record = auth_service.create_approval_token(
                user=caller,
                tool=tool,
                device=device,
                firmware_sha256=str(req.get("firmware_sha256") or ""),
                wipe_data=req.get("wipe_data") is not False,
                burn_mode=str(req.get("burn_mode") or "auto"),
            )
        else:
            record = auth_service.create_approval_token(
                user=caller, tool=tool, device=device, command=command
            )
    except ValueError as exc:
        return error_response(str(exc), status_code=400)
    return {"success": True, "approval": record}


@router.post("/approval-tokens/consume")
async def auth_consume_approval_token(request: Request, req: dict):
    """Validate-and-consume one approval token before a destructive action.

    Called by the gms-rt CLI right before executing the approved command.
    The approval token itself is the proof of human approval; the caller may
    hold a human session or an agent service token. Enforces the exact
    tool + device + SHA256(command) binding, single use, and TTL, plus the
    agent token's allowed_devices ACL.
    """
    caller = get_authenticated_user(request)
    if caller is None:
        return error_response("请先认证后再消费审批令牌", status_code=401)
    token = str(req.get("token") or "").strip()
    tool = str(req.get("tool") or "").strip()
    device = str(req.get("device") or "").strip()
    command = str(req.get("command") or "")
    if not token or not tool or not device:
        return error_response("token/tool/device 必填", status_code=400)
    if tool not in _APPROVAL_TOOLS:
        return error_response(f"未知工具: {tool}", status_code=400)
    if tool == auth_service.BURN_TOOL:
        # 精确绑定：burn 消费时命令串同样由服务端从
        # 固件SHA256+wipe_data+burn_mode+设备列表派生；客户端传来的
        # command 字段不参与匹配，伪造的 command 无法通过校验。
        try:
            command = auth_service.derive_burn_command(
                device=device,
                firmware_sha256=str(req.get("firmware_sha256") or ""),
                wipe_data=req.get("wipe_data") is not False,
                burn_mode=str(req.get("burn_mode") or "auto"),
            )
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        # Match the consumer against the canonical device list, exactly as
        # create_approval_token stored it (sorted, deduped CSV).
        device = auth_service.normalize_burn_devices(device)
        if not device:
            return error_response("device 必须包含至少一个有效设备序列号", status_code=400)
    # Agent token device ACL applies at approval time so a token scoped to
    # specific devices cannot be driven against anything else. Multi-device
    # burns carry a CSV canonical device list ("A,B"); verify every member
    # instead of testing the CSV blob against single-value membership.
    record = getattr(request.state, "agent_token_record", None)
    if record is not None and not auth_service.agent_acl_allows_all(
        record, "devices", [part for part in device.split(",") if part.strip()]
    ):
        return error_response(
            f"Agent token 不允许操作设备 {device}", status_code=403
        )
    if auth_service.consume_approval_token(
        token, tool=tool, device=device, command=command
    ):
        return {"success": True, "consumed": True}
    state = auth_service.approval_token_state(
        token, tool=tool, device=device, command=command
    )
    # 一次性令牌被拒时要区分「重签」还是「换参数」：过期/已用重新签发即可，
    # 参数不匹配则需要按本次真实参数重签，否则同一请求会反复失败。
    reasons = {
        "used": "审批令牌已被使用（一次性）",
        "expired": "审批令牌已过期",
        "mismatch": "审批令牌与本次操作不匹配",
        "missing": "缺少审批令牌",
    }
    return error_response(
        f"{reasons.get(state, '审批令牌无效')}：请重新运行 gms-rt-approval-create 签发",
        status_code=403,
        code="FORBIDDEN",
        details={"reason": f"approval_{state}"},
    )
