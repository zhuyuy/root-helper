"""Local catalog and effective capability policies for project worktrees."""

import hashlib
import json
import re
import shutil
from collections import Counter
from pathlib import Path

from .capability_files import CLIENTS, desired_files, reconcile
from .db import write_tx
from .errors import HubError
from .git_ops import GitOpsError

MODES = ("always", "demand", "off")
SKILL_ROOTS = (".agents/skills", ".codex/skills", ".gemini/config/skills", ".claude/skills")


def valid_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w][\w.-]*", name) or name == "find-capabilities":
        raise HubError(f"Invalid or reserved capability name: {name}")
    return name


def skill_metadata(folder):
    raw = (folder / "SKILL.md").read_text(encoding="utf-8-sig")
    fields = {}
    # Read only the common scalar frontmatter fields, including folded descriptions.
    if raw.startswith("---\n"):
        header = raw[4:].split("\n---", 1)[0]
        for key in ("name", "description"):
            match = re.search(rf"^{key}:[ \t]*(.*(?:\n[ \t]+.+)*)", header, re.M)
            if match:
                value = match[1].strip()
                if value.startswith((">", "|")):
                    value = value.partition("\n")[2]
                fields[key] = " ".join(value.strip("'\"").split())
    return fields.get("name") or folder.name, fields.get("description", "")


def check_server(spec):
    if not isinstance(spec, dict) or bool(spec.get("command")) == bool(spec.get("url")):
        raise HubError("MCP needs either command or url.")
    allowed = {"command", "args", "env"} if "command" in spec else {"url", "headers"}
    if set(spec) - allowed:
        raise HubError(f"Expected only these MCP fields: {sorted(allowed)}")
    for key, value in spec.items():
        if key in ("env", "headers"):
            ok = isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
        elif key == "args":
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
        else:
            ok = isinstance(value, str) and bool(value.strip())
        if not ok:
            raise HubError(f"Invalid MCP field: {key}")


