"""Read-only SDK project identity probe, shared by discovery and build execution.

The script runs on the authorized SDK host. No remote URL credentials or
absolute workspace paths are returned; only project-relative identity evidence.
"""
from __future__ import annotations

import json
import re
import shlex

from .source_provider_contract import SourceProviderError


PROJECT_PROBE = r"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

def fail(message):
    raise ValueError(message)

def _probe_env():
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    extra = [str(p) for p in (Path.home() / "bin", Path.home() / ".local" / "bin") if p.is_dir()]
    if extra:
        current = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(extra + ([current] if current else []))
    return env

def find_repo(root):
    env = _probe_env()
    found = shutil.which("repo", path=env.get("PATH"))
    if found:
        return [found]
    for candidate in (
        Path.home() / "bin" / "repo",
        Path.home() / ".local" / "bin" / "repo",
        Path("/usr/local/bin/repo"),
        Path("/usr/bin/repo"),
        Path("/opt/bin/repo"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]
    embedded = root / ".repo" / "repo" / "repo"
    try:
        resolved = embedded.resolve(strict=True)
    except OSError:
        resolved = None
    if resolved and resolved.is_file() and root in resolved.parents:
        return [sys.executable, str(resolved)]
    fail("SDK repo command is not installed or not in PATH")

def _command_label(args):
    if len(args) >= 2 and args[0] == sys.executable and Path(args[1]).name == "repo":
        return "repo"
    return Path(args[0]).name

def run(cwd, *args):
    label = _command_label(args)
    try:
        result = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=False,
                                env=_probe_env())
    except FileNotFoundError:
        fail("SDK metadata command not found: " + label)
    if result.returncode:
        fail("SDK metadata command failed: " + label)
    try:
        return result.stdout.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        fail("SDK metadata output is not valid UTF-8")

def git(cwd, *args):
    return run(cwd, "git", "-c", "core.hooksPath=/dev/null", *args).strip()

def remote_identity(value):
    # Normalize only equivalent URL spellings. Different hosts, schemes,
    # ports and project paths are not implicitly trusted aliases.
    value = value.strip()
    if "://" not in value:
        match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):([^:]+)", value)
        if not match:
            fail("Unsupported SDK Git Remote URL")
        value = "ssh://" + match[1] + "/" + match[2]
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        fail("Invalid SDK Git Remote URL")
    if url.scheme not in ("ssh", "https") or not url.hostname or url.password or url.query or url.fragment:
        fail("Unsupported SDK Git Remote URL")
    path = url.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not path or any(part in ("", ".", "..") for part in path.split("/")) or "%" in path:
        fail("Invalid SDK Git Remote project path")
    return [url.scheme, url.hostname.lower(), port or (22 if url.scheme == "ssh" else 443), path]

def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()

def sha(value):
    if not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", value):
        fail("Invalid SDK HEAD")
    return value

