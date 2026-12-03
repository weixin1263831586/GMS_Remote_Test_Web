"""Identity and authorization are independent; missing service ownership fails closed."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from features.auth import CurrentUser, require_human_principal, require_identity_context


def request_for(user, method="session"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user, auth_method=method))


def test_human_identity_is_independent_of_host_and_elevation():
    request = request_for(CurrentUser("account-1", "alice", "user"))
    request.state.is_elevated = True
    identity = require_identity_context(request)
    assert (identity.user_id, identity.actor_id, identity.owner_id) == ("account-1",) * 3
    assert identity.principal.role == "user"
    assert identity.host_id is None


def test_machine_has_separate_actor_and_owner():
    request = request_for(CurrentUser("agent:x", "agent:x", "agent_service",
                                      resource_owner_id="account-1"), "agent_token")
    identity = require_identity_context(request)
    assert identity.user_id is None
    assert identity.actor_id == "agent:x"
    assert identity.owner_id == "account-1"


def test_missing_machine_owner_cannot_become_anonymous():
    request = request_for(CurrentUser("agent:x", "agent:x", "agent_service"), "agent_token")
    with pytest.raises(HTTPException) as raised:
        require_identity_context(request, development_resolver=lambda _: "host")
    assert raised.value.status_code == 401


@pytest.mark.parametrize(("actor", "role", "method"), [
    ("agent:x", "agent_service", "agent_token"),
    ("automation:x", "user", "machine_authority"),
])
def test_internal_adapter_cannot_treat_machine_principal_as_browser_user(actor, role, method):
    request = request_for(CurrentUser(actor, actor, role, resource_owner_id="account-1"), None)
    identity = require_identity_context(request)
    assert identity.auth_method == method and identity.user_id is None
    with pytest.raises(HTTPException) as denied:
        require_human_principal(request)
    assert denied.value.status_code == 403
