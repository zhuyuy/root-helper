"""Manage workspace instructions and inspect a workspace without initializing it."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import __version__
from .config import HubPaths
from .db import SCHEMA_VERSION
from .errors import HubError

BEGIN = "<!-- root-helper:begin -->"
END = "<!-- root-helper:end -->"
CLAUDE = "@AGENTS.md\n"
PERSONAL = "## 个人补充\n\n<!-- 请在这里添加个人规范。同步时会保留标准区之外的内容。 -->\n"
GUIDES_DIR = ".local/guides"


def _read(path):
    # Preserve personal text on either side of the managed block, including line endings.
    return path.read_bytes().decode("utf-8-sig") if path.is_file() else ""


def _guides():
    folder = Path(__file__).parent / "templates/guides"
    return {
        f"{GUIDES_DIR}/{path.name}": path.read_text(encoding="utf-8").rstrip() + "\n"
        for path in sorted(folder.glob("*.md"))
    }


def _instructions(root):
    template = (Path(__file__).parent / "templates/workspace.md").read_text(encoding="utf-8").rstrip()
    managed = f"{BEGIN}\n{template}\n{END}"
    agents = _read(root / "AGENTS.md")
    claude = _read(root / "CLAUDE.md")

    def personal(text):
        text = text.replace("\r\n", "\n")
        for standard in (managed, template):
            if standard in text:
                return text.replace(standard, "", 1).strip()
        return text.strip()

    if BEGIN in agents or END in agents:
        if agents.count(BEGIN) != 1 or agents.count(END) != 1 or agents.index(BEGIN) > agents.index(END):
            raise HubError("AGENTS.md 标准区标记不完整，请修复后重新同步。")
        result = agents[:agents.index(BEGIN)] + managed + agents[agents.index(END) + len(END):]
    else:
        result = f"{managed}\n\n{PERSONAL}"
        extra = personal(agents)
        if extra:
            result += f"\n{extra}\n"

    if claude and claude != agents:
        extra = personal(claude.removeprefix(CLAUDE.strip()))
        if BEGIN in extra or END in extra:
            raise HubError("CLAUDE.md 中存在无法识别的标准区，请核对后重新同步。")
        if extra and extra not in result:
            result = result.rstrip() + f"\n\n### 原 CLAUDE.md 补充\n\n{extra}\n"

    files = {
        "AGENTS.md": result,
        "CLAUDE.md": claude if claude.replace("\r\n", "\n") == CLAUDE else CLAUDE,
    }
    for rel, text in _guides().items():
        existing = _read(root / rel)
        files[rel] = existing if existing and existing.replace("\r\n", "\n") == text else text
    return files


def sync_instructions(paths: HubPaths):
    planned = _instructions(paths.root)
    updated = [name for name, content in planned.items() if _read(paths.root / name) != content]
    for name in updated:
        path = paths.root / name
        for current in (path, *path.parents):
            if current == paths.root:
                break
            if current.is_symlink():
                raise HubError(f"{name} 是链接文件，请先将其改为独立文件。")
        if path.exists() and not path.is_file():
            raise HubError(f"{name} 不是普通文件，请处理后重新同步。")
        if path.exists() and path.stat().st_nlink > 1:
            raise HubError(f"{name} 是链接文件，请先将其改为独立文件。")
    for name in updated:
        path = paths.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(planned[name], encoding="utf-8", newline="\n")
    return {"updated": updated}


def sync_dashboard_launcher(paths: HubPaths, *, requested=False) -> Path | None:
    windows = os.name == "nt"
    if not windows and not requested:
        return None
    template_name = "Open Dashboard.cmd" if windows else "Open Dashboard.sh"
    name = "Open Dashboard.command" if sys.platform == "darwin" else template_name
    launcher = paths.root / name
    template = (Path(__file__).parent / "templates" / template_name).read_text(encoding="ascii")
    try:
        with launcher.open("xb") as output:
            output.write((template.replace("\n", "\r\n") if windows else template).encode("ascii"))
            if not windows:
                os.fchmod(output.fileno(), 0o700)
    except FileExistsError:
        pass
    return launcher


def doctor(paths: HubPaths):
    issues = []
    for directory in (paths.local_dir, paths.tasks_artifacts_dir, paths.worktrees_dir):
        if not directory.is_dir():
            issues.append(f"缺少 {directory}，请运行 root-helper init")
    runtime = paths.root / ".runtime"
    if runtime.exists() and Path(sys.prefix).resolve() != runtime.resolve():
        issues.append(f"当前解释器未使用工作空间环境 {runtime}")
    schema = None
    if not paths.db_path.is_file():
        issues.append("缺少 hub.db，请运行 root-helper init")
    else:
        try:
            with closing(sqlite3.connect(paths.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    issues.append("数据库完整性检查失败")
                if conn.execute("PRAGMA foreign_key_check").fetchone():
                    issues.append("数据库存在失效的外键引用")
                row = conn.execute("SELECT value FROM hub_meta WHERE key='schema_version'").fetchone()
                schema = row[0] if row else None
                if schema != SCHEMA_VERSION:
                    issues.append(f"数据库版本 {schema} 与运行版本要求的 {SCHEMA_VERSION} 不一致")
        except sqlite3.Error as exc:
            issues.append(f"无法检查数据库：{exc}")
    try:
        for name, content in _instructions(paths.root).items():
            if _read(paths.root / name) != content:
                issues.append(f"{name} 需要同步，请运行 root-helper sync")
    except (HubError, OSError, UnicodeError) as exc:
        issues.append(str(exc))
    return {"ok": not issues, "root": paths.root.as_posix(), "version": __version__,
            "python": sys.executable, "schema_version": schema, "issues": issues}
