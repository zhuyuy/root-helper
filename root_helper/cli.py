from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

from . import __version__
from . import capability_cli, environment
from .config import get_hub_paths
from .migrate_legacy import migrate_legacy_root
from .peers import DEFAULT_PEER_TIMEOUT_SECONDS
from .service import (
    AGENT_ROLES,
    HubError,
    HubService,
    NOTE_VERDICTS,
    PERIOD_TYPES,
    TASK_PRIORITIES,
    TASK_STATUSES,
    TASK_TYPES,
)


def _ensure_utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _split_csv(val: Optional[str]) -> List[str]:
    if not val:
        return []
    return [x.strip() for x in val.split(",") if x.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="root-helper",
        description="root-helper — SQLite-backed personal & multi-agent task coordination hub.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--home",
        dest="home",
        help="Override hub root directory (defaults to ROOT_HELPER_HOME, COORD_ROOT, a .runtime workspace or the current directory).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    capability_cli.add_commands(sub)
    environment.add_commands(sub)

    sub.add_parser("init", help="Initialize workspace data, directories, instructions and local guides.")
    sync = sub.add_parser("sync", help="Refresh AGENTS.md, CLAUDE.md and local guides.")
    sync.add_argument("--launcher", action="store_true", help="Also create a desktop dashboard launcher.")
    sub.add_parser("doctor", help="Check workspace health without applying changes.")
    maintenance = sub.add_parser("self", help="Maintain the workspace installation.")
    actions = maintenance.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="Check the latest stable GitHub Release without installing it.")
    update = actions.add_parser("update", help="Back up and upgrade from the latest GitHub Release.")
    source = update.add_mutually_exclusive_group()
    source.add_argument("--wheel", type=Path, help="Install an explicitly trusted local wheel.")
    source.add_argument("--git", action="store_true", help="Build from the registered source repository.")

    jobs = sub.add_parser("job", help="Register and transfer long-running jobs.")
    job_sub = jobs.add_subparsers(dest="action", required=True)
    register = job_sub.add_parser("register", help="Register a JSON definition and its listed files.")
    register.add_argument("manifest", type=Path)
    register.add_argument("--replace", action="store_true")
    job_sub.add_parser("list").add_argument("--project")
    job_sub.add_parser("show").add_argument("key")
    job_export = job_sub.add_parser("export", help="Export one job with its files to ZIP.")
    job_export.add_argument("key")
    job_export.add_argument("--output", type=Path, required=True)
    job_import = job_sub.add_parser("import", help="Restore a job ZIP to this hub.")
    job_import.add_argument("file", type=Path)
    job_import.add_argument("--replace", action="store_true")

    # project
    sp_proj = sub.add_parser("project", help="Manage whitelisted target projects.")
    proj_sub = sp_proj.add_subparsers(dest="project_cmd", required=True)

    sp_plist = proj_sub.add_parser("list", help="List projects.")
    sp_plist.add_argument("--all", action="store_true", help="Include archived projects.")

    sp_padd = proj_sub.add_parser("add", help="Register or update a project.")
    sp_padd.add_argument("key", help="Short unique key (e.g. demo-app).")
    sp_padd.add_argument("--path", required=True, help="Absolute local path to repository.")
    sp_padd.add_argument("--display-name", help="Human-readable project display name.")
    sp_padd.add_argument("--aliases", default="", help="Comma-separated aliases.")
    sp_padd.add_argument("--vcs", choices=("git", "none"), default="git")
    sp_padd.add_argument("--forge", choices=("gitlab", "github", "none"), default="gitlab")
    sp_padd.add_argument("--remote-url", help="Override git remote URL (auto-detected if omitted).")
    sp_padd.add_argument("--target-branch", default="main")
    sp_padd.add_argument("--worktree-root", help="Custom git worktree directory.")
    sp_padd.add_argument("--verify-cmd", action="append", help="Verification command (repeatable).")
    sp_padd.add_argument("--notes", default="")
    sp_padd.add_argument("--no-check-path", action="store_true", help="Skip checking path existence.")

    sp_prem = proj_sub.add_parser("remove", help="Archive (or hard-delete if unused) a project.")
    sp_prem.add_argument("key")
    sp_prem.add_argument("--hard", action="store_true", help="Delete row if zero tasks reference it.")

    # add
    sp_add = sub.add_parser("add", help="Create a new task.")
    sp_add.add_argument("--title", required=True)
    sp_add.add_argument("--project", help="Project key or alias (optional for --type personal).")
    sp_add.add_argument("--type", default="code", choices=TASK_TYPES)
    sp_add.add_argument("--priority", default="P1", choices=TASK_PRIORITIES)
    sp_add.add_argument("--epic", help="Optional epic/theme grouping for reporting.")
    sp_add.add_argument("--tags", default="", help="Comma-separated tags.")
    sp_add.add_argument("--body", default="", help="Description & acceptance criteria.")
    sp_add.add_argument("--body-file", help="Read description from a UTF-8 file.")
    sp_add.add_argument("--depends-on", default="", help="Comma-separated prerequisite task IDs.")
    sp_add.add_argument("--branch", help="Optional semantic branch name.")
    sp_add.add_argument("--pin", action="store_true", help="Mark task as protected against blackboard cleanup.")
    sp_add.add_argument("--job", dest="job_key", help="Optional linked long-running job key.")
    sp_add.add_argument("--source", default="cli")
    sp_add.add_argument("--actor", default="human")
    sp_add.add_argument("--status", choices=TASK_STATUSES, help="Optional initial status override.")

    # list
    sp_list = sub.add_parser("list", help="List tasks with optional filters.")
    sp_list.add_argument("--status", help="Single or comma-separated statuses, or 'all'.")
    sp_list.add_argument("--project", help="Filter by project key or alias.")
    sp_list.add_argument("--type", choices=TASK_TYPES)
    sp_list.add_argument("--priority", choices=TASK_PRIORITIES)
    sp_list.add_argument("--epic")
    sp_list.add_argument("--tag")
    sp_list.add_argument("--job", dest="job_key", help="Filter by linked long-running job key.")
    sp_list.add_argument("--pinned", action="store_true", help="Only list pinned / protected tasks.")
    sp_list.add_argument("--query", help="Search title/description/id/branch/job.")
    sp_list.add_argument("--ready-only", action="store_true", help="Only ready tasks with satisfied deps.")
    sp_list.add_argument("--include-cancelled", action="store_true")
    sp_list.add_argument("--limit", type=int)

    # show
    sp_show = sub.add_parser("show", help="Show full task details and event timeline.")
    sp_show.add_argument("task_id")

    # update
    sp_upd = sub.add_parser("update", help="Update editable task metadata.")
    sp_upd.add_argument("task_id")
    sp_upd.add_argument("--title")
    sp_upd.add_argument("--project")
    sp_upd.add_argument("--type", choices=TASK_TYPES)
    sp_upd.add_argument("--priority", choices=TASK_PRIORITIES)
    sp_upd.add_argument("--epic")
    sp_upd.add_argument("--tags", help="Comma-separated tags (replaces existing).")
    sp_upd.add_argument("--body")
    sp_upd.add_argument("--summary")
    sp_upd.add_argument("--depends-on", help="Comma-separated dependency IDs (replaces existing).")
    sp_upd.add_argument("--job", dest="job_key", help="Linked long-running job key (pass '' to clear).")
    upd_pin = sp_upd.add_mutually_exclusive_group()
    upd_pin.add_argument("--pin", action="store_true", help="Enable long-term protection against cleanup.")
    upd_pin.add_argument("--unpin", action="store_true", help="Explicitly remove protection flag (requires non-monitoring status).")
    sp_upd.add_argument("--actor", default="human")

    # claim
    sp_claim = sub.add_parser("claim", help="Atomically claim a specific task or the next eligible one.")
    sp_claim.add_argument("task_id", nargs="?")
    sp_claim.add_argument("--next", action="store_true", help="Claim highest-priority eligible ready task.")
    sp_claim.add_argument("--agent", required=True, help="Unique agent/actor identifier.")
    sp_claim.add_argument("--role", choices=AGENT_ROLES, help="Collaborator role (research, plan, implement, review, verify).")
    sp_claim.add_argument("--setup-worktree", action="store_true", help="Create/attach isolated git worktree.")
    sp_claim.add_argument("--branch", help="Semantic git branch name (e.g. feat/..., fix/...).")
    sp_claim.add_argument("--lease-minutes", type=int)
    sp_claim.add_argument("--force", action="store_true", help="Bypass dependency check for explicit task.")

    # handoff
    sp_ho = sub.add_parser("handoff", help="Transfer or take over exclusive write lock on a task.")
    sp_ho.add_argument("task_id")
    sp_ho.add_argument("--to", dest="to_agent", required=True, help="Target agent receiving write lock.")
    sp_ho.add_argument("--from", dest="from_agent", help="Initiating agent/actor (defaults to current owner).")
    sp_ho.add_argument("--role", default="implement", choices=AGENT_ROLES)
    sp_ho.add_argument("--message", default="", help="Handoff brief or instructions for next agent.")
    sp_ho.add_argument("--artifact", default="", help="Comma-separated blackboard artifact filenames (e.g. plan.md).")
    sp_ho.add_argument("--setup-worktree", action="store_true", help="Create/attach isolated git worktree if absent.")
    sp_ho.add_argument("--branch", help="Semantic git branch name (e.g. feat/..., fix/...).")
    sp_ho.add_argument("--lease-minutes", type=int)

    # join
    sp_join = sub.add_parser("join", help="Attach to a task as a read-only collaborator and fetch context brief.")
    sp_join.add_argument("task_id")
    sp_join.add_argument("--agent", required=True, help="Collaborator agent identifier.")
    sp_join.add_argument("--role", default="review", choices=AGENT_ROLES)
    sp_join.add_argument("--note", default="", help="Optional note when joining.")

    # brief
    sp_brief = sub.add_parser("brief", help="Fetch high-signal task context, blackboard artifacts, and git status.")
    sp_brief.add_argument("task_id")

    # artifact
    sp_art = sub.add_parser("artifact", help="Manage task blackboard artifacts in .local/tasks/<TASK-ID>/.")
    art_sub = sp_art.add_subparsers(dest="artifact_cmd", required=True)
    art_sub.add_parser("list", help="List blackboard artifacts.").add_argument("task_id")
    sp_art_read = art_sub.add_parser("read", help="Read a blackboard artifact.")
    sp_art_read.add_argument("task_id")
    sp_art_read.add_argument("name")
    sp_art_write = art_sub.add_parser("write", help="Write a blackboard artifact.")
    sp_art_write.add_argument("task_id")
    sp_art_write.add_argument("name", help="Relative filename (e.g. plan.md, review-1.md).")
    sp_art_write.add_argument("--content", help="Inline text content.")
    sp_art_write.add_argument("--file", help="Read content from a UTF-8 file.")
    sp_art_write.add_argument("--actor", default="agent")
    sp_art_write.add_argument("--role", choices=AGENT_ROLES)
    sp_art_write.add_argument("--note", default="")

    # peers & consult
    sub.add_parser("peers", help="List built-in and .local/peers.json CLI peer configurations.")
    sp_con = sub.add_parser("consult", help="Invoke a peer CLI read-only on a task with multi-turn thread continuation.")
    sp_con.add_argument("task_id")
    sp_con.add_argument("--peer", required=True, help="Peer CLI name (claude, codex, gemini, acpx:<agent>, or custom).")
    sp_con.add_argument("--question", default="", help="Consultation prompt or follow-up question.")
    sp_con.add_argument("--role", default="review", choices=AGENT_ROLES)
    sp_con.add_argument("--actor", default="lead-agent", help="Requesting agent identifier.")
    sp_con.add_argument("--artifact", default="", help="Comma-separated blackboard artifacts to inline.")
    sp_con.add_argument("--prompt-file", help="Path to a markdown/text file to include.")
    sp_con.add_argument("--thread", type=int, help="Existing thread number for multi-turn session continuation.")
    sp_con.add_argument("--model", help="Optional model override flag passed to peer CLI.")
    sp_con.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_PEER_TIMEOUT_SECONDS,
        help="Subprocess timeout in seconds (default %(default)s).",
    )

    # heartbeat
    sp_hb = sub.add_parser("heartbeat", help="Extend an active task lease.")
    sp_hb.add_argument("task_id")
    sp_hb.add_argument("--agent")
    sp_hb.add_argument("--note")
    sp_hb.add_argument("--lease-minutes", type=int)

    # release
    sp_rel = sub.add_parser("release", help="Release an active task back to ready.")
    sp_rel.add_argument("task_id")
    sp_rel.add_argument("--agent")
    sp_rel.add_argument("--reason", default="")

    # block / unblock
    sp_blk = sub.add_parser("block", help="Mark a task as blocked awaiting human decision.")
    sp_blk.add_argument("task_id")
    sp_blk.add_argument("--reason", required=True)
    sp_blk.add_argument("--agent")

    sp_ublk = sub.add_parser("unblock", help="Unblock a task and return it to ready.")
    sp_ublk.add_argument("task_id")
    sp_ublk.add_argument("--project", help="Bind a registered project while unblocking.")
    sp_ublk.add_argument("--note", default="")
    sp_ublk.add_argument("--actor", default="human")

    # review
    sp_rev = sub.add_parser("review", help="Submit MR link & semantic branch and move task to review.")
    sp_rev.add_argument("task_id")
    sp_rev.add_argument("--mr-url", required=True)
    sp_rev.add_argument("--branch")
    sp_rev.add_argument("--summary", default="")
    sp_rev.add_argument("--agent")

    # rework
    sp_rew = sub.add_parser("rework", help="Send a task back to ready with review feedback.")
    sp_rew.add_argument("task_id")
    sp_rew.add_argument("--feedback", required=True)
    sp_rew.add_argument("--priority", choices=TASK_PRIORITIES)
    sp_rew.add_argument("--actor", default="human")

    # monitor
    sp_mon = sub.add_parser(
        "monitor",
        help="Move a task into long-term monitoring (releases write lock and enables pin protection).",
    )
    sp_mon.add_argument("task_id")
    sp_mon.add_argument("--note", default="")
    sp_mon.add_argument("--summary")
    sp_mon.add_argument("--job", dest="job_key", help="Optional linked long-running job key.")
    sp_mon.add_argument("--cleanup-worktree", action="store_true")
    sp_mon.add_argument("--force-cleanup", action="store_true")
    sp_mon.add_argument("--actor", default="human")

    # done
    sp_done = sub.add_parser("done", help="Mark a task done and optionally clean up worktree.")
    sp_done.add_argument("task_id")
    sp_done.add_argument("--note", default="")
    sp_done.add_argument("--summary")
    sp_done.add_argument("--cleanup-worktree", action="store_true")
    sp_done.add_argument("--force-cleanup", action="store_true")
    sp_done.add_argument(
        "--unpin",
        action="store_true",
        help="Explicitly remove pin protection when closing task (retained by default).",
    )
    sp_done.add_argument("--actor", default="human")

    # cancel / reopen / note
    sp_can = sub.add_parser("cancel", help="Cancel a task.")
    sp_can.add_argument("task_id")
    sp_can.add_argument("--reason", default="")
    sp_can.add_argument("--cleanup-worktree", action="store_true")
    sp_can.add_argument("--force-cleanup", action="store_true")
    sp_can.add_argument("--actor", default="human")

    sp_reop = sub.add_parser("reopen", help="Reopen a done/cancelled/blocked task to ready.")
    sp_reop.add_argument("task_id")
    sp_reop.add_argument("--note", default="")
    sp_reop.add_argument("--actor", default="human")

    sp_note = sub.add_parser("note", help="Append a structured collaboration note to a task.")
    sp_note.add_argument("task_id")
    sp_note.add_argument("--message", required=True)
    sp_note.add_argument("--actor", default="human")
    sp_note.add_argument("--role", choices=AGENT_ROLES)
    sp_note.add_argument("--to", dest="to_actor", help="Optional recipient agent/actor.")
    sp_note.add_argument("--verdict", choices=NOTE_VERDICTS)
    sp_note.add_argument("--artifact", default="", help="Comma-separated referenced blackboard artifact filenames.")

    # tick
    sp_tick = sub.add_parser("tick", help="Reclaim expired leases and auto-sync merged MRs.")
    sp_tick.add_argument("--no-check-mr", action="store_true", help="Skip remote MR merge checks.")
    sp_tick.add_argument("--idle-minutes", type=int)
    sp_tick.add_argument("--log", action="store_true", help="Write the scheduler result to .local/tick-last.json.")

    # clean
    sp_clean = sub.add_parser(
        "clean",
        help="Preview or clean aged blackboard directories for unpinned done/cancelled tasks.",
    )
    sp_clean.add_argument(
        "--older-than",
        dest="older_than_days",
        type=int,
        default=30,
        help="Minimum days since completion/update before cleanup eligibility (default: %(default)s).",
    )
    sp_clean.add_argument(
        "--apply",
        action="store_true",
        help="Delete eligible blackboard directories (defaults to dry-run preview).",
    )
    sp_clean.add_argument(
        "--exclude-cancelled",
        action="store_true",
        help="Keep cancelled task blackboards.",
    )
    sp_clean.add_argument("--actor", default="human")

    # metrics
    sp_met = sub.add_parser("metrics", help="Return structured metrics JSON for period reporting.")
    sp_met.add_argument("--period", default="weekly", choices=PERIOD_TYPES)
    sp_met.add_argument("--date", help="Reference date/key (YYYY-MM-DD, YYYY-Www, YYYY-MM, YYYY-Qn, YYYY).")
    sp_met.add_argument("--project")
    sp_met.add_argument("--epic")

    # export / import
    sp_exp = sub.add_parser("export", help="Export hub data to portable JSONL.")
    sp_exp.add_argument("--output", help="Write to file path instead of stdout.")

    sp_imp = sub.add_parser("import", help="Import portable JSONL snapshot into hub.db.")
    sp_imp.add_argument("file", help="Path to JSONL file.")
    sp_imp.add_argument("--replace", action="store_true", help="Replace conflicting long-running job definitions.")
    sp_imp.add_argument("--skip-projects", action="store_true", help="Keep local project definitions while importing the other records.")

    # migrate-legacy
    sp_mig = sub.add_parser("migrate-legacy", help="Import legacy tasks/*.md and projects.json into SQLite.")
    sp_mig.add_argument("--projects-file", help="Override projects.json path.")
    sp_mig.add_argument("--tasks-dir", help="Override tasks/ directory path.")

    # serve
    sp_srv = sub.add_parser("serve", help="Start the local lightweight Web Kanban server.")
    sp_srv.add_argument("--host", default="127.0.0.1")
    sp_srv.add_argument("--port", type=int, help="Listen port (default: choose a free port).")
    sp_srv.add_argument("--open", action="store_true", help="Open browser automatically.")
    sp_srv.add_argument("--view", choices=("kanban", "metrics", "projects", "capabilities", "environment"),
                        help="Open this dashboard tab with --open.")
    mode = sp_srv.add_mutually_exclusive_group()
    mode.add_argument("--background", action="store_true", help="Start a background server.")
    mode.add_argument("--status", action="store_true", help="Check the background server.")
    mode.add_argument("--stop", action="store_true", help="Stop the background server.")
    mode.add_argument("--background-worker", action="store_true", help=argparse.SUPPRESS)

    return p


