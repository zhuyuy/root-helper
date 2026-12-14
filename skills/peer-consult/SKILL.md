---
name: peer-consult
description: Multi-agent task handoff, blackboard artifact sharing, and read-only cross-CLI peer consultation/review via root_helper (`brief`, `handoff`, `join`, `artifact`, `consult`). Use when collaborating across multiple coding agents (Antigravity, Claude Code, Codex, Gemini) on a `TASK-YYYYMMDD-NNN` ticket, taking over or reviewing a task in progress, or consulting another local coding CLI for design/code review and multi-turn debate.
---

# `peer-consult` — Multi-Agent Blackboard Relay & Cross-CLI Consultation

Use `root_helper` (run from the workspace or use its installed CLI, or override via `ROOT_HELPER_HOME` / `--home <HUB_DIR>`) to coordinate multiple agents around a **single `TASK-ID`**, a **single isolated Git worktree**, and an **out-of-repo task blackboard (`.local/tasks/<TASK-ID>/`)**.

## Core Rules

1. **One Exclusive Writer (`owner`), Many Read-Only Collaborators**:
   - Only the current `task.owner` may edit files in `worktree_path` or run mutating `git` commands.
   - Read-only reviewers/researchers attach with `join` (never mutating `worktree_path`).
   - Write ownership moves atomically via `handoff` (never create duplicate tickets for research/review/implementation of the same deliverable).
2. **Keep Intermediate Drafts Out of the Target Git Repo**:
   - Store research notes (`research.md`), implementation plans (`plan.md`), and review reports (`review-1.md`) in `.local/tasks/<TASK-ID>/` (via `artifact write` or direct file access to `artifact_dir`).
   - Never drop temporary markdown drafts or internal `TASK-YYYYMMDD-NNN` references inside `worktree_path`.

## Workflow 1: Recovering Context, Joining for Review, or Taking Over a Task

```powershell
# 1. Inspect full context, current writer, git diff summary, and blackboard artifacts
root-helper --home "<HUB_DIR>" brief <TASK-ID>

# 2a. Attach read-only (e.g. to review plan.md or code diff without stealing write lock)
root-helper --home "<HUB_DIR>" join <TASK-ID> --agent "<YOUR_AGENT_ID>" --role review
root-helper --home "<HUB_DIR>" artifact read <TASK-ID> plan.md
root-helper --home "<HUB_DIR>" artifact write <TASK-ID> review-1.md --content "<findings>" --actor "<YOUR_AGENT_ID>" --role review
root-helper --home "<HUB_DIR>" note <TASK-ID> --actor "<YOUR_AGENT_ID>" --role review --to "<WRITER_ID>" --verdict <approved|changes_requested|question> --artifact review-1.md --message "<concise verdict>"

# 2b. Take over or hand off write lock (attaches worktree on demand if prior phase was research-only)
root-helper --home "<HUB_DIR>" handoff <TASK-ID> --to "<NEXT_AGENT_ID>" --role implement --setup-worktree --branch "<type>/<concise-slug>" --artifact plan.md --message "<handoff instructions>"
```

## Workflow 2: Consulting Another Local CLI Without Leaving Your Session (`consult`)

When the user asks to have another agent/model review a plan or diff—or when you want a second opinion and multi-turn technical debate without giving up your write lock:

```powershell
# 1. Check which peer CLIs are available on this machine (claude, codex, gemini, acpx:<agent>, or custom .local/peers.json)
root-helper --home "<HUB_DIR>" peers

# 2. Round 1: Run a read-only consultation in the task's worktree (UTF-8 safe, auto-logs to hub.db and .local/tasks/<TASK-ID>/)
root-helper --home "<HUB_DIR>" consult <TASK-ID> --peer claude --role review --actor "<YOUR_AGENT_ID>" --artifact plan.md --question "Check transaction boundaries, edge cases, and backward compatibility."

# 3. Round 2+ (Optional): Follow up on the same thread (automatically resumes the peer's session_id)
root-helper --home "<HUB_DIR>" consult <TASK-ID> --peer claude --thread 1 --actor "<YOUR_AGENT_ID>" --question "Regarding point 2, confirm whether lazy migration handles existing rows safely."
```
