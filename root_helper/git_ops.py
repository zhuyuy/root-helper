from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class GitOpsError(Exception):
    """Raised when a git or forge operation fails."""


_INTERNAL_BRANCH_PREFIXES = ("agent/", "local/", "wip/")
_TASK_ID_RE = re.compile(r"task-\d{8}-\d{3,}", re.IGNORECASE)
_INVALID_BRANCH_CHARS_RE = re.compile(r"[\s~^:?*\[\\]")


def _subprocess_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def is_internal_branch(branch: Optional[str]) -> bool:
    if not branch:
        return False
    b = branch.strip()
    lower = b.lower()
    if any(lower.startswith(prefix) for prefix in _INTERNAL_BRANCH_PREFIXES):
        return True
    return bool(_TASK_ID_RE.search(b))


def validate_public_branch_name(branch: str) -> str:
    b = branch.strip()
    if not b:
        raise GitOpsError("Branch name cannot be empty.")
    if (
        _INVALID_BRANCH_CHARS_RE.search(b)
        or ".." in b
        or "@{" in b
        or "//" in b
        or b.startswith("/")
        or b.endswith("/")
        or b.endswith(".lock")
        or b.endswith(".")
    ):
        raise GitOpsError(f"Invalid git branch name '{b}'.")
    if is_internal_branch(b):
        raise GitOpsError(
            f"Branch '{b}' contains internal task ID or temporary prefix (agent/, local/, wip/). "
            "Use a project-compliant semantic branch name (e.g. feat/..., fix/..., docs/..., chore/...)."
        )
    return b


def run_git(repo_path: Path, args: List[str], check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(repo_path)] + args
    proc = subprocess.run(cmd, **_subprocess_kwargs())
    if check and proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise GitOpsError(f"Git command failed ({' '.join(cmd)}): {stderr}")
    return proc


def detect_remote_url(repo_path: Path) -> Optional[str]:
    if not repo_path.exists():
        return None
    proc = run_git(repo_path, ["remote", "get-url", "origin"], check=False)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def setup_task_worktree(
    default_wt_root: Path,
    project: Dict[str, Any],
    task_id: str,
    existing_branch: Optional[str] = None,
    existing_wt: Optional[str] = None,
    requested_branch: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    if project.get("vcs", "git") != "git":
        return str(Path(project["local_path"]).resolve()).replace("\\", "/"), None

    repo_path = Path(project["local_path"]).resolve()
    if not repo_path.exists():
        raise GitOpsError(f"Registered project path does not exist: {repo_path}")

    wt_root = (
        Path(project["worktree_root"]).resolve()
        if project.get("worktree_root")
        else (default_wt_root / project["key"]).resolve()
    )
    wt_path = Path(existing_wt).resolve() if existing_wt else (wt_root / task_id)
    branch = requested_branch or existing_branch or f"local/{task_id}"
    target_branch = project.get("target_branch") or "main"

    if wt_path.exists() and (wt_path / ".git").exists():
        cur_proc = run_git(wt_path, ["branch", "--show-current"], check=False)
        current_branch = cur_proc.stdout.strip() if cur_proc.returncode == 0 else ""
        if requested_branch and current_branch and current_branch != requested_branch:
            if is_internal_branch(current_branch):
                run_git(wt_path, ["branch", "-m", current_branch, requested_branch], check=True)
                current_branch = requested_branch
            else:
                raise GitOpsError(
                    f"Worktree '{wt_path}' is already on semantic branch '{current_branch}', "
                    f"cannot override with '{requested_branch}'."
                )
        return str(wt_path).replace("\\", "/"), (current_branch or branch)

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo_path, ["worktree", "prune"], check=False)
    run_git(repo_path, ["fetch", "origin", target_branch], check=False)

    branch_check = run_git(
        repo_path, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], check=False
    )
    if branch_check.returncode == 0:
        run_git(repo_path, ["worktree", "add", str(wt_path), branch], check=True)
    else:
        base_ref = "HEAD"
        for candidate in (f"origin/{target_branch}", target_branch):
            chk = run_git(repo_path, ["rev-parse", "--verify", "--quiet", candidate], check=False)
            if chk.returncode == 0:
                base_ref = candidate
                break
        run_git(
            repo_path,
            ["worktree", "add", "-b", branch, str(wt_path), base_ref],
            check=True,
        )

    return str(wt_path).replace("\\", "/"), branch


