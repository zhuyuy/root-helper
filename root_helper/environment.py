"""Versioned per-machine snapshots, separate from task data and JSONL exports."""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from . import environment_bundle as bundle
from . import environment_collect as probes
from .errors import HubError
from .jobs import canonical, digest

LEGACY = "archive/dev-environment/"
DECISIONS = "decisions.json"


def _encode(data):
    return (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def _decisions_from_markdown(content):
    rows = []
    for line in content.decode("utf-8-sig").splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if not line.startswith("|") or len(cells) != 3 or cells[0] == "项目" or cells[0].startswith("---"):
            continue
        rows.append(dict(zip(("name", "decision", "note"), cells)))
    return rows


def _validate_decisions(rows):
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and set(row) == {"name", "decision", "note"}
        and all(isinstance(v, str) for v in row.values()) for row in rows
    ):
        raise HubError("环境决策格式错误。")
    return rows


def _snapshot_id(data):
    try:
        if set(data) != {"collected_at", "platform", "architecture", "release", "source", "sections", "warnings"}:
            raise ValueError
        stamp = datetime.fromisoformat(data["collected_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None or data["source"] not in ("legacy", "collect"):
            raise ValueError
        if not all(isinstance(data[key], str) for key in ("release", "architecture", "platform")):
            raise ValueError
        if not isinstance(data["warnings"], list) or not all(isinstance(v, str) for v in data["warnings"]):
            raise ValueError
        if not isinstance(data["sections"]["tools"], dict):
            raise ValueError
        for section in data["sections"].values():
            if not isinstance(section, dict) or not all(isinstance(v, str) for v in section.values()):
                raise ValueError
    except (AttributeError, ValueError, TypeError, KeyError) as exc:
        raise HubError("环境快照格式或时间无效。") from exc
    return digest(canonical(data).encode())[:16]


def _validate(files):
    snapshots = 0
    for name, raw in files.items():
        if name == DECISIONS:
            _validate_decisions(json.loads(raw))
        elif name.startswith("snapshots/"):
            if name != f"snapshots/{_snapshot_id(json.loads(raw))}.json":
                raise HubError("快照标识与内容不匹配。")
            snapshots += 1
        elif not name.startswith(LEGACY) or any(p.startswith(".") for p in name.split("/")):
            raise HubError(f"未知的档案文件 {name}。")
    if not snapshots and DECISIONS not in files:
        raise HubError("档案中没有环境快照或决策。")


def compare(before, after):
    changes = []
    left = dict(before["sections"])
    right = dict(after["sections"])
    for sections, snap in ((left, before), (right, after)):
        sections["system"] = {k: snap[k] for k in ("platform", "release", "architecture")}
    for group in sorted(left.keys() & right.keys()):
        a, b = left[group], right[group]
        for key in sorted(a.keys() | b.keys()):
            if a.get(key) != b.get(key):
                kind = "added" if key not in a else "removed" if key not in b else "changed"
                changes.append({"section": group, "name": key, "kind": kind,
                                "before": a.get(key), "after": b.get(key)})
    return {"from": before["id"], "to": after["id"], "changes": changes,
            "uncompared": sorted(left.keys() ^ right.keys()),
            "warnings": before["warnings"] + after["warnings"]}


class Environment:
    def __init__(self, paths):
        self.root = paths.local_dir / "environment"
        self.snapshots = self.root / "snapshots"
        if self.root.is_symlink() or self.snapshots.is_symlink():
            raise HubError("请勿将环境档案目录指向链接。")

    def _load(self, file):
        if file.is_symlink():
            raise HubError("请勿使用链接快照。")
        data = json.loads(file.read_bytes())
        if file.stem != _snapshot_id(data):
            raise HubError("快照校验失败。")
        return {**data, "id": file.stem}

    def history(self):
        rows = []
        for file in self.snapshots.glob("*.json"):
            data = self._load(file)
            rows.append({k: data[k] for k in ("id", "source", "platform", "release", "architecture", "collected_at")})
        return sorted(rows, key=lambda item: datetime.fromisoformat(
            item["collected_at"].replace("Z", "+00:00")), reverse=True)

    def show(self, key=None):
        if not key:
            history = self.history()
            if not history:
                raise HubError("没有快照，请先使用 env collect 或 env import。")
            key = history[0]["id"]
        if not re.fullmatch("[0-9a-f]{16}", key) or not (self.snapshots / f"{key}.json").is_file():
            raise HubError("未找到指定的环境快照。", http_status=404)
        return self._load(self.snapshots / f"{key}.json")

    def decisions(self):
        path = self.root / DECISIONS
        if path.is_symlink():
            raise HubError("环境决策必须为普通文件。")
        return _validate_decisions(json.loads(path.read_bytes())) if path.exists() else []

    def save_decision(self, name, decision, note):
        name, decision = name.strip(), decision.strip()
        if not name or not decision:
            raise HubError("项目和选择不能为空。")
        rows = self.decisions()
        for row in rows:
            if row["name"] == name:
                row.update(decision=decision, note=row["note"] if note is None else note)
                break
        else:
            rows.append({"name": name, "decision": decision, "note": note or ""})
        self._save(self.root / DECISIONS, rows)
        return rows

    def _save(self, target, content):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            stage = Path(tmp) / target.name
            stage.write_bytes(_encode(content))
            os.replace(stage, target)

    def collect(self):
        data = probes.collect()
        key = _snapshot_id(data)
        self._save(self.snapshots / f"{key}.json", data)
        return {"id": key, "collected_at": data["collected_at"], "warnings": data["warnings"],
                "counts": {k: len(v) for k, v in data["sections"].items()}}

    def diff(self, start=None, end=None):
        before = self.show(start)
        after = self.show(end) if end else {"id": "live", **probes.collect()}
        return compare(before, after)

    def dashboard(self, key=None, baseline=None):
        history = self.history()
        data = self.show(key or history[0]["id"]) if history or key else None
        diff = compare(self.show(baseline), data) if baseline and data else None
        return {"history": history, "snapshot": data, "diff": diff, "decisions": self.decisions()}

    def export(self, output):
        output = output.expanduser()
        if output.resolve().is_relative_to(self.root):
            raise HubError("请将 ZIP 存放在档案目录之外。")
        files = bundle.directory_files(self.root)
        _validate(files)
        return bundle.write_bundle(files, output)

    def restore(self, source):
        source = source.expanduser()
        if source.is_dir():
            original = bundle.directory_files(source)
            try:
                data = probes.legacy_snapshot(original)
                rows = _decisions_from_markdown(original.get("04-decisions-to-confirm.md", b""))
            except (AttributeError, TypeError, ValueError, KeyError, IndexError) as exc:
                raise HubError("旧环境档案格式无效。") from exc
            files = {LEGACY + name: raw for name, raw in original.items()}
            files[DECISIONS] = _encode(rows)
            files[f"snapshots/{_snapshot_id(data)}.json"] = _encode(data)
        else:
            files = bundle.read_bundle(source)
        _validate(files)
        return {"status": bundle.install(self.root, files), "files": len(files),
                "snapshots": len(self.history()), "decisions": len(self.decisions())}


def add_commands(sub):
    parser = sub.add_parser("env", help="Manage private development environment snapshots.")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("collect", help="Save a new read-only inventory snapshot.")
    actions.add_parser("history", help="List saved snapshots, newest first.")
    choices = actions.add_parser("decisions", help="Show or record a personal environment decision.")
    choices.add_argument("--set", nargs=2, metavar=("TOPIC", "CHOICE"))
    choices.add_argument("--note", help="Note for --set.")
    actions.add_parser("show", help="Read a snapshot (default: latest).").add_argument("id", nargs="?")
    diff = actions.add_parser("diff", help="Compare saved snapshots or probe the live system without saving.")
    diff.add_argument("--from", dest="start", help="Baseline ID (default: latest).")
    diff.add_argument("--to", dest="end", help="Target ID (default: live).")
    actions.add_parser("export", help="Export private data including archived files to a new ZIP.").add_argument(
        "--output", type=Path, required=True)
    actions.add_parser("import", help="Restore a ZIP or migrate a dev-environment directory.").add_argument(
        "source", type=Path)


def dispatch(args, paths):
    env = Environment(paths)
    if args.action == "history":
        return {"history": env.history()}
    if args.action == "decisions":
        if args.set:
            return {"decisions": env.save_decision(*args.set, args.note)}
        if args.note is not None:
            raise HubError("--note 需要与 --set 一起使用。")
        return {"decisions": env.decisions()}
    if args.action == "show":
        return env.show(args.id)
    if args.action == "collect":
        return env.collect()
    if args.action == "diff":
        return env.diff(args.start, args.end)
    if args.action == "export":
        return env.export(args.output)
    return env.restore(args.source)