def inspect_project(root, multi, project, candidate, names, trusted, selected, legacy, paths):
    relative, manifest_project = candidate
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or str(path) != relative or any(ord(ch) < 32 for ch in relative):
        fail("Invalid SDK project path")
    worktree = root / path
    try:
        canonical = worktree.resolve(strict=True)
    except OSError:
        fail("SDK project worktree is missing or inaccessible: " + relative)
    if canonical != worktree or (canonical != root and root not in canonical.parents) or relative in paths:
        fail("SDK project path is outside the workspace or ambiguous")
    paths.add(relative)
    if git(worktree, "rev-parse", "--show-toplevel") != str(worktree):
        fail("SDK project is not a Git worktree")
    for option in ("--absolute-git-dir", "--git-common-dir"):
        raw_git_dir = git(worktree, "rev-parse", option)
        try:
            git_dir = (worktree / raw_git_dir).resolve(strict=True)
        except OSError as exc:
            fail(f"SDK project Git metadata is inaccessible ({option}: {type(exc).__name__})")
        if git_dir != root and root not in git_dir.parents:
            fail("SDK project Git metadata is outside the workspace")
    if multi:
        # Use Repo's designated remote, not an arbitrary remote added to
        # the checkout. The returned project and path must also agree.
        fields = run(root, *find_repo(root), "forall", "-e", relative, "-c",
                     'printf "%s\\t%s\\t%s\\n" "$REPO_PROJECT" "$REPO_PATH" "$REPO_REMOTE"').strip().split("\t")
        if len(fields) != 3 or fields[:2] != [manifest_project, relative] or not fields[2]:
            fail("SDK Repo project metadata is inconsistent")
        remote = fields[2]
    else:
        remotes = git(worktree, "remote").splitlines()
        remote = "origin" if "origin" in remotes else remotes[0] if len(remotes) == 1 else ""
        if not remote:
            fail("Single-repository SDK has no unambiguous Git Remote")
    if remote.startswith("-"):
        fail("Invalid SDK Git Remote name")
    urls = git(worktree, "remote", "get-url", "--all", remote).splitlines()
    actual = sorted({tuple(remote_identity(url)) for url in urls})
    if not actual or any(url not in trusted for url in actual):
        fail("SDK Git Remote identity mismatch: " + project)
    status_args = ["status", "--porcelain", "--untracked-files=normal"]
    if relative == ".":
        status_args.extend(["--", ":(exclude).gms_build_logs"])
    if git(worktree, *status_args):
        fail("SDK project has modified or untracked files: " + project)
    return {"project": project, "repo_path": relative,
                     "remote_sha256": digest(json.dumps(actual[0] if legacy else actual, separators=(",", ":"))),
                     **({} if legacy else {"manifest_project": manifest_project,
                         "policy_sha256": digest(json.dumps([sorted(names), trusted, selected], separators=(",", ":")))}),
                     "base_commit": sha(git(worktree, "rev-parse", "HEAD")),
                     "match_method": ("configured_path" if selected else
                                      "manifest_alias" if manifest_project != project else
                                      "manifest_project" if multi else "single_git_remote"),
                     "remote_verified": True}


def verify_observation(root, multi, effective, resolved, projects):
    # Detect changes while reading metadata (including local manifests).
    if multi:
        repo_cmd = find_repo(root)
        if effective != digest(run(root, *repo_cmd, "manifest")) or resolved != digest(run(root, *repo_cmd, "manifest", "-r")):
            fail("SDK manifest changed during repository resolution")
    elif resolved != sha(git(root, "rev-parse", "HEAD")):
        fail("SDK HEAD changed during repository resolution")
    for row in projects:
        if row["base_commit"] != sha(git(root / row["repo_path"], "rev-parse", "HEAD")):
            fail("SDK project HEAD changed during repository resolution")


