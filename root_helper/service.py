from __future__ import annotations

import calendar
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .capabilities import CapabilityRegistry
from .config import HubPaths
from .db import init_db, now_iso, now_local, open_connection, write_tx
from .errors import HubError
from .jobs import JobRegistry, list_manifests, save_manifest
from .git_ops import (
    GitOpsError,
    check_mr_status,
    cleanup_task_worktree,
    detect_remote_url,
    inspect_worktree_git_status,
    is_internal_branch,
    setup_task_worktree,
    validate_public_branch_name,
    worktree_recently_active,
)
from .peers import DEFAULT_PEER_TIMEOUT_SECONDS, build_consultation_prompt, inspect_peers, invoke_peer_cli

TASK_STATUSES = ("ready", "active", "blocked", "review", "monitoring", "done", "cancelled", "archived")
TASK_TYPES = ("code", "doc", "research", "ops", "personal")
TASK_PRIORITIES = ("P0", "P1", "P2")
PERIOD_TYPES = ("daily", "weekly", "monthly", "quarterly", "yearly", "all")
AGENT_ROLES = ("research", "plan", "implement", "review", "verify", "general")
NOTE_VERDICTS = (
    "info",
    "question",
    "answer",
    "approved",
    "changes_requested",
    "handoff",
    "discussion",
)
_SYSTEM_ACTORS = frozenset({"system", "tick-reaper", "tick-mr-sync"})

PIN_SENTINEL_FILE = ".pin"
IGNORED_ARTIFACT_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "target",
        "dist",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".next",
        ".turbo",
    }
)

_PROJECT_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_JOB_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def parse_iso(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=now_local().tzinfo)
        return parsed
    except ValueError:
        return None


def _normalize_tags(tags: Optional[Iterable[str]]) -> List[str]:
    if not tags:
        return []
    out: List[str] = []
    seen = set()
    for raw in tags:
        t = str(raw).strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def _normalize_str_list(items: Optional[Iterable[str]]) -> List[str]:
    if not items:
        return []
    return [str(x).strip() for x in items if str(x).strip()]


def _normalize_job_key(job_key: Optional[str]) -> Optional[str]:
    if job_key is None:
        return None
    clean = str(job_key).strip()
    if not clean:
        return None
    if not _JOB_KEY_RE.fullmatch(clean):
        raise HubError(
            f"Invalid job key '{clean}'. Use lowercase letters, digits, dot, dash, or underscore."
        )
    return clean


def _should_skip_artifact_dir(parent: Path, dirname: str) -> bool:
    if dirname.startswith(".") or dirname in IGNORED_ARTIFACT_DIRS:
        return True
    try:
        return (parent / dirname / ".git").exists()
    except OSError:
        return False


