"""远端只读 git SDK 源码 provider（ssh_git）。

SDK 仓库位于远端编译服务器时的只读检索 provider：经 ADR 0004 唯一 SSH
执行层（``SSHManager`` 连接池 + ``SSHExecutor``）在远端执行只读 git 四件套
（``rev-parse --verify`` / ``log -1`` / ``grep`` / ``show``），继承
:class:`~features.sdk.source_local_git.LocalGitProvider`
的 result_id 签名与分段读取语义；SSH 目标与凭据只来自管理员部署配置
（``sdk_sources.providers``，环境变量优先）。

只读保证（三层结构性强制）：

- 子命令白名单 ``_READONLY_GIT_SUBCOMMANDS``：``_git_command`` 之外直接抛
  编程错误（500），不存在任何写入/删除/网络子命令通道；
- 全参数 ``shlex.quote``：revision / query / path 永远不会离开引号边界，
  无法与远端 shell 元字符拼接；
- 统一 ``--no-optional-locks``：远端仓库不产生/更新 ``index.lock`` 等副作用。

与 local_git 的语义差异（如实声明，evidence gate 依赖此契约）：

- ``reproducible`` 仍为 True：revision 解析为 commit，read 走
  ``git cat-file blob <commit>:<path>``，与 local_git 相同的 blob 语义；
- 行视图与字节视图共用同一条经执行器字节汇的传输路径
  （:meth:`SSHGitProvider._write_blob`），``blob_sha256`` 是原始字节的
  SHA-256：非 UTF-8 内容不会被 ``errors="replace"`` 改写后再摘要，两种
  视图对同一 blob 给出相同校验和。行视图只做显示层 UTF-8 解码；
- 行视图保留原有 8MB 上限：超过 ``MAX_BLOB_BYTES`` 的 blob 按「文件不存在
  或超过读取上限」返回 404，**不**截取前缀——前缀配上整块 blob 的
  ``blob_sha256``/``total_lines``/``reproducible`` 会把部分证据标成完整
  证据。这类大文件仍可用字节视图无损分页读取；
- 全树 grep 输出超过执行器 8MB 捕获上限时按截断处理（``limited=True``），
  不报错——与 local_git 的 deadline 截断语义一致。
"""

from __future__ import annotations

import contextvars
import copy
import json
import shlex
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any, BinaryIO

from foundation.proc.command_result import CommandResult

# 与执行器共用同一截断标记（单一来源）；ssh_git 输出内出现该标记意味着
# 远端输出超过执行器捕获上限，搜索结果必须如实上报 limited=True。
from foundation.ssh_runtime.executor import _TRUNCATION_MARKER, ssh_executor

from .source_local_git import LocalGitProvider
from .source_provider_contract import (
    _COMMIT_RE,
    MAX_BLOB_BYTES,
    SEARCH_DEFAULT_LIMIT,
    SEARCH_MAX_LIMIT,
    ProviderConfig,
    SourceProviderError,
    _safe_repo_path,
)


# 远端 git grep 全树耗时与本地同量级；上限放宽到 120s 覆盖跨机房链路。
SSH_GIT_DEFAULT_TIMEOUT_SECONDS = 60
SSH_GIT_GREP_TIMEOUT_SECONDS = 120
# repo_manifest 多仓模式的墙钟预算：全局 deadline（波间检查）与单分片
# execute 超时共用该值。实际最坏墙钟 ≈ deadline + 最后一波（≤100s）+
# 命中仓回查 60s ≈ 260s；冷缓存（首次子仓发现 +180s）可达 ~440s。
# 客户端 HTTP 预算由 GMS_SDK_CURL_TIMEOUT（CLI 默认 480s）覆盖，
# 全仓超时返回 limited 结果 + hint（path_filter 过滤命中路径并优先相关仓，
# 不减少检索仓库集合；需要限制仓库数时应注册明确的子仓源）。
SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS = 100
# 全量发现模式：并行 SSH 分片参数（每分片一条独立连接、一条串行循环命令）。
# - 每片 32 仓按实测吞吐校准（远端 0.7-1.5s/仓 → 每片 25-50s，100s 内）；
# - 每波最多 8 条并发连接：远端 sshd MaxStartups 默认 10:30:100（同时建连
#   超过 10 个随机丢弃连接，banner 报错实测复现），8 条留安全余量；
# - 分片数超过一波时自动分波执行（波内并行、波间串行）；
# - 仓级 timeout 隔离巨型仓（prebuilts/clang 单仓 90s+ 实测，跳过保其余）。
SSH_GIT_SHARD_REPOS = 32              # 每片仓数（ceil 分片）
SSH_GIT_SHARD_WAVE_SIZE = 8           # 每波并发连接数
SSH_GIT_PER_REPO_TIMEOUT_SECONDS = 15  # 单仓 grep 远端超时（跳过慢仓）
SSH_GIT_DISCOVER_TIMEOUT_SECONDS = 180
SSH_GIT_DISCOVER_MAX_REPOS = 8192     # 发现子仓数的防御上限
# metadata 逐仓收集 HEAD 的仓数上限：超过则只返回 repo_count（上千仓的
# 逐仓 rev-parse 是分钟级操作，metadata 不承担这个成本）。
SSH_GIT_HEADS_MAX_REPOS = 64
# Cross-provider per-server cap; individual searches must not multiply sshd load.
SSH_GIT_SERVER_CONCURRENCY = 4
_SERVER_LIMIT_LOCK = threading.Lock()
_SERVER_LIMITERS: dict[tuple[str, int, str], threading.BoundedSemaphore] = {}
_SEARCH_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "sdk_source_search_deadline", default=None
)

# 唯一放行的远端 git 子命令（只读）；其他子命令一律编程错误。
_READONLY_GIT_SUBCOMMANDS = frozenset({"rev-parse", "log", "grep", "show", "cat-file"})

# 多仓输出协议（固定标记，不来自用户输入）：
#   @@GMS_SDK_REPO@@<repo>\t<commit>   —— 仓库切换头（commit 可为 HEAD 占位）
#   @@GMS_SDK_SUBJ@@<subject>          —— 仓库提交主题（metadata 专用）
#   <commit>:<rel path>\0<line>\0<text> —— git grep -z -n 记录
_REPO_SEP = "@@GMS_SDK_REPO@@"
_SUBJ_SEP = "@@GMS_SDK_SUBJ@@"
_INCOMPLETE_SEP = "@@GMS_SDK_INCOMPLETE@@"
_HEAD_LABEL = "HEAD"


def _stderr_tail(result: CommandResult) -> str:
    lines = (result.stderr or "").strip().splitlines()
    return (lines[-1][:200] if lines else "") or f"git exit {result.code}"


def _is_head_label(label: str, default_revision: str) -> bool:
    """多仓模式允许的 revision 标签：空 / HEAD / 源声明的默认 revision。

    多仓检索固定在各子仓 HEAD 上执行；默认 revision（如静态配置声明的
    "main"）是源注册时已知的标签语义，允许作为同义标签通过。其他显式
    revision（分支/tag/commit）必须拒绝——静默用 HEAD 结果冒充目标版本
    会让跨版本补丁归属分析误判根因。
    """
    value = str(label or "").strip().lower()
    if not value or value == "head":
        return True
    declared = str(default_revision or "").strip().lower()
    return bool(declared) and value == declared