class CapabilityRegistry:
    def __init__(self, service):
        self.service = service
        self.home = service.paths.root
        self.library = service.paths.local_dir / "capabilities" / "skills"

    def _scope(self, conn, *, project=None, task=None, group=None):
        if sum(bool(v) for v in (project, task, group)) > 1:
            raise HubError("Choose a group, project or task.")
        chain = ["global"]
        if task:
            row = self.service._get_task_row(conn, task)
            project, task = row["project_key"], row["id"]
        if project:
            match = self.service._resolve_project(conn, project)
            if not match:
                raise HubError(f"Unknown project: {project}")
            project = match["key"]
            row = conn.execute("SELECT group_name FROM capability_members WHERE project_key=?", (project,)).fetchone()
            group = row[0] if row else None
        if group:
            if not conn.execute("SELECT 1 FROM capability_groups WHERE name=?", (group,)).fetchone():
                raise HubError(f"Unknown group: {group}")
            chain.append(f"group:{group}")
        if project:
            chain.append(f"project:{project}")
        if task:
            chain.append(f"task:{task}")
        return chain

    def cwd_scope(self):
        cwd = Path.cwd().resolve()
        with self.service._conn() as conn:
            for row in conn.execute("SELECT id, worktree_path FROM tasks WHERE worktree_path IS NOT NULL"):
                if cwd.is_relative_to(Path(row["worktree_path"])):
                    return {"task": row["id"]}
            for row in conn.execute("SELECT key, local_path FROM projects WHERE archived=0"):
                if cwd.is_relative_to(Path(row["local_path"])):
                    return {"project": row["key"]}
        return {}

    def _items(self, conn, chain):
        rules = {(r["scope"], r["key"]): r["mode"] for r in conn.execute("SELECT * FROM capability_rules")}
        items = {}
        for row in conn.execute("SELECT * FROM capability_sources ORDER BY key, preferred DESC, rowid"):
            key = row["key"]
            if key not in items:
                kind, name = key.split(":", 1)
                origin = next((s for s in reversed(chain) if (s, key) in rules), "default")
                items[key] = {
                    "key": key, "kind": kind, "name": name, "description": row["description"],
                    "source": row["source"], "sources": [], "definition": json.loads(row["definition"]),
                    "mode": rules.get((origin, key), "demand"), "origin": origin,
                    "override": rules.get((chain[-1], key), "inherit"),
                }
            items[key]["sources"].append(row["source"])
        # A shared skill prefix defines a pack. Keep a configured pack even if it shrinks.
        prefixes = {k: "pack:" + i["name"].split("-", 1)[0] for k, i in items.items()
                    if i["kind"] == "skill" and "-" in i["name"]}
        sizes = Counter(prefixes.values())
        configured = {key for _, key in rules if key.startswith("pack:")}
        for key, pack in prefixes.items():
            if sizes[pack] < 2 and pack not in configured:
                continue
            item = items[key]
            item.update(pack=pack, pack_override=rules.get((chain[-1], pack), "inherit"))
            for level in reversed(chain):
                if (level, key) in rules:
                    break
                if (level, pack) in rules:
                    item.update(origin=level, mode=rules[level, pack], via_pack=True)
                    break
        return items

    @staticmethod
    def _lookup(items, query):
        matches = [x for x in items.values() if query in (x["key"], x["name"])]
        if len(matches) != 1:
            raise HubError(f"Unknown or ambiguous capability {query!r}. Specify kind:name.")
        return matches[0]

    def catalog(self, **scope):
        with self.service._conn() as conn:
            chain = self._scope(conn, **scope)
            items = self._items(conn, chain)
            groups = [r[0] for r in conn.execute("SELECT name FROM capability_groups ORDER BY name")]
            projects = [dict(r) for r in conn.execute(
                "SELECT p.key,p.display_name,m.group_name FROM projects p "
                "LEFT JOIN capability_members m ON p.key=m.project_key WHERE p.archived=0 ORDER BY p.key"
            )]
            tasks = [dict(r) for r in conn.execute(
                "SELECT id,title,project_key FROM tasks WHERE status IN ('active','review','blocked','monitoring') ORDER BY id DESC"
            )]
        for item in items.values():
            definition = item.pop("definition")
            if item["kind"] == "mcp":
                item["clients"] = definition["clients"]
            if item["kind"] == "skill":
                item["external_sources"] = [s for s in item["sources"] if Path(s).parent in self.personal_roots()]
                item["missing"] = not (Path(item["source"]) / "SKILL.md").is_file()
                if len(item["sources"]) > 1:
                    try:
                        entries = [Path(s) / "SKILL.md" for s in item["sources"]]
                        if len({p.resolve() for p in entries}) == 1:
                            item["comparison"] = "同一文件"
                        elif len({hashlib.sha256(p.read_bytes()).digest() for p in entries}) == 1:
                            item["comparison"] = "SKILL.md 一致"
                        else:
                            item["comparison"] = "SKILL.md 有差异"
                    except OSError:
                        item["comparison"] = "部分来源不可读"
            item["duplicate"] = len(item["sources"]) > 1
        return {"chain": chain, "items": list(items.values()), "groups": groups,
                "projects": projects, "tasks": tasks, "library": str(self.library)}

    def resolve(self, query, *, show=False, limit=5, **scope):
        with self.service._conn() as conn:
            chain = self._scope(conn, **scope)
            items = self._items(conn, chain)
        visible = {k: v for k, v in items.items() if v["mode"] != "off"}
        if show:
            item = self._lookup(visible, query)
            definition = item.pop("definition")
            if item["kind"] == "mcp":
                item["clients"] = definition["clients"]
                item["transport"] = "http" if "url" in definition["server"] else "stdio"
                if item["mode"] == "demand":
                    item["hint"] = "需要连接时，可在任务范围设为常驻并刷新客户端。检索不会启动服务。"
            if item["kind"] == "skill":
                path = Path(item["source"]) / "SKILL.md"
                if not path.is_file():
                    raise HubError(f"Missing skill: {path}")
                item["instructions"] = path.read_text(encoding="utf-8-sig")
            return item
        words = query.casefold().split()
        if not words or limit < 1:
            raise HubError("Provide keywords and a positive limit.")
        matches = []
        for item in visible.values():
            key = item["key"].casefold()
            description = item["description"].casefold()
            if all(word in key or word in description for word in words):
                score = sum(word in key for word in words)
                matches.append((score, {k: item[k] for k in ("key", "description", "mode", "origin")}))
        matches.sort(key=lambda pair: -pair[0])
        return {"chain": chain, "matches": [item for _, item in matches[:limit]]}

    def summary(self, task):
        with self.service._conn() as conn:
            chain = self._scope(conn, task=task)
            items = self._items(conn, chain)
        if not items:
            return {}
        return {"chain": chain, "always": [k for k, v in items.items() if v["mode"] == "always"],
                "demand_count": sum(v["mode"] == "demand" for v in items.values()),
                "find": f'root-helper --home "{self.home.as_posix()}" capability find "<关键词>" --task {task}'}

    @staticmethod
    def personal_roots():
        return [Path.home() / path for path in SKILL_ROOTS]

    def scan(self, paths=()):
        roots = [Path(p).expanduser().absolute() for p in paths] or [self.library, *self.personal_roots()]
        found, warnings = [], []
        for root in roots:
            if not root.is_dir():
                if paths:
                    warnings.append(f"找不到目录：{root}")
                continue
            folders = [root] if (root / "SKILL.md").is_file() else sorted(root.iterdir())
            for folder in folders:
                if folder.name.startswith(".") or not (folder / "SKILL.md").is_file():
                    continue
                try:
                    name, description = skill_metadata(folder)
                    if name == "find-capabilities":
                        continue
                    found.append((f"skill:{valid_name(name)}", str(folder), description))
                except (OSError, UnicodeError, HubError) as exc:
                    warnings.append(f"{folder}: {exc}")
        with self.service._conn() as conn, write_tx(conn):
            for key, source, description in found:
                conn.execute("DELETE FROM capability_sources WHERE source=? AND key LIKE 'skill:%' AND key<>?",
                             (source, key))
                self._save(conn, key, source, description, {})
        result = self.sync()
        result["warnings"].extend(warnings)
        return {"registered": len(found), **result}

    @staticmethod
    def _save(conn, key, source, description, definition):
        conn.execute(
            "INSERT INTO capability_sources (key,source,description,definition) VALUES (?,?,?,?) "
            "ON CONFLICT(key,source) DO UPDATE SET description=excluded.description,definition=excluded.definition",
            (key, source, description, json.dumps(definition, ensure_ascii=False)),
        )

    def register(self, kind, name, description, *, spec=None, clients=CLIENTS, command=None):
        key = f"{kind}:{valid_name(name)}"
        if kind == "mcp":
            check_server(spec)
            if not clients or set(clients) - set(CLIENTS):
                raise HubError(f"Choose MCP clients from {CLIENTS}.")
            source, definition = "local", {"server": spec, "clients": clients}
        else:
            source, definition = command or name, {}
        with self.service._conn() as conn, write_tx(conn):
            self._save(conn, key, source, description, definition)
        return {"key": key, **self.sync()}

    def group(self, name, projects=None, *, remove=False):
        name = name.strip()
        if not name:
            raise HubError("Provide a group name.")
        with self.service._conn() as conn, write_tx(conn):
            if remove:
                conn.execute("DELETE FROM capability_groups WHERE name=?", (name,))
                conn.execute("DELETE FROM capability_rules WHERE scope=?", (f"group:{name}",))
            else:
                conn.execute("INSERT OR IGNORE INTO capability_groups VALUES (?)", (name,))
                if projects is not None:
                    conn.execute("DELETE FROM capability_members WHERE group_name=?", (name,))
                    for project in projects:
                        match = self.service._resolve_project(conn, project)
                        if not match:
                            raise HubError(f"Unknown project: {project}")
                        conn.execute("INSERT OR REPLACE INTO capability_members VALUES (?,?)", (match["key"], name))
        return self.sync()

    def set_mode(self, keys, mode, **scope):
        if mode not in (*MODES, "inherit") or not isinstance(keys, list) or not keys:
            raise HubError("Choose capabilities and a valid mode.")
        with self.service._conn() as conn, write_tx(conn):
            chain = self._scope(conn, **scope)
            items = self._items(conn, chain)
            for query in keys:
                members = [k for k, item in items.items() if item.get("pack") == query] if isinstance(query, str) else []
                if members:
                    key = query
                    conn.executemany("DELETE FROM capability_rules WHERE scope=? AND key=?",
                                     [(chain[-1], k) for k in members])
                else:
                    key = self._lookup(items, query)["key"]
                if mode == "inherit":
                    conn.execute("DELETE FROM capability_rules WHERE scope=? AND key=?", (chain[-1], key))
                else:
                    conn.execute("INSERT OR REPLACE INTO capability_rules VALUES (?,?,?)", (chain[-1], key, mode))
        return self.sync()

    def source(self, key, source, action):
        with self.service._conn() as conn, write_tx(conn):
            item = self._lookup(self._items(conn, ["global"]), key)
            key = item["key"]
            if source not in item["sources"]:
                raise HubError("Unknown capability source.")
            if action == "prefer":
                conn.execute("UPDATE capability_sources SET preferred=(source=?) WHERE key=?", (source, key))
            elif action == "forget":
                conn.execute("DELETE FROM capability_sources WHERE key=? AND source=?", (key, source))
                if len(item["sources"]) == 1:
                    conn.execute("DELETE FROM capability_rules WHERE key=?", (key,))
            elif action == "collect":
                src = Path(source)
                if item["kind"] != "skill" or src.parent not in self.personal_roots() or src.resolve() != src:
                    raise HubError("Only ordinary skill directories in a personal skill root can be collected.")
                folder = hashlib.sha256(source.encode()).hexdigest()[:12] + "-" + src.name
                dest = self.library / folder
                if dest.exists():
                    raise HubError(f"Already collected: {dest}")
                self.library.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest))
                conn.execute("UPDATE capability_sources SET source=? WHERE key=? AND source=?", (str(dest), key, source))
            else:
                raise HubError("Expected prefer, forget or collect.")
        return self.sync()

    def sync(self, task=None, *, detach=False):
        warnings, targets = [], []
        with self.service._conn() as conn, write_tx(conn):
            roots = {} if task else {"global": self.home}
            if not conn.execute("SELECT 1 FROM capability_sources LIMIT 1").fetchone() and not conn.execute(
                "SELECT 1 FROM capability_files LIMIT 1"
            ).fetchone():
                return {"targets": [], "warnings": []}
            for row in conn.execute(
                "SELECT t.id,t.worktree_path,p.local_path FROM tasks t JOIN projects p ON t.project_key=p.key "
                "WHERE p.vcs='git' AND t.worktree_path IS NOT NULL AND (? IS NULL OR t.id=?)", (task, task)
            ):
                root = Path(row["worktree_path"]).resolve()
                if root != Path(row["local_path"]).resolve() and (root / ".git").is_file():
                    roots[row["id"]] = root
            for target, root in roots.items():
                tid = None if target == "global" else target
                row = conn.execute("SELECT manifest FROM capability_files WHERE target=?", (target,)).fetchone()
                previous = json.loads(row[0]) if row else {}
                try:
                    items = self._items(conn, self._scope(conn, task=tid))
                    wanted = {} if detach else desired_files(items.values(), self.home, tid, warnings)
                    if not previous and not wanted:
                        continue
                    current = reconcile(root, tid, previous, wanted, warnings)
                    if current:
                        conn.execute("INSERT OR REPLACE INTO capability_files VALUES (?,?)",
                                     (target, json.dumps(current)))
                    else:
                        conn.execute("DELETE FROM capability_files WHERE target=?", (target,))
                    targets.append({"target": target, "files": len(current)})
                except (OSError, GitOpsError, UnicodeError) as exc:
                    warnings.append(f"{target}: {exc}")
        return {"targets": targets, "warnings": warnings}

    def attach(self, detail):
        task = detail["task"]["id"]
        summary = self.summary(task)
        if summary:
            detail["capabilities"] = {**summary, **self.sync(task)}
