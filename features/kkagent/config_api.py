"""Unified model catalog and explicit provider probes."""

import asyncio
import shutil

from fastapi import APIRouter, Query, Request

from foundation.ai import ModelGateway
from foundation.config import config_manager
from foundation.security.redaction import redact_sensitive_data
from foundation.web.responses import error_response, success_response

from .session import KKAGENT_BINARY


router = APIRouter()


@router.get("/api/config/ai")
async def get_ai_config(
    request: Request,
    probe: bool = Query(False),
    provider: str = Query(''),
    probe_mode: str = Query('inference'),
):
    """获取脱敏 AI 配置和可用性状态；真实模型探测必须显式请求（支持 inference / models 双模式）。"""
    ai_config = config_manager.get_ai_config()

    if not ai_config:
        return error_response('AI 未配置或未启用，请在 configs/local/config.json 中配置 ai_models 段并设置 enabled: true', status_code=404)

    gateway = ModelGateway(ai_config)
    retrieval_cfg = (config_manager.load_config() or {}).get('retrieval', {})
    snapshot = gateway.status_snapshot(retrieval_config=retrieval_cfg)
    statuses = list(snapshot['providers'])
    local_provider = snapshot['local_provider']
    primary_provider = snapshot['primary_provider']
    target_provider = (provider or local_provider or primary_provider).strip()

    if probe:
        known = {item['provider'] for item in statuses}
        if target_provider not in known:
            return error_response('要检测的 AI provider 不存在', status_code=404)
        mode = (
            probe_mode.strip().lower()
            if isinstance(probe_mode, str) and probe_mode.strip()
            else 'inference'
        )
        probed = await asyncio.to_thread(gateway.probe, target_provider, mode=mode)
        statuses = [
            probed if item['provider'] == target_provider else item
            for item in statuses
        ]

    # Publish actual eligible routes separately from provider naming/readiness.
    safe_config = redact_sensitive_data(ai_config)
    safe_config['status'] = {
        'local_provider': local_provider,
        'primary_provider': primary_provider,
        'probe_target': target_provider,
        'probed': bool(probe),
        'providers': redact_sensitive_data(statuses),
        'kkagent_installed': bool(shutil.which(KKAGENT_BINARY)),
        'routes': snapshot['routes'],
    }
    safe_config['model_options'] = snapshot['model_options']
    return success_response(safe_config)
