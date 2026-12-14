from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from foundation.task_lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind


JOB_QUEUED = "queued"
JOB_RUNNING = "running"
JOB_COMPLETED = "completed"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"

BUILD_JOB = register_task_kind(TaskKindContract(
    kind="build_job",
    scope=TaskScope.ACCOUNT,
    transitions={
        JOB_QUEUED: {JOB_RUNNING, JOB_CANCELLED},
        JOB_RUNNING: {JOB_COMPLETED, JOB_FAILED, JOB_CANCELLED},
    },
    phases={
        JOB_QUEUED: TaskPhase.QUEUED,
        JOB_RUNNING: TaskPhase.RUNNING,
        JOB_COMPLETED: TaskPhase.SUCCEEDED,
        JOB_FAILED: TaskPhase.FAILED,
        JOB_CANCELLED: TaskPhase.CANCELLED,
    },
    terminal=frozenset({JOB_COMPLETED, JOB_FAILED, JOB_CANCELLED}),
    resumable=frozenset({JOB_QUEUED, JOB_RUNNING}),
    cancellable=frozenset({JOB_QUEUED, JOB_RUNNING}),
    idempotent_updates=True,
))
TERMINAL_JOB_STATUSES = BUILD_JOB.terminal


class BuildJobCreateRequest(BaseModel):
    server_id: str
    template_id: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    server_password: str = ""
    source_type: str = "manual"
    source_key: str = ""
    owner: str = ""
    actor_id: str = ""
    automation_run_id: str = ""
    # Workspace provenance is optional but never guessed: when an SDK source is
    # named, its workspace manifest must resolve or job creation fails closed.
    sdk_source_id: str = ""
    sdk_revision: str = ""


class BuildServerConfig(BaseModel):
    id: str
    name: str = ""
    host: str = ""
    port: int = 22
    username: str = ""
    auth: dict[str, Any] = Field(default_factory=dict)
    workspace_root: str = ""
    max_concurrent_jobs: int = 1
    backend: str = "ssh"
    artifact_patterns: list[str] = Field(default_factory=list)
    gerrit_patch_builds: bool = False
    gerrit_fetch_base: str = ""


class BuildTemplateConfig(BaseModel):
    id: str
    name: str = ""
    description: str = ""
    server_id: str = ""
    workspace: str = ""
    init_commands: list[str] = Field(default_factory=list)
    command: str
    parameters_schema: dict[str, dict[str, Any]] = Field(default_factory=dict)
    timeout_sec: int = 21600
    artifact_patterns: list[str] = Field(default_factory=list)
    enabled: bool = True
