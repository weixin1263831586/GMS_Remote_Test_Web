from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from features.redmine.api import (
    send_department_reminder_email,
    update_email_config,
)


def test_reminder_email_requires_email_send_permission():
    principal = SimpleNamespace(has_permission=lambda _permission: False)
    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ):
        response = asyncio.run(send_department_reminder_email(SimpleNamespace()))

    assert response.status_code == 403
    assert "email.send" in response.body.decode("utf-8")


def test_reminder_email_passes_channel_owner_and_ref():
    from features.email import api as email_api

    email_api._rate_events.clear()
    principal = SimpleNamespace(
        username="hcq",
        resource_owner_id="owner-1",
        has_permission=lambda _permission: True,
    )

    class _FakeRequest:
        async def json(self):
            return {"user_id": "42", "issue_ids": ["1001", "1002"]}

    fake_mgr = object()
    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ), patch(
        "features.redmine.api._load_user_map_for_request",
        return_value=[{"id": "42", "name": "Alice", "email": "alice@example.com"}],
    ), patch(
        "features.redmine.api._effective_stale_days", return_value=3
    ), patch(
        "features.redmine.api._get_redmine_base_url", return_value="https://redmine.example.com"
    ), patch(
        "features.redmine.api.get_redmine_config_for_request", return_value=fake_mgr
    ), patch(
        "features.redmine.api.send_email",
        return_value={"sent": True, "mode": "smtp", "error": None},
    ) as send_mock:
        result = asyncio.run(send_department_reminder_email(_FakeRequest()))

    assert result["success"] is True
    send_mock.assert_called_once()
    kwargs = send_mock.call_args.kwargs
    assert kwargs["channel"] == "redmine_reminder"
    assert kwargs["owner_id"] == "owner-1"
    assert kwargs["username"] == "hcq"
    assert kwargs["ref_type"] == "redmine_issue"
    assert kwargs["ref_id"] == "1001,1002"
    email_api._rate_events.clear()


def test_reminder_email_enforces_shared_rate_limit():
    import pytest

    from features.email import api as email_api
    from foundation.web.error_model import ApiError

    email_api._rate_events.clear()
    principal = SimpleNamespace(
        username="rate-test-user",
        resource_owner_id="owner-1",
        has_permission=lambda _permission: True,
    )
    for _ in range(email_api.RATE_LIMIT_MAX_SENDS):
        email_api.enforce_send_rate_limit("rate-test-user")

    with patch(
        "features.redmine.api.require_authenticated_user", return_value=principal
    ), pytest.raises(ApiError) as exc_info:
        asyncio.run(send_department_reminder_email(SimpleNamespace()))

    assert exc_info.value.status_code == 429
    email_api._rate_events.clear()


def test_update_email_config_validates_port_range():
    class _FakeRequest:
        async def json(self):
            return {"smtp_host": "smtp.example.com", "smtp_port": 99999}

    fake_mgr = SimpleNamespace(load_config=lambda: {})
    with patch(
        "features.redmine.api.require_human_principal_when_auth_required"
    ), patch(
        "features.redmine.api.get_redmine_config_for_request", return_value=fake_mgr
    ):
        response = asyncio.run(update_email_config(_FakeRequest()))

    assert response.status_code == 400
    assert "65535" in response.body.decode("utf-8")
