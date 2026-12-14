from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .db import now_iso, write_tx
from .service import HubService, TASK_PRIORITIES, TASK_STATUSES, TASK_TYPES

_LOG_LINE_RE = re.compile(r"^-\s+`([^`]+)`\s+\[([^\]]+)\]\s+(.*)$")


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if s in ("", "null", "~"):
        return None
    if s == "true":
        return True
    if s == "false":
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("[") and s.endswith("]")):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return s
    if s.startswith("'") and s.endswith("'") and len(s) >= 2:
        return s[1:-1].replace("''", "'")
    if re.match(r"^-?\d+$", s):
        return int(s)
    return s


def _parse_legacy_markdown(path: Path) -> Tuple[Dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text

    meta: Dict[str, Any] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        meta[k.strip()] = _parse_yaml_scalar(v)
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    return meta, body


def _extract_sections(body: str) -> Tuple[str, List[Dict[str, Any]]]:
    desc_lines: List[str] = []
    log_lines: List[str] = []
    mode = "desc"

    for line in body.splitlines():
        s = line.strip()
        if s == "## 需求背景与验收标准":
            mode = "desc"
            continue
        if s == "## 待确认问题":
            mode = "pending"
            continue
        if s == "## 执行日志与交付摘要":
            mode = "log"
            continue
        if mode == "desc":
            desc_lines.append(line)
        elif mode == "log":
            log_lines.append(line)

    description = "\n".join(desc_lines).strip()
    events: List[Dict[str, Any]] = []
    for raw in log_lines:
        m = _LOG_LINE_RE.match(raw.strip())
        if not m:
            continue
        ts, actor, msg = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
        events.append({"created_at": ts, "actor": actor, "message": msg, "event_type": _infer_event_type(msg)})
    return description, events


def _infer_event_type(msg: str) -> str:
    if "创建任务" in msg:
        return "created"
    if "原子认领" in msg or "认领任务" in msg:
        return "claimed"
    if "续期" in msg or "心跳" in msg:
        return "heartbeat"
    if "打回返工" in msg or "返工" in msg:
        return "rework"
    if "提交 MR" in msg or "流转至 review" in msg:
        return "submitted_review"
    if "解除阻塞" in msg:
        return "unblocked"
    if "阻塞" in msg:
        return "blocked"
    if "自动回收" in msg:
        return "reaped"
    if "归档至 done" in msg or "完成并归档" in msg or "审阅完成" in msg:
        return "done"
    return "note"


def _extract_summary(events: List[Dict[str, Any]]) -> str:
    for ev in reversed(events):
        msg = ev["message"]
        if "摘要：" in msg:
            return msg.split("摘要：", 1)[1].strip()
        if "备注：" in msg:
            part = msg.split("备注：", 1)[1].strip()
            part = re.sub(r"\s*\(Worktree 清理:.*\)\s*$", "", part).strip()
            if part:
                return part
    return ""


def migrate_legacy_root(
    service: HubService,
    *,
    projects_file: Optional[Path] = None,
    tasks_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    root = service.paths.root
    pfile = projects_file or (root / "projects.json")
    tdir = tasks_dir or (root / "tasks")

    migrated_projects = 0
    if pfile.exists():
        raw = json.loads(pfile.read_text(encoding="utf-8"))
        for key, cfg in (raw.get("projects") or {}).items():
            service.upsert_project(
                key=key,
                display_name=key,
                local_path=cfg.get("path") or "",
                aliases=cfg.get("aliases") or [],
                vcs=cfg.get("vcs") or "git",
                forge=cfg.get("forge") or "gitlab",
                target_branch=cfg.get("target_branch") or "main",
                worktree_root=cfg.get("worktree_root"),
                verify_commands=cfg.get("verify_commands") or [],
                notes=cfg.get("notes") or "",
                validate_path_exists=False,
            )
            migrated_projects += 1

    task_files: List[Tuple[str, Path]] = []
    if tdir.exists():
        for bucket in ("ready", "active", "blocked", "review", "done"):
            bdir = tdir / bucket
            if not bdir.exists():
                continue
            for fp in sorted(bdir.rglob("TASK-*.md")):
                task_files.append((bucket, fp))

    pending_deps: List[Tuple[str, str]] = []
    migrated_tasks = 0
    migrated_events = 0
    unmapped_projects: List[str] = []

    with service._conn() as conn:
        with write_tx(conn):
            for bucket, fp in task_files:
                meta, body = _parse_legacy_markdown(fp)
                tid = str(meta.get("id") or fp.stem).strip().upper()
                title = str(meta.get("title") or tid).strip()
                raw_proj = str(meta.get("project") or "").strip()
                proj_key: Optional[str] = None
                if raw_proj:
                    resolved = service._resolve_project(conn, raw_proj)
                    if resolved:
                        proj_key = resolved["key"]
                    else:
                        unmapped_projects.append(f"{tid}:{raw_proj}")

                status = str(meta.get("status") or bucket).strip().lower()
                if status not in TASK_STATUSES:
                    status = bucket if bucket in TASK_STATUSES else "done"

                ttype = str(meta.get("type") or "code").strip().lower()
                if ttype not in TASK_TYPES:
                    ttype = "code"

                prio = str(meta.get("priority") or "P1").strip().upper()
                if prio not in TASK_PRIORITIES:
                    prio = "P1"

                description, parsed_events = _extract_sections(body)
                summary = _extract_summary(parsed_events)
                rework_count = sum(1 for e in parsed_events if e["event_type"] == "rework")

                created_at = str(meta.get("created_at") or now_iso())
                updated_at = str(meta.get("updated_at") or created_at)
                completed_at: Optional[str] = None
                if status == "done":
                    done_ev = [e for e in parsed_events if e["event_type"] == "done"]
                    completed_at = done_ev[-1]["created_at"] if done_ev else updated_at

                mr_url = meta.get("mr_url")
                if mr_url is not None:
                    mr_url = str(mr_url).strip() or None
                mr_merged_at = (
                    completed_at
                    if status == "done" and mr_url and mr_url.startswith("http")
                    else None
                )

                existing = conn.execute("SELECT uid FROM tasks WHERE id = ?", (tid,)).fetchone()
                uid = existing["uid"] if existing else uuid.uuid4().hex

                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, uid, project_key, title, description, type, priority, status,
                        epic, tags_json, owner, claimed_at, lease_until, worktree_path,
                        branch, mr_url, mr_merged_at, blocked_reason, summary, source,
                        rework_count, created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        project_key = excluded.project_key,
                        title = excluded.title,
                        description = excluded.description,
                        type = excluded.type,
                        priority = excluded.priority,
                        status = excluded.status,
                        owner = excluded.owner,
                        claimed_at = excluded.claimed_at,
                        lease_until = excluded.lease_until,
                        worktree_path = excluded.worktree_path,
                        branch = excluded.branch,
                        mr_url = excluded.mr_url,
                        mr_merged_at = excluded.mr_merged_at,
                        blocked_reason = excluded.blocked_reason,
                        summary = excluded.summary,
                        rework_count = excluded.rework_count,
                        updated_at = excluded.updated_at,
                        completed_at = excluded.completed_at
                    """,
                    (
                        tid,
                        uid,
                        proj_key,
                        title,
                        description,
                        ttype,
                        prio,
                        status,
                        None,
                        "[]",
                        meta.get("owner"),
                        meta.get("claimed_at"),
                        meta.get("lease_until"),
                        meta.get("worktree"),
                        meta.get("branch"),
                        mr_url,
                        mr_merged_at,
                        meta.get("blocked_reason"),
                        summary,
                        str(meta.get("source") or "migration"),
                        rework_count,
                        created_at,
                        updated_at,
                        completed_at,
                    ),
                )
                migrated_tasks += 1

                deps = meta.get("depends_on") or []
                if isinstance(deps, list):
                    for d in deps:
                        ds = str(d).strip().upper()
                        if ds and ds != tid:
                            pending_deps.append((tid, ds))

                for ev in parsed_events:
                    exists = conn.execute(
                        """
                        SELECT 1 FROM task_events
                        WHERE task_id = ? AND event_type = ? AND actor = ? AND created_at = ? AND message = ?
                        """,
                        (tid, ev["event_type"], ev["actor"], ev["created_at"], ev["message"]),
                    ).fetchone()
                    if not exists:
                        conn.execute(
                            """
                            INSERT INTO task_events (
                                task_id, event_type, actor, from_status, to_status,
                                message, payload_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, '{}', ?)
                            """,
                            (
                                tid,
                                ev["event_type"],
                                ev["actor"],
                                None,
                                None,
                                ev["message"],
                                ev["created_at"],
                            ),
                        )
                        migrated_events += 1

            migrated_deps = 0
            for tid, dep_id in pending_deps:
                has_dep = conn.execute("SELECT 1 FROM tasks WHERE id = ?", (dep_id,)).fetchone()
                if has_dep:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)",
                        (tid, dep_id),
                    )
                    migrated_deps += cur.rowcount

    return {
        "projects": migrated_projects,
        "tasks": migrated_tasks,
        "dependencies": migrated_deps,
        "events": migrated_events,
        "unmapped_projects": unmapped_projects,
    }
