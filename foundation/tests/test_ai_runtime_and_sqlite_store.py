"""Unit tests for foundation.ai_runtime and foundation.sqlite_store."""

from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import requests

from foundation.ai_runtime import (
    extract_json_object,
    invoke_chat_completion,
)
from foundation.sqlite_store import SqliteStore, ensure_columns


class _DemoStore(SqliteStore):
    _REQUIRED_TABLES = frozenset({"demo_items"})
    _FILE_MODE = 0o600

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_items (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL DEFAULT ''
            )
            """
        )
        ensure_columns(
            conn,
            "demo_items",
            {"extra": "TEXT NOT NULL DEFAULT ''"},
        )


def test_sqlite_store_initializes_migrates_and_self_heals(tmp_path):
    db_path = tmp_path / "nested" / "demo.sqlite3"
    store = _DemoStore(db_path)

    with store._transaction() as conn:
        conn.execute("INSERT INTO demo_items (id, label, extra) VALUES (?, ?, ?)", ("1", "alpha", "ok"))

    with store._readonly() as conn:
        row = conn.execute("SELECT id, label, extra FROM demo_items WHERE id = '1'").fetchone()
    assert dict(row) == {"id": "1", "label": "alpha", "extra": "ok"}

    # Simulate external DB recreation without schema: _connect must self-heal.
    db_path.unlink()
    with store._transaction() as conn:
        conn.execute("INSERT INTO demo_items (id, label, extra) VALUES (?, ?, ?)", ("2", "beta", "healed"))
    with store._readonly() as conn:
        row = conn.execute("SELECT label, extra FROM demo_items WHERE id = '2'").fetchone()
    assert dict(row) == {"label": "beta", "extra": "healed"}


def test_extract_json_object_handles_fences_and_thinking_preamble():
    fenced = 'Here is the result:\n```json\n{"root_cause": "SELinux denial", "confidence": "high"}\n```'
    assert extract_json_object(fenced, required_keys=("root_cause",)) == {
        "root_cause": "SELinux denial",
        "confidence": "high",
    }

    thinking = (
        "Thinking Process:\nStep 1: check logs.\n"
        '{"root_cause": "missing permission", "solution": "grant READ_PHONE_STATE"}'
    )
    assert extract_json_object(thinking, required_keys=("root_cause",)) == {
        "root_cause": "missing permission",
        "solution": "grant READ_PHONE_STATE",
    }
    assert extract_json_object("no json here") is None


def test_invoke_chat_completion_retries_transient_error_and_respects_stop():
    provider = {
        "base_url": "https://model.example",
        "model": "glm-local",
        "api_key": "synthetic-key",
    }
    ok_response = Mock()
    ok_response.status_code = 200
    ok_response.json.return_value = {
        "choices": [{"message": {"content": '{"root_cause": "ok"}'}, "finish_reason": "stop"}]
    }

    attempts = {"count": 0}

    def flaky_post(*_args, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise requests.ConnectionError("temporary reset")
        return ok_response

    result = invoke_chat_completion(
        "local_glm",
        provider,
        messages=[{"role": "user", "content": "diagnose"}],
        max_retries=2,
        retry_delay=0.0,
        post_fn=flaky_post,
    )
    assert result.success is True
    assert result.text == '{"root_cause": "ok"}'
    assert attempts["count"] == 2

    stopped = invoke_chat_completion(
        "local_glm",
        provider,
        messages=[{"role": "user", "content": "diagnose"}],
        stop=lambda: True,
        post_fn=flaky_post,
    )
    assert stopped.stopped is True
    assert stopped.state == "stopped"
