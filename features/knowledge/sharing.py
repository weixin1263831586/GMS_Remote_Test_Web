"""One explicit shared corpus; never use an administrator account as its owner."""
from __future__ import annotations

from fastapi import HTTPException

from features.auth import get_authenticated_user
from features.users import owner_id_from_request

from .storage import LEGACY_DEFAULT_SPACES, PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE


def private_owner(request):
    owner = owner_id_from_request(request)
    if owner == PUBLIC_KNOWLEDGE_OWNER:
        raise HTTPException(status_code=403, detail="Invalid knowledge principal")
    return owner


def public_reader(request):
    user = get_authenticated_user(request)
    return user if user and getattr(request.state, "auth_method", None) == "session" else None


def require_public_admin(request):
    user = public_reader(request)
    if not user or user.role != "admin":
        raise HTTPException(status_code=403, detail="公共知识库仅管理员可修改")
    return user


def storage_scope(store, request, space_id, *, write=False, default=False):
    """Resolve an explicit space to its authorized owner. Unknown IDs never fall back."""
    owner = private_owner(request)
    space_id = str(space_id or "").strip()
    if space_id == PUBLIC_KNOWLEDGE_SPACE:
        if write:
            require_public_admin(request)
        elif not public_reader(request):
            raise HTTPException(status_code=401, detail="公共知识库需要登录")
        store.ensure_default_spaces(PUBLIC_KNOWLEDGE_OWNER)
        return PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE
    if space_id in {item[0] for item in LEGACY_DEFAULT_SPACES} or (default and not space_id):
        return owner, store.default_space_id(owner, space_id or "gms", create=write)
    if space_id and space_id not in {row["space_id"] for row in store.list_spaces(owner)}:
        raise HTTPException(status_code=404, detail="知识库不存在")
    return owner, space_id


def readable_scopes(store, request, space_id=""):
    if space_id:
        return [storage_scope(store, request, space_id)]
    scopes = [(private_owner(request), "")]
    if public_reader(request):
        scopes.append((PUBLIC_KNOWLEDGE_OWNER, PUBLIC_KNOWLEDGE_SPACE))
    return scopes


def resource_owner(store, request, resource_id, *, node=False, write=False):
    owner = private_owner(request)
    exists = store.has_node if node else store.get_doc
    if exists(owner, resource_id):
        return owner
    if public_reader(request) and exists(PUBLIC_KNOWLEDGE_OWNER, resource_id):
        if write:
            require_public_admin(request)
        return PUBLIC_KNOWLEDGE_OWNER
    raise HTTPException(status_code=404, detail="节点不存在" if node else "文档不存在")


def with_access(row, request, owner):
    shared = owner == PUBLIC_KNOWLEDGE_OWNER
    user = public_reader(request) if shared else None
    return {**row, "visibility": "public" if shared else "private",
            "can_manage": not shared or bool(user and user.role == "admin")}