def _dispatch(args: argparse.Namespace, svc: HubService) -> Any:
    cmd = args.cmd

    if cmd == "env":
        return environment.dispatch(args, svc.paths)

    if cmd == "capability":
        return capability_cli.dispatch(args, svc.capabilities)

    if cmd in ("init", "sync", "doctor"):
        from .workspace import doctor, sync_dashboard_launcher, sync_instructions

        if cmd == "doctor":
            return doctor(svc.paths)
        result = svc.init_hub() if cmd == "init" else {}
        result["instructions"] = sync_instructions(svc.paths)
        if launcher := sync_dashboard_launcher(svc.paths, requested=getattr(args, "launcher", False)):
            result["launcher"] = launcher.name
        return result

    if cmd == "self":
        from .update import update_workspace

        if args.action == "check":
            from .releases import check_release

            return check_release()
        return update_workspace(svc, args.wheel, from_git=args.git)

    if cmd == "project":
        if args.project_cmd == "list":
            return {"projects": svc.list_projects(include_archived=args.all)}
        if args.project_cmd == "add":
            proj = svc.upsert_project(
                key=args.key,
                local_path=args.path,
                display_name=args.display_name,
                aliases=_split_csv(args.aliases),
                vcs=args.vcs,
                forge=args.forge,
                remote_url=args.remote_url,
                target_branch=args.target_branch,
                worktree_root=args.worktree_root,
                verify_commands=args.verify_cmd or [],
                notes=args.notes,
                validate_path_exists=not args.no_check_path,
            )
            return {"project": proj}
        if args.project_cmd == "remove":
            return svc.remove_project(args.key, hard=args.hard)

    if cmd == "add":
        body = args.body or ""
        if args.body_file:
            body = Path(args.body_file).read_text(encoding="utf-8")
        return svc.create_task(
            title=args.title,
            project=args.project,
            description=body,
            task_type=args.type,
            priority=args.priority,
            epic=args.epic,
            tags=_split_csv(args.tags),
            depends_on=_split_csv(args.depends_on),
            branch=args.branch,
            pinned=args.pin,
            job_key=args.job_key,
            source=args.source,
            actor=args.actor,
            status=args.status,
        )

    if cmd == "list":
        return svc.list_tasks(
            status=args.status,
            project=args.project,
            task_type=args.type,
            priority=args.priority,
            epic=args.epic,
            tag=args.tag,
            job_key=args.job_key,
            pinned_only=args.pinned,
            query=args.query,
            ready_only=args.ready_only,
            include_cancelled=args.include_cancelled,
            limit=args.limit,
        )

    if cmd == "show":
        return svc.get_task(args.task_id)

    if cmd == "update":
        pinned_flag = True if args.pin else (False if args.unpin else None)
        return svc.update_task(
            args.task_id,
            title=args.title,
            description=args.body,
            project=args.project,
            task_type=args.type,
            priority=args.priority,
            epic=args.epic,
            tags=_split_csv(args.tags) if args.tags is not None else None,
            summary=args.summary,
            depends_on=_split_csv(args.depends_on) if args.depends_on is not None else None,
            pinned=pinned_flag,
            job_key=args.job_key,
            actor=args.actor,
        )

    if cmd == "claim":
        return svc.claim_task(
            task_id=args.task_id,
            pick_next=args.next,
            agent=args.agent,
            role=args.role,
            setup_worktree=args.setup_worktree,
            branch=args.branch,
            lease_minutes=args.lease_minutes,
            force=args.force,
        )

    if cmd == "handoff":
        return svc.handoff_task(
            args.task_id,
            to_agent=args.to_agent,
            from_agent=args.from_agent,
            role=args.role,
            message=args.message,
            artifacts=_split_csv(args.artifact),
            setup_worktree=args.setup_worktree,
            branch=args.branch,
            lease_minutes=args.lease_minutes,
        )

    if cmd == "join":
        return svc.join_task(
            args.task_id,
            agent=args.agent,
            role=args.role,
            note=args.note,
        )

    if cmd == "brief":
        return svc.get_task_brief(args.task_id)

    if cmd == "artifact":
        if args.artifact_cmd == "list":
            return {
                "task_id": args.task_id.strip().upper(),
                "artifacts": svc.list_task_artifacts(args.task_id),
            }
        if args.artifact_cmd == "read":
            return svc.read_task_artifact(args.task_id, args.name)
        if args.artifact_cmd == "write":
            if args.file:
                content = Path(args.file).expanduser().resolve().read_text(encoding="utf-8")
            elif args.content is not None:
                content = args.content
            else:
                content = sys.stdin.read()
            return svc.write_task_artifact(
                args.task_id,
                name=args.name,
                content=content,
                actor=args.actor,
                role=args.role,
                note=args.note,
            )

    if cmd == "peers":
        return svc.list_peers()

    if cmd == "consult":
        return svc.consult_peer(
            args.task_id,
            peer=args.peer,
            question=args.question,
            role=args.role,
            actor=args.actor,
            artifacts=_split_csv(args.artifact),
            prompt_file=args.prompt_file,
            thread_id=args.thread,
            model=args.model,
            timeout_seconds=args.timeout,
        )

    if cmd == "heartbeat":
        return svc.heartbeat(
            args.task_id,
            agent=args.agent,
            note=args.note,
            lease_minutes=args.lease_minutes,
        )

    if cmd == "release":
        return svc.release_task(args.task_id, agent=args.agent, reason=args.reason)

    if cmd == "block":
        return svc.block_task(args.task_id, reason=args.reason, agent=args.agent)

    if cmd == "unblock":
        return svc.unblock_task(
            args.task_id, project=args.project, note=args.note, actor=args.actor
        )

    if cmd == "review":
        return svc.submit_review(
            args.task_id,
            mr_url=args.mr_url,
            branch=args.branch,
            summary=args.summary,
            agent=args.agent,
        )

    if cmd == "rework":
        return svc.rework_task(
            args.task_id, feedback=args.feedback, priority=args.priority, actor=args.actor
        )

    if cmd == "monitor":
        return svc.monitor_task(
            args.task_id,
            note=args.note,
            summary=args.summary,
            job_key=args.job_key,
            cleanup_worktree=args.cleanup_worktree,
            force_cleanup=args.force_cleanup,
            actor=args.actor,
        )

    if cmd == "done":
        return svc.complete_task(
            args.task_id,
            note=args.note,
            summary=args.summary,
            cleanup_worktree=args.cleanup_worktree,
            force_cleanup=args.force_cleanup,
            unpin=args.unpin,
            actor=args.actor,
        )

    if cmd == "cancel":
        return svc.cancel_task(
            args.task_id,
            reason=args.reason,
            actor=args.actor,
            cleanup_worktree=args.cleanup_worktree,
            force_cleanup=args.force_cleanup,
        )

    if cmd == "reopen":
        return svc.reopen_task(args.task_id, note=args.note, actor=args.actor)

    if cmd == "note":
        return svc.add_note(
            args.task_id,
            message=args.message,
            actor=args.actor,
            role=args.role,
            to_actor=args.to_actor,
            verdict=args.verdict,
            artifacts=_split_csv(args.artifact),
        )

    if cmd == "tick":
        if args.log:
            from .background import logged_tick

            return logged_tick(svc, check_mr=not args.no_check_mr, idle_minutes=args.idle_minutes)
        return svc.tick(check_mr=not args.no_check_mr, idle_minutes=args.idle_minutes)

    if cmd == "clean":
        return svc.clean_artifacts(
            older_than_days=args.older_than_days,
            apply=args.apply,
            include_cancelled=not args.exclude_cancelled,
            actor=args.actor,
        )

    if cmd == "metrics":
        return svc.get_metrics(
            period=args.period, ref_date=args.date, project=args.project, epic=args.epic
        )

    if cmd == "job":
        if args.action == "register":
            return svc.jobs.register(args.manifest, args.replace)
        if args.action == "list":
            return svc.jobs.list(args.project)
        if args.action == "show":
            return svc.jobs.show(args.key)
        if args.action == "export":
            return svc.jobs.export(args.key, args.output)
        if args.action == "import":
            return svc.jobs.import_bundle(args.file, args.replace)

    if cmd == "export":
        jsonl = svc.export_jsonl()
        if args.output:
            out_path = Path(args.output).expanduser().resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(jsonl, encoding="utf-8")
            return {"exported_to": str(out_path).replace("\\", "/"), "bytes": len(jsonl.encode("utf-8"))}
        sys.stdout.write(jsonl)
        return None

    if cmd == "import":
        raw = Path(args.file).expanduser().resolve().read_text(encoding="utf-8")
        return svc.import_jsonl(raw, include_projects=not args.skip_projects, replace_jobs=args.replace)

    if cmd == "migrate-legacy":
        return migrate_legacy_root(
            svc,
            projects_file=Path(args.projects_file) if args.projects_file else None,
            tasks_dir=Path(args.tasks_dir) if args.tasks_dir else None,
        )

    if cmd == "serve":
        if args.view and (not args.open or args.status or args.stop):
            raise HubError("--view 请搭配 serve --open 使用。")
        if args.background or args.status or args.stop:
            from .background import manage_server

            return manage_server(svc.paths, args)
        from .web.server import run_server

        run_server(svc, host=args.host, port=args.port or 0, open_browser=args.open,
                   background=args.background_worker, view=args.view)
        return None

    raise HubError(f"Unknown command: {cmd}")


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    svc = HubService(get_hub_paths(args.home))
    try:
        result = _dispatch(args, svc)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if args.cmd == "doctor" and not result["ok"] else 0
    except HubError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return exc.code
    except Exception as exc:
        print(json.dumps({"error": f"Unexpected error: {exc}"}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