def _row_to_project(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    d.pop("max_concurrent", None)  # Older databases retain this unused column.
    d["aliases"] = json.loads(d.pop("aliases_json", "[]") or "[]")
    d["verify_commands"] = json.loads(d.pop("verify_commands_json", "[]") or "[]")
    d["archived"] = bool(d.get("archived", 0))
    return d


def _row_to_task(
    row: sqlite3.Row,
    *,
    depends_on: Optional[List[str]] = None,
    deps_satisfied: Optional[bool] = None,
) -> Dict[str, Any]:
    d = dict(row)
    d["pinned"] = bool(d.get("pinned", 0))
    d["job_key"] = d.get("job_key") or None
    d["tags"] = json.loads(d.pop("tags_json", "[]") or "[]")
    d["depends_on"] = depends_on if depends_on is not None else []
    if deps_satisfied is not None:
        d["deps_satisfied"] = deps_satisfied
    return d


def _row_to_event(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    raw_payload = d.pop("payload_json", "{}") or "{}"
    try:
        d["payload"] = json.loads(raw_payload)
    except json.JSONDecodeError:
        d["payload"] = {}
    return d


def compute_period_window(
    period: str, ref: Optional[str] = None
) -> Tuple[str, Optional[dt.date], Optional[dt.date]]:
    """Return (period_key, start_date_inclusive, end_date_exclusive)."""
    p = (period or "weekly").strip().lower()
    if p not in PERIOD_TYPES:
        raise HubError(f"Unsupported period '{period}'. Choose from {', '.join(PERIOD_TYPES)}.")

    today = now_local().date()
    if p == "all":
        return "all", None, None

    r = (ref or "").strip()

    if p == "daily":
        d = dt.date.fromisoformat(r[:10]) if r else today
        return d.isoformat(), d, d + dt.timedelta(days=1)

    if p == "weekly":
        m = re.fullmatch(r"(\d{4})-W(\d{2})", r, re.IGNORECASE)
        if m:
            start = dt.date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
        else:
            d = dt.date.fromisoformat(r[:10]) if r else today
            start = d - dt.timedelta(days=d.weekday())
        iso_year, iso_week, _ = start.isocalendar()
        return f"{iso_year}-W{iso_week:02d}", start, start + dt.timedelta(days=7)

    if p == "monthly":
        m = re.fullmatch(r"(\d{4})-(\d{2})", r)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
        else:
            d = dt.date.fromisoformat(r[:10]) if r else today
            y, mo = d.year, d.month
        start = dt.date(y, mo, 1)
        last_day = calendar.monthrange(y, mo)[1]
        return f"{y:04d}-{mo:02d}", start, dt.date(y, mo, last_day) + dt.timedelta(days=1)

    if p == "quarterly":
        m = re.fullmatch(r"(\d{4})-Q([1-4])", r, re.IGNORECASE)
        if m:
            y, q = int(m.group(1)), int(m.group(2))
        else:
            d = dt.date.fromisoformat(r[:10]) if r else today
            y, q = d.year, ((d.month - 1) // 3) + 1
        start_month = (q - 1) * 3 + 1
        end_month = start_month + 2
        start = dt.date(y, start_month, 1)
        last_day = calendar.monthrange(y, end_month)[1]
        return f"{y:04d}-Q{q}", start, dt.date(y, end_month, last_day) + dt.timedelta(days=1)

    # yearly
    m = re.fullmatch(r"(\d{4})", r)
    if m:
        y = int(m.group(1))
    else:
        d = dt.date.fromisoformat(r[:10]) if r else today
        y = d.year
    return f"{y:04d}", dt.date(y, 1, 1), dt.date(y + 1, 1, 1)


class HubService:
    def __init__(self, paths: HubPaths):
        self.paths = paths
        self._initialized = False
        self.jobs = JobRegistry(paths.local_dir, self._conn)
        self.capabilities = CapabilityRegistry(self)

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if not self._initialized or not self.paths.db_path.exists():
            conn = init_db(self.paths)
            self._initialized = True
        else:
            conn = open_connection(self.paths.db_path)
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Meta & Init
    # ------------------------------------------------------------------

    def init_hub(self) -> Dict[str, Any]:
        with self._conn() as conn:
            meta = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM hub_meta").fetchall()
            }
        return {
            "root": str(self.paths.root).replace("\\", "/"),
            "db_path": str(self.paths.db_path).replace("\\", "/"),
            "worktrees_dir": str(self.paths.worktrees_dir).replace("\\", "/"),
            "tasks_artifacts_dir": str(self.paths.tasks_artifacts_dir).replace("\\", "/"),
            "peers_config_path": str(self.paths.peers_config_path).replace("\\", "/"),
            "meta": meta,
        }

    def _get_meta_int(self, conn: sqlite3.Connection, key: str, default: int) -> int:
        row = conn.execute("SELECT value FROM hub_meta WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return default

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    def list_projects(self, *, include_archived: bool = False) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            sql = "SELECT * FROM projects"
            if not include_archived:
                sql += " WHERE archived = 0"
            sql += " ORDER BY key ASC"
            rows = conn.execute(sql).fetchall()

            counts_rows = conn.execute(
                """
                SELECT project_key, status, COUNT(*) AS cnt
                FROM tasks
                WHERE project_key IS NOT NULL
                GROUP BY project_key, status
                """
            ).fetchall()
            counts_map: Dict[str, Dict[str, int]] = {}
            for r in counts_rows:
                pk = r["project_key"]
                counts_map.setdefault(pk, {s: 0 for s in TASK_STATUSES})
                counts_map[pk][r["status"]] = int(r["cnt"])

            out: List[Dict[str, Any]] = []
            for r in rows:
                p = _row_to_project(r)
                c = counts_map.get(p["key"], {s: 0 for s in TASK_STATUSES})
                p["counts"] = c
                p["total_tasks"] = sum(c.values())
                out.append(p)
            return out

    def get_project(self, key_or_alias: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            return self._resolve_project(conn, key_or_alias)

    def _resolve_project(
        self, conn: sqlite3.Connection, query: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        if not query or not query.strip():
            return None
        q = query.strip().lower()
        rows = conn.execute("SELECT * FROM projects").fetchall()
        for r in rows:
            if r["key"].lower() == q:
                return _row_to_project(r)
            aliases = json.loads(r["aliases_json"] or "[]")
            if any(str(a).strip().lower() == q for a in aliases):
                return _row_to_project(r)
        return None

    def upsert_project(
        self,
        *,
        key: str,
        local_path: str,
        display_name: Optional[str] = None,
        aliases: Optional[Sequence[str]] = None,
        vcs: str = "git",
        forge: str = "gitlab",
        remote_url: Optional[str] = None,
        target_branch: str = "main",
        worktree_root: Optional[str] = None,
        verify_commands: Optional[Sequence[str]] = None,
        notes: str = "",
        archived: bool = False,
        validate_path_exists: bool = True,
    ) -> Dict[str, Any]:
        k = key.strip()
        if not _PROJECT_KEY_RE.match(k):
            raise HubError("Project key must match ^[A-Za-z0-9_.-]+$.")
        if vcs not in ("git", "none"):
            raise HubError("vcs must be 'git' or 'none'.")
        if forge not in ("gitlab", "github", "none"):
            raise HubError("forge must be 'gitlab', 'github', or 'none'.")

        resolved_path = Path(local_path).expanduser().resolve()
        if validate_path_exists and not resolved_path.exists():
            raise HubError(f"Project path does not exist: {resolved_path}")

        norm_path = str(resolved_path).replace("\\", "/")
        wt_root = (
            str(Path(worktree_root).expanduser().resolve()).replace("\\", "/")
            if worktree_root
            else str((self.paths.worktrees_dir / k).resolve()).replace("\\", "/")
        )
        detected_remote = remote_url
        if not detected_remote and vcs == "git" and resolved_path.exists():
            detected_remote = detect_remote_url(resolved_path)

        ts = now_iso()
        alias_list = _normalize_str_list(aliases)
        verify_list = _normalize_str_list(verify_commands)
        dname = (display_name or k).strip()

        with self._conn() as conn:
            with write_tx(conn):
                existing = conn.execute(
                    "SELECT created_at FROM projects WHERE key = ?", (k,)
                ).fetchone()
                created_at = existing["created_at"] if existing else ts
                conn.execute(
                    """
                    INSERT INTO projects (
                        key, display_name, local_path, aliases_json, vcs, forge, remote_url,
                        target_branch, worktree_root, verify_commands_json,
                        notes, archived, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        display_name = excluded.display_name,
                        local_path = excluded.local_path,
                        aliases_json = excluded.aliases_json,
                        vcs = excluded.vcs,
                        forge = excluded.forge,
                        remote_url = excluded.remote_url,
                        target_branch = excluded.target_branch,
                        worktree_root = excluded.worktree_root,
                        verify_commands_json = excluded.verify_commands_json,
                        notes = excluded.notes,
                        archived = excluded.archived,
                        updated_at = excluded.updated_at
                    """,
                    (
                        k,
                        dname,
                        norm_path,
                        json.dumps(alias_list, ensure_ascii=False),
                        vcs,
                        forge,
                        detected_remote,
                        (target_branch or "main").strip(),
                        wt_root,
                        json.dumps(verify_list, ensure_ascii=False),
                        notes or "",
                        1 if archived else 0,
                        created_at,
                        ts,
                    ),
                )
            row = conn.execute("SELECT * FROM projects WHERE key = ?", (k,)).fetchone()
            return _row_to_project(row)

    def remove_project(self, key: str, *, hard: bool = False) -> Dict[str, Any]:
        k = key.strip()
        with self._conn() as conn:
            with write_tx(conn):
                row = conn.execute("SELECT * FROM projects WHERE key = ?", (k,)).fetchone()
                if not row:
                    raise HubError(f"Project '{k}' not found.", http_status=404)
                task_cnt = conn.execute(
                    "SELECT COUNT(*) AS c FROM tasks WHERE project_key = ?", (k,)
                ).fetchone()["c"]
                if hard and task_cnt == 0:
                    conn.execute("DELETE FROM capability_rules WHERE scope=?", (f"project:{k}",))
                    conn.execute("DELETE FROM projects WHERE key = ?", (k,))
                    return {"removed": k, "mode": "deleted"}
                conn.execute(
                    "UPDATE projects SET archived = 1, updated_at = ? WHERE key = ?",
                    (now_iso(), k),
                )
                return {"removed": k, "mode": "archived", "referenced_tasks": int(task_cnt)}

    # ------------------------------------------------------------------
    # Tasks & Events Helpers
    # ------------------------------------------------------------------

    def _next_task_id(self, conn: sqlite3.Connection, date_str: Optional[str] = None) -> str:
        day = date_str or now_local().strftime("%Y%m%d")
        prefix = f"TASK-{day}-"
        rows = conn.execute(
            "SELECT id FROM tasks WHERE id LIKE ?", (f"{prefix}%",)
        ).fetchall()
        max_seq = 0
        for r in rows:
            tail = r["id"][len(prefix) :]
            if tail.isdigit():
                max_seq = max(max_seq, int(tail))
        return f"{prefix}{max_seq + 1:03d}"

    def _add_event(
        self,
        conn: sqlite3.Connection,
        *,
        task_id: str,
        event_type: str,
        actor: str,
        from_status: Optional[str] = None,
        to_status: Optional[str] = None,
        message: str = "",
        payload: Optional[Dict[str, Any]] = None,
        created_at: Optional[str] = None,
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO task_events (
                task_id, event_type, actor, from_status, to_status, message, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                event_type,
                actor or "system",
                from_status,
                to_status,
                message or "",
                json.dumps(payload or {}, ensure_ascii=False),
                created_at or now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def _load_deps_map(
        self, conn: sqlite3.Connection, task_ids: Sequence[str]
    ) -> Tuple[Dict[str, List[str]], Dict[str, bool]]:
        if not task_ids:
            return {}, {}
        placeholders = ",".join("?" for _ in task_ids)
        rows = conn.execute(
            f"""
            SELECT d.task_id, d.depends_on_id, dep.status AS dep_status
            FROM task_dependencies d
            JOIN tasks dep ON dep.id = d.depends_on_id
            WHERE d.task_id IN ({placeholders})
            ORDER BY d.depends_on_id ASC
            """,
            list(task_ids),
        ).fetchall()
        deps_map: Dict[str, List[str]] = {tid: [] for tid in task_ids}
        sat_map: Dict[str, bool] = {tid: True for tid in task_ids}
        for r in rows:
            tid = r["task_id"]
            deps_map[tid].append(r["depends_on_id"])
            if r["dep_status"] not in ("done", "monitoring"):
                sat_map[tid] = False
        return deps_map, sat_map

    def _hydrate_task(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
        tid = row["id"]
        deps_map, sat_map = self._load_deps_map(conn, [tid])
        return _row_to_task(row, depends_on=deps_map[tid], deps_satisfied=sat_map[tid])

    def _get_task_row(self, conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        tid = task_id.strip().upper()
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if not row:
            raise HubError(f"Task '{task_id}' not found.", http_status=404)
        return row

    def _normalize_role(self, role: Optional[str], fallback: str = "implement") -> str:
        r = (role or fallback).strip().lower()
        if r not in AGENT_ROLES:
            raise HubError(f"Invalid role '{role}'. Choose from {', '.join(AGENT_ROLES)}.")
        return r

    def _task_artifact_dir(self, task_id: str, *, create: bool = False) -> Path:
        art_dir = self.paths.task_artifact_dir(task_id)
        if create:
            art_dir.mkdir(parents=True, exist_ok=True)
        return art_dir

    def _sync_pin_sentinel(
        self,
        task_id: str,
        *,
        pinned: bool,
        title: str = "",
        job_key: Optional[str] = None,
    ) -> None:
        art_dir = self._task_artifact_dir(task_id, create=pinned)
        sentinel = art_dir / PIN_SENTINEL_FILE
        if pinned:
            payload = {
                "task_id": task_id.strip().upper(),
                "pinned": True,
                "title": title,
                "job_key": job_key,
                "updated_at": now_iso(),
            }
            sentinel.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        elif sentinel.is_file():
            try:
                sentinel.unlink()
            except OSError:
                pass

    def _load_linked_job_summary(
        self, conn: sqlite3.Connection, job_key: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        if not job_key:
            return None
        row = conn.execute("SELECT manifest FROM jobs WHERE key = ?", (job_key,)).fetchone()
        if not row:
            return None
        try:
            spec = json.loads(row[0])
        except json.JSONDecodeError:
            return None
        return {
            "key": spec.get("key"),
            "title": spec.get("title"),
            "scheduler": spec.get("scheduler"),
            "project_key": spec.get("project_key"),
            "description": spec.get("description"),
            "health_check": spec.get("health_check"),
            "logs": spec.get("logs"),
        }

    def _count_task_artifacts(self, task_id: str) -> int:
        art_dir = self.paths.task_artifact_dir(task_id)
        if not art_dir.exists():
            return 0
        cnt = 0
        try:
            for root_d, dirs, files in os.walk(art_dir):
                root_path = Path(root_d)
                dirs[:] = [d for d in dirs if not _should_skip_artifact_dir(root_path, d)]
                cnt += sum(1 for f in files if not f.startswith("."))
        except OSError:
            return 0
        return cnt

    def list_task_artifacts(self, task_id: str) -> List[Dict[str, Any]]:
        art_dir = self._task_artifact_dir(task_id, create=False)
        if not art_dir.exists():
            return []
        items: List[Dict[str, Any]] = []
        for root_d, dirs, files in os.walk(art_dir):
            root_path = Path(root_d)
            dirs[:] = [d for d in dirs if not _should_skip_artifact_dir(root_path, d)]
            for fn in files:
                if fn.startswith("."):
                    continue
                fpath = Path(root_d) / fn
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                rel = fpath.relative_to(art_dir).as_posix()
                mtime_iso = dt.datetime.fromtimestamp(
                    st.st_mtime, tz=now_local().tzinfo
                ).isoformat(timespec="seconds")
                items.append(
                    {
                        "name": rel,
                        "path": str(fpath.resolve()).replace("\\", "/"),
                        "size_bytes": int(st.st_size),
                        "updated_at": mtime_iso,
                    }
                )
        items.sort(key=lambda x: (x["updated_at"], x["name"]), reverse=True)
        return items

    def _resolve_safe_artifact_path(
        self, task_id: str, name: str, *, create_dir: bool = False
    ) -> Tuple[Path, Path, str]:
        clean = (name or "").strip().replace("\\", "/").lstrip("/")
        if not clean or clean.startswith(".") or "/." in clean or ".." in clean.split("/"):
            raise HubError(f"Invalid artifact filename '{name}'.", http_status=400)
        art_dir = self._task_artifact_dir(task_id, create=create_dir).resolve()
        target = (art_dir / clean).resolve()
        try:
            rel = target.relative_to(art_dir).as_posix()
        except ValueError as exc:
            raise HubError(f"Artifact path escapes task blackboard: '{name}'.", http_status=400) from exc
        return art_dir, target, rel

    def read_task_artifact(
        self, task_id: str, name: str, *, max_bytes: int = 256_000
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            tid = row["id"]
        _, target, rel = self._resolve_safe_artifact_path(tid, name, create_dir=False)
        if not target.exists() or not target.is_file():
            raise HubError(f"Artifact '{rel}' not found for task {tid}.", http_status=404)
        raw = target.read_bytes()
        truncated = len(raw) > max_bytes
        content = raw[:max_bytes].decode("utf-8", errors="replace")
        st = target.stat()
        return {
            "task_id": tid,
            "name": rel,
            "path": str(target).replace("\\", "/"),
            "size_bytes": len(raw),
            "truncated": truncated,
            "updated_at": dt.datetime.fromtimestamp(
                st.st_mtime, tz=now_local().tzinfo
            ).isoformat(timespec="seconds"),
            "content": content,
        }

    def write_task_artifact(
        self,
        task_id: str,
        *,
        name: str,
        content: str,
        actor: str = "agent",
        role: Optional[str] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        clean_actor = (actor or "agent").strip()
        resolved_role = self._normalize_role(role, "general") if role else None
        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            tid = row["id"]
        _, target, rel = self._resolve_safe_artifact_path(tid, name, create_dir=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content or "", encoding="utf-8")
        size_bytes = target.stat().st_size

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, tid)
                ts = now_iso()
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, tid))
                msg = f"写入黑板产物 `{rel}` ({size_bytes} bytes)" + (
                    f" — {note.strip()}" if note and note.strip() else ""
                )
                payload: Dict[str, Any] = {"artifacts": [rel], "size_bytes": size_bytes}
                if resolved_role:
                    payload["role"] = resolved_role
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="artifact",
                    actor=clean_actor,
                    from_status=row["status"],
                    to_status=row["status"],
                    message=msg,
                    payload=payload,
                    created_at=ts,
                )
        return {
            "task_id": tid,
            "name": rel,
            "path": str(target).replace("\\", "/"),
            "size_bytes": size_bytes,
        }

    def _extract_participants(
        self,
        events: Sequence[Dict[str, Any]],
        current_owner: Optional[str],
        current_role: Optional[str],
    ) -> List[Dict[str, Any]]:
        by_actor: Dict[str, Dict[str, Any]] = {}
        for ev in events:
            actor = str(ev.get("actor") or "").strip()
            if not actor or actor in _SYSTEM_ACTORS:
                continue
            ev_type = ev.get("event_type")
            if ev_type not in (
                "claimed",
                "handoff",
                "joined",
                "consult",
                "note",
                "artifact",
                "submitted_review",
            ):
                continue
            payload = ev.get("payload") or {}
            role = payload.get("role")
            entry = by_actor.setdefault(
                actor,
                {
                    "actor": actor,
                    "roles": [],
                    "last_seen_at": ev.get("created_at"),
                    "is_owner": False,
                },
            )
            if role and role not in entry["roles"]:
                entry["roles"].append(role)
            entry["last_seen_at"] = ev.get("created_at")

            to_actor = str(payload.get("to_actor") or "").strip()
            if ev_type == "handoff" and to_actor and to_actor not in _SYSTEM_ACTORS:
                t_entry = by_actor.setdefault(
                    to_actor,
                    {
                        "actor": to_actor,
                        "roles": [],
                        "last_seen_at": ev.get("created_at"),
                        "is_owner": False,
                    },
                )
                if role and role not in t_entry["roles"]:
                    t_entry["roles"].append(role)
                t_entry["last_seen_at"] = ev.get("created_at")

        if current_owner and current_owner not in _SYSTEM_ACTORS:
            owner_entry = by_actor.setdefault(
                current_owner,
                {
                    "actor": current_owner,
                    "roles": [],
                    "last_seen_at": None,
                    "is_owner": True,
                },
            )
            owner_entry["is_owner"] = True
            if current_role and current_role not in owner_entry["roles"]:
                owner_entry["roles"].append(current_role)

        for actor_key, item in by_actor.items():
            item["is_owner"] = bool(current_owner and actor_key == current_owner)

        return sorted(
            by_actor.values(),
            key=lambda x: (0 if x["is_owner"] else 1, str(x.get("last_seen_at") or "")),
        )

    def _load_collab_summaries(
        self, conn: sqlite3.Connection, task_rows: Sequence[sqlite3.Row]
    ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Optional[Dict[str, Any]]]]:
        if not task_rows:
            return {}, {}
        tids = [r["id"] for r in task_rows]
        owners = {r["id"]: (r["owner"], r["owner_role"]) for r in task_rows}
        placeholders = ",".join("?" for _ in tids)
        ev_rows = conn.execute(
            f"""
            SELECT * FROM task_events
            WHERE task_id IN ({placeholders})
            ORDER BY created_at ASC, id ASC
            """,
            tids,
        ).fetchall()
        grouped: Dict[str, List[Dict[str, Any]]] = {tid: [] for tid in tids}
        for er in ev_rows:
            ev = _row_to_event(er)
            grouped[ev["task_id"]].append(ev)

        participants_map: Dict[str, List[Dict[str, Any]]] = {}
        latest_map: Dict[str, Optional[Dict[str, Any]]] = {}
        for tid in tids:
            evs = grouped[tid]
            ow, ow_role = owners[tid]
            participants_map[tid] = self._extract_participants(evs, ow, ow_role)
            latest_map[tid] = evs[-1] if evs else None
        return participants_map, latest_map

    # ------------------------------------------------------------------
    # Task CRUD & Queries
    # ------------------------------------------------------------------

    def create_task(
        self,
        *,
        title: str,
        project: Optional[str] = None,
        description: str = "",
        task_type: str = "code",
        priority: str = "P1",
        epic: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        depends_on: Optional[Sequence[str]] = None,
        branch: Optional[str] = None,
        pinned: bool = False,
        job_key: Optional[str] = None,
        source: str = "cli",
        actor: str = "human",
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise HubError("Task title cannot be empty.")

        ttype = (task_type or "code").strip().lower()
        if ttype not in TASK_TYPES:
            raise HubError(f"Invalid task type '{task_type}'. Choose from {', '.join(TASK_TYPES)}.")

        prio = (priority or "P1").strip().upper()
        if prio not in TASK_PRIORITIES:
            raise HubError(f"Invalid priority '{priority}'. Choose from {', '.join(TASK_PRIORITIES)}.")

        if branch:
            try:
                branch = validate_public_branch_name(branch)
            except GitOpsError as exc:
                raise HubError(str(exc)) from exc

        clean_job_key = _normalize_job_key(job_key)
        tag_list = _normalize_tags(tags)
        dep_ids = [d.strip().upper() for d in (depends_on or []) if d.strip()]
        clean_epic = epic.strip() if epic and epic.strip() else None

        with self._conn() as conn:
            with write_tx(conn):
                proj_key: Optional[str] = None
                blocked_reason: Optional[str] = None
                resolved_status = status.strip().lower() if status else "ready"
                if resolved_status not in TASK_STATUSES:
                    raise HubError(f"Invalid status '{resolved_status}'.")

                if project and project.strip():
                    proj = self._resolve_project(conn, project)
                    if proj:
                        proj_key = proj["key"]
                    else:
                        resolved_status = "blocked"
                        blocked_reason = (
                            f"项目 '{project.strip()}' 未在白名单注册，请先注册路径后解阻。"
                        )
                elif ttype in ("code", "doc"):
                    resolved_status = "blocked"
                    blocked_reason = "未指定归属项目，请绑定白名单项目后解阻。"

                for dep_id in dep_ids:
                    exists = conn.execute(
                        "SELECT 1 FROM tasks WHERE id = ?", (dep_id,)
                    ).fetchone()
                    if not exists:
                        raise HubError(f"Dependency task '{dep_id}' does not exist.")

                tid = self._next_task_id(conn)
                uid = uuid.uuid4().hex
                ts = now_iso()
                effective_pinned = bool(pinned) or resolved_status == "monitoring"
                completed_at = ts if resolved_status in ("done", "monitoring") else None

                conn.execute(
                    """
                    INSERT INTO tasks (
                        id, uid, project_key, title, description, type, priority, status,
                        pinned, job_key, epic, tags_json, branch, blocked_reason, source,
                        created_at, updated_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tid,
                        uid,
                        proj_key,
                        clean_title,
                        (description or "").strip(),
                        ttype,
                        prio,
                        resolved_status,
                        1 if effective_pinned else 0,
                        clean_job_key,
                        clean_epic,
                        json.dumps(tag_list, ensure_ascii=False),
                        branch,
                        blocked_reason,
                        source or "cli",
                        ts,
                        ts,
                        completed_at,
                    ),
                )
                for dep_id in dep_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)",
                        (tid, dep_id),
                    )

                init_msg = (
                    f"创建任务（项目 `{proj_key}`）进入 `{resolved_status}`。"
                    if proj_key
                    else (
                        f"创建任务进入 `blocked`：{blocked_reason}"
                        if blocked_reason
                        else f"创建个人/通用任务进入 `{resolved_status}`。"
                    )
                )
                if effective_pinned:
                    init_msg += "（已开启长期防回收保护）"
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="created",
                    actor=actor,
                    from_status=None,
                    to_status=resolved_status,
                    message=init_msg,
                    payload={
                        "source": source,
                        "project_key": proj_key,
                        "epic": clean_epic,
                        "pinned": effective_pinned,
                        "job_key": clean_job_key,
                    },
                    created_at=ts,
                )
        if effective_pinned:
            self._sync_pin_sentinel(tid, pinned=True, title=clean_title, job_key=clean_job_key)
        return self.get_task(tid)

    def list_tasks(
        self,
        *,
        status: Optional[str] = None,
        project: Optional[str] = None,
        task_type: Optional[str] = None,
        priority: Optional[str] = None,
        epic: Optional[str] = None,
        tag: Optional[str] = None,
        job_key: Optional[str] = None,
        pinned_only: bool = False,
        query: Optional[str] = None,
        ready_only: bool = False,
        include_cancelled: bool = False,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            where: List[str] = []
            params: List[Any] = []

            if status and status.lower() != "all":
                statuses = [s.strip().lower() for s in status.split(",") if s.strip()]
                placeholders = ",".join("?" for _ in statuses)
                where.append(f"t.status IN ({placeholders})")
                params.extend(statuses)
            else:
                where.append("t.status <> 'archived'")
                if not include_cancelled:
                    where.append("t.status <> 'cancelled'")

            if project:
                proj = self._resolve_project(conn, project)
                pk = proj["key"] if proj else project.strip()
                where.append("t.project_key = ?")
                params.append(pk)

            if task_type:
                where.append("t.type = ?")
                params.append(task_type.strip().lower())

            if priority:
                where.append("t.priority = ?")
                params.append(priority.strip().upper())

            if epic:
                where.append("LOWER(COALESCE(t.epic, '')) = LOWER(?)")
                params.append(epic.strip())

            if job_key and job_key.strip():
                where.append("t.job_key = ?")
                params.append(job_key.strip())

            if pinned_only:
                where.append("t.pinned = 1")

            if query and query.strip():
                like = f"%{query.strip()}%"
                where.append(
                    "(t.id LIKE ? OR t.title LIKE ? OR t.description LIKE ? OR COALESCE(t.epic, '') LIKE ? OR COALESCE(t.branch, '') LIKE ? OR COALESCE(t.job_key, '') LIKE ?)"
                )
                params.extend([like, like, like, like, like, like])

            sql = """
                SELECT t.*, p.forge AS project_forge, p.local_path AS project_path, p.target_branch AS project_target_branch
                FROM tasks t
                LEFT JOIN projects p ON p.key = t.project_key
            """
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += """
                ORDER BY
                    CASE t.status
                        WHEN 'active' THEN 0
                        WHEN 'review' THEN 1
                        WHEN 'blocked' THEN 2
                        WHEN 'ready' THEN 3
                        WHEN 'monitoring' THEN 4
                        WHEN 'done' THEN 5
                        ELSE 6
                    END,
                    CASE t.priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END,
                    CASE WHEN t.status IN ('done', 'monitoring') THEN COALESCE(t.updated_at, t.completed_at, '') ELSE '' END DESC,
                    t.id ASC
            """
            rows = conn.execute(sql, params).fetchall()
            tids = [r["id"] for r in rows]
            deps_map, sat_map = self._load_deps_map(conn, tids)
            participants_map, latest_map = self._load_collab_summaries(conn, rows)

            items: List[Dict[str, Any]] = []
            tag_lower = tag.strip().lower() if tag and tag.strip() else None
            for r in rows:
                tid = r["id"]
                t = _row_to_task(r, depends_on=deps_map[tid], deps_satisfied=sat_map[tid])
                if tag_lower and not any(x.lower() == tag_lower for x in t["tags"]):
                    continue
                if ready_only and (t["status"] != "ready" or not t["deps_satisfied"]):
                    continue
                t["artifact_dir"] = str(self._task_artifact_dir(tid, create=False)).replace("\\", "/")
                t["artifact_count"] = self._count_task_artifacts(tid)
                t["participants"] = participants_map.get(tid, [])
                t["latest_event"] = latest_map.get(tid)
                items.append(t)

            if limit is not None and limit > 0:
                items = items[:limit]

            counts_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status"
            ).fetchall()
            counts = {s: 0 for s in TASK_STATUSES}
            for cr in counts_rows:
                counts[cr["status"]] = int(cr["cnt"])

            return {"count": len(items), "counts": counts, "tasks": items}

    def get_task(self, task_id: str) -> Dict[str, Any]:
        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            task = self._hydrate_task(conn, row)
            events = [
                _row_to_event(er)
                for er in conn.execute(
                    "SELECT * FROM task_events WHERE task_id = ? ORDER BY created_at ASC, id ASC",
                    (task["id"],),
                ).fetchall()
            ]
            project_cfg = None
            if task.get("project_key"):
                prow = conn.execute(
                    "SELECT * FROM projects WHERE key = ?", (task["project_key"],)
                ).fetchone()
                if prow:
                    project_cfg = _row_to_project(prow)
            tid = task["id"]
            task["artifact_dir"] = str(self._task_artifact_dir(tid, create=False)).replace("\\", "/")
            artifacts = self.list_task_artifacts(tid)
            task["artifact_count"] = len(artifacts)
            participants = self._extract_participants(
                events, task.get("owner"), task.get("owner_role")
            )
            task["participants"] = participants
            linked_job = self._load_linked_job_summary(conn, task.get("job_key"))
            return {
                "task": task,
                "events": events,
                "project": project_cfg,
                "linked_job": linked_job,
                "artifacts": artifacts,
                "participants": participants,
            }

    def update_task(
        self,
        task_id: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        project: Optional[str] = None,
        task_type: Optional[str] = None,
        priority: Optional[str] = None,
        epic: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        summary: Optional[str] = None,
        depends_on: Optional[Sequence[str]] = None,
        pinned: Optional[bool] = None,
        job_key: Optional[str] = None,
        actor: str = "human",
    ) -> Dict[str, Any]:
        sentinel_sync: Optional[Tuple[str, bool, str, Optional[str]]] = None
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                updates: Dict[str, Any] = {}
                changed_fields: List[str] = []

                if title is not None:
                    ct = title.strip()
                    if not ct:
                        raise HubError("Task title cannot be empty.")
                    if ct != row["title"]:
                        updates["title"] = ct
                        changed_fields.append("title")

                if description is not None and description.strip() != row["description"]:
                    updates["description"] = description.strip()
                    changed_fields.append("description")

                if task_type is not None:
                    tt = task_type.strip().lower()
                    if tt not in TASK_TYPES:
                        raise HubError(f"Invalid task type '{task_type}'.")
                    if tt != row["type"]:
                        updates["type"] = tt
                        changed_fields.append("type")

                if priority is not None:
                    pr = priority.strip().upper()
                    if pr not in TASK_PRIORITIES:
                        raise HubError(f"Invalid priority '{priority}'.")
                    if pr != row["priority"]:
                        updates["priority"] = pr
                        changed_fields.append("priority")

                if epic is not None:
                    ce = epic.strip() or None
                    if ce != row["epic"]:
                        updates["epic"] = ce
                        changed_fields.append("epic")

                if tags is not None:
                    tj = json.dumps(_normalize_tags(tags), ensure_ascii=False)
                    if tj != row["tags_json"]:
                        updates["tags_json"] = tj
                        changed_fields.append("tags")

                if summary is not None and summary.strip() != row["summary"]:
                    updates["summary"] = summary.strip()
                    changed_fields.append("summary")

                if pinned is not None:
                    if not pinned and row["status"] == "monitoring":
                        raise HubError(
                            f"Task {tid} is in 'monitoring' status and must remain pinned. Move it to 'done' before unpinning.",
                            http_status=409,
                        )
                    p_int = 1 if pinned else 0
                    if p_int != int(row["pinned"] or 0):
                        updates["pinned"] = p_int
                        changed_fields.append("pinned")

                if job_key is not None:
                    clean_jk = _normalize_job_key(job_key)
                    if clean_jk != row["job_key"]:
                        updates["job_key"] = clean_jk
                        changed_fields.append("job_key")

                if project is not None:
                    if project.strip() == "":
                        if row["project_key"] is not None:
                            updates["project_key"] = None
                            changed_fields.append("project_key")
                    else:
                        proj = self._resolve_project(conn, project)
                        if not proj:
                            raise HubError(f"Project '{project}' is not registered.")
                        if proj["key"] != row["project_key"]:
                            updates["project_key"] = proj["key"]
                            changed_fields.append("project_key")

                ts = now_iso()
                if updates:
                    updates["updated_at"] = ts
                    set_clause = ", ".join(f"{k} = ?" for k in updates)
                    conn.execute(
                        f"UPDATE tasks SET {set_clause} WHERE id = ?",
                        list(updates.values()) + [tid],
                    )

                if depends_on is not None:
                    dep_ids = [d.strip().upper() for d in depends_on if d.strip()]
                    for dep_id in dep_ids:
                        if dep_id == tid:
                            raise HubError("Task cannot depend on itself.")
                        if not conn.execute("SELECT 1 FROM tasks WHERE id = ?", (dep_id,)).fetchone():
                            raise HubError(f"Dependency task '{dep_id}' does not exist.")
                    conn.execute("DELETE FROM task_dependencies WHERE task_id = ?", (tid,))
                    for dep_id in dep_ids:
                        conn.execute(
                            "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)",
                            (tid, dep_id),
                        )
                    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, tid))
                    changed_fields.append("depends_on")

                if changed_fields:
                    self._add_event(
                        conn,
                        task_id=tid,
                        event_type="updated",
                        actor=actor,
                        from_status=row["status"],
                        to_status=row["status"],
                        message=f"更新字段：{', '.join(changed_fields)}",
                        payload={"fields": changed_fields},
                        created_at=ts,
                    )
                    final_pinned = bool(updates.get("pinned", row["pinned"]))
                    final_title = str(updates.get("title", row["title"]))
                    final_jk = updates.get("job_key", row["job_key"])
                    if "pinned" in changed_fields or (
                        final_pinned and ("title" in changed_fields or "job_key" in changed_fields)
                    ):
                        sentinel_sync = (tid, final_pinned, final_title, final_jk)
            if sentinel_sync is not None:
                self._sync_pin_sentinel(
                    sentinel_sync[0],
                    pinned=sentinel_sync[1],
                    title=sentinel_sync[2],
                    job_key=sentinel_sync[3],
                )
            detail = self.get_task(tid)
            if "project_key" in changed_fields:
                self.capabilities.attach(detail)
            return detail

    # ------------------------------------------------------------------
    # Lifecycle Operations (Atomic SQLite Transactions)
    # ------------------------------------------------------------------

    def claim_task(
        self,
        *,
        task_id: Optional[str] = None,
        pick_next: bool = False,
        agent: str,
        role: Optional[str] = None,
        setup_worktree: bool = False,
        branch: Optional[str] = None,
        lease_minutes: Optional[int] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        if not task_id and not pick_next:
            raise HubError("Specify either task_id or pick_next=True.")
        if branch and pick_next:
            raise HubError("--branch cannot be combined with --next.")
        actor = (agent or "").strip()
        if not actor:
            raise HubError("agent identifier is required.")

        requested_branch: Optional[str] = None
        if branch:
            try:
                requested_branch = validate_public_branch_name(branch)
            except GitOpsError as exc:
                raise HubError(str(exc)) from exc

        claimed_tid: Optional[str] = None
        project_cfg: Optional[Dict[str, Any]] = None
        existing_branch: Optional[str] = None
        existing_wt: Optional[str] = None
        prev_status = "ready"
        resolved_role = "implement"

        with self._conn() as conn:
            with write_tx(conn):
                lease_min = (
                    int(lease_minutes)
                    if lease_minutes is not None
                    else self._get_meta_int(conn, "default_lease_minutes", 45)
                )
                if pick_next:
                    candidates = conn.execute(
                        """
                        SELECT q.id
                        FROM v_task_ready_queue q
                        WHERE q.deps_satisfied = 1
                        ORDER BY
                            CASE q.priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END,
                            q.id ASC
                        LIMIT 1
                        """
                    ).fetchone()
                    if not candidates:
                        return {"claimed": False, "reason": "No eligible ready tasks available."}
                    claimed_tid = candidates["id"]
                else:
                    row = self._get_task_row(conn, str(task_id))
                    claimed_tid = row["id"]
                    if row["status"] not in ("ready", "monitoring"):
                        hint = (
                            f" Use 'handoff {claimed_tid} --to {actor}' to take over write lock or 'join {claimed_tid} --agent {actor}' for read-only review."
                            if row["status"] == "active"
                            else ""
                        )
                        raise HubError(
                            f"Task {claimed_tid} is in state '{row['status']}', expected 'ready' or 'monitoring'.{hint}",
                            code=2,
                            http_status=409,
                        )
                    if not force:
                        deps_map, sat_map = self._load_deps_map(conn, [claimed_tid])
                        if not sat_map[claimed_tid]:
                            total_deps = len(deps_map[claimed_tid])
                            done_cnt = conn.execute(
                                """
                                SELECT COUNT(*) AS c
                                FROM task_dependencies d
                                JOIN tasks dep ON dep.id = d.depends_on_id
                                WHERE d.task_id = ? AND dep.status IN ('done', 'monitoring')
                                """,
                                (claimed_tid,),
                            ).fetchone()["c"]
                            raise HubError(
                                f"Task {claimed_tid} has unfinished dependencies ({done_cnt}/{total_deps} done).",
                                code=2,
                                http_status=409,
                            )

                row = self._get_task_row(conn, claimed_tid)
                default_role = "research" if row["type"] == "research" else "implement"
                resolved_role = self._normalize_role(role, default_role)
                prev_status = row["status"]
                existing_branch = row["branch"]
                existing_wt = row["worktree_path"]
                if row["project_key"]:
                    prow = conn.execute(
                        "SELECT * FROM projects WHERE key = ?", (row["project_key"],)
                    ).fetchone()
                    if prow:
                        project_cfg = _row_to_project(prow)

                now = now_local()
                ts = now.isoformat(timespec="seconds")
                lease_until = (now + dt.timedelta(minutes=lease_min)).isoformat(timespec="seconds")
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'active',
                        owner = ?,
                        owner_role = ?,
                        claimed_at = ?,
                        lease_until = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (actor, resolved_role, ts, lease_until, ts, claimed_tid),
                )
                self._add_event(
                    conn,
                    task_id=claimed_tid,
                    event_type="claimed",
                    actor=actor,
                    from_status=prev_status,
                    to_status="active",
                    message=f"认领任务（角色 `{resolved_role}`，租约至 `{lease_until}`）",
                    payload={
                        "role": resolved_role,
                        "lease_until": lease_until,
                        "setup_worktree": setup_worktree,
                    },
                    created_at=ts,
                )

        self._task_artifact_dir(claimed_tid, create=True)

        # Perform potentially slow git worktree creation outside SQLite write lock
        wt_path = existing_wt
        final_branch = requested_branch or existing_branch
        if setup_worktree and project_cfg:
            try:
                wt_path, final_branch = setup_task_worktree(
                    self.paths.worktrees_dir,
                    project_cfg,
                    claimed_tid,
                    existing_branch=existing_branch,
                    existing_wt=existing_wt,
                    requested_branch=requested_branch,
                )
            except GitOpsError as exc:
                # Roll back claim cleanly if worktree creation failed
                with self._conn() as conn:
                    with write_tx(conn):
                        ts = now_iso()
                        conn.execute(
                            """
                            UPDATE tasks
                            SET status = ?, owner = NULL, owner_role = NULL, claimed_at = NULL, lease_until = NULL, updated_at = ?
                            WHERE id = ?
                            """,
                            (prev_status, ts, claimed_tid),
                        )
                        self._add_event(
                            conn,
                            task_id=claimed_tid,
                            event_type="released",
                            actor=actor,
                            from_status="active",
                            to_status=prev_status,
                            message=f"创建 worktree 失败，自动回滚认领：{exc}",
                            created_at=ts,
                        )
                raise HubError(f"Failed to set up worktree: {exc}") from exc

            with self._conn() as conn:
                with write_tx(conn):
                    ts = now_iso()
                    conn.execute(
                        "UPDATE tasks SET worktree_path = ?, branch = ?, updated_at = ? WHERE id = ?",
                        (wt_path, final_branch, ts, claimed_tid),
                    )
                    self._add_event(
                        conn,
                        task_id=claimed_tid,
                        event_type="note",
                        actor=actor,
                        from_status="active",
                        to_status="active",
                        message=f"挂载隔离 worktree：`{wt_path}`（分支 `{final_branch}`）",
                        payload={"worktree_path": wt_path, "branch": final_branch, "role": resolved_role},
                        created_at=ts,
                    )

        detail = self.get_task(claimed_tid)
        self.capabilities.attach(detail)
        detail["claimed"] = True
        detail["branch_is_temporary"] = is_internal_branch(detail["task"].get("branch"))
        return detail

    def handoff_task(
        self,
        task_id: str,
        *,
        to_agent: str,
        from_agent: Optional[str] = None,
        role: str = "implement",
        message: str = "",
        artifacts: Optional[Sequence[str]] = None,
        setup_worktree: bool = False,
        branch: Optional[str] = None,
        lease_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        target_actor = (to_agent or "").strip()
        if not target_actor:
            raise HubError("--to agent identifier is required for handoff.")
        resolved_role = self._normalize_role(role, "implement")

        requested_branch: Optional[str] = None
        if branch:
            try:
                requested_branch = validate_public_branch_name(branch)
            except GitOpsError as exc:
                raise HubError(str(exc)) from exc

        norm_artifacts = _normalize_str_list(artifacts)
        project_cfg: Optional[Dict[str, Any]] = None
        existing_branch: Optional[str] = None
        existing_wt: Optional[str] = None
        prev_status = "active"
        prev_owner: Optional[str] = None
        prev_role: Optional[str] = None
        prev_lease: Optional[str] = None
        prev_claimed_at: Optional[str] = None

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                prev_status = row["status"]
                if prev_status not in ("active", "ready", "monitoring"):
                    raise HubError(
                        f"Task {tid} is in state '{prev_status}'; only 'active', 'ready', or 'monitoring' tasks can be handed off.",
                        code=2,
                        http_status=409,
                    )
                prev_owner = row["owner"]
                prev_role = row["owner_role"]
                prev_lease = row["lease_until"]
                prev_claimed_at = row["claimed_at"]
                existing_branch = row["branch"]
                existing_wt = row["worktree_path"]

                if row["project_key"]:
                    prow = conn.execute(
                        "SELECT * FROM projects WHERE key = ?", (row["project_key"],)
                    ).fetchone()
                    if prow:
                        project_cfg = _row_to_project(prow)

                lease_min = (
                    int(lease_minutes)
                    if lease_minutes is not None
                    else self._get_meta_int(conn, "default_lease_minutes", 45)
                )
                now = now_local()
                ts = now.isoformat(timespec="seconds")
                lease_until = (now + dt.timedelta(minutes=lease_min)).isoformat(timespec="seconds")
                initiator = (from_agent or prev_owner or target_actor).strip()

                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'active',
                        owner = ?,
                        owner_role = ?,
                        claimed_at = COALESCE(claimed_at, ?),
                        lease_until = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (target_actor, resolved_role, ts, lease_until, ts, tid),
                )

                from_desc = (
                    f"`{prev_owner}` ({prev_role or 'unspecified'})"
                    if prev_owner
                    else f"`{prev_status}`"
                )
                msg_parts = [f"写锁交接：{from_desc} → `{target_actor}` (`{resolved_role}`)"]
                if norm_artifacts:
                    msg_parts.append(f"黑板产物：{', '.join(f'`{a}`' for a in norm_artifacts)}")
                if message and message.strip():
                    msg_parts.append(message.strip())

                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="handoff",
                    actor=initiator,
                    from_status=prev_status,
                    to_status="active",
                    message=" — ".join(msg_parts),
                    payload={
                        "from_owner": prev_owner,
                        "from_role": prev_role,
                        "to_actor": target_actor,
                        "role": resolved_role,
                        "verdict": "handoff",
                        "artifacts": norm_artifacts,
                        "lease_until": lease_until,
                        "setup_worktree": setup_worktree,
                    },
                    created_at=ts,
                )

        self._task_artifact_dir(tid, create=True)

        if (setup_worktree or (requested_branch and existing_wt)) and project_cfg:
            try:
                wt_path, final_branch = setup_task_worktree(
                    self.paths.worktrees_dir,
                    project_cfg,
                    tid,
                    existing_branch=existing_branch,
                    existing_wt=existing_wt,
                    requested_branch=requested_branch,
                )
            except GitOpsError as exc:
                with self._conn() as conn:
                    with write_tx(conn):
                        ts = now_iso()
                        conn.execute(
                            """
                            UPDATE tasks
                            SET status = ?, owner = ?, owner_role = ?, claimed_at = ?, lease_until = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (prev_status, prev_owner, prev_role, prev_claimed_at, prev_lease, ts, tid),
                        )
                raise HubError(f"Failed to set up worktree during handoff: {exc}") from exc

            with self._conn() as conn:
                with write_tx(conn):
                    ts = now_iso()
                    conn.execute(
                        "UPDATE tasks SET worktree_path = ?, branch = ?, updated_at = ? WHERE id = ?",
                        (wt_path, final_branch, ts, tid),
                    )
                    if wt_path != existing_wt or final_branch != existing_branch:
                        self._add_event(
                            conn,
                            task_id=tid,
                            event_type="note",
                            actor=target_actor,
                            from_status="active",
                            to_status="active",
                            message=f"交接挂载隔离 worktree：`{wt_path}`（分支 `{final_branch}`）",
                            payload={
                                "worktree_path": wt_path,
                                "branch": final_branch,
                                "role": resolved_role,
                            },
                            created_at=ts,
                        )

        detail = self.get_task(tid)
        self.capabilities.attach(detail)
        detail["handed_off"] = True
        detail["branch_is_temporary"] = is_internal_branch(detail["task"].get("branch"))
        return detail

    def join_task(
        self,
        task_id: str,
        *,
        agent: str,
        role: str = "review",
        note: str = "",
    ) -> Dict[str, Any]:
        actor = (agent or "").strip()
        if not actor:
            raise HubError("agent identifier is required for join.")
        resolved_role = self._normalize_role(role, "review")

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                if row["status"] == "cancelled":
                    raise HubError(f"Task {tid} is cancelled.", http_status=409)
                ts = now_iso()
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, tid))
                msg = f"以只读协作者身份接入（角色 `{resolved_role}`，写锁仍归 `{row['owner'] or 'unassigned'}`）"
                if note and note.strip():
                    msg += f" — {note.strip()}"
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="joined",
                    actor=actor,
                    from_status=row["status"],
                    to_status=row["status"],
                    message=msg,
                    payload={"role": resolved_role, "readonly": True},
                    created_at=ts,
                )

        self._task_artifact_dir(tid, create=True)
        brief = self.get_task_brief(tid)
        brief["joined"] = True
        return brief

    def get_task_brief(self, task_id: str) -> Dict[str, Any]:
        detail = self.get_task(task_id)
        task = detail["task"]
        events = detail["events"]
        project = detail["project"]
        artifacts = detail["artifacts"]
        participants = detail["participants"]

        key_event_types = {
            "handoff",
            "joined",
            "consult",
            "note",
            "artifact",
            "blocked",
            "rework",
            "submitted_review",
            "monitoring",
        }
        recent_messages = [
            {
                "id": ev["id"],
                "event_type": ev["event_type"],
                "actor": ev["actor"],
                "role": (ev.get("payload") or {}).get("role"),
                "to_actor": (ev.get("payload") or {}).get("to_actor"),
                "verdict": (ev.get("payload") or {}).get("verdict"),
                "artifacts": (ev.get("payload") or {}).get("artifacts") or [],
                "message": ev["message"],
                "created_at": ev["created_at"],
            }
            for ev in events
            if ev["event_type"] in key_event_types
        ][-10:]

        capabilities = self.capabilities.summary(task["id"])
        linked_job = detail.get("linked_job")
        return {
            **({"capabilities": capabilities} if capabilities else {}),
            **({"linked_job": linked_job} if linked_job else {}),
            "task": {
                "id": task["id"],
                "title": task["title"],
                "description": task["description"],
                "project_key": task["project_key"],
                "type": task["type"],
                "priority": task["priority"],
                "status": task["status"],
                "pinned": task["pinned"],
                "job_key": task["job_key"],
                "epic": task["epic"],
                "tags": task["tags"],
                "branch": task["branch"],
                "mr_url": task["mr_url"],
                "worktree_path": task["worktree_path"],
                "artifact_dir": task["artifact_dir"],
                "blocked_reason": task["blocked_reason"],
                "summary": task["summary"],
            },
            "collaboration": {
                "writer": {
                    "owner": task["owner"],
                    "role": task.get("owner_role"),
                    "lease_until": task["lease_until"],
                },
                "participants": participants,
                "artifact_dir": task["artifact_dir"],
                "artifacts": artifacts,
                "recent_messages": recent_messages,
            },
            "worktree_git": inspect_worktree_git_status(task.get("worktree_path")),
            "project": (
                {
                    "key": project["key"],
                    "local_path": project["local_path"],
                    "forge": project["forge"],
                    "target_branch": project["target_branch"],
                    "verify_commands": project["verify_commands"],
                    "notes": project["notes"],
                }
                if project
                else None
            ),
        }

    def list_peers(self) -> Dict[str, Any]:
        return {
            "peers_config_path": str(self.paths.peers_config_path).replace("\\", "/"),
            "peers": inspect_peers(self.paths.peers_config_path),
        }

    def consult_peer(
        self,
        task_id: str,
        *,
        peer: str,
        question: str = "",
        role: str = "review",
        actor: str = "lead-agent",
        artifacts: Optional[Sequence[str]] = None,
        prompt_file: Optional[str] = None,
        thread_id: Optional[int] = None,
        model: Optional[str] = None,
        timeout_seconds: int = DEFAULT_PEER_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        resolved_role = self._normalize_role(role, "review")
        detail = self.get_task(task_id)
        task = detail["task"]
        tid = task["id"]
        project = detail["project"]

        art_dir = self._task_artifact_dir(tid, create=True)
        cwd = self.paths.root
        if task.get("worktree_path") and Path(task["worktree_path"]).exists():
            cwd = Path(task["worktree_path"]).resolve()
        elif project and project.get("local_path") and Path(project["local_path"]).exists():
            cwd = Path(project["local_path"]).resolve()

        inlined_files: List[Tuple[str, str]] = []
        ref_names: List[str] = []
        for art_name in _normalize_str_list(artifacts):
            _, target, rel = self._resolve_safe_artifact_path(tid, art_name, create_dir=False)
            if not target.exists():
                raise HubError(f"Referenced artifact '{rel}' does not exist in {art_dir}.")
            inlined_files.append((rel, target.read_text(encoding="utf-8", errors="replace")[:65_536]))
            ref_names.append(rel)

        if prompt_file:
            pf = Path(prompt_file)
            if not pf.is_absolute():
                candidate_in_art = art_dir / prompt_file
                pf = candidate_in_art if candidate_in_art.exists() else pf.resolve()
            if not pf.exists():
                raise HubError(f"Prompt file not found: {prompt_file}")
            inlined_files.append((pf.name, pf.read_text(encoding="utf-8", errors="replace")[:65_536]))
            if pf.parent.resolve() == art_dir.resolve() and pf.name not in ref_names:
                ref_names.append(pf.name)

        clean_q = (question or "").strip()
        if not clean_q and not inlined_files:
            raise HubError("Provide --question and/or --artifact / --prompt-file for consultation.")
        if not clean_q:
            clean_q = "Please review the attached artifact(s) and current codebase state."

        threads_meta_path = art_dir / ".threads.json"
        threads_meta: Dict[str, Any] = {"next_thread_id": 1, "threads": {}}
        if threads_meta_path.exists():
            try:
                threads_meta = json.loads(threads_meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                threads_meta = {"next_thread_id": 1, "threads": {}}

        session_id: Optional[str] = None
        is_followup = False
        if thread_id is not None:
            t_entry = (threads_meta.get("threads") or {}).get(str(thread_id))
            if not t_entry:
                raise HubError(f"Consultation thread {thread_id} not found for task {tid}.")
            eff_tid = int(thread_id)
            session_id = t_entry.get("peer_session_id")
            round_num = len(t_entry.get("rounds") or []) + 1
            is_followup = True
            if not peer:
                peer = t_entry["peer"]
        else:
            eff_tid = int(threads_meta.get("next_thread_id") or 1)
            threads_meta["next_thread_id"] = eff_tid + 1
            round_num = 1

        prompt_text = build_consultation_prompt(
            task=task,
            role=resolved_role,
            question=clean_q,
            cwd=cwd,
            artifact_dir=art_dir,
            inlined_files=inlined_files,
            is_followup=is_followup,
        )

        capabilities = self.capabilities.summary(tid)
        if capabilities:
            prompt_text += f"\n需要其他本地能力时可检索：{capabilities['find']}\n"

        res = invoke_peer_cli(
            peer_name=peer,
            peers_config_path=self.paths.peers_config_path,
            prompt=prompt_text,
            cwd=cwd,
            artifact_dir=art_dir,
            task_id=tid,
            thread_id=eff_tid,
            session_id=session_id,
            model=model,
            timeout_seconds=timeout_seconds,
        )

        safe_peer = re.sub(r"[^a-zA-Z0-9_.-]+", "-", res["peer"]).strip("-") or "peer"
        out_name = f"consult-t{eff_tid}-r{round_num}-{safe_peer}.md"
        out_path = art_dir / out_name
        ts = now_iso()
        verdict = res.get("verdict") or "discussion"

        transcript = (
            f"# Peer Consultation · {tid} (Thread #{eff_tid}, Round {round_num})\n\n"
            f"- **Peer**: `{res['peer']}` (`{res['driver']}`)\n"
            f"- **Role**: `{resolved_role}`\n"
            f"- **Requested By**: `{actor}`\n"
            f"- **Verdict**: `{verdict}`\n"
            f"- **Time**: `{ts}`\n"
            + (f"- **Peer Session**: `{res['session_id']}`\n" if res.get("session_id") else "")
            + (f"- **Input Artifacts**: {', '.join(f'`{r}`' for r in ref_names)}\n" if ref_names else "")
            + f"\n## Question\n\n{clean_q}\n\n## Peer Response\n\n{res['reply']}\n"
        )
        out_path.write_text(transcript, encoding="utf-8")

        t_record = threads_meta.setdefault("threads", {}).setdefault(
            str(eff_tid),
            {
                "thread_id": eff_tid,
                "peer": res["peer"],
                "role": resolved_role,
                "peer_session_id": res.get("session_id"),
                "rounds": [],
            },
        )
        if res.get("session_id"):
            t_record["peer_session_id"] = res["session_id"]
        t_record.setdefault("rounds", []).append(
            {
                "round": round_num,
                "requested_by": actor,
                "question": clean_q,
                "artifact": out_name,
                "verdict": verdict,
                "created_at": ts,
            }
        )
        threads_meta_path.write_text(
            json.dumps(threads_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        first_line = next(
            (ln.strip() for ln in res["reply"].splitlines() if ln.strip() and not ln.strip().startswith("VERDICT")),
            "",
        )[:140]
        event_msg = (
            f"跨 Agent 咨询 `{res['peer']}` ({resolved_role}, T#{eff_tid}·R{round_num}) → `{verdict}`"
            f"（报告 `{out_name}`）"
            + (f"：{first_line}" if first_line else "")
        )
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, tid)
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, tid))
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="consult",
                    actor=res["peer"],
                    from_status=row["status"],
                    to_status=row["status"],
                    message=event_msg,
                    payload={
                        "requested_by": actor,
                        "to_actor": actor,
                        "peer": res["peer"],
                        "role": resolved_role,
                        "thread": eff_tid,
                        "round": round_num,
                        "verdict": verdict,
                        "artifacts": [out_name],
                        "input_artifacts": ref_names,
                        "peer_session_id": res.get("session_id"),
                    },
                    created_at=ts,
                )

        return {
            "task_id": tid,
            "thread": eff_tid,
            "round": round_num,
            "peer": res["peer"],
            "role": resolved_role,
            "verdict": verdict,
            "peer_session_id": res.get("session_id"),
            "artifact": out_name,
            "artifact_path": str(out_path.resolve()).replace("\\", "/"),
            "reply": res["reply"],
        }

    def heartbeat(
        self,
        task_id: str,
        *,
        agent: Optional[str] = None,
        note: Optional[str] = None,
        lease_minutes: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                if row["status"] != "active":
                    raise HubError(f"Task {tid} is '{row['status']}', cannot heartbeat.", http_status=409)
                lease_min = (
                    int(lease_minutes)
                    if lease_minutes is not None
                    else self._get_meta_int(conn, "default_lease_minutes", 45)
                )
                now = now_local()
                ts = now.isoformat(timespec="seconds")
                lease_until = (now + dt.timedelta(minutes=lease_min)).isoformat(timespec="seconds")
                actor = (agent or row["owner"] or "agent").strip()
                conn.execute(
                    "UPDATE tasks SET lease_until = ?, updated_at = ? WHERE id = ?",
                    (lease_until, ts, tid),
                )
                msg = f"续期租约至 `{lease_until}`" + (f" — {note.strip()}" if note and note.strip() else "")
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="heartbeat",
                    actor=actor,
                    from_status="active",
                    to_status="active",
                    message=msg,
                    payload={"lease_until": lease_until},
                    created_at=ts,
                )
            return self.get_task(tid)

    def release_task(
        self, task_id: str, *, agent: Optional[str] = None, reason: str = ""
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                if row["status"] != "active":
                    raise HubError(f"Task {tid} is '{row['status']}', cannot release.", http_status=409)
                actor = (agent or row["owner"] or "human").strip()
                ts = now_iso()
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'ready', owner = NULL, owner_role = NULL, lease_until = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, tid),
                )
                msg = "释放任务回 `ready` 队列" + (f"：{reason.strip()}" if reason.strip() else "")
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="released",
                    actor=actor,
                    from_status="active",
                    to_status="ready",
                    message=msg,
                    created_at=ts,
                )
            return self.get_task(tid)

    def block_task(
        self, task_id: str, *, reason: str, agent: Optional[str] = None
    ) -> Dict[str, Any]:
        clean_reason = (reason or "").strip()
        if not clean_reason:
            raise HubError("Block reason cannot be empty.")
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                prev = row["status"]
                if prev in ("done", "cancelled", "archived"):
                    raise HubError(f"Task {tid} is already '{prev}'.", http_status=409)
                actor = (agent or row["owner"] or "human").strip()
                ts = now_iso()
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'blocked', lease_until = NULL, blocked_reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (clean_reason, ts, tid),
                )
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="blocked",
                    actor=actor,
                    from_status=prev,
                    to_status="blocked",
                    message=f"标记阻塞：{clean_reason}",
                    payload={"reason": clean_reason},
                    created_at=ts,
                )
            return self.get_task(tid)

    def unblock_task(
        self,
        task_id: str,
        *,
        project: Optional[str] = None,
        note: str = "",
        actor: str = "human",
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                if row["status"] != "blocked":
                    raise HubError(f"Task {tid} is '{row['status']}', not 'blocked'.", http_status=409)
                proj_key = row["project_key"]
                if project and project.strip():
                    proj = self._resolve_project(conn, project)
                    if not proj:
                        raise HubError(f"Project '{project}' is not registered.")
                    proj_key = proj["key"]
                elif row["type"] in ("code", "doc") and not proj_key:
                    raise HubError(f"Task {tid} requires a registered project before unblocking.")

                ts = now_iso()
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'ready', project_key = ?, blocked_reason = NULL,
                        owner = NULL, owner_role = NULL, lease_until = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (proj_key, ts, tid),
                )
                msg = "解除阻塞并重新进入 `ready` 队列" + (f"：{note.strip()}" if note.strip() else "")
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="unblocked",
                    actor=actor,
                    from_status="blocked",
                    to_status="ready",
                    message=msg,
                    payload={"project_key": proj_key},
                    created_at=ts,
                )
            return self.get_task(tid)

    def submit_review(
        self,
        task_id: str,
        *,
        mr_url: str,
        branch: Optional[str] = None,
        summary: str = "",
        agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_mr = (mr_url or "").strip()
        if not clean_mr:
            raise HubError("mr_url is required.")
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                prev = row["status"]
                if prev not in ("active", "ready"):
                    raise HubError(
                        f"Task {tid} is '{prev}', cannot submit to review.", http_status=409
                    )

                final_branch = (branch or row["branch"] or "").strip()
                if not final_branch:
                    raise HubError("Semantic --branch name is required when submitting review.")
                try:
                    final_branch = validate_public_branch_name(final_branch)
                except GitOpsError as exc:
                    raise HubError(str(exc)) from exc

                actor = (agent or row["owner"] or "agent").strip()
                ts = now_iso()
                clean_summary = (summary or "").strip() or row["summary"]
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'review', owner = ?, lease_until = NULL,
                        branch = ?, mr_url = ?, summary = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (actor, final_branch, clean_mr, clean_summary, ts, tid),
                )
                msg = f"提交 MR 待审阅：`{clean_mr}`" + (
                    f" — {clean_summary}" if clean_summary else ""
                )
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="submitted_review",
                    actor=actor,
                    from_status=prev,
                    to_status="review",
                    message=msg,
                    payload={"mr_url": clean_mr, "branch": final_branch},
                    created_at=ts,
                )
            return self.get_task(tid)

    def rework_task(
        self,
        task_id: str,
        *,
        feedback: str,
        priority: Optional[str] = None,
        actor: str = "human",
    ) -> Dict[str, Any]:
        clean_fb = (feedback or "").strip()
        if not clean_fb:
            raise HubError("Rework feedback cannot be empty.")
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                prev = row["status"]
                if prev not in ("review", "blocked", "done", "monitoring"):
                    raise HubError(f"Task {tid} is '{prev}', cannot request rework.", http_status=409)
                new_prio = row["priority"]
                if priority:
                    p = priority.strip().upper()
                    if p not in TASK_PRIORITIES:
                        raise HubError(f"Invalid priority '{priority}'.")
                    new_prio = p
                ts = now_iso()
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'ready', priority = ?, owner = NULL, owner_role = NULL, lease_until = NULL,
                        completed_at = NULL, rework_count = rework_count + 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_prio, ts, tid),
                )
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="rework",
                    actor=actor,
                    from_status=prev,
                    to_status="ready",
                    message=f"审阅打回返工：{clean_fb}",
                    payload={"feedback": clean_fb},
                    created_at=ts,
                )
            return self.get_task(tid)

    def _cleanup_worktree(self, tid, project, path, force):
        detached = self.capabilities.sync(tid, detach=True)
        if detached["warnings"]:
            return False, " / ".join(detached["warnings"])
        removed, message = cleanup_task_worktree(project, path, force=force)
        if not removed and detached["targets"]:
            self.capabilities.sync(tid)
        return removed, message

    def monitor_task(
        self,
        task_id: str,
        *,
        note: str = "",
        summary: Optional[str] = None,
        job_key: Optional[str] = None,
        cleanup_worktree: bool = False,
        force_cleanup: bool = False,
        mr_merged_at: Optional[str] = None,
        merge_commit_sha: Optional[str] = None,
        actor: str = "human",
    ) -> Dict[str, Any]:
        clean_jk = _normalize_job_key(job_key) if job_key is not None else None
        wt_cleaned = False
        wt_msg = "skipped"
        project_cfg: Optional[Dict[str, Any]] = None
        wt_path: Optional[str] = None

        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            tid = row["id"]
            if row["status"] == "archived":
                raise HubError("Restore the archived task first.", http_status=409)
            if row["status"] == "cancelled":
                raise HubError(f"Task {tid} is cancelled; reopen it first.", http_status=409)
            wt_path = row["worktree_path"]
            if row["project_key"]:
                prow = conn.execute(
                    "SELECT * FROM projects WHERE key = ?", (row["project_key"],)
                ).fetchone()
                if prow:
                    project_cfg = _row_to_project(prow)

        if cleanup_worktree and wt_path:
            wt_cleaned, wt_msg = self._cleanup_worktree(tid, project_cfg, wt_path, force_cleanup)

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, tid)
                prev = row["status"]
                if prev == "archived":
                    raise HubError("Restore the archived task first.", http_status=409)
                if prev == "cancelled":
                    raise HubError(f"Task {tid} is cancelled; reopen it first.", http_status=409)
                ts = now_iso()
                new_summary = summary.strip() if summary and summary.strip() else row["summary"]
                if not new_summary and note and note.strip():
                    new_summary = note.strip()
                new_wt = None if wt_cleaned else row["worktree_path"]
                merged_at = mr_merged_at or row["mr_merged_at"]
                final_jk = clean_jk if job_key is not None else row["job_key"]
                final_title = row["title"]
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'monitoring', pinned = 1, job_key = ?,
                        owner = NULL, owner_role = NULL, lease_until = NULL, blocked_reason = NULL,
                        worktree_path = ?, summary = ?, mr_merged_at = ?,
                        completed_at = COALESCE(completed_at, ?), updated_at = ?
                    WHERE id = ?
                    """,
                    (final_jk, new_wt, new_summary, merged_at, ts, ts, tid),
                )
                msg = "转入长期监测（自动开启防回收保护）"
                if final_jk:
                    msg += f" [job: `{final_jk}`]"
                if note and note.strip():
                    msg += f"：{note.strip()}"
                if cleanup_worktree:
                    msg += f" (worktree: {wt_msg})"
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="monitoring",
                    actor=actor,
                    from_status=prev,
                    to_status="monitoring",
                    message=msg,
                    payload={
                        "pinned": True,
                        "job_key": final_jk,
                        "worktree_cleaned": wt_cleaned,
                        "worktree_message": wt_msg,
                        "mr_merged_at": merged_at,
                        "merge_commit_sha": merge_commit_sha,
                    },
                    created_at=ts,
                )
        self._sync_pin_sentinel(tid, pinned=True, title=final_title, job_key=final_jk)
        res = self.get_task(tid)
        res["worktree_cleaned"] = wt_cleaned
        res["worktree_message"] = wt_msg
        return res

    def complete_task(
        self,
        task_id: str,
        *,
        note: str = "",
        summary: Optional[str] = None,
        cleanup_worktree: bool = False,
        force_cleanup: bool = False,
        unpin: bool = False,
        mr_merged_at: Optional[str] = None,
        merge_commit_sha: Optional[str] = None,
        actor: str = "human",
    ) -> Dict[str, Any]:
        wt_cleaned = False
        wt_msg = "skipped"
        project_cfg: Optional[Dict[str, Any]] = None
        wt_path: Optional[str] = None

        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            tid = row["id"]
            if row["status"] == "archived":
                raise HubError("Restore the archived task first.", http_status=409)
            wt_path = row["worktree_path"]
            if row["project_key"]:
                prow = conn.execute(
                    "SELECT * FROM projects WHERE key = ?", (row["project_key"],)
                ).fetchone()
                if prow:
                    project_cfg = _row_to_project(prow)

        if cleanup_worktree and wt_path:
            wt_cleaned, wt_msg = self._cleanup_worktree(tid, project_cfg, wt_path, force_cleanup)

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, tid)
                prev = row["status"]
                if prev == "archived":
                    raise HubError("Restore the archived task first.", http_status=409)
                ts = now_iso()
                new_summary = summary.strip() if summary and summary.strip() else row["summary"]
                if not new_summary and note and note.strip():
                    new_summary = note.strip()
                new_wt = None if wt_cleaned else row["worktree_path"]
                merged_at = mr_merged_at or row["mr_merged_at"]
                was_pinned = bool(row["pinned"])
                final_pinned = 0 if unpin else (1 if was_pinned else 0)
                final_title = row["title"]
                final_jk = row["job_key"]
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'done', pinned = ?, owner = CASE WHEN status = 'monitoring' THEN NULL ELSE owner END,
                        owner_role = CASE WHEN status = 'monitoring' THEN NULL ELSE owner_role END,
                        lease_until = NULL, blocked_reason = NULL,
                        worktree_path = ?, summary = ?, mr_merged_at = ?,
                        completed_at = COALESCE(completed_at, ?), updated_at = ?
                    WHERE id = ?
                    """,
                    (final_pinned, new_wt, new_summary, merged_at, ts, ts, tid),
                )
                msg = "任务完成并归档"
                if was_pinned and not unpin:
                    msg += "（保留长期防回收保护标记）"
                elif was_pinned and unpin:
                    msg += "（已显式解除防回收保护标记）"
                if note and note.strip():
                    msg += f"：{note.strip()}"
                if cleanup_worktree:
                    msg += f" (worktree: {wt_msg})"
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="done",
                    actor=actor,
                    from_status=prev,
                    to_status="done",
                    message=msg,
                    payload={
                        "pinned": bool(final_pinned),
                        "worktree_cleaned": wt_cleaned,
                        "worktree_message": wt_msg,
                        "mr_merged_at": merged_at,
                        "merge_commit_sha": merge_commit_sha,
                    },
                    created_at=ts,
                )
        if was_pinned:
            self._sync_pin_sentinel(
                tid, pinned=bool(final_pinned), title=final_title, job_key=final_jk
            )
        res = self.get_task(tid)
        res["worktree_cleaned"] = wt_cleaned
        res["worktree_message"] = wt_msg
        return res

    def archive_task(self, task_id: str, *, restore: bool = False, actor: str = "human") -> Dict[str, Any]:
        with self._conn() as conn, write_tx(conn):
            row = self._get_task_row(conn, task_id)
            tid, prev = row["id"], row["status"]
            allowed = ("archived",) if restore else ("ready", "active", "blocked", "review")
            if prev not in allowed:
                raise HubError(f"Cannot {'restore' if restore else 'archive'} task in {prev}.", http_status=409)
            status = "ready" if restore else "archived"
            ts = now_iso()
            conn.execute(
                """UPDATE tasks SET status=?, owner=NULL, owner_role=NULL, lease_until=NULL,
                   blocked_reason=CASE WHEN ? THEN NULL ELSE blocked_reason END, updated_at=? WHERE id=?""",
                (status, restore, ts, tid),
            )
            self._add_event(
                conn, task_id=tid, actor=actor, event_type="restored" if restore else "archived",
                from_status=prev, to_status=status, created_at=ts,
                message="从归档恢复到待认领" if restore else "手动归档，保留工作树和任务记录",
                payload={"previous_owner": row["owner"]},
            )
        return self.get_task(tid)

    def cancel_task(
        self,
        task_id: str,
        *,
        reason: str = "",
        actor: str = "human",
        cleanup_worktree: bool = False,
        force_cleanup: bool = False,
    ) -> Dict[str, Any]:
        wt_cleaned = False
        wt_msg = "skipped"
        project_cfg: Optional[Dict[str, Any]] = None
        wt_path: Optional[str] = None

        with self._conn() as conn:
            row = self._get_task_row(conn, task_id)
            tid = row["id"]
            if row["status"] == "archived":
                raise HubError("Restore the archived task first.", http_status=409)
            wt_path = row["worktree_path"]
            if row["project_key"]:
                prow = conn.execute(
                    "SELECT * FROM projects WHERE key = ?", (row["project_key"],)
                ).fetchone()
                if prow:
                    project_cfg = _row_to_project(prow)

        if cleanup_worktree and wt_path:
            wt_cleaned, wt_msg = self._cleanup_worktree(tid, project_cfg, wt_path, force_cleanup)

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, tid)
                prev = row["status"]
                if prev == "archived":
                    raise HubError("Restore the archived task first.", http_status=409)
                ts = now_iso()
                new_wt = None if wt_cleaned else row["worktree_path"]
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'cancelled', lease_until = NULL, worktree_path = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_wt, ts, tid),
                )
                msg = "取消任务" + (f"：{reason.strip()}" if reason.strip() else "")
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="cancelled",
                    actor=actor,
                    from_status=prev,
                    to_status="cancelled",
                    message=msg,
                    payload={"worktree_cleaned": wt_cleaned},
                    created_at=ts,
                )
        return self.get_task(tid)

    def reopen_task(
        self, task_id: str, *, note: str = "", actor: str = "human"
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                prev = row["status"]
                if prev not in ("done", "cancelled", "blocked", "monitoring"):
                    raise HubError(f"Task {tid} is '{prev}', cannot reopen.", http_status=409)
                ts = now_iso()
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'ready', owner = NULL, owner_role = NULL, lease_until = NULL,
                        blocked_reason = NULL, completed_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (ts, tid),
                )
                msg = "重新打开任务并进入 `ready` 队列" + (f"：{note.strip()}" if note.strip() else "")
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="reopened",
                    actor=actor,
                    from_status=prev,
                    to_status="ready",
                    message=msg,
                    created_at=ts,
                )
            return self.get_task(tid)

    def add_note(
        self,
        task_id: str,
        *,
        message: str,
        actor: str = "human",
        role: Optional[str] = None,
        to_actor: Optional[str] = None,
        verdict: Optional[str] = None,
        artifacts: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        clean = (message or "").strip()
        if not clean:
            raise HubError("Note message cannot be empty.")
        resolved_role = self._normalize_role(role, "general") if role else None
        resolved_verdict: Optional[str] = None
        if verdict:
            v = verdict.strip().lower()
            if v not in NOTE_VERDICTS:
                raise HubError(f"Invalid verdict '{verdict}'. Choose from {', '.join(NOTE_VERDICTS)}.")
            resolved_verdict = v
        clean_to = to_actor.strip() if to_actor and to_actor.strip() else None
        norm_artifacts = _normalize_str_list(artifacts)

        prefix_bits: List[str] = []
        if resolved_role:
            prefix_bits.append(f"[{resolved_role}]")
        if clean_to:
            prefix_bits.append(f"@{clean_to}")
        if resolved_verdict and resolved_verdict != "info":
            prefix_bits.append(f"({resolved_verdict})")
        formatted = (" ".join(prefix_bits) + " " + clean).strip() if prefix_bits else clean
        if norm_artifacts:
            formatted += f" [产物: {', '.join(norm_artifacts)}]"

        payload: Dict[str, Any] = {}
        if resolved_role:
            payload["role"] = resolved_role
        if clean_to:
            payload["to_actor"] = clean_to
        if resolved_verdict:
            payload["verdict"] = resolved_verdict
        if norm_artifacts:
            payload["artifacts"] = norm_artifacts

        with self._conn() as conn:
            with write_tx(conn):
                row = self._get_task_row(conn, task_id)
                tid = row["id"]
                ts = now_iso()
                conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (ts, tid))
                self._add_event(
                    conn,
                    task_id=tid,
                    event_type="note",
                    actor=actor,
                    from_status=row["status"],
                    to_status=row["status"],
                    message=formatted,
                    payload=payload,
                    created_at=ts,
                )
            return self.get_task(tid)

    # ------------------------------------------------------------------
    # Tick (Lease Reclaim + Auto MR Merge Sync)
    # ------------------------------------------------------------------

    def tick(self, *, check_mr: bool = True, idle_minutes: Optional[int] = None) -> Dict[str, Any]:
        now = now_local()
        recovered_stale: List[str] = []
        busy_expired_warnings: List[str] = []
        auto_merged: List[Dict[str, Any]] = []
        mr_checked: List[Dict[str, Any]] = []

        # 1. Reclaim expired active tasks
        with self._conn() as conn:
            idle_min = (
                int(idle_minutes)
                if idle_minutes is not None
                else self._get_meta_int(conn, "stale_idle_minutes", 15)
            )
            active_rows = conn.execute(
                "SELECT * FROM tasks WHERE status = 'active'"
            ).fetchall()

        for row in active_rows:
            tid = row["id"]
            lease_dt = parse_iso(row["lease_until"])
            if lease_dt and lease_dt < now:
                art_dir_str = str(self._task_artifact_dir(tid, create=False))
                if idle_min > 0 and (
                    worktree_recently_active(row["worktree_path"], idle_min)
                    or worktree_recently_active(art_dir_str, idle_min)
                ):
                    busy_expired_warnings.append(tid)
                    continue
                with self._conn() as conn:
                    with write_tx(conn):
                        fresh = conn.execute(
                            "SELECT status, owner FROM tasks WHERE id = ?", (tid,)
                        ).fetchone()
                        if not fresh or fresh["status"] != "active":
                            continue
                        prev_owner = fresh["owner"]
                        ts = now_iso()
                        conn.execute(
                            """
                            UPDATE tasks
                            SET status = 'ready', owner = NULL, owner_role = NULL, claimed_at = NULL,
                                lease_until = NULL, updated_at = ?
                            WHERE id = ?
                            """,
                            (ts, tid),
                        )
                        self._add_event(
                            conn,
                            task_id=tid,
                            event_type="reaped",
                            actor="tick-reaper",
                            from_status="active",
                            to_status="ready",
                            message=f"租约已过期且工作区无近期活动（原持有者 `{prev_owner}`），自动回收到 `ready` 队列。",
                            created_at=ts,
                        )
                        recovered_stale.append(tid)

        # 2. Check remote MR/PR merge status
        if check_mr:
            with self._conn() as conn:
                review_rows = conn.execute(
                    """
                    SELECT t.id, t.mr_url, t.project_key, t.pinned
                    FROM tasks t
                    WHERE t.status = 'review' AND t.mr_url IS NOT NULL AND t.mr_url <> ''
                    """
                ).fetchall()
                proj_rows = {
                    r["key"]: _row_to_project(r)
                    for r in conn.execute("SELECT * FROM projects").fetchall()
                }

            for r in review_rows:
                tid = r["id"]
                mr_url = r["mr_url"]
                is_pinned = bool(r["pinned"])
                proj = proj_rows.get(r["project_key"]) if r["project_key"] else None
                is_merged, state_label, merged_at, merge_sha = check_mr_status(proj, mr_url)
                mr_checked.append({"id": tid, "mr_url": mr_url, "state": state_label})
                if is_merged:
                    if is_pinned:
                        done_res = self.monitor_task(
                            tid,
                            note="检测到远端 MR 已合并，长期保护任务自动转入 monitoring 监测。",
                            cleanup_worktree=True,
                            mr_merged_at=merged_at or now_iso(),
                            merge_commit_sha=merge_sha,
                            actor="tick-mr-sync",
                        )
                        target_status = "monitoring"
                    else:
                        done_res = self.complete_task(
                            tid,
                            note="检测到远端 MR 已合并，自动归档。",
                            cleanup_worktree=True,
                            mr_merged_at=merged_at or now_iso(),
                            merge_commit_sha=merge_sha,
                            actor="tick-mr-sync",
                        )
                        target_status = "done"
                    auto_merged.append(
                        {
                            "id": tid,
                            "mr_url": mr_url,
                            "target_status": target_status,
                            "merge_commit_sha": merge_sha,
                            "worktree_cleaned": done_res.get("worktree_cleaned"),
                        }
                    )

        with self._conn() as conn:
            counts_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status"
            ).fetchall()
            counts = {s: 0 for s in TASK_STATUSES}
            for cr in counts_rows:
                counts[cr["status"]] = int(cr["cnt"])

        return {
            "timestamp": now_iso(),
            "counts": counts,
            "recovered_stale": recovered_stale,
            "busy_expired_warnings": busy_expired_warnings,
            "mr_checked": mr_checked,
            "auto_merged": auto_merged,
        }

    # ------------------------------------------------------------------
    # Structured Metrics for Daily / Weekly / Monthly / Quarterly / Yearly Reports
    # ------------------------------------------------------------------

    def get_metrics(
        self,
        *,
        period: str = "weekly",
        ref_date: Optional[str] = None,
        project: Optional[str] = None,
        epic: Optional[str] = None,
    ) -> Dict[str, Any]:
        period_key, start_date, end_date = compute_period_window(period, ref_date)
        start_prefix = start_date.isoformat() if start_date else None
        end_prefix = end_date.isoformat() if end_date else None

        with self._conn() as conn:
            proj_filter_key: Optional[str] = None
            if project and project.strip():
                resolved = self._resolve_project(conn, project)
                proj_filter_key = resolved["key"] if resolved else project.strip()

            base_where: List[str] = []
            base_params: List[Any] = []
            if proj_filter_key:
                base_where.append("project_key = ?")
                base_params.append(proj_filter_key)
            if epic and epic.strip():
                base_where.append("LOWER(COALESCE(epic, '')) = LOWER(?)")
                base_params.append(epic.strip())

            where_sql = (" WHERE " + " AND ".join(base_where)) if base_where else ""
            all_metrics_rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM v_task_metrics{where_sql}", base_params
                ).fetchall()
            ]
            for r in all_metrics_rows:
                r["tags"] = json.loads(r.pop("tags_json", "[]") or "[]")

            def _in_window(ts_val: Optional[str]) -> bool:
                if not ts_val:
                    return False
                if not start_prefix or not end_prefix:
                    return True
                d = ts_val[:10]
                return start_prefix <= d < end_prefix

            created_in = [r for r in all_metrics_rows if _in_window(r.get("created_at"))]
            completed_in = [
                r
                for r in all_metrics_rows
                if r["status"] in ("done", "monitoring") and _in_window(r.get("completed_at"))
            ]
            cancelled_in = [
                r
                for r in all_metrics_rows
                if r["status"] == "cancelled" and _in_window(r.get("updated_at"))
            ]

            # Events in window
            ev_where = list(base_where)
            ev_params = list(base_params)
            if start_prefix and end_prefix:
                ev_where.append("substr(e.created_at, 1, 10) >= ? AND substr(e.created_at, 1, 10) < ?")
                ev_params.extend([start_prefix, end_prefix])
            ev_sql = """
                SELECT e.*, t.project_key, t.epic, t.title
                FROM task_events e
                JOIN tasks t ON t.id = e.task_id
            """
            if ev_where:
                ev_sql += " WHERE " + " AND ".join(
                    w.replace("project_key", "t.project_key").replace("epic", "t.epic")
                    for w in ev_where
                )
            ev_sql += " ORDER BY e.created_at ASC, e.id ASC"
            events_in = [dict(r) for r in conn.execute(ev_sql, ev_params).fetchall()]

            touched_ids = {e["task_id"] for e in events_in}
            rework_events = sum(1 for e in events_in if e["event_type"] == "rework")
            mr_merged_count = sum(1 for r in completed_in if r.get("has_mr"))

            def _avg(vals: List[float]) -> Optional[float]:
                return round(sum(vals) / len(vals), 2) if vals else None

            dev_vals = [float(r["dev_hours"]) for r in completed_in if r["dev_hours"] is not None and r["dev_hours"] >= 0]
            rev_vals = [float(r["review_hours"]) for r in completed_in if r["review_hours"] is not None and r["review_hours"] >= 0]
            lead_vals = [float(r["lead_hours"]) for r in completed_in if r["lead_hours"] is not None and r["lead_hours"] >= 0]

            def _bucket_count(rows: List[Dict[str, Any]], field: str, fallback: str = "(unassigned)") -> Dict[str, int]:
                acc: Dict[str, int] = {}
                for r in rows:
                    k = r.get(field) or fallback
                    acc[str(k)] = acc.get(str(k), 0) + 1
                return dict(sorted(acc.items(), key=lambda kv: (-kv[1], kv[0])))

            tag_counts: Dict[str, int] = {}
            for r in completed_in:
                for t in r.get("tags") or []:
                    tag_counts[t] = tag_counts.get(t, 0) + 1
            tag_counts = dict(sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0])))

            snapshot = {s: 0 for s in TASK_STATUSES}
            for r in all_metrics_rows:
                snapshot[r["status"]] = snapshot.get(r["status"], 0) + 1

            # Daily series inside window (or across active dates for 'all')
            daily_map: Dict[str, Dict[str, int]] = {}
            for r in created_in:
                d = r["created_at"][:10]
                daily_map.setdefault(d, {"created": 0, "completed": 0})
                daily_map[d]["created"] += 1
            for r in completed_in:
                d = r["completed_at"][:10]
                daily_map.setdefault(d, {"created": 0, "completed": 0})
                daily_map[d]["completed"] += 1
            daily_series = [
                {"date": d, "created": v["created"], "completed": v["completed"]}
                for d, v in sorted(daily_map.items())
            ]

            in_progress = [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "project_key": r["project_key"],
                    "status": r["status"],
                    "priority": r["priority"],
                    "epic": r["epic"],
                    "owner": r["owner"],
                    "mr_url": r["mr_url"],
                    "updated_at": r["updated_at"],
                }
                for r in all_metrics_rows
                if r["status"] in ("active", "review", "blocked")
            ]

            monitoring_list = [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "project_key": r["project_key"],
                    "type": r["type"],
                    "priority": r["priority"],
                    "epic": r["epic"],
                    "pinned": bool(r.get("pinned", 0)),
                    "job_key": r.get("job_key"),
                    "summary": r["summary"],
                    "updated_at": r["updated_at"],
                    "completed_at": r["completed_at"],
                }
                for r in all_metrics_rows
                if r["status"] == "monitoring"
            ]

            completed_list = sorted(
                [
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "project_key": r["project_key"],
                        "type": r["type"],
                        "priority": r["priority"],
                        "status": r["status"],
                        "pinned": bool(r.get("pinned", 0)),
                        "job_key": r.get("job_key"),
                        "epic": r["epic"],
                        "tags": r["tags"],
                        "owner": r["owner"],
                        "branch": r["branch"],
                        "mr_url": r["mr_url"],
                        "summary": r["summary"],
                        "rework_count": r["rework_count"],
                        "dev_hours": r["dev_hours"],
                        "review_hours": r["review_hours"],
                        "lead_hours": r["lead_hours"],
                        "created_at": r["created_at"],
                        "completed_at": r["completed_at"],
                    }
                    for r in completed_in
                ],
                key=lambda x: str(x.get("completed_at") or ""),
                reverse=True,
            )

            return {
                "period": period.lower(),
                "period_key": period_key,
                "start_date": start_prefix,
                "end_date_exclusive": end_prefix,
                "filters": {"project": proj_filter_key, "epic": epic},
                "totals": {
                    "created": len(created_in),
                    "completed": len(completed_in),
                    "monitoring": len(monitoring_list),
                    "cancelled": len(cancelled_in),
                    "mr_merged": mr_merged_count,
                    "rework_events": rework_events,
                    "touched_tasks": len(touched_ids),
                    "event_count": len(events_in),
                    "current_snapshot": snapshot,
                },
                "cycle_time": {
                    "avg_dev_hours": _avg(dev_vals),
                    "avg_review_hours": _avg(rev_vals),
                    "avg_lead_hours": _avg(lead_vals),
                },
                "breakdowns": {
                    "completed_by_project": _bucket_count(completed_in, "project_key"),
                    "completed_by_type": _bucket_count(completed_in, "type"),
                    "completed_by_priority": _bucket_count(completed_in, "priority"),
                    "completed_by_epic": _bucket_count(completed_in, "epic", "(no epic)"),
                    "completed_by_tag": tag_counts,
                    "completed_by_owner": _bucket_count(completed_in, "owner"),
                    "created_by_project": _bucket_count(created_in, "project_key"),
                },
                "daily_series": daily_series,
                "completed_tasks": completed_list,
                "monitoring_tasks": monitoring_list,
                "in_progress_tasks": in_progress,
            }

    # ------------------------------------------------------------------
    # Controlled Blackboard Cleanup (Respects monitoring, pin, job & disk sentinels)
    # ------------------------------------------------------------------

    def clean_artifacts(
        self,
        *,
        older_than_days: int = 30,
        apply: bool = False,
        include_cancelled: bool = True,
        actor: str = "human",
    ) -> Dict[str, Any]:
        if older_than_days < 0:
            raise HubError("--older-than must be >= 0.")

        cutoff = now_local() - dt.timedelta(days=older_than_days)
        eligible_statuses = {"done", "cancelled"} if include_cancelled else {"done"}
        art_root = self.paths.tasks_artifacts_dir
        if not art_root.is_dir():
            return {
                "dry_run": not apply,
                "older_than_days": older_than_days,
                "cleaned_count": 0,
                "reclaimed_bytes": 0,
                "candidates": [],
                "protected": [],
            }

        with self._conn() as conn:
            task_map = {
                r["id"]: dict(r)
                for r in conn.execute("SELECT * FROM tasks").fetchall()
            }

        candidates: List[Dict[str, Any]] = []
        protected: List[Dict[str, Any]] = []
        cleaned_count = 0
        reclaimed_bytes = 0

        for entry in sorted(art_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() and not entry.is_symlink():
                continue
            tid = entry.name.strip().upper()
            if entry.is_symlink():
                protected.append({"task_id": tid, "path": entry.as_posix(), "reason": "symlink"})
                continue

            row = task_map.get(tid)
            if not row:
                protected.append(
                    {"task_id": tid, "path": entry.as_posix(), "reason": "untracked_directory"}
                )
                continue

            st = row["status"]
            if st not in eligible_statuses:
                protected.append(
                    {"task_id": tid, "status": st, "path": entry.as_posix(), "reason": f"status:{st}"}
                )
                continue

            if bool(row.get("pinned")):
                protected.append(
                    {"task_id": tid, "status": st, "path": entry.as_posix(), "reason": "pinned"}
                )
                continue

            if row.get("job_key"):
                protected.append(
                    {
                        "task_id": tid,
                        "status": st,
                        "path": entry.as_posix(),
                        "reason": f"linked_job:{row['job_key']}",
                    }
                )
                continue

            if (entry / PIN_SENTINEL_FILE).exists():
                protected.append(
                    {"task_id": tid, "status": st, "path": entry.as_posix(), "reason": "disk_pin_sentinel"}
                )
                continue

            if (entry / "job.json").exists():
                protected.append(
                    {"task_id": tid, "status": st, "path": entry.as_posix(), "reason": "contains_job_json"}
                )
                continue

            has_pid = any(entry.glob("*.pid")) or (
                (entry / "private").is_dir() and any((entry / "private").glob("*.pid"))
            )
            if has_pid:
                protected.append(
                    {"task_id": tid, "status": st, "path": entry.as_posix(), "reason": "contains_pid_file"}
                )
                continue

            ref_ts = parse_iso(row.get("completed_at") or row.get("updated_at") or row.get("created_at"))
            if older_than_days > 0 and (ref_ts is None or ref_ts > cutoff):
                protected.append(
                    {
                        "task_id": tid,
                        "status": st,
                        "path": entry.as_posix(),
                        "reason": "within_retention_window",
                    }
                )
                continue

            total_bytes = 0
            file_count = 0
            for root_d, _, files in os.walk(entry):
                for fn in files:
                    file_count += 1
                    try:
                        total_bytes += (Path(root_d) / fn).stat().st_size
                    except OSError:
                        pass

            item = {
                "task_id": tid,
                "title": row["title"],
                "status": st,
                "completed_at": row.get("completed_at"),
                "path": entry.as_posix(),
                "files": file_count,
                "bytes": total_bytes,
            }
            if apply:
                shutil.rmtree(entry)
                cleaned_count += 1
                reclaimed_bytes += total_bytes
                with self._conn() as conn:
                    with write_tx(conn):
                        self._add_event(
                            conn,
                            task_id=tid,
                            event_type="cleaned",
                            actor=actor,
                            from_status=st,
                            to_status=st,
                            message=f"回收历史黑板目录（清理 {file_count} 个文件 / {total_bytes} bytes，保留工单记录与交付摘要）",
                            payload={"files": file_count, "bytes": total_bytes},
                        )
            else:
                reclaimed_bytes += total_bytes
            candidates.append(item)

        return {
            "dry_run": not apply,
            "older_than_days": older_than_days,
            "cleaned_count": cleaned_count,
            "candidate_count": len(candidates),
            "reclaimed_bytes": reclaimed_bytes,
            "candidates": candidates,
            "protected": protected,
        }

    # ------------------------------------------------------------------
    # Portable JSONL Export & Import
    # ------------------------------------------------------------------

    def export_jsonl(self) -> str:
        lines: List[str] = []
        with self._conn() as conn:
            meta = {
                r["key"]: r["value"]
                for r in conn.execute("SELECT key, value FROM hub_meta").fetchall()
            }
            lines.append(
                json.dumps(
                    {"kind": "meta", "exported_at": now_iso(), "data": meta},
                    ensure_ascii=False,
                )
            )
            for r in conn.execute("SELECT * FROM projects ORDER BY key ASC").fetchall():
                lines.append(
                    json.dumps({"kind": "project", "data": _row_to_project(r)}, ensure_ascii=False)
                )
            for job in list_manifests(conn):
                lines.append(json.dumps({"kind": "job", "data": job}, ensure_ascii=False))
            for r in conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall():
                lines.append(
                    json.dumps({"kind": "task", "data": _row_to_task(r)}, ensure_ascii=False)
                )
            for r in conn.execute(
                "SELECT task_id, depends_on_id FROM task_dependencies ORDER BY task_id, depends_on_id"
            ).fetchall():
                lines.append(
                    json.dumps(
                        {
                            "kind": "dependency",
                            "data": {"task_id": r["task_id"], "depends_on_id": r["depends_on_id"]},
                        },
                        ensure_ascii=False,
                    )
                )
            for r in conn.execute(
                "SELECT * FROM task_events ORDER BY task_id ASC, created_at ASC, id ASC"
            ).fetchall():
                lines.append(
                    json.dumps({"kind": "event", "data": _row_to_event(r)}, ensure_ascii=False)
                )
        return "\n".join(lines) + "\n"

    def import_jsonl(self, content: str, *, include_projects: bool = True, replace_jobs: bool = False) -> Dict[str, Any]:
        jobs_buf: List[Dict[str, Any]] = []
        projects_buf: List[Dict[str, Any]] = []
        tasks_buf: List[Dict[str, Any]] = []
        deps_buf: List[Dict[str, Any]] = []
        events_buf: List[Dict[str, Any]] = []

        for idx, line in enumerate(content.splitlines(), start=1):
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise HubError(f"Invalid JSONL at line {idx}: {exc}") from exc
            kind = obj.get("kind")
            data = obj.get("data") or {}
            if kind == "job":
                jobs_buf.append(data)
            elif kind == "project":
                projects_buf.append(data)
            elif kind == "task":
                tasks_buf.append(data)
            elif kind == "dependency":
                deps_buf.append(data)
            elif kind == "event":
                events_buf.append(data)

        imported = {"projects": 0, "tasks": 0, "dependencies": 0, "events": 0, "jobs": 0}
        with self._conn() as conn:
            with write_tx(conn):
                for spec in jobs_buf:
                    if save_manifest(conn, spec, replace_jobs) != "unchanged":
                        imported["jobs"] += 1
                if include_projects:
                    for p in projects_buf:
                        ts = now_iso()
                        conn.execute(
                            """
                            INSERT INTO projects (
                                key, display_name, local_path, aliases_json, vcs, forge, remote_url,
                                target_branch, worktree_root, verify_commands_json,
                                notes, archived, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(key) DO UPDATE SET
                                display_name = excluded.display_name,
                                local_path = excluded.local_path,
                                aliases_json = excluded.aliases_json,
                                vcs = excluded.vcs,
                                forge = excluded.forge,
                                remote_url = excluded.remote_url,
                                target_branch = excluded.target_branch,
                                worktree_root = excluded.worktree_root,
                                verify_commands_json = excluded.verify_commands_json,
                                notes = excluded.notes,
                                archived = excluded.archived,
                                updated_at = excluded.updated_at
                            """,
                            (
                                p["key"],
                                p.get("display_name") or p["key"],
                                p.get("local_path") or "",
                                json.dumps(p.get("aliases") or [], ensure_ascii=False),
                                p.get("vcs") or "git",
                                p.get("forge") or "gitlab",
                                p.get("remote_url"),
                                p.get("target_branch") or "main",
                                p.get("worktree_root"),
                                json.dumps(p.get("verify_commands") or [], ensure_ascii=False),
                                p.get("notes") or "",
                                1 if p.get("archived") else 0,
                                p.get("created_at") or ts,
                                p.get("updated_at") or ts,
                            ),
                        )
                        imported["projects"] += 1

                known_projects = {
                    r["key"] for r in conn.execute("SELECT key FROM projects").fetchall()
                }
                pinned_to_sync: List[Tuple[str, str, Optional[str]]] = []
                for t in tasks_buf:
                    ts = now_iso()
                    pk = t.get("project_key")
                    if pk and pk not in known_projects:
                        pk = None
                    st = t.get("status") or "ready"
                    if st not in TASK_STATUSES:
                        st = "ready"
                    pinned_int = 1 if (t.get("pinned") or st == "monitoring") else 0
                    jk = _normalize_job_key(t.get("job_key"))
                    conn.execute(
                        """
                        INSERT INTO tasks (
                            id, uid, project_key, title, description, type, priority, status,
                            pinned, job_key, epic, tags_json, owner, owner_role, claimed_at, lease_until,
                            worktree_path, branch, mr_url, mr_merged_at, blocked_reason, summary, source,
                            rework_count, created_at, updated_at, completed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            project_key = excluded.project_key,
                            title = excluded.title,
                            description = excluded.description,
                            type = excluded.type,
                            priority = excluded.priority,
                            status = excluded.status,
                            pinned = excluded.pinned,
                            job_key = excluded.job_key,
                            epic = excluded.epic,
                            tags_json = excluded.tags_json,
                            owner = excluded.owner,
                            owner_role = excluded.owner_role,
                            claimed_at = excluded.claimed_at,
                            lease_until = excluded.lease_until,
                            worktree_path = excluded.worktree_path,
                            branch = excluded.branch,
                            mr_url = excluded.mr_url,
                            mr_merged_at = excluded.mr_merged_at,
                            blocked_reason = excluded.blocked_reason,
                            summary = excluded.summary,
                            source = excluded.source,
                            rework_count = excluded.rework_count,
                            updated_at = excluded.updated_at,
                            completed_at = excluded.completed_at
                        """,
                        (
                            t["id"],
                            t.get("uid") or uuid.uuid4().hex,
                            pk,
                            t["title"],
                            t.get("description") or "",
                            t.get("type") or "code",
                            t.get("priority") or "P1",
                            st,
                            pinned_int,
                            jk,
                            t.get("epic"),
                            json.dumps(t.get("tags") or [], ensure_ascii=False),
                            t.get("owner"),
                            t.get("owner_role"),
                            t.get("claimed_at"),
                            t.get("lease_until"),
                            t.get("worktree_path"),
                            t.get("branch"),
                            t.get("mr_url"),
                            t.get("mr_merged_at"),
                            t.get("blocked_reason"),
                            t.get("summary") or "",
                            t.get("source") or "import",
                            int(t.get("rework_count") or 0),
                            t.get("created_at") or ts,
                            t.get("updated_at") or ts,
                            t.get("completed_at"),
                        ),
                    )
                    imported["tasks"] += 1
                    if pinned_int:
                        pinned_to_sync.append((t["id"], t["title"], jk))

                for d in deps_buf:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)",
                        (d["task_id"], d["depends_on_id"]),
                    )
                    imported["dependencies"] += cur.rowcount

                for e in events_buf:
                    exists = conn.execute(
                        """
                        SELECT 1 FROM task_events
                        WHERE task_id = ? AND event_type = ? AND actor = ? AND created_at = ? AND message = ?
                        """,
                        (
                            e["task_id"],
                            e["event_type"],
                            e["actor"],
                            e["created_at"],
                            e.get("message") or "",
                        ),
                    ).fetchone()
                    if not exists:
                        conn.execute(
                            """
                            INSERT INTO task_events (
                                task_id, event_type, actor, from_status, to_status,
                                message, payload_json, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                e["task_id"],
                                e["event_type"],
                                e["actor"],
                                e.get("from_status"),
                                e.get("to_status"),
                                e.get("message") or "",
                                json.dumps(e.get("payload") or {}, ensure_ascii=False),
                                e["created_at"],
                            ),
                        )
                        imported["events"] += 1

        for tid_item, title_item, jk_item in pinned_to_sync:
            self._sync_pin_sentinel(tid_item, pinned=True, title=title_item, job_key=jk_item)

        return {"imported": imported}
