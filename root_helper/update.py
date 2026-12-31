"""Upgrade an installed workspace with its own Python interpreter."""

from __future__ import annotations

import argparse
import json
import importlib.util
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

from . import __version__
from .background import manage_server
from .errors import HubError
from .releases import check_release, download
from .git_ops import run_git


def _python(*args):
    result = subprocess.run([sys.executable, "-I", "-m", *map(str, args)], capture_output=True,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        raise HubError((result.stderr or result.stdout).strip())
    return result.stdout


def _build(svc, folder):
    project = svc.get_project("root-helper")
    if not project or project["archived"] or project["key"] != "root-helper":
        raise HubError("请先登记 root-helper 开发仓库，或用 --wheel 指定本地安装包。")
    repo = Path(project["local_path"])
    branch = project["target_branch"]
    run_git(repo, ["fetch", "origin", f"refs/heads/{branch}"])
    revision = run_git(repo, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"]).stdout.strip()
    archive = folder / "source.zip"
    run_git(repo, ["archive", "--format=zip", f"--output={archive}", revision])
    _python("pip", "wheel", "--disable-pip-version-check", "--no-deps", "--wheel-dir", folder, archive)
    wheel, = folder.glob("root_helper-*.whl")
    return wheel, revision


BACKUP_IGNORED_TASK_DIRS = (
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "target",
)


def _backup(paths, dest):
    dest.mkdir(parents=True)
    with closing(sqlite3.connect(paths.db_path.as_uri() + "?mode=ro", uri=True)) as db, \
            closing(sqlite3.connect(dest / "hub.db")) as copy:
        db.backup(copy)
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise HubError("备份校验失败，已停止升级。")
    for source in (paths.tasks_artifacts_dir, paths.local_dir / "job-files",
                   paths.local_dir / "capabilities", paths.local_dir / "guides",
                   paths.local_dir / "environment",
                   paths.peers_config_path, paths.root / "AGENTS.md", paths.root / "CLAUDE.md"):
        if source.is_dir():
            ignore = (
                shutil.ignore_patterns(*BACKUP_IGNORED_TASK_DIRS)
                if source == paths.tasks_artifacts_dir
                else None
            )
            shutil.copytree(source, dest / source.name, symlinks=True, ignore=ignore)
        elif source.is_file():
            shutil.copy2(source, dest / source.name)


def _install(staged, dest):
    # The running Windows console launcher cannot be uninstalled. Keep the existing
    # entry point and swap the pure Python package and its distribution metadata.
    site = Path(__file__).resolve().parent.parent
    old_info, = site.glob("root_helper-*.dist-info")
    new_info, = staged.glob("root_helper-*.dist-info")
    previous = dest / "installed"
    previous.mkdir()
    with ExitStack() as rollback:
        for current in (site / "root_helper", old_info):
            saved = current.rename(previous / current.name)
            rollback.callback(saved.rename, current)
        for new in (staged / "root_helper", new_info):
            installed = new.rename(site / new.name)
            rollback.callback(installed.rename, new)
        rollback.pop_all()


def _stage(wheel, staged):
    options = ["--no-index", "--no-deps", "--target", str(staged), str(wheel)]
    if importlib.util.find_spec("pip"):
        _python("pip", "install", "--disable-pip-version-check", "--no-compile", *options)
    elif uv := shutil.which("uv"):
        result = subprocess.run([uv, "pip", "install", "--offline", "--no-cache",
                                 "--python", sys.executable, *options], capture_output=True, text=True)
        if result.returncode:
            raise HubError(result.stderr.strip())
    else:
        raise HubError("当前环境缺少 pip 和 uv，请在 .runtime 执行 python -m ensurepip。")


def update_workspace(svc, wheel=None, *, from_git=False):
    paths = svc.paths
    runtime = paths.root / ".runtime"
    if Path(sys.prefix).resolve() != runtime.resolve() or not Path(__file__).resolve().is_relative_to(runtime.resolve()):
        raise HubError("请通过当前工作空间 .runtime 中安装的 root-helper 执行升级。")
    if not paths.db_path.is_file():
        raise HubError("请先执行 root-helper init。")

    def cli(*args):
        return json.loads(_python("root_helper", "--home", paths.root, *args))

    with tempfile.TemporaryDirectory(dir=runtime) as tmp:
        revision = None
        release = None
        if from_git:
            wheel, revision = _build(svc, Path(tmp))
        elif wheel is None:
            release = check_release()
            if not release["update_available"]:
                return {**release, "updated": False, "version": __version__}
            wheel = download(release, Path(tmp))
        wheel = wheel.expanduser().resolve()
        if not wheel.is_file() or not wheel.match("root_helper-*.whl"):
            raise HubError("请指定 root-helper 的 wheel 安装包。")

        staged = Path(tmp) / "package"
        _stage(wheel, staged)
        if release and not (staged / f"root_helper-{release['latest']}.dist-info").is_dir():
            raise HubError("发布包内部版本与标签不一致。")

        if not (staged / "root_helper/update.py").is_file():
            raise HubError("该安装包不支持工作空间自升级。")

        # Only stop and restore a server tracked by this workspace, on its original port.
        state_file = paths.local_dir / "serve-state.json"
        running = False
        if state_file.is_file():
            state = json.loads(state_file.read_text(encoding="utf-8"))
            args = argparse.Namespace(host=state["host"], port=state["port"], stop=True, status=False)
            running = manage_server(paths, args)["stopped"]

        dest = paths.local_dir / "backups" / datetime.now().strftime("self-update-%Y%m%d-%H%M%S-%f")
        try:
            _backup(paths, dest)
            _install(staged, dest)
            # Run the newly installed code, including its migrations and template.
            initialized = cli("init")
            health = cli("doctor")
        except Exception as exc:
            raise HubError(f"升级失败，请检查备份目录 {dest}。{exc}") from exc
        finally:
            if running:
                server = cli("serve", "--background", "--host", state["host"], "--port", state["port"])
        return {"updated": True, "source": "github" if release else "git" if from_git else "wheel",
                "previous_version": __version__, "version": health["version"], "revision": revision,
                "backup": dest.as_posix(), "instructions": initialized["instructions"],
                "server": server if running else None, "health": health}
