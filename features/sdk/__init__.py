"""Android SDK registration and reproducible source search public surface."""

import inspect
from pathlib import Path

from . import source_api, source_manage_api
from .preflight_index import (
    cross_process_preflight_cached,
    get_preflight_index_metrics,
    invalidate_sdk_preflight_cache,
)
from .source_codesearch import (
    search_indexed_paths,
    search_indexed_source,
)
from .source_manifest import (
    BINDING_KIND_LOCAL,
    BINDING_KIND_SSH,
    WorkspaceManifest,
    manifest_conflict,
    manifest_identity,
    public_workspace_binding,
    workspace_binding,
    workspace_binding_conflict,
)
from .source_project_identity import project_probe_environment
from .source_provider import (
    DEFAULT_SDK_OWNER_ID,
    SourceProviderError,
    initialize_source_runtime,
    registry_state,
    sdk_sources_available,
    source_registry,
)
from .source_repo_rank import configure_codesearch_hints, configure_knowledge_hints


_SDK_SOURCE_FIELDS = frozenset({
    "source_id", "provider", "default_revision", "android_version", "repo_root_exposed",
    "ssh_host", "ssh_port", "ssh_username", "multi_repo", "discover_repos",
})


def _registry_for(owner_id: str | None = None):
    if owner_id is None:
        return source_registry()
    params = inspect.signature(source_registry).parameters
    if "owner_id" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return source_registry(owner_id=owner_id)
    return source_registry()


def validate_workspace_source(
    source_id: str,
    workspace: str,
    expected_binding: dict | None = None,
    *,
    require_registered_root: bool = False,
    owner_id: str | None = None,
):
    """Verify the configured provider and workspace binding without connecting to the SDK."""
    provider = _registry_for(owner_id).get(source_id)
    root = workspace.strip()
    if provider.kind == "local_git":
        if Path(provider.config.repo_root).resolve() != Path(root).resolve():
            raise SourceProviderError("SDK 源与构建工作目录不一致", status_code=409)
        binding = workspace_binding(kind=BINDING_KIND_LOCAL, workspace=root)
    elif provider.kind == "ssh_git":
        binding = workspace_binding(
            kind=BINDING_KIND_SSH,
            workspace=root,
            host=provider.config.ssh_host,
            port=provider.config.ssh_port,
            username=provider.config.ssh_username,
        )
        if require_registered_root:
            registered = workspace_binding(
                kind=BINDING_KIND_SSH, workspace=provider.config.repo_root,
                host=provider.config.ssh_host, port=provider.config.ssh_port,
                username=provider.config.ssh_username,
            )
            if workspace_binding_conflict({"workspace_binding": registered}, {"workspace_binding": binding}):
                raise SourceProviderError("补丁编译目录须与已登记 SDK 的目录一致", status_code=409)
    else:
        raise SourceProviderError(
            f"SDK 源 '{source_id}'（{provider.kind}）无法校验构建工作目录的来源",
            status_code=422,
        )
    if expected_binding is not None:
        mismatch = workspace_binding_conflict(
            {"workspace_binding": expected_binding}, {"workspace_binding": binding},
        )
        if mismatch:
            raise SourceProviderError(f"SDK 源工作区不在该构建服务器上：{mismatch}", status_code=409)
    return provider, binding


def resolve_workspace_projects(
    source_id: str,
    *,
    workspace: str,
    expected_binding: dict,
    requests: dict,
    owner_id: str = "",
    refresh: bool = False,
) -> dict:
    """Resolve repository identity only on the registered, bound SDK checkout."""
    provider, _ = validate_workspace_source(
        source_id,
        workspace,
        expected_binding,
        require_registered_root=True,
        owner_id=owner_id or None,
    )
    if provider.kind != "ssh_git":
        raise SourceProviderError("补丁仓库解析需要已登记 SSH SDK", status_code=422)
    return provider.read_project_identity(
        workspace, requests, owner_id=owner_id, refresh=refresh,
    )


def pin_workspace_manifest(
    source_id: str,
    revision: str = "",
    *,
    workspace: str = "",
    expected_binding: dict | None = None,
    owner_id: str | None = None,
) -> dict:
    """Pin the manifest and confirm that the named checkout is at that revision."""
    root = workspace.strip()
    if not root:
        if expected_binding is not None:
            raise SourceProviderError("校验预期绑定需要指定工作区", status_code=422)
        return _registry_for(owner_id).get(source_id).workspace_manifest(revision)
    provider, binding = validate_workspace_source(
        source_id, root, expected_binding, owner_id=owner_id
    )
    head = provider.workspace_manifest("HEAD", workspace=root)
    pin = provider.workspace_manifest(revision, workspace=root)
    mismatch = manifest_conflict(pin, head)
    if mismatch:
        raise SourceProviderError(mismatch, status_code=409)
    pin["workspace_binding"] = binding
    return pin


def verify_workspace_manifest(
    manifest_id: str, revision: str = "", *, owner_id: str | None = None
) -> dict:
    """Re-resolve a signed workspace pin; a moved workspace raises 409."""
    return _registry_for(owner_id).verify_workspace_manifest(manifest_id, revision)


def list_sdk_sources(request) -> dict:
    """Read the authorized SDK inventory for Web and Assistant consumers."""
    from features.auth import principal_owner_id_when_auth_required, require_agent_scope

    require_agent_scope("sdk.read")(request)
    owner_id = principal_owner_id_when_auth_required(request) or DEFAULT_SDK_OWNER_ID
    try:
        sources = [
            {key: value for key, value in source.items() if key in _SDK_SOURCE_FIELDS}
            for source in source_registry(owner_id=owner_id).list_sources()
        ]
    except SourceProviderError as exc:
        raise exc.as_api_error() from exc
    return {"success": True, "sources": sources}


__all__ = [
    "BINDING_KIND_LOCAL",
    "BINDING_KIND_SSH",
    "SourceProviderError",
    "WorkspaceManifest",
    "configure_codesearch_hints",
    "configure_knowledge_hints",
    "cross_process_preflight_cached",
    "get_preflight_index_metrics",
    "initialize_source_runtime",
    "invalidate_sdk_preflight_cache",
    "list_sdk_sources",
    "manifest_conflict",
    "manifest_identity",
    "pin_workspace_manifest",
    "project_probe_environment",
    "public_workspace_binding",
    "registry_state",
    "resolve_workspace_projects",
    "sdk_sources_available",
    "search_indexed_paths",
    "search_indexed_source",
    "source_api",
    "source_manage_api",
    "validate_workspace_source",
    "verify_workspace_manifest",
    "workspace_binding",
    "workspace_binding_conflict",
]
