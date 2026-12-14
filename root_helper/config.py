from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

LOCAL_DIR_NAME = ".local"
DB_FILE_NAME = "hub.db"
TICK_LOG_NAME = "tick-last.json"
PEERS_FILE_NAME = "peers.json"
TASKS_ARTIFACTS_DIR_NAME = "tasks"
WORKTREES_DIR_NAME = ".worktrees"


@dataclass(frozen=True)
class HubPaths:
    root: Path
    local_dir: Path
    db_path: Path
    worktrees_dir: Path
    tick_log_path: Path
    tasks_artifacts_dir: Path
    peers_config_path: Path

    def ensure_dirs(self) -> None:
        self.local_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_artifacts_dir.mkdir(parents=True, exist_ok=True)

    def task_artifact_dir(self, task_id: str) -> Path:
        return self.tasks_artifacts_dir / task_id.strip().upper()


def resolve_hub_root(explicit_root: Optional[str] = None) -> Path:
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()
    env_home = os.environ.get("ROOT_HELPER_HOME") or os.environ.get("COORD_ROOT")
    if env_home:
        return Path(env_home).expanduser().resolve()
    # A workspace-local virtual environment travels with its workspace.
    runtime = Path(sys.prefix)
    if runtime.name == ".runtime":
        return runtime.parent.resolve()
    return Path.cwd().resolve()


def get_hub_paths(explicit_root: Optional[str] = None) -> HubPaths:
    root = resolve_hub_root(explicit_root)
    local_dir = root / LOCAL_DIR_NAME
    return HubPaths(
        root=root,
        local_dir=local_dir,
        db_path=local_dir / DB_FILE_NAME,
        worktrees_dir=root / WORKTREES_DIR_NAME,
        tick_log_path=local_dir / TICK_LOG_NAME,
        tasks_artifacts_dir=local_dir / TASKS_ARTIFACTS_DIR_NAME,
        peers_config_path=local_dir / PEERS_FILE_NAME,
    )