def probe(root, requests):
    root = Path(root)
    try:
        resolved_root = root.resolve(strict=True)
    except OSError:
        fail("SDK workspace directory does not exist or is inaccessible")
    if not root.is_absolute() or resolved_root != root:
        fail("SDK workspace must use its canonical path")
    if not isinstance(requests, dict) or not 1 <= len(requests) <= 10:
        fail("Expected 1 to 10 SDK project identities")
    multi = (root / ".repo" / "manifests").is_dir()
    listing = []
    if multi:
        repo_cmd = find_repo(root)
        for line in run(root, *repo_cmd, "list").splitlines():
            path, sep, project = line.partition(" : ")
            if not sep or not path or not project:
                fail("Invalid SDK repo list")
            listing.append((path, project))
        effective = digest(run(root, *repo_cmd, "manifest"))
        resolved = digest(run(root, *repo_cmd, "manifest", "-r"))
    else:
        effective = resolved = sha(git(root, "rev-parse", "HEAD"))
    projects = []
    paths = set()
    for project, policy in sorted(requests.items()):
        legacy = isinstance(policy, str)
        if legacy:
            policy = {"manifest_projects": [project], "remote_urls": [policy], "repo_path": ""}
        names = set(policy["manifest_projects"])
        trusted = sorted({tuple(remote_identity(url)) for url in policy["remote_urls"]})
        selected = policy["repo_path"]
        candidates = [(path, name) for path, name in listing if name in names] if multi else [(".", project)]
        if multi and not candidates:
            candidates = [
                (path, name) for path, name in listing
                if any(target.endswith("/" + name.strip("/")) for target in names if name.strip("/"))
            ]
        if selected:
            candidates = [item for item in candidates if item[0] == selected]
        if len(candidates) > 1 and policy.get("discover") is True and len(requests) == 1:
            # Discovery alone may return multiple choices; execution always
            # requires a unique verified path. Bound the remote work.
            if len(candidates) > 10:
                fail("Too many SDK repository candidates; configure an exact path")
            verified = []
            for candidate in candidates:
                try:
                    verified.append(inspect_project(root, multi, project, candidate, names, trusted,
                                                    candidate[0], False, set()))
                except (ValueError, OSError, UnicodeError):
                    continue
            if not verified:
                fail("No SDK candidate passed repository identity checks")
            # All candidate rows refer to the same observation. Do not return
            # mixed generations, or re-run repo list/manifest for each path.
            verify_observation(root, multi, effective, resolved, verified)
            return {"schema_version": 1, "match_status": "selection_required",
                    "workspace_mode": "repo", "effective_manifest_digest": effective,
                    "resolved_manifest_digest": resolved, "candidates": verified}
        if len(candidates) != 1:
            fail("Gerrit project must map to exactly one SDK project: " + project)
        projects.append(inspect_project(root, multi, project, candidates[0], names, trusted, selected, legacy, paths))
    verify_observation(root, multi, effective, resolved, projects)
    return {"schema_version": 1, "workspace_mode": "repo" if multi else "single_repo",
            "effective_manifest_digest": effective, "resolved_manifest_digest": resolved,
            "projects": projects}

if __name__ == "__main__":
    try:
        result = probe(sys.argv[1], json.loads(sys.argv[2]))
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    except (ValueError, OSError, UnicodeError) as exc:
        # OSError can contain an absolute path; do not return it to clients.
        sys.exit(str(exc) if type(exc) is ValueError else f"SDK metadata is unreadable ({type(exc).__name__})")
"""


def project_probe_command(workspace: str, requests: dict) -> str:
    return shlex.join(["python3", "-c", PROJECT_PROBE, workspace, json.dumps(requests)])


def parse_project_evidence(output: str, requests: dict) -> dict:
    try:
        evidence = json.loads(output)
        if evidence.get("match_status") == "selection_required":
            if len(requests) != 1 or not all(isinstance(policy, dict) and policy.get("discover") is True
                                              for policy in requests.values()):
                raise ValueError()
            candidates = evidence["candidates"]
            if not 1 <= len(candidates) <= 10 or len({row["repo_path"] for row in candidates}) != len(candidates):
                raise ValueError()
            for row in candidates:
                single = {**evidence, "projects": [row]}
                single.pop("match_status")
                single.pop("candidates")
                parse_project_evidence(json.dumps(single), requests)
            return evidence
        if (evidence["schema_version"] != 1
                or evidence["workspace_mode"] not in ("repo", "single_repo")
                or [row["project"] for row in evidence["projects"]] != sorted(requests)
                or any(row["remote_verified"] is not True
                       or not re.fullmatch(r"[a-f0-9]{64}", row["remote_sha256"])
                       or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", row["base_commit"])
                       or not isinstance(row["repo_path"], str)
                       for row in evidence["projects"])
                or any(not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", evidence[key])
                       for key in ("effective_manifest_digest", "resolved_manifest_digest"))):
            raise ValueError()
    except (ValueError, TypeError, KeyError) as exc:
        raise SourceProviderError("SDK 仓库身份检查未返回完整证据", status_code=422) from exc
    return evidence


def project_probe_environment(requests: dict, evidence: dict) -> list[str]:
    """Arguments to env(1), shared with the private snapshot verifier."""
    return [
        "GMS_SDK_PROBE=" + PROJECT_PROBE,
        "GMS_SDK_REQUEST=" + json.dumps(requests),
        "GMS_SDK_EXPECTED=" + json.dumps(evidence, sort_keys=True, separators=(",", ":")),
    ]
