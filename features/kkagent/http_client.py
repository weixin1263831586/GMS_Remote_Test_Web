"""AI 提供商 HTTP 传输层：端点、输出预算、请求与统一补全结果。

从 features/assistant/universal_ai.py 拆出（统一模型网关，ADR 0034）：
本模块负责一次补全的输出预算、请求发送和结果状态。provider 选择、
failover、业务 prompt 与业务 JSON 解析由调用方负责。

GLM-5.x 等常开思考模型会拒绝 disable_thinking 参数并要求改用推理档位；
post_chat 对这类错误统一改用 reasoning_effort=low 重试一次。
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass

from features.kkagent.health import auth_headers
from foundation.outbound import create_http_session


API_FORMAT_ANTHROPIC = 'anthropic'  # /v1/messages 端点
API_FORMAT_OPENAI = 'openai'  # /v1/chat/completions 端点

_THINKING_CONTROL_KEYS = ('disable_thinking', 'skip_reasoning', 'enable_thinking')
_ALWAYS_THINKING_MARKERS = (
    '不支持关闭思考',
    '始终思考',
    'disable_thinking',
    'enable_thinking',
    'thinking mode',
    'reasoning',
    'thinking',
)
# 仅当 base_url 以版本段结尾时（/v1、GLM 的 /v4 等）才不再补默认 /v1，
# 否则 https://api.anthropic.com/v1 会拼出 /v1/v1/messages。
_VERSION_TAIL_RE = re.compile(r'/v\d+$')

# 常开思考模型的拒绝通常表现为 400/404/422 校验错误；限定这些状态码，
# 避免错误文案偶然包含关键词时把 401/5xx 的准确错误替换成重试结果。
_THINKING_RETRY_STATUSES = frozenset({400, 404, 422})


def _error_message(response) -> str:
    """提取提供商错误文案；JSON 结构不符时回退到响应体片段。"""
    try:
        payload = response.json()
    except Exception:
        return (response.text or '')[:300]
    if not isinstance(payload, dict):
        return (response.text or '')[:300]
    error = payload.get('error')
    if isinstance(error, dict):
        return str(error.get('message') or '')
    if isinstance(error, str):
        return error
    return (response.text or '')[:300]


def rejects_disabling_thinking(error_text: str) -> bool:
    text = (error_text or '').lower()
    return any(marker in text for marker in _ALWAYS_THINKING_MARKERS)


def api_format_for(provider_name: str, config: dict) -> str:
    """返回提供商使用的 Anthropic 或 OpenAI API 格式。"""
    api_format = config.get('api_format')
    if api_format:
        return api_format

    base_url = config.get('base_url', '')
    if 'anthropic' in base_url.lower() or base_url.endswith('/messages'):
        return API_FORMAT_ANTHROPIC

    return API_FORMAT_OPENAI


def endpoint_url(base_url: str, api_format: str) -> str:
    """按 API 格式补全端点；已带端点后缀的 base_url 原样使用。

    根地址补默认版本段（/v1/...）；以版本段结尾（/v1、GLM 的 /v4）
    或已带完整端点后缀的 base_url 只补缺失的端点路径，不重复 /v1。
    """
    base = (base_url or '').rstrip('/')
    if api_format == API_FORMAT_ANTHROPIC:
        if base.endswith('/messages'):
            return base
        if _VERSION_TAIL_RE.search(base):
            return f'{base}/messages'
        return f'{base}/v1/messages'
    if base.endswith(('/chat/completions', '/completions')):
        return base
    if _VERSION_TAIL_RE.search(base):
        return f'{base}/chat/completions'
    return f'{base}/v1/chat/completions'


def build_chat_request(
    provider_name: str,
    provider_config: dict,
    *,
    messages: list[dict],
    max_tokens: int,
    system_prompt: str = '',
) -> tuple[str, dict, dict, str]:
    """构造一次补全请求的 ``(url, headers, data, api_format)``。

    默认关闭思考参数（常开思考模型的拒绝由 post_chat 统一降级重试）。
    ``system_prompt`` 落在标准位置：Anthropic 格式放顶层 ``system``
    字段并从 ``messages`` 剔除 system 角色（Messages API 不接受 system
    当普通消息）；OpenAI 格式保留调用方放入 ``messages`` 的 system 角色。
    """
    api_format = api_format_for(provider_name, provider_config)
    base_url = provider_config['base_url']
    model = provider_config['model']

    if api_format == API_FORMAT_ANTHROPIC:
        url = endpoint_url(base_url, api_format)
        headers = {
            **auth_headers(provider_name, provider_config, 'x-api-key'),
            'Content-Type': 'application/json',
            'anthropic-version': '2023-06-01',
        }
        # Anthropic Messages：system 是顶层字段；调用方为兼容 OpenAI 格式
        # 放进 messages 的 system 消息在这里上提，绝不能重复发送。
        chat_messages = [message for message in messages if str(message.get('role') or '') != 'system']
        data = {
            'model': model,
            'max_tokens': max_tokens,
            'messages': chat_messages,
            'disable_thinking': True,
            'skip_reasoning': True,
        }
        if system_prompt:
            data['system'] = system_prompt
        # 与原实现一致：None 值不进入 payload。
        data = {key: value for key, value in data.items() if value is not None}
    else:
        url = endpoint_url(base_url, api_format)
        headers = {
            **auth_headers(provider_name, provider_config),
            'Content-Type': 'application/json',
        }
        data = {
            'model': model,
            'messages': messages,
            'temperature': provider_config.get('temperature', 0.3),
            'max_tokens': max_tokens,
            'disable_thinking': True,
            'skip_reasoning': True,
            'enable_thinking': False,
        }
    return url, headers, data, api_format


class ModelCallStoppedError(Exception):
    """The caller cancelled while the provider connection was still open.

    ``exited`` is true only when the transport thread was observed to finish;
    otherwise the blocked request is still unconfirmed and must not be treated
    as a reclaimed resource.
    """

    def __init__(self, exited: bool = True):
        super().__init__('model call stopped')
        self.exited = exited


def _post_once(session, url, headers, data, api_format, timeout, options):
    response = session.post(url, headers={'Connection': 'keep-alive', **headers}, json=data, timeout=timeout, **options)
    if response.status_code in _THINKING_RETRY_STATUSES and rejects_disabling_thinking(_error_message(response)):
        retry_data = {k: v for k, v in data.items() if k not in _THINKING_CONTROL_KEYS}
        if api_format != API_FORMAT_ANTHROPIC:
            retry_data['reasoning_effort'] = 'low'
        response = session.post(
            url, headers={'Connection': 'keep-alive', **headers}, json=retry_data, timeout=timeout, **options
        )
    return response


def post_chat(
    url: str,
    headers: dict,
    data: dict,
    api_format: str,
    timeout: int = 60,
    *,
    allow_redirects: bool = True,
    direct: bool = False,
    stop=None,
    stop_poll_seconds: float = 0.2,
):
    """POST one completion through the shared HTTP session factory.

    ``direct`` turns off inherited proxy settings for a loopback or LAN model.
    Redirects and the caller's read timeout stay on this request: a transport
    preset that forced them would change providers that redirect to a versioned
    path, or would replace a caller-specific budget.

    ``stop`` is checked while the POST is in flight. When it becomes true the
    session is closed so the provider connection is released instead of waiting
    out the read timeout. The response body is not returned after a stop.
    """
    options = {} if allow_redirects else {'allow_redirects': False}
    session = create_http_session(trust_env=not direct)
    if stop is None:
        try:
            return _post_once(session, url, headers, data, api_format, timeout, options)
        finally:
            session.close()

    done = threading.Event()
    box: dict = {}

    def run():
        try:
            box['response'] = _post_once(session, url, headers, data, api_format, timeout, options)
        except Exception as exc:
            box['error'] = exc
        finally:
            done.set()

    thread = threading.Thread(target=run, name='model-gateway-post', daemon=True)
    thread.start()
    try:
        while not done.wait(stop_poll_seconds):
            if stop():
                session.close()
                raise ModelCallStoppedError(exited=done.wait(5))
        if stop():
            raise ModelCallStoppedError()
        if 'error' in box:
            raise box['error']
        return box['response']
    finally:
        session.close()


_OUTPUT_DEFAULT = 2000
_TRUNCATED_REASONS = frozenset({'length', 'max_tokens'})


def _positive_int(value) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def output_budget(provider: dict | None, requested: int | None = None, *, ceiling: int | None = None) -> int:
    """One output-token budget for every completion.

    The request cannot exceed the provider's configured ``max_tokens``.
    When neither side sets a limit, the budget is 2000. ``ceiling`` is the
    extra cap already used by local RAG and vision calls.
    """
    configured = _positive_int((provider or {}).get('max_tokens'))
    asked = _positive_int(requested)
    limit = asked or configured or _OUTPUT_DEFAULT
    if configured:
        limit = min(limit, configured)
    if ceiling is not None:
        capped = _positive_int(ceiling)
        if capped:
            limit = min(limit, capped)
    return max(1, limit)


@dataclass(frozen=True)
class CompletionResult:
    """One completion outcome. ``state`` is completed, truncated, stopped, or failed."""

    success: bool
    text: str = ''
    error: str = ''
    status_code: int = 0
    finish_reason: str = ''
    truncated: bool = False
    stopped: bool = False
    exit_confirmed: bool = True

    @property
    def state(self) -> str:
        if self.stopped:
            return 'stopped' if self.exit_confirmed else 'stop_unconfirmed'
        if not self.success:
            return 'failed'
        if self.truncated:
            return 'truncated'
        return 'completed'


def stopped_completion(*, exited: bool = True) -> CompletionResult:
    return CompletionResult(
        success=False,
        stopped=True,
        exit_confirmed=exited,
        error='stopped' if exited else 'stop_unconfirmed',
    )


def _finish_reason(payload: dict, api_format: str) -> str:
    if api_format == API_FORMAT_ANTHROPIC:
        return str(payload.get('stop_reason') or '')
    choices = payload.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ''
    return str(choices[0].get('finish_reason') or '')


def interpret_chat_response(response, api_format: str) -> CompletionResult:
    """Read one provider response into the shared completion result.

    Callers keep their own prompt and business JSON parsing. HTTP status,
    finish reason, truncation and the response text are decided here.
    """
    status_code = _positive_int(getattr(response, 'status_code', 0))
    if status_code != 200:
        return CompletionResult(success=False, status_code=status_code, error=_error_message(response))
    try:
        payload = response.json()
    except Exception:
        return CompletionResult(success=False, status_code=status_code, error='response is not JSON')
    if not isinstance(payload, dict):
        return CompletionResult(success=False, status_code=status_code, error='response is not an object')
    text = _extract_completion_text(payload, api_format)
    if text is None:
        return CompletionResult(success=False, status_code=status_code, error='invalid completion response')
    reason = _finish_reason(payload, api_format)
    return CompletionResult(
        success=True,
        text=text if isinstance(text, str) else '',
        status_code=status_code,
        finish_reason=reason,
        truncated=reason in _TRUNCATED_REASONS,
    )


def _extract_completion_text(payload: dict, api_format: str) -> str | None:
    """Distinguish invalid provider envelopes from valid, possibly empty text."""
    if api_format == API_FORMAT_ANTHROPIC:
        items = payload.get('content')
        if not isinstance(items, list):
            return None
        if any(not isinstance(part, dict) for part in items):
            return None
        if any('text' in part and not isinstance(part['text'], str) for part in items):
            return None
        if len(items) <= 1:
            return items[0].get('text', '') if items else ''
        return '\n'.join(part['text'] for part in items if part.get('type') == 'text' and part.get('text'))

    choices = payload.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    message = choice.get('message') or {}
    if not isinstance(message, dict):
        return None
    # Preserve explicitly supported reasoning-only and legacy text providers.
    fields = (message.get('content'), message.get('reasoning'), message.get('reasoning_content'), choice.get('text'))
    if any(value is not None and not isinstance(value, str) for value in fields):
        return None
    if not any(key in message for key in ('content', 'reasoning', 'reasoning_content')) and 'text' not in choice:
        return None
    return next((value for value in fields if value), '')


def parse_response_text(payload: dict, api_format: str) -> str:
    """Extract shared provider text without promoting malformed JSON to an answer."""
    return _extract_completion_text(payload, api_format) or ''