def cleanup_task_worktree(
    project: Optional[Dict[str, Any]],
    wt_str: Optional[str],
    force: bool = False,
) -> Tuple[bool, str]:
    if not wt_str:
        return False, "no worktree recorded"
    wt_path = Path(wt_str)
    if not wt_path.exists():
        return False, "worktree directory already absent"
    if not project or project.get("vcs", "git") != "git":
        return False, "project is not git-managed"
    repo_path = Path(project["local_path"]).resolve()
    if repo_path.resolve() == wt_path.resolve():
        return False, "worktree equals main repo path; skipping removal"

    if not force:
        status_proc = run_git(wt_path, ["status", "--porcelain"], check=False)
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            return False, "worktree has uncommitted changes (use --force-cleanup to override)"

    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(wt_path))
    proc = run_git(repo_path, args, check=False)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "worktree remove failed").strip()
    return True, "removed"


def inspect_worktree_git_status(wt_str: Optional[str]) -> Optional[Dict[str, Any]]:
    if not wt_str:
        return None
    wt_path = Path(wt_str)
    if not wt_path.exists():
        return {"exists": False}
    br_proc = run_git(wt_path, ["branch", "--show-current"], check=False)
    st_proc = run_git(wt_path, ["status", "--short"], check=False)
    diff_proc = run_git(wt_path, ["diff", "--stat"], check=False)
    head_proc = run_git(wt_path, ["log", "-n", "3", "--oneline"], check=False)
    status_lines = [
        ln for ln in (st_proc.stdout or "").splitlines() if ln.strip()
    ] if st_proc.returncode == 0 else []
    return {
        "exists": True,
        "branch": br_proc.stdout.strip() if br_proc.returncode == 0 else None,
        "dirty": bool(status_lines),
        "changed_files": len(status_lines),
        "status_short": status_lines[:40],
        "diff_stat": (diff_proc.stdout or "").strip() if diff_proc.returncode == 0 else "",
        "recent_commits": [
            ln.strip() for ln in (head_proc.stdout or "").splitlines() if ln.strip()
        ] if head_proc.returncode == 0 else [],
    }


def worktree_recently_active(wt_str: Optional[str], idle_minutes: int) -> bool:
    if not wt_str:
        return False
    wt_path = Path(wt_str)
    if not wt_path.exists():
        return False
    cutoff = time.time() - (idle_minutes * 60)
    try:
        for root_dir, dirs, files in os.walk(wt_path):
            dirs[:] = [
                d
                for d in dirs
                if d not in (".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist")
            ]
            for fn in files:
                fpath = Path(root_dir) / fn
                try:
                    if fpath.stat().st_mtime >= cutoff:
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def check_mr_status(
    project: Optional[Dict[str, Any]], mr_url: str
) -> Tuple[bool, str, Optional[str], Optional[str]]:
    """Return (is_merged, state_label, merged_at, merge_commit_sha)."""
    if not mr_url or not project:
        return False, "missing mr_url or project", None, None
    repo_path = Path(project["local_path"]).resolve()
    if not repo_path.exists():
        return False, "repo_path missing", None, None
    forge = project.get("forge", "gitlab")
    if forge == "gitlab":
        m = re.search(r"/merge_requests/(\d+)", mr_url)
        target = m.group(1) if m else mr_url
        proc = subprocess.run(
            ["glab", "mr", "view", target, "--output", "json"],
            cwd=str(repo_path),
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            try:
                info = json.loads(proc.stdout)
                state = str(info.get("state", "")).lower()
                return (
                    state == "merged",
                    state,
                    info.get("merged_at"),
                    info.get("merge_commit_sha"),
                )
            except json.JSONDecodeError:
                return False, "invalid json from glab", None, None
        return False, "glab check skipped/failed", None, None
    if forge == "github":
        proc = subprocess.run(
            ["gh", "pr", "view", mr_url, "--json", "state,mergedAt,mergeCommit"],
            cwd=str(repo_path),
            **_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            try:
                info = json.loads(proc.stdout)
                state = str(info.get("state", "")).lower()
                mc = info.get("mergeCommit") or {}
                sha = mc.get("oid") if isinstance(mc, dict) else None
                return state == "merged", state, info.get("mergedAt"), sha
            except json.JSONDecodeError:
                return False, "invalid json from gh", None, None
    return False, "unsupported forge", None, None
