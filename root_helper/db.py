from __future__ import annotations

import contextlib
import datetime as dt
import platform
import socket
import sqlite3
import uuid
from pathlib import Path
from typing import Iterator

from .config import HubPaths

SCHEMA_VERSION = "5"

TASK_SCHEMA = """CREATE TABLE IF NOT EXISTS tasks (
    id             TEXT PRIMARY KEY,
    uid            TEXT NOT NULL UNIQUE,
    project_key    TEXT REFERENCES projects(key) ON UPDATE CASCADE ON DELETE SET NULL,
    title          TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    type           TEXT NOT NULL DEFAULT 'code' CHECK (type IN ('code', 'doc', 'research', 'ops', 'personal')),
    priority       TEXT NOT NULL DEFAULT 'P1' CHECK (priority IN ('P0', 'P1', 'P2')),
    status         TEXT NOT NULL DEFAULT 'ready' CHECK (status IN ('ready', 'active', 'blocked', 'review', 'monitoring', 'done', 'cancelled', 'archived')),
    pinned         INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
    job_key        TEXT,
    epic           TEXT,
    tags_json      TEXT NOT NULL DEFAULT '[]',
    owner          TEXT,
    owner_role     TEXT,
    claimed_at     TEXT,
    lease_until    TEXT,
    worktree_path  TEXT,
    branch         TEXT,
    mr_url         TEXT,
    mr_merged_at   TEXT,
    blocked_reason TEXT,
    summary        TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'cli',
    rework_count   INTEGER NOT NULL DEFAULT 0 CHECK (rework_count >= 0),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    completed_at   TEXT
);"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS hub_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    key                  TEXT PRIMARY KEY,
    display_name         TEXT NOT NULL,
    local_path           TEXT NOT NULL,
    aliases_json         TEXT NOT NULL DEFAULT '[]',
    vcs                  TEXT NOT NULL DEFAULT 'git' CHECK (vcs IN ('git', 'none')),
    forge                TEXT NOT NULL DEFAULT 'gitlab' CHECK (forge IN ('gitlab', 'github', 'none')),
    remote_url           TEXT,
    target_branch        TEXT NOT NULL DEFAULT 'main',
    worktree_root        TEXT,
    verify_commands_json TEXT NOT NULL DEFAULT '[]',
    notes                TEXT NOT NULL DEFAULT '',
    archived             INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    key       TEXT PRIMARY KEY,
    manifest  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capability_sources (
    key TEXT NOT NULL,
    source TEXT NOT NULL,
    description TEXT NOT NULL,
    definition TEXT NOT NULL,
    preferred INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, source)
);
CREATE TABLE IF NOT EXISTS capability_groups (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS capability_members (
    project_key TEXT PRIMARY KEY REFERENCES projects(key) ON DELETE CASCADE ON UPDATE CASCADE,
    group_name TEXT NOT NULL REFERENCES capability_groups(name) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS capability_rules (
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('always', 'demand', 'off')),
    PRIMARY KEY (scope, key)
);
CREATE TABLE IF NOT EXISTS capability_files (
    target TEXT PRIMARY KEY,
    manifest TEXT NOT NULL
);

""" + TASK_SCHEMA + """

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id       TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on_id),
    CHECK (task_id <> depends_on_id)
);

CREATE TABLE IF NOT EXISTS task_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    event_type   TEXT NOT NULL,
    actor        TEXT NOT NULL,
    from_status  TEXT,
    to_status    TEXT,
    message      TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status_priority ON tasks(status, priority, id);
CREATE INDEX IF NOT EXISTS idx_tasks_project_status  ON tasks(project_key, status);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at      ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_completed_at    ON tasks(completed_at);
CREATE INDEX IF NOT EXISTS idx_tasks_epic            ON tasks(epic);
CREATE INDEX IF NOT EXISTS idx_tasks_pinned          ON tasks(pinned);
CREATE INDEX IF NOT EXISTS idx_tasks_job_key         ON tasks(job_key);
CREATE INDEX IF NOT EXISTS idx_task_events_task_time ON task_events(task_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_events_type_time ON task_events(event_type, created_at);
CREATE INDEX IF NOT EXISTS idx_task_events_time      ON task_events(created_at);
CREATE INDEX IF NOT EXISTS idx_task_deps_depends     ON task_dependencies(depends_on_id);

DROP VIEW IF EXISTS v_task_metrics;
CREATE VIEW v_task_metrics AS
SELECT
    t.id,
    t.uid,
    t.project_key,
    t.title,
    t.type,
    t.priority,
    t.status,
    t.pinned,
    t.job_key,
    t.epic,
    t.tags_json,
    t.owner,
    t.owner_role,
    t.branch,
    t.mr_url,
    CASE WHEN t.mr_url IS NOT NULL AND t.mr_url <> '' THEN 1 ELSE 0 END AS has_mr,
    t.mr_merged_at,
    t.summary,
    t.source,
    t.rework_count,
    t.created_at,
    t.claimed_at,
    t.updated_at,
    t.completed_at,
    substr(t.created_at, 1, 10) AS created_date,
    substr(t.created_at, 1, 7) AS created_month,
    substr(t.created_at, 1, 4) AS created_year,
    CASE WHEN t.completed_at IS NOT NULL THEN substr(t.completed_at, 1, 10) END AS completed_date,
    CASE WHEN t.completed_at IS NOT NULL THEN substr(t.completed_at, 1, 7) END AS completed_month,
    CASE
        WHEN t.completed_at IS NOT NULL THEN
            substr(t.completed_at, 1, 4) || '-Q' ||
            CAST(((CAST(substr(t.completed_at, 6, 2) AS INTEGER) - 1) / 3) + 1 AS TEXT)
    END AS completed_quarter,
    CASE WHEN t.completed_at IS NOT NULL THEN substr(t.completed_at, 1, 4) END AS completed_year,
    (
        SELECT MIN(e.created_at)
        FROM task_events e
        WHERE e.task_id = t.id AND e.event_type = 'claimed'
    ) AS first_claimed_at,
    (
        SELECT MIN(e.created_at)
        FROM task_events e
        WHERE e.task_id = t.id AND e.event_type = 'submitted_review'
    ) AS first_review_at,
    (
        SELECT MAX(e.created_at)
        FROM task_events e
        WHERE e.task_id = t.id AND e.event_type = 'submitted_review'
    ) AS last_review_at,
    (
        SELECT COUNT(*)
        FROM task_events e
        WHERE e.task_id = t.id
    ) AS event_count,
    CASE
        WHEN (
            SELECT MIN(e.created_at) FROM task_events e
            WHERE e.task_id = t.id AND e.event_type = 'claimed'
        ) IS NOT NULL AND (
            SELECT MIN(e.created_at) FROM task_events e
            WHERE e.task_id = t.id AND e.event_type = 'submitted_review'
        ) IS NOT NULL THEN
            ROUND(
                (
                    julianday((SELECT MIN(e.created_at) FROM task_events e WHERE e.task_id = t.id AND e.event_type = 'submitted_review'))
                    - julianday((SELECT MIN(e.created_at) FROM task_events e WHERE e.task_id = t.id AND e.event_type = 'claimed'))
                ) * 24.0,
                2
            )
    END AS dev_hours,
    CASE
        WHEN t.completed_at IS NOT NULL AND (
            SELECT MAX(e.created_at) FROM task_events e
            WHERE e.task_id = t.id AND e.event_type = 'submitted_review'
        ) IS NOT NULL THEN
            ROUND(
                (
                    julianday(t.completed_at)
                    - julianday((SELECT MAX(e.created_at) FROM task_events e WHERE e.task_id = t.id AND e.event_type = 'submitted_review'))
                ) * 24.0,
                2
            )
    END AS review_hours,
    CASE
        WHEN t.completed_at IS NOT NULL THEN
            ROUND((julianday(t.completed_at) - julianday(t.created_at)) * 24.0, 2)
    END AS lead_hours
FROM tasks t;

DROP VIEW IF EXISTS v_task_ready_queue;
CREATE VIEW v_task_ready_queue AS
SELECT
    t.id,
    t.project_key,
    t.priority,
    t.title,
    (
        SELECT COUNT(*) FROM task_dependencies d WHERE d.task_id = t.id
    ) AS deps_total,
    (
        SELECT COUNT(*)
        FROM task_dependencies d
        JOIN tasks dep ON dep.id = d.depends_on_id
        WHERE d.task_id = t.id AND dep.status IN ('done', 'monitoring')
    ) AS deps_done,
    CASE
        WHEN (
            SELECT COUNT(*) FROM task_dependencies d WHERE d.task_id = t.id
        ) = (
            SELECT COUNT(*)
            FROM task_dependencies d
            JOIN tasks dep ON dep.id = d.depends_on_id
            WHERE d.task_id = t.id AND dep.status IN ('done', 'monitoring')
        ) THEN 1 ELSE 0
    END AS deps_satisfied
FROM tasks t
WHERE t.status = 'ready';
"""


