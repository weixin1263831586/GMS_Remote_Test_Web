"""Tests for three-tier websites & utility-tools persistence and environment defaults."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from features.system import tools_data_api, utility_tools_api
from foundation.config.paths import (
    example_config_path,
    user_utility_tools_path,
    utility_tools_config_path,
    websites_config_path,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(tools_data_api.router)
    app.include_router(utility_tools_api.router)
    return TestClient(app)


def test_canonical_shortcut_paths(tmp_path, monkeypatch):
    monkeypatch.delenv('GMS_CONFIG_ROOT', raising=False)
    monkeypatch.delenv('GMS_DATA_ROOT', raising=False)

    assert websites_config_path(tmp_path) == tmp_path / 'configs' / 'local' / 'websites.json'
    assert utility_tools_config_path(tmp_path) == tmp_path / 'configs' / 'local' / 'utility_tools.json'
    assert user_utility_tools_path(tmp_path) == tmp_path / 'data' / 'settings' / 'user_utility_tools.json'


def test_example_templates_exist_and_validate():
    websites_example = example_config_path(PROJECT_ROOT, 'websites.json')
    utility_example = example_config_path(PROJECT_ROOT, 'utility_tools.json')

    assert websites_example.is_file()
    assert utility_example.is_file()

    websites_payload = json.loads(websites_example.read_text(encoding='utf-8'))
    tools_data_api._validate_tools_data(websites_payload['tools'])

    utility_payload = json.loads(utility_example.read_text(encoding='utf-8'))
    validated = utility_tools_api._validate_utility_tools_state(utility_payload)
    assert validated['schema_version'] == 1
    assert '常用工具' in validated['categories']


def test_websites_three_tier_precedence_and_save_defaults(tmp_path, monkeypatch):
    user_file = tmp_path / 'data' / 'settings' / 'user_tools.json'
    local_file = tmp_path / 'configs' / 'local' / 'websites.json'
    monkeypatch.setattr(tools_data_api, 'TOOLS_DATA_FILE', str(user_file))
    monkeypatch.setattr(tools_data_api, 'WEBSITES_CONFIG_FILE', str(local_file))
    monkeypatch.setattr(tools_data_api, 'owner_id_from_request', lambda _req: 'alice')
    monkeypatch.setattr(tools_data_api, 'require_human_principal_when_auth_required', lambda _req: None)

    client = _make_client()

    # 1. No user data, no local default -> falls back to example template.
    resp = client.get('/api/websites/load')
    assert resp.status_code == 200
    body = resp.json()
    assert body['success'] is True
    assert body['source'] == 'example_default'
    assert body['has_user_data'] is False
    assert 'Google' in body['tools']

    # 2. Save environment defaults -> configs/local/websites.json takes over for fresh users.
    env_tools = {'团队': [{'icon': '🏢', 'title': '内网门户', 'url': 'https://portal.example.local'}]}
    save_def = client.post('/api/websites/save-defaults', json={'tools': env_tools})
    assert save_def.status_code == 200
    assert local_file.is_file()

    resp2 = client.get('/api/websites/load')
    body2 = resp2.json()
    assert body2['source'] == 'local_default'
    assert body2['has_user_data'] is False
    assert body2['tools'] == env_tools

    # 3. User-specific save overrides environment default.
    user_tools = {'个人': [{'icon': '🔖', 'title': 'Docs', 'url': 'https://docs.example.com'}]}
    assert client.post('/api/websites/save', json={'tools': user_tools}).status_code == 200
    resp3 = client.get('/api/websites/load')
    body3 = resp3.json()
    assert body3['source'] == 'user'
    assert body3['has_user_data'] is True
    assert body3['tools'] == user_tools


def test_utility_tools_three_tier_precedence_and_manifest_extension(tmp_path, monkeypatch):
    user_file = tmp_path / 'data' / 'settings' / 'user_utility_tools.json'
    local_file = tmp_path / 'configs' / 'local' / 'utility_tools.json'
    tools_dir = tmp_path / 'tools'
    tools_dir.mkdir(parents=True)
    custom_bin = tools_dir / 'custom_helper.sh'
    custom_bin.write_text('#!/bin/sh\necho ok\n', encoding='utf-8')

    monkeypatch.setattr(utility_tools_api, 'USER_UTILITY_TOOLS_FILE', str(user_file))
    monkeypatch.setattr(utility_tools_api, 'UTILITY_TOOLS_CONFIG_FILE', str(local_file))
    monkeypatch.setattr(utility_tools_api, 'UTILITY_TOOLS_DIR', tools_dir)
    monkeypatch.setattr(utility_tools_api, 'owner_id_from_request', lambda _req: 'bob')
    monkeypatch.setattr(utility_tools_api, 'require_human_principal_when_auth_required', lambda _req: None)

    client = _make_client()

    # 1. No user data, no local default -> falls back to example template.
    resp = client.get('/api/utility-tools/load')
    assert resp.status_code == 200
    body = resp.json()
    assert body['success'] is True
    assert body['source'] == 'example_default'
    assert body['has_user_data'] is False
    assert '常用工具' in body['state']['categories']

    # 2. Save environment defaults with custom download_manifest -> persisted to configs/local/utility_tools.json.
    env_state = {
        'schema_version': 1,
        'categories': {
            '常用工具': [{'icon': '📦', 'title': '自定义脚本', 'tool_id': 'custom-helper'}],
        },
        'category_meta': {'常用工具': {'icon': '🧰', 'color': 'var(--info-color)'}},
        'hidden_builtins': ['builtin-weekly-report'],
        'hidden_categories': [],
    }
    save_def = client.post(
        '/api/utility-tools/save-defaults',
        json={
            'state': env_state,
            'download_manifest': {
                'custom-helper': {'path': 'custom_helper.sh', 'download_name': 'custom_helper.sh'},
                'escape-attempt': {'path': '../etc/passwd', 'download_name': 'passwd'},
            },
        },
    )
    assert save_def.status_code == 200
    assert local_file.is_file()

    # Subsequent save-defaults without download_manifest preserves existing manifest.
    assert client.post('/api/utility-tools/save-defaults', json={'state': env_state}).status_code == 200
    persisted_local = json.loads(local_file.read_text(encoding='utf-8'))
    assert 'custom-helper' in persisted_local['download_manifest']

    # Load returns local_default when user has no personal override.
    resp2 = client.get('/api/utility-tools/load')
    body2 = resp2.json()
    assert body2['source'] == 'local_default'
    assert body2['has_user_data'] is False
    assert body2['state']['hidden_builtins'] == ['builtin-weekly-report']

    # Custom manifest entry downloads cleanly; path traversal is rejected with 403.
    dl_ok = client.get('/api/tools/download/custom-helper')
    assert dl_ok.status_code == 200
    assert b'echo ok' in dl_ok.content
    dl_bad = client.get('/api/tools/download/escape-attempt')
    assert dl_bad.status_code == 403

    # 3. User-specific save overrides environment defaults.
    user_state = {
        'schema_version': 1,
        'categories': {'测试工具': [{'icon': '🔧', 'title': '个人工具', 'url': 'https://tool.example.com'}]},
        'category_meta': {},
        'hidden_builtins': [],
        'hidden_categories': ['报告工具'],
    }
    assert client.post('/api/utility-tools/save', json={'state': user_state}).status_code == 200
    resp3 = client.get('/api/utility-tools/load')
    body3 = resp3.json()
    assert body3['source'] == 'user'
    assert body3['has_user_data'] is True
    assert body3['state']['hidden_categories'] == ['报告工具']
