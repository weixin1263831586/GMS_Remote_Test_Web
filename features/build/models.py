from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from foundation.task_runtime.lifecycle import TaskKindContract, TaskPhase, TaskScope, register_task_kind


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


class GerritProjectBinding(BaseModel):
    """Operator-owned exact identity policy for one Gerrit project in one SDK."""
    manifest_projects: list[str] = Field(default_factory=list, max_length=10)
    remote_urls: list[str] = Field(default_factory=list, max_length=10)
    repo_path: str = ""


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
    # sdk_source_id -> Gerrit project -> exact administrator-approved mapping.
    gerrit_project_bindings: dict[str, dict[str, GerritProjectBinding]] = Field(default_factory=dict)


def default_build_environment_schema() -> dict[str, dict[str, Any]]:
    # Known variables keep their specific value restrictions.
    return {"BUILD_NUMBER": {"pattern": r"[A-Za-z0-9._-]{1,64}"}}


def build_environment_policy(template: dict[str, Any]) -> dict[str, Any]:
    """One policy for public form metadata and execution-time validation."""
    schema = template.get("environment_schema", default_build_environment_schema())
    custom = template.get("allow_custom_environment")
    return {
        "allow_custom": bool(schema) if custom is None else custom is True,
        "max_variables": 32,
        "name_pattern": r"[A-Z_][A-Z0-9_]{0,63}",
        "blocked_prefixes": [
            "LD_", "DYLD_", "BASH", "PYTHON", "GIT_", "SSH_", "SHELLOPT",
            "PERL", "RUBY", "NODE_", "NPM_", "GCONV", "GLIBC_", "GMS_",
            "XDG_", "AWS_", "AZURE_", "GOOGLE_APPLICATION_", "KRB5_",
            "CCACHE_", "PKG_CONFIG_", "CMAKE_", "ANDROID_HOST_", "ANDROID_SOONG_",
        ],
        "blocked_names": [
            "PATH", "IFS", "ENV", "HOME", "SHELL", "CDPATH", "GLOBIGNORE",
            "PROMPT_COMMAND", "MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKEFILES",
            "CC", "CXX", "AR", "AS", "LD", "SUDO_ASKPASS", "GIT_ASKPASS",
            "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS",
            "CLASSPATH", "LOCPATH", "ZDOTDIR", "TERMINFO", "TERMINFO_DIRS",
            "OUT_DIR", "OUT_DIR_COMMON_BASE", "ANDROID_BUILD_TOP", "ANDROID_PRODUCT_OUT",
            "JAVA_HOME", "ANDROID_JAVA_HOME", "JAVAC", "CONFIG_SHELL", "COMPILER_PATH",
            "LIBRARY_PATH", "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        ],
        "secret_name_pattern": r"(?:^|_)(?:PASSWORD|PASSWD|TOKEN|SECRET|CREDENTIALS?|PRIVATE_KEY|API_KEY|ACCESS_KEY)(?:_|$)",
        "custom_value_pattern": r"[A-Za-z0-9._+,:/@% =-]{1,256}",
        "custom_max_length": 256,
    }


class BuildTemplateConfig(BaseModel):
    id: str
    name: str = ""
    description: str = ""
    server_id: str = ""
    workspace: str = ""
    init_commands: list[str] = Field(default_factory=list)
    command: str
    parameters_schema: dict[str, dict[str, Any]] = Field(default_factory=dict)
    environment_schema: dict[str, dict[str, Any]] = Field(default_factory=default_build_environment_schema)
    # None preserves an explicitly empty schema as disabled; False is strict allowlist mode.
    allow_custom_environment: bool | None = None
    timeout_sec: int = 21600
    artifact_patterns: list[str] = Field(default_factory=list)
    enabled: bool = True