def now_local() -> dt.datetime:
    return dt.datetime.now().astimezone()


def now_iso() -> str:
    return now_local().isoformat(timespec="seconds")


def open_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def _migrate_existing_schema(conn: sqlite3.Connection) -> None:
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "tasks" in tables:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "owner_role" not in cols:
            with write_tx(conn):
                conn.execute("ALTER TABLE tasks ADD COLUMN owner_role TEXT")
            cols.add("owner_role")
        if "pinned" not in cols:
            with write_tx(conn):
                conn.execute("ALTER TABLE tasks ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
            cols.add("pinned")
        if "job_key" not in cols:
            with write_tx(conn):
                conn.execute("ALTER TABLE tasks ADD COLUMN job_key TEXT")
            cols.add("job_key")

        # SQLite needs a table rebuild to extend the status CHECK constraint.
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
        if "'archived'" not in sql or "'monitoring'" not in sql or "CHECK (pinned IN (0, 1))" not in sql:
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                with write_tx(conn):
                    conn.execute("DROP VIEW IF EXISTS v_task_metrics")
                    conn.execute("DROP VIEW IF EXISTS v_task_ready_queue")
                    conn.execute(TASK_SCHEMA.replace("tasks (", "tasks_new ("))
                    names = ", ".join(
                        r["name"]
                        for r in conn.execute("PRAGMA table_info(tasks_new)")
                        if r["name"] in cols
                    )
                    conn.execute(f"INSERT INTO tasks_new ({names}) SELECT {names} FROM tasks")
                    conn.execute("UPDATE tasks_new SET pinned = 1 WHERE status = 'monitoring'")
                    conn.execute("DROP TABLE tasks")
                    conn.execute("ALTER TABLE tasks_new RENAME TO tasks")
                    if conn.execute("PRAGMA foreign_key_check").fetchone():
                        raise sqlite3.IntegrityError("Invalid task references during migration")
            finally:
                conn.execute("PRAGMA foreign_keys=ON")


def init_db(paths: HubPaths) -> sqlite3.Connection:
    paths.ensure_dirs()
    conn = open_connection(paths.db_path)
    _migrate_existing_schema(conn)
    conn.executescript(SCHEMA_SQL)
    ts = now_iso()
    defaults = {
        "schema_version": SCHEMA_VERSION,
        "machine_id": f"{socket.gethostname().lower()}-{uuid.uuid4().hex[:8]}",
        "hostname": socket.gethostname(),
        "os": platform.system(),
        "default_lease_minutes": "45",
        "stale_idle_minutes": "15",
    }
    with write_tx(conn):
        for k, v in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO hub_meta(key, value, updated_at) VALUES (?, ?, ?)",
                (k, v, ts),
            )
        conn.execute(
            "INSERT INTO hub_meta(key, value, updated_at) VALUES ('schema_version', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (SCHEMA_VERSION, ts),
        )
    return conn


@contextlib.contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
