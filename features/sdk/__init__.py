"""Android SDK registration and reproducible source search public surface."""

from pathlib import Path

from . import source_api, source_manage_api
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
from .source_provider import (
    SourceProviderError,
    initialize_source_runtime,
    registry_state,
    sdk_sources_available,
    source_registry,
)
from .source_repo_rank import configure_codesearch_hints, configure_knowledge_hints


_SDK_SOURCE_HIDDEN_KEYS = frozenset({
    "repo_root", "password", "token", "secret", "private_key",
})


def pin_workspace_manifest(source_id: str, revision: str = "", *, workspace: str = "") -> dict:
    """Pin an SDK source and (optionally) the checkout a build will compile.

    Without ``workspace`` this pins the source's own workspace. With it, the
    caller (a build job) names the directory it is about to build in: the
    checkout must be at the pinned revision (otherwise the job would compile
    code the pin does not describe), and the returned pin records the host and
    directory it was read from. A local pin must be that same directory; a
    remote pin is read by the source's remote provider over its
    admin-configured SSH connection instead of trusting the local host.
    """
    provider = source_registry().get(source_id)
    root = str(workspace or "").strip()
    if not root:
        return provider.workspace_manifest(revision)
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
    else:
        raise SourceProviderError(
            f"SDK 源 '{source_id}'（{provider.kind}）无法校验构建工作目录的来源",
            status_code=422,
        )
    head = provider.workspace_manifest("HEAD", workspace=root)
    pin = provider.workspace_manifest(revision, workspace=root)
    mismatch = manifest_conflict(pin, head)
    if mismatch:
        raise SourceProviderError(mismatch, status_code=409)
    pin["workspace_binding"] = binding
    return pin


def verify_workspace_manifest(manifest_id: str, revision: str = "") -> dict:
    """Re-resolve a signed workspace pin; a moved workspace raises 409."""
    return source_registry().verify_workspace_manifest(manifest_id, revision)


def list_sdk_sources(request):
    """已登记 SDK 源码源清单，供私人助理 只读查询。

    与 ``GET /api/sdk/sources`` 同一份 registry 结果；展平为 ``sources``，
    便于工具层直接展示。路径与凭据不进入工具结果。
    """
    from fastapi.responses import JSONResponse

    from .source_api import list_sdk_sources as list_registered

    payload = list_registered(request)
    if isinstance(payload, JSONResponse):
        return payload
    sources = []
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict) and isinstance(data.get("sources"), list):
        sources = [
            {
                key: value
                for key, value in item.items()
                if key not in _SDK_SOURCE_HIDDEN_KEYS
            }
            if isinstance(item, dict) else item
            for item in data["sources"]
        ]
    return {"success": True, "sources": sources}


__all__ = [
    "BINDING_KIND_LOCAL",
    "BINDING_KIND_SSH",
    "SourceProviderError",
    "WorkspaceManifest",
    "configure_codesearch_hints",
    "configure_knowledge_hints",
    "initialize_source_runtime",
    "list_sdk_sources",
    "manifest_conflict",
    "manifest_identity",
    "pin_workspace_manifest",
    "public_workspace_binding",
    "registry_state",
    "sdk_sources_available",
    "search_indexed_paths",
    "search_indexed_source",
    "source_api",
    "source_manage_api",
    "verify_workspace_manifest",
    "workspace_binding",
    "workspace_binding_conflict",
]
