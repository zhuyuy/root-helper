"""Command-line entry points for the local capability catalog."""

import json
from pathlib import Path

from .capabilities import MODES
from .capability_files import CLIENTS
from .errors import HubError


def add_commands(sub):
    parser = sub.add_parser("capability", help="Manage local skills, MCP servers and CLI discovery.")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("list", "find", "show", "set"):
        command = commands.add_parser(action)
        scope = command.add_mutually_exclusive_group()
        for name in ("project", "task", "group"):
            scope.add_argument("--" + name)
        scope.add_argument("--global", dest="global_scope", action="store_true")
        if action == "find":
            command.add_argument("query")
            command.add_argument("--limit", type=int, default=5)
        if action == "show":
            command.add_argument("key")
        if action == "set":
            command.add_argument("key", nargs="+")
            command.add_argument("--mode", choices=(*MODES, "inherit"), required=True)
    scan = commands.add_parser("scan", help="Index a skill or directory of skills without moving it.")
    scan.add_argument("paths", nargs="*", type=Path)
    for kind in ("mcp", "cli"):
        command = commands.add_parser("add-" + kind)
        command.add_argument("name")
        command.add_argument("--description", default="")
        if kind == "mcp":
            command.add_argument("--file", type=Path, required=True, help="One portable server definition (JSON).")
            command.add_argument("--clients", default=",".join(CLIENTS))
        else:
            command.add_argument("--command")
    for action in ("prefer", "forget", "collect"):
        command = commands.add_parser(action, help={
            "prefer": "Choose the source for duplicate names.",
            "forget": "Unregister a source without deleting it.",
            "collect": "Move a registered personal skill into the private hub library.",
        }[action])
        command.add_argument("key")
        command.add_argument("--source", required=True)
    group = commands.add_parser("group", help="Create a group or replace its membership.")
    group.add_argument("name")
    options = group.add_mutually_exclusive_group()
    options.add_argument("--projects", help="Comma-separated project keys. Empty clears the group.")
    options.add_argument("--remove", action="store_true")
    commands.add_parser("sync", help="Apply current selections to this workspace and linked task worktrees.")


def dispatch(args, registry):
    action = args.action
    if action in ("list", "find", "show", "set"):
        scope = {name: getattr(args, name) for name in ("project", "task", "group") if getattr(args, name)}
        if not scope and not args.global_scope and action != "set":
            scope = registry.cwd_scope()
        if action == "list":
            return registry.catalog(**scope)
        if action == "set":
            return registry.set_mode(args.key, args.mode, **scope)
        if action == "show":
            return registry.resolve(args.key, show=True, **scope)
        return registry.resolve(args.query, limit=args.limit, **scope)
    if action == "scan":
        return registry.scan(args.paths)
    if action == "group":
        projects = None if args.projects is None else [p.strip() for p in args.projects.split(",") if p.strip()]
        return registry.group(args.name, projects, remove=args.remove)
    if action == "add-mcp":
        try:
            spec = json.loads(args.file.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise HubError(f"Cannot read MCP definition: {exc}") from exc
        clients = [v.strip() for v in args.clients.split(",")]
        return registry.register("mcp", args.name, args.description, spec=spec, clients=clients)
    if action == "add-cli":
        return registry.register("cli", args.name, args.description, command=args.command)
    if action == "sync":
        return registry.sync()
    return registry.source(args.key, str(Path(args.source).expanduser().absolute())
                           if args.key.startswith("skill:") else args.source, action)
