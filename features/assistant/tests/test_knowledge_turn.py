"""Fast Q&A is read-only and uses at most one generation for the current route."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from features.assistant import knowledge_turn
from features.assistant.kkagent_bridge import BridgeTurnResult
from features.assistant.response import ToolResult


ITEM = {
    'doc_id': 'doc',
    'title': 'Guide',
    'heading_path': 'Security patch',
    'reference': 'ref',
    'source_revision': 'rev',
    'snippet': '安全补丁等级查询：`getprop ro.build.version.security_patch`。',
}


def session():
    return {'session_id': 'fast-test', 'status': 'thinking', 'messages': [], 'steps': []}


def req(text, **kwargs):
    return SimpleNamespace(message=text, **kwargs)


def outcome(items, **extra):
    return ToolResult(success=True, tool_name='knowledge_search', data={'items': items, **extra})


@pytest.fixture(autouse=True)
def no_persistence(monkeypatch):
    monkeypatch.setattr(
        knowledge_turn,
        '_append_step',
        lambda current, title, status, detail, **kw: current['steps'].append(
            {'title': title, 'status': status, 'data': kw.get('data')}
        ),
    )
    monkeypatch.setattr(
        knowledge_turn,
        '_append_message',
        lambda current, role, content, **kw: current['messages'].append(
            {'role': role, 'content': content, 'data': kw.get('data')}
        ),
    )


@pytest.mark.parametrize(
    ('question', 'mode'),
    [
        ('VBA机制', 'overview'),
        ('ADV问题怎么解决', 'overview'),
        ('设备锁定命令', 'lookup'),
        ('安全补丁FTP服务器', 'lookup'),
        ('GRF SSI固件', 'overview'),
        ('Mainline包补丁地址', 'lookup'),
        ('Mainline包补丁下载地址', 'lookup'),
        ('Mainline包补丁下载链接', 'lookup'),
        ('STS测试命令', 'lookup'),
        ('STS 测试命令是什么？', 'lookup'),
        ('帮我下载Mainline包', None),
        ('立即下载Mainline包', None),
        ('安全补丁等级查询', 'lookup'),
        ('查询在线设备列表', None),
        ('开始烧写固件', None),
        ('Redmine工单分析', None),
        ('执行锁定命令', None),
    ],
)
def test_route(question, mode):
    assert knowledge_turn.knowledge_route(question) == mode


@pytest.mark.asyncio
async def test_literal_command_does_not_call_model():
    execute = AsyncMock(
        side_effect=[
            outcome([ITEM], topic_matched=True, direct_reference='ref'),
            outcome([ITEM]),
        ]
    )
    infer = AsyncMock()
    current = session()
    assert await knowledge_turn.run_knowledge_turn(
        current, object(), req('安全补丁等级查询'), execute=execute, infer=infer
    )
    infer.assert_not_awaited()
    assert execute.await_count == 2
    assert current['steps'][-1]['data']['model_calls'] == 0
    assert current['messages'][-1]['data']['knowledge_sources'][0]['reference'] == 'ref'


@pytest.mark.asyncio
async def test_download_address_answers_from_literal_source_without_model():
    snippet = '- 最新 mainline 包及 SDK 补丁下载地址：<https://example.invalid/mainline/patches>'
    link = {**ITEM, 'reference': 'link', 'snippet': snippet}
    passage = {**ITEM, 'snippet': '前' * 607 + snippet}
    execute = AsyncMock(
        side_effect=[
            outcome([passage, link], topic_matched=True, direct_reference='link'),
            outcome([link]),
        ]
    )
    infer = AsyncMock()
    current = session()
    question = 'Mainline包补丁下载地址'
    assert await knowledge_turn.run_knowledge_turn(current, object(), req(question), execute=execute, infer=infer)
    assert execute.await_args_list[0].args[-1]['q'] == 'bundle:lookup:' + question
    assert execute.await_args_list[1].args[-1]['q'] == 'read:link'
    infer.assert_not_awaited()
    assert snippet in current['messages'][-1]['content']
    assert current['messages'][-1]['data']['knowledge_sources'][0]['reference'] == 'link'


@pytest.mark.asyncio
@pytest.mark.parametrize('second_source_current', [True, False])
async def test_sts_command_lookup_compares_only_current_source_plans(second_source_current):
    patch = {**ITEM, 'title': 'Security Patch Guide', 'reference': 'patch', 'snippet': 'run sts-engbuild'}
    guide = {
        **ITEM,
        'doc_id': 'gms',
        'title': 'GMS Developer Guide',
        'reference': 'guide',
        'snippet': '全量测试 `run sts-dynamic-full`',
    }
    execute = AsyncMock(
        side_effect=[
            outcome([patch, guide], topic_matched=True, direct_reference='patch'),
            outcome([patch]),
            outcome([guide] if second_source_current else []),
        ]
    )
    infer = AsyncMock()
    current = session()

    assert await knowledge_turn.run_knowledge_turn(current, object(), req('STS测试命令'), execute=execute, infer=infer)

    infer.assert_not_awaited()
    assert {call.args[-1]['q'] for call in execute.await_args_list[1:]} == {'read:patch', 'read:guide'}
    answer = current['messages'][-1]
    assert 'run sts-engbuild' in answer['content']
    refs = {source['reference'] for source in answer['data']['knowledge_sources']}
    if second_source_current:
        assert '不同的 STS 测试计划' in answer['content']
        assert 'run sts-dynamic-full' in answer['content']
        assert refs == {'patch', 'guide'}
    else:
        assert '不同的 STS 测试计划' not in answer['content']
        assert 'run sts-dynamic-full' not in answer['content']
        assert refs == {'patch'}


@pytest.mark.asyncio
async def test_overview_one_model_call_and_revalidates_source():
    execute = AsyncMock(side_effect=[outcome([ITEM], topic_matched=True), outcome([ITEM])])
    infer = AsyncMock(
        return_value=BridgeTurnResult(
            ok=True,
            text=json.dumps(
                {
                    'claims': [
                        {
                            'statement': '使用原文查询命令',
                            'citations': [{'id': 'E1', 'quote': 'getprop ro.build.version.security_patch'}],
                        }
                    ],
                }
            ),
        )
    )
    current = session()
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('VBA机制'), execute=execute, infer=infer)
    infer.assert_awaited_once()
    assert current['steps'][-1]['data']['model_calls'] == 1
    assert '使用原文查询命令' in current['messages'][-1]['content']
    assert 'coverage_complete' not in current['messages'][-1]['content']


@pytest.mark.asyncio
async def test_unverified_answer_keeps_connected_engine_state():
    execute = AsyncMock(side_effect=[outcome([ITEM], topic_matched=True), outcome([ITEM])])
    infer = AsyncMock(
        return_value=BridgeTurnResult(
            ok=True,
            text=json.dumps(
                {
                    'claims': [
                        {
                            'statement': '原文未包含的结论',
                            'citations': [{'id': 'E1', 'quote': 'this quote is absent from the passage'}],
                        }
                    ],
                }
            ),
        )
    )
    current = session()
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('VBA机制'), execute=execute, infer=infer)
    assert current['agent_backend'] == {'mode': 'kkagent', 'state': 'ready'}
    assert '暂未生成可核对的回答' in current['messages'][-1]['content']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'infer, state',
    [
        (AsyncMock(side_effect=asyncio.TimeoutError()), 'timeout'),
        (AsyncMock(return_value=BridgeTurnResult(ok=False, error='kkagent 回合超时', error_code='timeout')), 'failed'),
    ],
)
async def test_engine_timeout_and_failure_set_connection_states(infer, state):
    execute = AsyncMock(return_value=outcome([ITEM], topic_matched=True))
    current = session()
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('VBA机制'), execute=execute, infer=infer)
    assert current['agent_backend'] == {'mode': 'kkagent', 'state': state}


@pytest.mark.asyncio
async def test_missing_engine_leaves_backend_status_untouched():
    execute = AsyncMock(return_value=outcome([ITEM], topic_matched=True))
    current = session()
    current['agent_backend'] = {'mode': 'rules', 'state': 'unavailable'}
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('VBA机制'), execute=execute, infer=None)
    assert current['agent_backend'] == {'mode': 'rules', 'state': 'unavailable'}


@pytest.mark.asyncio
async def test_stale_evidence_and_execution_do_not_use_fast_answer():
    execute = AsyncMock(side_effect=[outcome([ITEM], topic_matched=True, direct_reference='ref'), outcome([])])
    infer = AsyncMock()
    current = session()
    assert await knowledge_turn.run_knowledge_turn(
        current, object(), req('安全补丁等级查询'), execute=execute, infer=infer
    )
    assert 'getprop' not in current['messages'][-1]['content']
    execute.reset_mock()
    assert not await knowledge_turn.run_knowledge_turn(
        current, object(), req('设备锁定命令', execute=True), execute=execute, infer=infer
    )
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_informational_miss_defers_to_read_only_retrieval():
    execute = AsyncMock(return_value=outcome([], topic_matched=False))
    infer = AsyncMock()
    current = session()
    assert not await knowledge_turn.run_knowledge_turn(
        current, object(), req('设备锁定命令'), execute=execute, infer=infer
    )
    infer.assert_not_awaited()
    assert current['steps'][-1]['status'] == 'warning'
    assert not current['messages']


def test_lock_direction_rejects_opposite_command_but_keeps_platform_variant():
    direction = knowledge_turn.command_direction('设备锁定命令')
    assert direction == 'lock'
    assert knowledge_turn.relevant_command_claim('fastboot oem at-lock-vboot', direction)
    assert knowledge_turn.relevant_command_claim('fastboot oem board:lock', direction)
    assert not knowledge_turn.relevant_command_claim('fastboot oem at-unlock-vboot', direction)
    assert not knowledge_turn.relevant_command_claim('fastboot flashing unlock', direction)
    assert knowledge_turn.command_direction('锁定和解锁命令') == ''
    assert knowledge_turn.knowledge_route('Android 17 CDD Vulkan 要求是什么') is None


@pytest.mark.asyncio
async def test_headerless_command_direct_answer_uses_verified_literal_block():
    note = {
        **ITEM,
        'title': 'Android系统',
        'heading_path': '',
        'snippet': '屏幕旋转命令：\nsettings get system user_rotation\nsettings put system accelerometer_rotation 0\n',
    }
    execute = AsyncMock(side_effect=[outcome([note], topic_matched=True, direct_reference='ref'), outcome([note])])
    infer = AsyncMock()
    current = session()
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('屏幕旋转命令'), execute=execute, infer=infer)
    infer.assert_not_awaited()
    assert 'settings get system user_rotation' in current['messages'][-1]['content']
    assert current['steps'][-1]['data']['answer_state'] == 'verified'
    assert 'agent_backend' not in current
    assert execute.await_count == 2


@pytest.mark.asyncio
async def test_rejected_model_reference_uses_current_best_source():
    stale = {**ITEM, 'reference': 'other', 'snippet': 'Another exact quote'}
    execute = AsyncMock(side_effect=[outcome([ITEM, stale], topic_matched=True), outcome([]), outcome([ITEM])])
    infer = AsyncMock(
        return_value=BridgeTurnResult(
            ok=True,
            text=json.dumps(
                {
                    'claims': [
                        {
                            'statement': 'Another exact quote',
                            'citations': [{'id': 'E2', 'quote': 'Another exact quote'}],
                        }
                    ]
                }
            ),
        )
    )
    current = session()
    assert await knowledge_turn.run_knowledge_turn(current, object(), req('屏幕旋转命令'), execute=execute, infer=infer)
    assert 'getprop ro.build.version.security_patch' in current['messages'][-1]['content']
    assert 'Another exact quote' not in current['messages'][-1]['content']
    assert current['steps'][-1]['data']['answer_state'] == 'verified_source_fallback'


@pytest.mark.asyncio
async def test_knowledge_turn_propagates_stop_and_tracks_unconfirmed_exit():
    execute = AsyncMock(return_value=outcome([ITEM], topic_matched=True))
    captured_stop = {}

    async def fake_infer(*_args, **kwargs):
        captured_stop['fn'] = kwargs.get('stop')
        assert callable(captured_stop['fn'])
        assert captured_stop['fn']() is False
        return BridgeTurnResult(
            ok=False,
            error='已请求停止 kkagent，但子进程退出尚未确认',
            error_code='stop_unconfirmed',
            exit_confirmed=False,
        )

    current = session()
    handled = await knowledge_turn.run_knowledge_turn(
        current,
        object(),
        req('VBA机制'),
        execute=execute,
        infer=fake_infer,
    )
    assert handled is True
    assert current['agent_backend'] == {'mode': 'kkagent', 'state': 'stop_unconfirmed'}
    current['status'] = 'cancelled'
    assert captured_stop['fn']() is True