def _parse_remote_grep_output(
    stdout: str, commit: str, path_filter: str, limit: int,
) -> tuple[list[dict], int, bool]:
    """解析远端 ``git grep -z -n`` 记录流，返回 (matches, scanned, limited)。

    记录协议与 :mod:`source_git_search` 相同：``<commit>:<path>\\0<line>\\0
    <text>\\n``。与本地解析的差异：SSHExecutor 按 8MB 上限截断整流并追加
    截断标记，残留的半条记录只说明截断，不能当作协议错误，因此统一降级为
    ``limited=True``（与 local_git 的 deadline 截断语义一致）。
    """
    matches: list[dict] = []
    scanned = 0
    limited = False
    prefix = commit + ":"
    fields: list[str] = []
    start = 0
    length = len(stdout)
    while start < length and not limited:
        delimiter = "\0" if len(fields) < 2 else "\n"
        end = stdout.find(delimiter, start)
        if end < 0:
            break
        fields.append(stdout[start:end])
        start = end + 1
        if len(fields) != 3:
            continue
        label, line_number, snippet = fields
        fields = []
        scanned += 1
        if not label.startswith(prefix) or not line_number.isdigit():
            raise SourceProviderError("git grep 远端输出格式无效", status_code=502)
        path = label[len(prefix):]
        if path_filter and path_filter not in path.lower():
            continue
        matches.append({
            "path": path, "line": int(line_number), "snippet": snippet[:400],
        })
        if len(matches) > limit:
            limited = True
    # 截断标记、半条记录（start < length）或未闭合字段都按截断上报。
    incomplete = bool(fields) or start < length
    return matches[:limit], scanned, limited or _TRUNCATION_MARKER in stdout or incomplete


def _parse_multi_output(
    stdout: str, path_filter: str, limit: int, strip_root: str = "", *, exact_path: bool = False,
) -> tuple[list[dict], int, bool]:
    """解析多仓聚合的 grep 记录流，返回 (matches, scanned, limited)。

    仓库切换头 ``@@REPO@@<repo>\\t<commit>`` 决定后续记录的归属；头里的
    仓库路径先经 ``strip_root`` 归一化为 SDK 相对路径，文件路径转成
    ``<repo rel>/<记录 path>``。截断标记或半条记录如实上报
    ``limited=True``（与单仓模式一致）。
    """
    matches: list[dict] = []
    scanned = 0
    limited = False
    incomplete = False
    current: tuple[str, str] | None = None  # (repo_rel, commit)
    start = 0
    length = len(stdout)
    while start < length and not limited:
        end = stdout.find("\n", start)
        if end < 0:
            # 尾部残行：流被截断在行中间。
            limited = True
            break
        unit = stdout[start:end]
        start = end + 1
        if unit == _INCOMPLETE_SEP:
            incomplete = True
            continue
        if unit.startswith(_REPO_SEP):
            header = unit[len(_REPO_SEP):]
            repo_abs, _, commit = header.partition("\t")
            commit = commit.strip()
            # 分片命令在 grep 前解析真实 SHA 并随头携带（与检索绑定）。
            if not _COMMIT_RE.match(commit):
                raise SourceProviderError("多仓输出头格式无效", status_code=502)
            repo_rel = repo_abs.rstrip("/")
            root = strip_root.rstrip("/")
            if root and repo_rel.startswith(root + "/"):
                repo_rel = repo_rel[len(root) + 1:]
            current = (repo_rel, commit)
            continue
        if unit.startswith(_SUBJ_SEP):
            # heads 输出里的主题行（search 流不会出现，忽略即可）。
            continue
        if not unit:
            continue
        if current is None:
            raise SourceProviderError("多仓 grep 输出缺少仓库头", status_code=502)
        fields = unit.split("\0")
        if len(fields) != 3:
            # 截断在记录中间：残记录按协议丢弃，如实上报截断。
            limited = True
            break
        label, line_number, snippet = fields
        scanned += 1
        prefix = current[1] + ":"
        if not label.startswith(prefix) or not line_number.isdigit():
            raise SourceProviderError("git grep 远端输出格式无效", status_code=502)
        full_path = current[0] + "/" + label[len(prefix):]
        if exact_path and full_path != path_filter:
            raise SourceProviderError("限定文件检索返回了其他路径", status_code=502)
        if not exact_path and path_filter and path_filter not in full_path.lower():
            continue
        matches.append({
            "path": full_path,
            "line": int(line_number),
            "snippet": snippet[:400],
            "repo": current[0],
            "commit": current[1],
        })
        if len(matches) > limit:
            limited = True
    return matches[:limit], scanned, limited or incomplete or _TRUNCATION_MARKER in stdout


