"""Materialize only selected capabilities, leaving client-owned files untouched."""

import hashlib
import json
import os
from pathlib import Path

from .git_ops import run_git

CLIENTS = ("codex", "antigravity", "claude")
MCP_PATHS = {
    "codex": ".codex/config.toml",
    "antigravity": ".agents/mcp_config.json",
    "claude": ".mcp.json",
}


def mcp_config(client, servers):
    if client == "codex":
        # The portable definition contains strings, string arrays and string maps.
        lines = []
        for name, spec in servers.items():
            lines.append(f'[mcp_servers."{name}"]')
            for key, value in spec.items():
                if key == "headers":
                    key = "http_headers"
                if isinstance(value, dict):
                    pairs = (f"{json.dumps(k)} = {json.dumps(v, ensure_ascii=False)}" for k, v in value.items())
                    literal = "{ " + ", ".join(pairs) + " }"
                else:
                    literal = json.dumps(value, ensure_ascii=False)
                lines.append(f"{key} = {literal}")
            lines.append("")
        return "\n".join(lines)

    output = {}
    for name, spec in servers.items():
        spec = dict(spec)
        if "url" in spec:
            if client == "antigravity":
                spec["serverUrl"] = spec.pop("url")
            else:
                spec["type"] = "http"
        output[name] = spec
    return json.dumps({"mcpServers": output}, ensure_ascii=False, indent=2) + "\n"


def desired_files(items, home, task, warnings):
    files = {}
    servers = {client: {} for client in CLIENTS}
    folders = (".agents/skills", ".claude/skills")
    command = f'root-helper --home "{home.as_posix()}" capability'
    scope = f" --task {task}" if task else ""
    if any(item["mode"] != "off" for item in items):
        cli = ", ".join(item["name"] for item in items if item["mode"] == "always" and item["kind"] == "cli")
        finder = (
            "---\nname: find-capabilities\n"
            "description: 当前工具无法满足任务时，检索本机已登记的 Skill、MCP 和 CLI。"
            + (f"常用命令包括 {cli}。" if cli else "") + "\n---\n"
            f'执行 {command} find "关键词"{scope}，只读取匹配的 {command} show <key>{scope}。\n'
            "跨项目工作时用当前任务的 --task 参数。按需读取说明不会启动 MCP 或修改默认配置。\n"
        )
        for folder in folders:
            files[f"{folder}/find-capabilities/SKILL.md"] = finder.encode()
    for item in items:
        if item["mode"] != "always":
            continue
        name = item["name"]
        if item["kind"] == "mcp":
            definition = item["definition"]
            for client in definition["clients"]:
                servers[client][name] = definition["server"]
        elif item["kind"] == "skill":
            src = Path(item["source"])
            if not (src / "SKILL.md").is_file():
                warnings.append(f"Skill 源目录缺失：{src}")
                continue
            resolved = src.resolve()
            if home.is_relative_to(resolved):
                warnings.append(f"不能将整个工作空间作为技能来源：{src}")
                continue
            for path in src.rglob("*"):
                rel = path.relative_to(src)
                if any(p in (".git", "__pycache__") for p in rel.parts) or not path.is_file():
                    continue
                if not path.resolve().is_relative_to(resolved):
                    warnings.append(f"跳过指向技能目录外的文件：{path}")
                    continue
                for folder in folders:
                    files[f"{folder}/{name}/{rel.as_posix()}"] = path
    for client, selected in servers.items():
        if selected:
            files[MCP_PATHS[client]] = mcp_config(client, selected).encode()
    return files


def update_exclude(root, paths):
    # info/exclude is shared by all checkouts. Scope the generated ignore file
    # to this linked checkout's private gitdir without changing the main tree.
    private = Path(run_git(root, ["rev-parse", "--absolute-git-dir"]).stdout.strip())
    config = private / "root-helper.inc"
    ignore = private / "root-helper.exclude"
    key = f"includeIf.gitdir:{private.as_posix()}.path"
    configured = run_git(root, ["config", "--local", "--get-all", key], check=False).stdout.splitlines()
    if not paths:
        if config.as_posix() in configured:
            run_git(root, ["config", "--local", "--fixed-value", "--unset-all", key, config.as_posix()])
        config.unlink(missing_ok=True)
        ignore.unlink(missing_ok=True)
        return

    # Preserve the effective user ignore patterns when overriding core.excludesFile.
    inherited = run_git(root, ["config", "--path", "--get-all", "core.excludesFile"], check=False)
    default = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git/ignore"
    original = next((Path(p) for p in reversed(inherited.stdout.splitlines()) if Path(p) != ignore), default)
    original = root / original
    base = original.read_bytes() if original.is_file() else b""
    patterns = []
    for path in sorted(paths):
        literal = "".join("\\" + ch if ch in "*?[]\\ " else ch for ch in path)
        patterns.append("/" + literal)
    ignore.write_bytes(base + b"\n" + ("\n".join(patterns) + "\n").encode())
    if not config.exists():
        run_git(root, ["config", "--file", str(config), "core.excludesFile", ignore.as_posix()])
    if config.as_posix() not in configured:
        run_git(root, ["config", "--local", "--add", key, config.as_posix()])


def reconcile(root, task, previous, wanted, warnings):
    """Track each generated file by content, including files inside skill folders."""
    current = {}
    tracked = set()
    if task:
        tracked = set(run_git(root, ["ls-files", "-z", "--", ".agents", ".claude", ".codex", ".mcp.json"]).stdout.split("\0"))
    occupied = set()
    for rel in wanted:
        if "/skills/" in rel:
            folder = "/".join(rel.split("/")[:3]) + "/"
            if (root / folder).exists() and folder + "SKILL.md" not in previous:
                occupied.add(folder)
    for folder in sorted(occupied):
        warnings.append(f"已有技能，保留原目录：{root / folder}")
    for rel in sorted(set(previous) | set(wanted)):
        path = root / rel
        if any(rel.startswith(folder) for folder in occupied):
            continue
        if rel in tracked or path.is_symlink() or path.resolve() != path:
            warnings.append(f"保留仓库文件或链接：{path}")
            continue
        if path.exists():
            if rel not in previous or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != previous[rel]:
                warnings.append(f"保留已有或手工修改的文件：{path}")
                continue
        if rel not in wanted:
            path.unlink(missing_ok=True)
            parent = path.parent
            while parent != root and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            continue
        source = wanted[rel]
        data = source.read_bytes() if isinstance(source, Path) else source
        digest = hashlib.sha256(data).hexdigest()
        if not path.exists() or previous.get(rel) != digest:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if isinstance(source, Path) and os.name != "nt":
                path.chmod(source.stat().st_mode & 0o777)
        current[rel] = digest
    if task and (current or previous):
        update_exclude(root, current)
    return current