class SSHGitProvider(LocalGitProvider):
    """在远端编译服务器上对 SDK Git 仓库做只读检索的 provider。"""

    kind = "ssh_git"

    def __init__(self, config: ProviderConfig, secret: bytes):
        super().__init__(config, secret)
        self._multi = bool(config.repos) or config.discover_repos
        self._repos = config.repos
        self._repo_abs = {self._repo_rel(repo): repo for repo in config.repos}
        # 全量发现模式的状态：repos 清单缓存（进程内 + 磁盘）与加载锁；
        # 首次检索时枚举远端子仓，TTL 过期后由下次检索刷新。
        self._discovered_repos: tuple[str, ...] | None = None
        self._discovered_at: float = 0.0
        self._discover_lock = threading.Lock()
        self._search_lock = threading.Lock()
        self._inflight_searches: dict[tuple, Future] = {}
        self._pinned_search_cache: dict[tuple, dict[str, Any]] = {}
        self._blob_cache: dict[tuple[str, str], bytes] = {}
        self._scoped_repos: dict[str, str] = {}
        # 延迟 import：source.system.ssh 同包模块；连接池容量小、按需复用。
        from features.system import SSHManager

        self._ssh = SSHManager(pool_size=4)

    # ------------------------------------------------------------- plumbing

    def _repo_rel(self, repo: str) -> str:
        """远端子仓绝对路径 → SDK 根相对路径（root 缺失时原样返回）。"""
        root = self.config.repo_root.rstrip("/")
        if root and repo.startswith(root + "/"):
            return repo[len(root) + 1:]
        return repo.rstrip("/")

    def _owning_repo_rel(self, path: str) -> str | None:
        """全 SDK 相对路径 → 所属子仓相对路径（最长前缀匹配）。"""
        best: str | None = None
        # Explicitly validated repositories bypass cold full-tree discovery on read.
        with self._search_lock:
            scoped = tuple(self._scoped_repos.items())
        for rel, _remote in scoped:
            if path.startswith(rel + "/"):
                if best is None or len(rel) > len(best):
                    best = rel
        if best is not None:
            return best
        for repo in self._repos_all():
            rel = self._repo_rel(repo)
            if path == rel or path.startswith(rel + "/"):
                if best is None or len(rel) > len(best):
                    best = rel
        return best

    # ---------------------------------------------------- repo discovery

    def _discover_command(self) -> str:
        """全量子仓枚举的固定模板（只读，无任何来自用户输入的插值）。

        目录型 ``.git``（普通仓）免校验直接采纳——其父目录必是 git 仓；
        仅 gitfile/submodule 型（``.git`` 为文件）才执行 ``rev-parse``
        校验（AOSP 树里极少）。``-maxdepth 6`` 覆盖 AOSP 最深层子仓且
        剪除深目录遍历；``out/``（构建产物，百万级文件）与 ``.repo``
        内部结构显式剪除——不加 maxdepth 时全树 find 在真实 SDK 上是
        分钟级（实测 180s 超时）。
        """
        return (
            "find " + shlex.quote(self.config.repo_root)
            + " -maxdepth 6 "
            + r"\( -name out -o -path '*/out/*' -o -path '*/.repo/*' \) -prune -o "
            + "-name .git \\( -type d -o -type f \\) -prune -print 2>/dev/null "
            + "| while read -r g; do "
            + "if [ -d \"$g\" ]; then printf '%s\\n' \"${g%/.git}\"; "
            + "else d=$(dirname \"$g\"); "
            + "git --no-optional-locks -C \"$d\" rev-parse --git-dir >/dev/null 2>&1 "
            + "&& printf '%s\\n' \"$d\"; fi; done | sort"
        )

    def _cache_path(self):
        """发现结果磁盘缓存路径（data_root/sdk_source_discovery/<hash>.json）。"""
        import hashlib

        from foundation.config import settings

        key = json.dumps([
            self.config.owner_id,
            self.config.ssh_host, self.config.ssh_port, self.config.ssh_username,
            self.config.repo_root,
        ], ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return settings.data_root / "sdk_source_discovery" / f"{digest}.json"

    def _load_discovered(self) -> tuple[str, ...] | None:
        """读取未过期的磁盘缓存（进程内缓存未命中时）。"""
        try:
            path = self._cache_path()
            if not path.is_file():
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
            generated = float(payload.get("generated_at") or 0)
            if time.time() - generated > self.config.discover_ttl_hours * 3600:
                return None
            repos = payload.get("repos")
            if not isinstance(repos, list) or not repos:
                return None
            return tuple(str(r) for r in repos)
        except Exception:
            return None

    def _store_discovered(self, repos: tuple[str, ...]) -> None:
        try:
            from foundation.config.private import write_private_json

            write_private_json(self._cache_path(), {
                "generated_at": time.time(),
                "source_id": self.config.source_id,
                "repo_root": self.config.repo_root,
                "repo_count": len(repos),
                "repos": list(repos),
            })
        except Exception:
            # 缓存写失败不影响检索（只是下次要重新发现）。
            pass

    def _repos_all(self) -> tuple[str, ...]:
        """当前生效的子仓清单（发现模式下惰性加载/刷新）。"""
        if not self.config.discover_repos:
            return self._repos
        now = time.time()
        if (
            self._discovered_repos is not None
            and now - self._discovered_at <= self.config.discover_ttl_hours * 3600
        ):
            return self._discovered_repos
        with self._discover_lock:
            if (
                self._discovered_repos is not None
                and time.time() - self._discovered_at
                <= self.config.discover_ttl_hours * 3600
            ):
                return self._discovered_repos
            cached = self._load_discovered()
            if cached is not None:
                self._discovered_repos = cached
                self._discovered_at = time.time()
                return cached
            repos = self._discover_repos_remote()
            self._discovered_repos = repos
            self._discovered_at = time.time()
            self._store_discovered(repos)
            return repos

    def _discover_repos_remote(self) -> tuple[str, ...]:
        deadline = _SEARCH_DEADLINE.get()
        remaining = deadline - time.monotonic() if deadline is not None else SSH_GIT_DISCOVER_TIMEOUT_SECONDS
        if remaining <= 0:
            raise SourceProviderError("SDK 仓库发现预算已耗尽", status_code=504)
        stdout = self._run_command_checked(
            self._discover_command(), "git 仓库发现",
            max(1, int(min(SSH_GIT_DISCOVER_TIMEOUT_SECONDS, remaining))),
        )
        repos = tuple(
            line.strip() for line in stdout.splitlines() if line.strip()
        )
        if not repos:
            raise SourceProviderError(
                "SDK 源自动发现未找到任何 git 子仓；"
                "请确认 repo_root 在远端存在且包含 git 仓库",
                status_code=502,
            )
        if len(repos) > SSH_GIT_DISCOVER_MAX_REPOS:
            repos = repos[:SSH_GIT_DISCOVER_MAX_REPOS]
        return repos

    def _shards(self, repos: tuple[str, ...]) -> list[tuple[str, ...]]:
        """把子仓清单切成分片：每片 SSH_GIT_SHARD_REPOS 个仓（按实测吞吐
        校准，100s 超时内余量充足）；分波执行由调用方按
        SSH_GIT_SHARD_WAVE_SIZE 切。"""
        if len(repos) <= SSH_GIT_SHARD_REPOS:
            return [repos]
        size = SSH_GIT_SHARD_REPOS
        return [repos[i:i + size] for i in range(0, len(repos), size)]

    def _connection_config(self) -> dict:
        """SSHManager 连接参数（host/port/username 键名与 features/system/host/ssh.py 对齐）。"""
        return {
            "host": self.config.ssh_host,
            "port": self.config.ssh_port,
            "username": self.config.ssh_username,
            "use_key_auth": self.config.ssh_use_key_auth,
            "private_key_path": self.config.ssh_key_path or "~/.ssh/id_rsa",
            "password": self.config.ssh_password,
        }

    def _server_limit(self) -> threading.BoundedSemaphore:
        key = (self.config.ssh_host, self.config.ssh_port, self.config.ssh_username)
        with _SERVER_LIMIT_LOCK:
            return _SERVER_LIMITERS.setdefault(
                key, threading.BoundedSemaphore(SSH_GIT_SERVER_CONCURRENCY)
            )

    def _run_remote(self, command: str, timeout: int, *, output: BinaryIO | None = None) -> CommandResult:
        """Execute via the shared host limiter, including SSH connection setup."""
        deadline = _SEARCH_DEADLINE.get()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            timeout = min(timeout, max(1, int(remaining))) if remaining > 0 else 0
        if timeout <= 0:
            return CommandResult(code=-1, timed_out=True)
        permit = self._server_limit()
        if not permit.acquire(timeout=max(0.0, float(timeout))):
            return CommandResult(code=-1, timed_out=True)
        try:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                timeout = min(timeout, max(1, int(remaining))) if remaining > 0 else 0
            if timeout <= 0:
                return CommandResult(code=-1, timed_out=True)
            with self._ssh.connection(self._connection_config()) as ssh:
                if output is not None:
                    return ssh_executor.run(ssh, command, timeout=timeout, stdout_sink=output.write)
                return self._ssh.execute_command(ssh, command, timeout=timeout)
        except RuntimeError as exc:
            raise SourceProviderError(
                "无法连接 SDK 源服务器 "
                f"{self.config.ssh_host}:{self.config.ssh_port}（SSH 连接失败）；"
                "请检查 sdk_sources.ssh_git 配置、网络与凭据",
                status_code=502,
            ) from exc
        finally:
            permit.release()

    def _git_command(self, *args: str, repo: str = "") -> str:
        """构造远端只读 git 命令行：子命令白名单 + 全参数 shlex.quote。"""
        subcommand = args[0] if args else ""
        if subcommand not in _READONLY_GIT_SUBCOMMANDS:
            raise RuntimeError(
                f"ssh_git provider 拒绝非只读 git 子命令: {subcommand}"
            )
        quoted = [shlex.quote(arg) for arg in args]
        target = repo or self.config.repo_root
        return " ".join(
            ["git", "--no-optional-locks", "-C", shlex.quote(target), *quoted]
        )

    # ------------------------------------------------- multi-repo builders
    #
    # 多仓命令是**固定模板**：查询词/路径全部经 shlex.quote 进入 ``in_q`` /
    # ``in_f`` 赋值边界，循环变量 ``$r`` 只来自内置仓库清单，远端 shell 永远
    # 不会执行任何拼接出的额外语句。git 子命令仍限于白名单四件套。
    # 仓库清单经 ``printf '%s\n' | while IFS= read -r`` 逐行消费：
    # read -r 不做单词拆分，含空格的仓库路径不再被 Shell 撕裂。

    @staticmethod
    def _repos_stdin(repos: tuple[str, ...]) -> str:
        """把仓库清单变成 ``printf '%s\\n' q1 q2 | while IFS= read -r r`` 前缀。"""
        repos_sql = " ".join(shlex.quote(repo) for repo in repos)
        return f"printf '%s\\n' {repos_sql} | while IFS= read -r r; do "

    def _shard_grep_command(
        self, query: str, path_grep: str, repos: tuple[str, ...],
        per_repo_timeout: int = 0, revision: str = "HEAD",
    ) -> str:
        """单分片固定模板：逐仓先解析请求 revision 的 commit，再 grep。

        rev-parse 与 grep 在同一循环体先后执行，结果头/记录引用同一个
        SHA。编译服务器在搜索期间移动 HEAD 不影响本批证据的
        可复现性——结果绑定的就是 grep 时实际检索的 commit，而不是聚合
        后回查得到的"现在的 HEAD"。rev-parse 失败按该仓不完整处理。

        ``per_repo_timeout > 0`` 时远端对每仓 grep 套 ``timeout <n>s``：
        prebuilts/clang 这类巨型仓单仓 grep 可达 90s+，没有仓级隔离时
        一颗老鼠屎坏一锅粥（整分片超时、全部仓的命中丢失）；仓级超时把
        慢仓的损失限制在该仓自身（跳过该仓、其余仓照常出结果）。
        """
        per_repo_guard = (
            f"timeout {int(per_repo_timeout)} " if per_repo_timeout > 0 else ""
        )
        # Caller validates pinned revisions; pass only a quoted commit expression.
        rev = shlex.quote(f"{revision}^{{commit}}")
        return (
            "in_q=" + shlex.quote(query) + "; "
            "in_f=" + (shlex.quote(path_grep) if path_grep else "''") + "; "
            + self._repos_stdin(repos)
            + f"c=$(git --no-optional-locks -C \"$r\" rev-parse --verify {rev} 2>/dev/null) "
            "|| { printf '@@GMS_SDK_INCOMPLETE@@\\n'; continue; }; "
            "printf '@@GMS_SDK_REPO@@%s\\t%s\\n' \"$r\" \"$c\"; "
            "if [ -n \"$in_f\" ] && [ \"$(git --no-optional-locks -C \"$r\" cat-file -t \"$c:$in_f\" 2>/dev/null)\" != blob ]; "
            "then continue; fi; "
            f"{per_repo_guard}"
            "git --no-optional-locks -C \"$r\" grep --fixed-strings --ignore-case "
            "--no-color --no-heading --no-break --no-column --full-name "
            "-z -n -I -e \"$in_q\" \"$c\" -- ${in_f:+\":(literal)$in_f\"} 2>/dev/null; "
            'rc=$?; if [ "$rc" -gt 1 ]; then '
            "printf '@@GMS_SDK_INCOMPLETE@@\\n'; fi; "
            "done"
        )

    def _multi_heads_command(
        self, with_subject: bool, repos: tuple[str, ...] = (),
    ) -> str:
        """逐仓收集 HEAD commit（可选主题），metadata/命中仓回查专用。"""
        body = (
            "c=$(git --no-optional-locks -C \"$r\" rev-parse --verify 'HEAD^{commit}' 2>/dev/null) || continue; "
            "printf '@@GMS_SDK_REPO@@%s\\t%s\\n' \"$r\" \"$c\"; "
        )
        if with_subject:
            body += (
                "s=$(git --no-optional-locks -C \"$r\" log -1 --format=%s 2>/dev/null); "
                "printf '@@GMS_SDK_SUBJ@@%s\\n' \"$s\"; "
            )
        body += "done"
        return self._repos_stdin(repos or self._repos_all()) + body

    def _parse_heads_output(self, stdout: str) -> dict[str, dict[str, str]]:
        """解析 heads/命中仓回查输出；{repo_rel: {commit, subject}}。"""
        heads: dict[str, dict[str, str]] = {}
        current: str | None = None
        root = self.config.repo_root.rstrip("/")
        for unit in stdout.splitlines():
            if unit.startswith(_REPO_SEP):
                repo_abs, _, commit = unit[len(_REPO_SEP):].partition("\t")
                commit = commit.strip()
                if not _COMMIT_RE.match(commit):
                    raise SourceProviderError("多仓输出头格式无效", status_code=502)
                repo_rel = repo_abs.rstrip("/")
                if root and repo_rel.startswith(root + "/"):
                    repo_rel = repo_rel[len(root) + 1:]
                current = repo_rel
                heads[current] = {"commit": commit, "subject": ""}
            elif unit.startswith(_SUBJ_SEP):
                if current is not None:
                    heads[current]["subject"] = unit[len(_SUBJ_SEP):][:200]
        return heads

    def _run_command_checked(
        self, command: str, label: str, timeout: int, error_status: int = 502,
    ) -> str:
        """超时返回 504，SSH 失败返回 502，Git 非零退出使用 error_status。"""
        result = self._run_remote(command, timeout)
        if result.timed_out:
            raise SourceProviderError(
                f"{label} 在远端执行超时（{timeout}s）", status_code=504
            )
        if result.code == -1:
            # 执行器用 -1 表示 SSH 异常（超时已在上面单独处理）。
            # 这不是 git 的真实退出码，不能沿用调用方的 422/404。
            raise SourceProviderError(f"{label} 执行失败", status_code=502)
        if result.code != 0:
            raise SourceProviderError(
                f"{label}: {_stderr_tail(result)}", status_code=error_status
            )
        return result.stdout

    def _run_remote_checked(self, *args: str, timeout: int, error_status: int = 502) -> str:
        """单仓只读 git 调用（白名单校验在 _git_command 内）。"""
        return self._run_command_checked(
            self._git_command(*args), f"git {args[0]}", timeout, error_status
        )

    def _multi_heads(
        self, with_subject: bool = False, repos: tuple[str, ...] = (),
        timeout: int = SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS,
    ) -> dict[str, dict[str, str]]:
        """逐仓收集 HEAD commit（可选主题）；返回 {repo_rel: {commit, subject}}。

        单仓 rev-parse 约 0.5s；仓数上限 SSH_GIT_HEADS_MAX_REPOS 由调用方
        （metadata）把控，命中仓回查通常只有个位数仓。
        """
        stdout = self._run_command_checked(
            self._multi_heads_command(with_subject, repos),
            "git rev-parse/log（多仓）", timeout,
        )
        heads = self._parse_heads_output(stdout)
        if not heads:
            raise SourceProviderError(
                "配置的远端子仓均不可用（rev-parse 全部失败）；"
                "请联系管理员检查 sdk_sources.ssh_git 配置",
                status_code=502,
            )
        return heads

    def read_project_identity(
        self, workspace: str, requests: dict, *, owner_id: str = "", refresh: bool = False,
    ) -> dict:
        """Read actual Repo/Git metadata via cross-process singleflight and bounded SSH transport."""
        from foundation.config.runtime_env import env_get

        from .preflight_index import cross_process_preflight_cached
        from .source_project_identity import parse_project_evidence, project_probe_command

        def _probe() -> dict:
            result = self._run_remote(project_probe_command(workspace, requests), 180)
            if result.timed_out:
                raise SourceProviderError("SDK 仓库身份检查超时", status_code=504)
            if result.code == -1 or result.truncated or not result.remote_exit_confirmed:
                raise SourceProviderError("SDK 仓库身份检查未完整返回", status_code=502)
            if result.code:
                raise SourceProviderError(
                    f"SDK 仓库身份检查失败：{_stderr_tail(result)}", status_code=422,
                )
            return parse_project_evidence(result.stdout, requests)

        ttl_raw = env_get("GMS_SDK_IDENTITY_CACHE_TTL_SECONDS", "15")
        try:
            ttl = max(0.0, float(ttl_raw))
        except ValueError:
            ttl = 15.0
        # Exclude the volatile in-process token (`[0]`) so separate processes share
        # verified public routing identity without storing credentials.
        public_namespace = self._cache_namespace()[1:]
        value, _ = cross_process_preflight_cached(
            kind="sdk_project_identity",
            owner_id=owner_id,
            namespace=public_namespace,
            key_parts={"workspace": workspace, "requests": requests},
            ttl_seconds=ttl,
            loader=_probe,
            workspace=workspace,
            source_id=self.config.source_id,
            refresh=refresh,
            parser_version="v1",
        )
        return value

    # --------------------------------------------------- workspace manifest

    def _manifest_git(self, repo: str, args: tuple[str, ...]) -> str:
        """Read one manifest Git object on the remote host (read-only)."""
        return self._run_command_checked(
            self._git_command(*args, repo=repo),
            f"git {args[0]}（工作区 manifest）",
            SSH_GIT_DEFAULT_TIMEOUT_SECONDS,
            error_status=422,
        )

    def _manifest_is_dir(self, path: str) -> bool:
        result = self._run_remote(
            f"test -d {shlex.quote(path)} && echo {shlex.quote('__GMS_MANIFEST_DIR__')}",
            SSH_GIT_DEFAULT_TIMEOUT_SECONDS,
        )
        if result.code == -1:
            raise SourceProviderError("远端 SDK 工作区探测失败", status_code=502)
        return "__GMS_MANIFEST_DIR__" in str(result.stdout or "")

    # ------------------------------------------------------ revision helpers

    def _verify_repo(self) -> None:
        if self._multi:
            # 多仓校验延迟到实际调用（发现/heads 空结果会显式报错），
            # 避免每次查询多打一轮 SSH。
            return
        try:
            self._run_remote_checked(
                "rev-parse", "--is-inside-work-tree",
                timeout=SSH_GIT_DEFAULT_TIMEOUT_SECONDS, error_status=422,
            )
        except SourceProviderError as exc:
            if exc.status_code != 422:
                raise
            raise SourceProviderError(
                "配置的 repo_root 不是远端有效 Git 仓库；"
                "请联系管理员检查 sdk_sources.ssh_git 配置",
                status_code=502,
            ) from None

    def resolve_commit(self, revision: str) -> str:
        revision = str(revision or "").strip()
        if not revision:
            revision = self.config.default_revision
        if not revision:
            raise SourceProviderError("revision 不能为空", status_code=422)
        if revision.startswith("-") or ".." in revision:
            raise SourceProviderError("revision 非法", status_code=422)
        if self._multi:
            # repo_manifest 多仓模式没有单一 revision：revision 只作请求
            # 标签，实际 commit 逐仓解析（见 search/_multi_heads）。
            return ""
        stdout = self._run_remote_checked(
            "rev-parse", "--verify", f"{revision}^{{commit}}",
            timeout=SSH_GIT_DEFAULT_TIMEOUT_SECONDS, error_status=422,
        )
        commit = stdout.strip()
        if not _COMMIT_RE.match(commit):
            raise SourceProviderError("revision 无法解析为 commit", status_code=422)
        return commit

    def revision_metadata(self, revision: str = "", *, repo_scope: str = "") -> dict[str, Any]:
        self._verify_repo()
        if repo_scope:
            if not self._multi:
                raise SourceProviderError("repo_scope requires a multi-repository SDK source", status_code=422)
            scope = _safe_repo_path(repo_scope)
            repo = self._resolve_repo_scope(scope)
            label = str(revision or "").strip() or self.config.default_revision
            pinned = bool(_COMMIT_RE.fullmatch(label))
            if not pinned and not _is_head_label(label, self.config.default_revision):
                raise SourceProviderError("repo_scope accepts HEAD or a full commit SHA", status_code=422)
            target = label if pinned else "HEAD"
            commit = self._run_command_checked(
                self._git_command("rev-parse", "--verify", f"{target}^{{commit}}", repo=repo),
                "SDK repository revision", SSH_GIT_DEFAULT_TIMEOUT_SECONDS, error_status=422,
            ).strip()
            if not _COMMIT_RE.fullmatch(commit):
                raise SourceProviderError("SDK repository did not return a commit SHA", status_code=502)
            if pinned and commit.lower() != label.lower():
                raise SourceProviderError("SDK repository resolved a different commit", status_code=409)
            return {
                "source_id": self.config.source_id,
                "revision": label,
                "repo_scope": scope,
                "commit": commit,
                "reproducible": True,
                "coverage_complete": True,
                "global_coverage_complete": False,
                "multi_repo": True,
            }
        if self._multi:
            label = str(revision or "").strip() or self.config.default_revision
            # 多仓模式没有可绑定的单一 revision：HEAD 以外的显式 revision
            # 拒绝解析（不能把各仓 HEAD 元数据标注成目标版本，调用方会
            # 据此做跨版本归属判断）。
            if not _is_head_label(label, self.config.default_revision):
                raise SourceProviderError(
                    f"多仓 SDK 源不支持 revision '{label}'：元数据在各子仓"
                    " HEAD 上收集，无法绑定目标版本 commit。请用 HEAD，或为"
                    "目标子仓注册单仓源并指定 default_revision。",
                    status_code=422,
                )
            repos = self._repos_all()
            # 逐仓 rev-parse 是 0.5s/仓：大仓清单（全量发现模式可达千仓）
            # 只返回 repo_count + 相对路径清单，不做逐仓 HEAD 收集。
            if len(repos) > SSH_GIT_HEADS_MAX_REPOS:
                return {
                    "source_id": self.config.source_id,
                    "revision": label,
                    # No per-repo HEADs were resolved; never claim this SDK
                    # checkout can be reproduced from a directory listing.
                    "commit": "",
                    "reproducible": False,
                    "coverage_complete": False,
                    "repos_resolved": 0,
                    "multi_repo": True,
                    "revision_is_head": True,
                    "discovered": self.config.discover_repos,
                    "repo_count": len(repos),
                    "repos": {self._repo_rel(r): {} for r in repos},
                }
            heads = self._multi_heads(with_subject=True, repos=repos)
            complete = len(heads) == len(repos)
            return {
                "source_id": self.config.source_id,
                "revision": label,
                # A multi-repository checkout has no single global commit.
                # Only repos[relative_path].commit identifies specific code.
                "commit": "",
                "commit_subject": "",
                "reproducible": complete,
                "coverage_complete": complete,
                "repos_resolved": len(heads),
                "multi_repo": True,
                "revision_is_head": True,
                "discovered": self.config.discover_repos,
                "repo_count": len(repos),
                "repos": heads,
            }
        commit = self.resolve_commit(revision)
        subject = self._run_remote_checked(
            "log", "-1", "--format=%s", commit,
            timeout=SSH_GIT_DEFAULT_TIMEOUT_SECONDS,
        ).strip()
        date = self._run_remote_checked(
            "log", "-1", "--format=%cI", commit,
            timeout=SSH_GIT_DEFAULT_TIMEOUT_SECONDS,
        ).strip()
        return {
            "source_id": self.config.source_id,
            "revision": revision or self.config.default_revision,
            "commit": commit,
            "commit_subject": subject[:200],
            "commit_date": date,
            "reproducible": True,
        }

    # -------------------------------------------------------------- search

    def search(
        self, revision: str, query: str, *, path_filter: str = "",
        limit: int = SEARCH_DEFAULT_LIMIT, repo_scope: str = "",
        permission_scope: str = "", budget_seconds: int | None = None, exact_path: bool = False,
    ) -> dict[str, Any]:
        """Budget includes waiting, cold discovery and SSH execution."""
        seconds = max(0.01, min(
            float(SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS if budget_seconds is None else budget_seconds), 600
        ))
        token = _SEARCH_DEADLINE.set(time.monotonic() + seconds)
        try:
            return self._search_impl(
                revision, query, path_filter=path_filter, limit=limit,
                repo_scope=repo_scope, permission_scope=permission_scope, exact_path=exact_path,
            )
        finally:
            _SEARCH_DEADLINE.reset(token)

    def _search_impl(
        self,
        revision: str,
        query: str,
        *,
        path_filter: str = "",
        limit: int = SEARCH_DEFAULT_LIMIT,
        repo_scope: str = "",
        permission_scope: str = "",
        exact_path: bool = False,
    ) -> dict[str, Any]:
        """Search one explicit repository or all repositories, without changing path_filter.

        Only pinned commits can be cached beyond the request: HEAD is mutable.
        Concurrent identical requests share a Future, including error propagation.
        Cache keys include caller permission, source/SSH endpoint and scope.
        """
        if not str(query or "").strip():
            raise SourceProviderError("query 不能为空", status_code=422)
        limit = max(1, min(int(limit or SEARCH_DEFAULT_LIMIT), SEARCH_MAX_LIMIT))
        filter_value = _safe_repo_path(path_filter) if exact_path else str(path_filter or "").strip().lower()
        scope = _safe_repo_path(repo_scope) if repo_scope else ""
        if exact_path and (not scope or filter_value != path_filter or not filter_value.startswith(scope + "/")):
            raise SourceProviderError("文件路径必须完整且位于指定子仓内", status_code=422)
        revision = str(revision or "").strip() or self.config.default_revision
        if scope and not self._multi:
            raise SourceProviderError("单仓源无需 repo_scope", status_code=422)
        if not self._multi and not scope:
            return self._search_single(revision, str(query), filter_value, limit)
        key = (
            permission_scope, self.config.source_id, self.config.ssh_host,
            self.config.ssh_port, self.config.ssh_username, self.config.repo_root,
            revision, str(query), filter_value, scope, limit, exact_path,
        )
        pinned = bool(scope and _COMMIT_RE.fullmatch(revision))
        with self._search_lock:
            if pinned and key in self._pinned_search_cache:
                return copy.deepcopy(self._pinned_search_cache[key])
            future = self._inflight_searches.get(key)
            owner = future is None
            if owner:
                future = Future()
                self._inflight_searches[key] = future
        if not owner:
            # A follower has no fresh budget; it waits only for this request's remainder.
            deadline = _SEARCH_DEADLINE.get()
            remaining = max(0, deadline - time.monotonic()) if deadline is not None else 0
            try:
                return copy.deepcopy(future.result(timeout=remaining))
            except FutureTimeoutError as exc:
                raise SourceProviderError("相同源码查询仍在执行，等待预算已耗尽", status_code=504) from exc
        try:
            if scope:
                payload = self._search_scoped(revision, str(query), filter_value, limit, scope, exact_path=exact_path)
            else:
                payload = self._search_multi(revision, str(query), filter_value, limit)
                payload["scope"] = "all_repositories"
                payload["searched_scope"] = "all_repositories"
                payload["global_coverage_complete"] = payload["coverage_complete"]
            with self._search_lock:
                if pinned and payload.get("coverage_complete"):
                    if len(self._pinned_search_cache) >= 128:
                        self._pinned_search_cache.pop(next(iter(self._pinned_search_cache)))
                    self._pinned_search_cache[key] = copy.deepcopy(payload)
            future.set_result(payload)
            return copy.deepcopy(payload)
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self._search_lock:
                self._inflight_searches.pop(key, None)

    def _search_single(
        self, revision: str, query: str, filter_value: str, limit: int,
    ) -> dict[str, Any]:
        self._verify_repo()
        commit = self.resolve_commit(revision)
        command = self._git_command(
            "grep", "--fixed-strings", "--ignore-case", "--no-color",
            "--no-heading", "--no-break", "--no-column", "--full-name",
            "-z", "-n", "-I", "-e", query, commit, "--",
        )
        result = self._run_remote(command, SSH_GIT_GREP_TIMEOUT_SECONDS)
        if result.timed_out:
            matches, scanned, limited = [], 0, True
        elif result.code not in (0, 1):
            raise SourceProviderError(
                f"git grep 失败: {_stderr_tail(result)}", status_code=502
            )
        else:
            matches, scanned, limited = _parse_remote_grep_output(
                result.stdout, commit, filter_value, limit
            )
        for match in matches:
            match.update(source_id=self.config.source_id, commit=commit)
        return self._search_payload(commit, matches, scanned, limited)

    def _search_scoped(
        self, revision: str, query: str, path_filter: str, limit: int, scope: str,
        *, exact_path: bool,
    ) -> dict[str, Any]:
        return search_scoped(self, revision, query, path_filter, limit, scope, exact_path=exact_path)

    # ------------------------------------------------------------- multi search

    def _new_shard_manager(self):
        """分片连接工厂（每分片一条独立连接；测试可覆写拦截）。"""
        from features.system import SSHManager

        return SSHManager(pool_size=1)

    def _run_shard(
        self, shard: tuple[str, ...], query: str, path_grep: str,
        *, deadline: float | None = None, revision: str = "HEAD",
    ) -> CommandResult:
        """Bound SSH connection acquisition and execution by the same deadline."""
        remaining = (
            SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        if remaining <= 0:
            return CommandResult(timed_out=True, code=-1)
        permit = self._server_limit()
        if not permit.acquire(timeout=remaining):
            return CommandResult(timed_out=True, code=-1)
        try:
            remaining = (
                SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            if remaining <= 0:
                return CommandResult(timed_out=True, code=-1)
            manager = self._new_shard_manager()
            with manager.connection(self._connection_config()) as ssh:
                return manager.execute_command(
                    ssh,
                    self._shard_grep_command(
                        query, path_grep, shard,
                        per_repo_timeout=min(
                            SSH_GIT_PER_REPO_TIMEOUT_SECONDS, max(1, int(remaining))
                        ),
                        revision=revision,
                    ),
                    timeout=max(1, int(remaining)),
                )
        except RuntimeError as exc:
            raise SourceProviderError(
                f"无法连接 SDK 源服务器 {self.config.ssh_host}:{self.config.ssh_port}",
                status_code=502,
            ) from exc
        finally:
            permit.release()

    def _search_multi(
        self, revision: str, query: str, filter_value: str, limit: int,
    ) -> dict[str, Any]:
        """全量多仓检索，按相关度排序并行 grep，每个分片绑定实际 commit。

        - path_filter 是**排序优先级**而非排除条件：仓库名命中的子仓排到
          检索序列最前（预算内优先出结果），但全集合都参与检索；文件级
          过滤统一在 _parse_multi_output 按**完整文件路径**逐条保证正确性
          （旧的「命中仓名就收窄仓库集合」会漏掉其他仓内路径含过滤词的
          命中，且 coverage_complete=true 时构成假阴性）；
        - 全量发现模式的子仓清单经 ``_repos_all()`` 自动枚举（TTL 缓存）；
        - 发现和排序占用请求预算。分片提交和等待使用剩余时间，超时返回已收集的结果并标记 limited。
        """
        label = str(revision or "").strip() or self.config.default_revision
        if label and (label.startswith("-") or ".." in label):
            raise SourceProviderError("revision 非法", status_code=422)
        # revision 语义收紧：多仓检索固定在各子仓
        # HEAD 上执行。HEAD/默认 revision 之外的显式 revision（分支、tag、
        # commit）必须显式拒绝——否则用户请求 Android14 版本却拿到 HEAD
        # 命中，跨版本失败分析的根因归属直接失真。拒绝并指引替代路径。
        if not _is_head_label(label, self.config.default_revision):
            raise SourceProviderError(
                f"多仓 SDK 源不支持 revision '{label}'：检索在各子仓 HEAD 上"
                "执行，无法绑定目标版本 commit（跨版本分析会误判根因归属）。"
                "请用 HEAD 检索，或为目标子仓注册单仓源并指定 default_revision。",
                status_code=422,
            )
        repos = self._repos_all()
        from .source_repo_rank import (
            codesearch_hints_for_query,
            knowledge_hints_for_query,
            rank_repos,
        )

        rel_to_abs = {self._repo_rel(repo): repo for repo in repos}
        ranking = rank_repos(
            query, list(rel_to_abs),
            knowledge_hints=knowledge_hints_for_query(query),
            codesearch_hints=codesearch_hints_for_query(query),
        )
        if filter_value:
            ranking.sort(key=lambda item: filter_value not in item[0].lower())
        repos = tuple(rel_to_abs[rel] for rel, _, _ in ranking)
        repos_total = len(repos)  # 计划检索的子仓数（全集合，path_filter 不收窄）
        shards = self._shards(repos)
        matches: list[dict[str, Any]] = []
        scanned = 0
        limited = False
        first_error: SourceProviderError | None = None
        results: list[CommandResult] = []
        repos_pending = repos_total  # 尚未消费结果的仓库数，包含未发起的波。
        executor = ThreadPoolExecutor(max_workers=SSH_GIT_SHARD_WAVE_SIZE)
        deadline = _SEARCH_DEADLINE.get() or (
            time.monotonic() + SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS
        )
        try:
            from concurrent.futures import FIRST_COMPLETED, wait

            # 分波执行：每波最多 SSH_GIT_SHARD_WAVE_SIZE 条并发连接
            # （远端 sshd MaxStartups 约束）；强相关仓经排序已集中在前
            # 几片，通常第一波就产出全部命中。
            for wave_start in range(0, len(shards), SSH_GIT_SHARD_WAVE_SIZE):
                if time.monotonic() >= deadline:
                    limited = True
                    break
                wave = shards[wave_start:wave_start + SSH_GIT_SHARD_WAVE_SIZE]
                futures = {
                    executor.submit(self._run_shard, shard, query, "", deadline=deadline): shard
                    for shard in wave
                }
                pending = set(futures)
                while pending:
                    remaining = deadline - time.monotonic()
                    # All in-flight jobs share the same wall-clock budget.
                    # Never turn zero remaining time into timeout=None.
                    if remaining <= 0:
                        limited = True
                        break
                    done, pending = wait(
                        pending, timeout=remaining, return_when=FIRST_COMPLETED
                    )
                    if not done:
                        limited = True
                        break
                    for future in done:
                        repos_pending -= len(futures[future])
                        try:
                            result = future.result(timeout=0)
                        except TimeoutError:
                            limited = True
                            continue
                        except SourceProviderError as exc:
                            # 分片失败（连接/执行错误）＝覆盖不完整，
                            # 与超时同语义。
                            first_error = first_error or exc
                            limited = True
                            continue
                        if result.timed_out:
                            limited = True
                            continue
                        if result.code not in (0, 1):
                            limited = True
                            first_error = first_error or SourceProviderError(
                                f"git grep 失败: {_stderr_tail(result)}",
                                status_code=502,
                            )
                            continue
                        results.append(result)
                        shard_matches, shard_scanned, shard_limited = _parse_multi_output(
                            result.stdout, filter_value, limit,
                            strip_root=self.config.repo_root,
                        )
                        matches.extend(shard_matches)
                        scanned += shard_scanned
                        limited = limited or shard_limited
                if pending:
                    limited = True
                    break
                if len(matches) >= limit:
                    limited = limited or len(matches) > limit or repos_pending > 0
                    break  # limit 已满：不再发起后续波
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if not results and first_error is not None and not matches:
            raise first_error
        matches = matches[:limit]
        # 命中的 commit 由分片命令在 grep 前解析并随结果头携带（与检索
        # 同一循环绑定）；没有真实 commit 的记录无法复现读取，
        # 降级丢弃并如实上报 limited。
        kept: list[dict[str, Any]] = []
        for match in matches:
            commit = str(match.get("commit") or "")
            if not commit or commit == _HEAD_LABEL:
                limited = True
                continue
            match["source_id"] = self.config.source_id
            match["result_id"] = self._make_result_id(match["path"], commit)
            kept.append(match)
        if len(kept) < len(matches):
            limited = True
        payload = self._multi_payload(
            label, kept, scanned, limited,
            repos_total=repos_total, repos_pending=repos_pending,
        )
        if ranking:
            payload["ranking"] = [
                {"repo": rel, "score": score, "reason": reason}
                for rel, score, reason in ranking[:8] if score > 0
            ]
        if limited and not filter_value:
            payload["hint"] = (
                "全库检索超时/截断：path_filter（如 frameworks/base、"
                "kernel-6.1）可优先检索相关仓并过滤命中路径，"
                "但不会减少检索仓库总数；需要严格限制仓库范围，"
                "请注册指定子仓的 SDK 源后重试"
            )
        return payload

    def _multi_payload(
        self, label: str, matches: list[dict[str, Any]], scanned: int, limited: bool,
        hint: str = "", *, repos_total: int = 0, repos_pending: int = 0,
    ) -> dict[str, Any]:
        payload = {
            "source_id": self.config.source_id,
            "commit": "",
            "reproducible": True,
            "multi_repo": True,
            "discovered": self.config.discover_repos,
            "revision": label,
            # 多仓检索在**各子仓 HEAD** 上执行；label 只是标签。请求了具体
            # revision 时必须显式声明不精确，不能让调用方把 HEAD 结果当作
            # 目标版本结果（跨版本补丁归属分析依赖该语义）。
            "revision_is_head": True,
            "total": len(matches),
            "scanned_files": scanned,
            "limited": bool(limited),
            # 覆盖元数据与 limited 分开表达：调用方可判断“结果是否覆盖
            # 全部子仓”，而不是从 limited/total 反推。
            "coverage_complete": not limited and repos_pending == 0,
            "repos_total": repos_total,
            "repos_pending": repos_pending,
            "matches": matches,
        }
        if hint:
            payload["hint"] = hint
        elif label and label.lower() not in ("head", ""):
            payload["hint"] = (
                f"多仓检索在子仓 HEAD 上执行；请求的 revision '{label}' 仅作为"
                "标签返回，命中 commit 才是各仓真实 HEAD。跨版本对比请使用"
                "目标子仓的单仓源指定 revision"
            )
        return payload

    # ---------------------------------------------------------------- read

    def _resolve_repo_scope(self, scope: str) -> str:
        if not scope:
            raise SourceProviderError("repo_scope 必须指向 Git 子仓根目录", status_code=422)
        if not self.config.discover_repos:
            repos = {self._repo_rel(repo): repo for repo in self._repos}
            if scope not in repos:
                raise SourceProviderError("repo_scope 未配置为有效子仓，请选择已注册子仓的完整路径", status_code=422)
            candidate = repos[scope]
        else:
            candidate = self.config.repo_root.rstrip("/") + "/" + scope
            root = self._run_command_checked(
                self._git_command("rev-parse", "--show-toplevel", repo=candidate),
                "repo_scope 子仓校验", SSH_GIT_DEFAULT_TIMEOUT_SECONDS, error_status=422,
            ).strip()
            if root.rstrip("/") != candidate.rstrip("/"):
                raise SourceProviderError("repo_scope 必须精确指向 Git 子仓根目录", status_code=422)
        with self._search_lock:
            self._scoped_repos[scope] = candidate
        return candidate

    def _blob_location(self, path: str) -> tuple[str, str]:
        if not self._multi:
            return self.config.repo_root, path
        repo_rel = self._owning_repo_rel(path)
        if repo_rel is None or path == repo_rel:
            raise SourceProviderError("SDK blob repository unavailable", status_code=404)
        root = self.config.repo_root.rstrip("/")
        repo = repo_rel if repo_rel.startswith("/") or not root else root + "/" + repo_rel
        return repo, path[len(repo_rel) + 1:]

    def _write_blob(self, commit: str, path: str, output: BinaryIO) -> None:
        repo, rel_path = self._blob_location(path)
        command = self._git_command("cat-file", "blob", f"{commit}:{rel_path}", repo=repo)
        result = self._run_remote(command, SSH_GIT_DEFAULT_TIMEOUT_SECONDS, output=output)
        if not self._blob_transfer_completed(result):
            # The spool may already hold a prefix of the object; a partial
            # transfer must never be previewed, digested or cached as content.
            self._discard_partial_blob(output)
            if result.timed_out:
                raise SourceProviderError("Remote SDK blob read timed out", status_code=504)
            raise SourceProviderError("Remote SDK blob read did not complete", status_code=502)
        if result.code != 0:
            self._discard_partial_blob(output)
            raise SourceProviderError("Git blob unavailable at the requested commit", status_code=404)

    @staticmethod
    def _discard_partial_blob(output: BinaryIO) -> None:
        try:
            output.seek(0)
            output.truncate(0)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _blob_transfer_completed(result: CommandResult) -> bool:
        """Executor completion contract for a sunk byte stream.

        ``-1`` is the executor's "no real remote exit status" code and
        ``truncated``/``remote_exit_confirmed=False`` mean the stream was cut,
        so none of them proves the whole object arrived.
        """
        if result.timed_out or result.code == -1:
            return False
        return bool(result.remote_exit_confirmed) and not result.truncated

    def _blob(self, commit: str, path: str) -> bytes | None:
        """Raw blob bytes at ``commit``, or ``None`` when unreadable/over cap.

        Uses the same audited ``_write_blob`` transfer as byte reads, so line
        and byte views digest exactly the object Git stored. A blob larger than
        ``MAX_BLOB_BYTES`` is refused (``None`` → legacy line-mode 404): a
        leading window labelled with the whole-blob contract would report
        partial evidence as complete. Such files stay readable through the
        lossless byte view, which pages the full object.
        """
        try:
            safe_path = _safe_repo_path(path)
        except SourceProviderError:
            return None
        cache_key = (commit, safe_path)
        with self._search_lock:
            cached = self._blob_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            with tempfile.TemporaryFile() as output:
                self._write_blob(commit, safe_path, output)
                size = output.tell()
                if size > MAX_BLOB_BYTES:
                    return None
                output.seek(0)
                blob = output.read(size)
        except SourceProviderError as exc:
            if exc.status_code == 404:
                return None
            raise
        except OSError as exc:
            raise SourceProviderError("SDK evidence storage unavailable", status_code=503) from exc
        with self._search_lock:
            if len(self._blob_cache) >= 256:
                self._blob_cache.pop(next(iter(self._blob_cache)))
            self._blob_cache[cache_key] = blob
        return blob


def search_scoped(
    provider, revision: str, query: str, path_filter: str, limit: int, scope: str,
    *, exact_path: bool,
) -> dict[str, Any]:
    """Search exactly one verified child repo; never imply global absence."""
    candidate = provider._resolve_repo_scope(scope)
    pinned = bool(_COMMIT_RE.fullmatch(revision))
    if not pinned and not _is_head_label(revision, provider.config.default_revision):
        raise SourceProviderError(
            "多仓子仓范围仅支持 HEAD 或完整的 commit SHA", status_code=422
        )
    deadline = _SEARCH_DEADLINE.get() or (
        time.monotonic() + SSH_GIT_MULTI_GREP_TIMEOUT_SECONDS
    )
    result = provider._run_shard(
        (candidate,), query, path_filter.removeprefix(scope + "/") if exact_path else "", deadline=deadline,
        revision=revision if pinned else "HEAD",
    )
    if result.timed_out:
        matches, scanned, limited = [], 0, True
    elif result.code not in (0, 1):
        raise SourceProviderError(
            f"指定子仓 git grep 失败: {_stderr_tail(result)}", status_code=502
        )
    else:
        matches, scanned, limited = _parse_multi_output(
            result.stdout, path_filter, limit, strip_root=provider.config.repo_root, exact_path=exact_path,
        )
    # Even zero-hit searches must report the real SHA pinned by the SSH shard.
    headers = [
        line[len(_REPO_SEP):].partition("\t")[2].strip()
        for line in result.stdout.splitlines() if line.startswith(_REPO_SEP)
    ]
    commit = next((value for value in headers if _COMMIT_RE.fullmatch(value)), "")
    if not commit and not limited:
        limited = True
    kept = []
    for match in matches:
        if match.get("repo") != scope or match.get("commit") != commit:
            limited = True
            continue
        match.update(
            source_id=provider.config.source_id,
            result_id=provider._make_result_id(match["path"], commit),
        )
        kept.append(match)
    payload = provider._multi_payload(
        revision, kept, scanned, limited,
        repos_total=1, repos_pending=0 if commit else 1,
    )
    payload.update(
        scope="repository", repo_scope=scope, searched_scope=scope,
        searched_repos=[scope], commit=commit, revision_is_head=not pinned,
        global_coverage_complete=False, coverage_scope="selected_repository",
    )
    if exact_path:
        payload.update(scope="file", coverage_scope="selected_file", searched_scope=path_filter)
    if not kept:
        payload["hint"] = "仅在指定文件检索，零命中不代表子仓或 SDK 不存在" if exact_path else (
            "仅在指定子仓检索，零命中不代表全 SDK 不存在；"
            "如需全库结论，请取消 repo_scope 并确认 coverage_complete"
        )
    return payload
