from __future__ import annotations

import datetime as dt
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from root_helper.config import get_hub_paths
from root_helper.migrate_legacy import migrate_legacy_root
from root_helper.service import HubError, HubService
from root_helper.web.server import create_server


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)


class RootHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.hub_dir = self.tmp_root / "hub"
        self.hub_dir.mkdir()
        self.repo_dir = self.tmp_root / "demo-repo"
        _init_git_repo(self.repo_dir)
        self.svc = HubService(get_hub_paths(str(self.hub_dir)))
        self.svc.init_hub()
        self.svc.upsert_project(
            key="demo",
            local_path=str(self.repo_dir),
            aliases=["DemoApp", "demo-alias"],
            forge="gitlab",
            target_branch="main",
            verify_commands=["git diff --check"],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unregistered_project_blocks_and_personal_task_is_ready(self) -> None:
        blocked = self.svc.create_task(title="Unknown repo task", project="unknown-repo", task_type="code")
        self.assertEqual(blocked["task"]["status"], "blocked")
        self.assertIsNone(blocked["task"]["project_key"])

        unblocked = self.svc.unblock_task(blocked["task"]["id"], project="DemoApp", note="bound")
        self.assertEqual(unblocked["task"]["status"], "ready")
        self.assertEqual(unblocked["task"]["project_key"], "demo")

        personal = self.svc.create_task(
            title="Architecture review with team",
            task_type="personal",
            epic="Q4 Planning",
            tags=["review", "architecture"],
        )
        self.assertEqual(personal["task"]["status"], "ready")
        self.assertIsNone(personal["task"]["project_key"])
        self.assertEqual(personal["task"]["epic"], "Q4 Planning")
        self.assertEqual(personal["task"]["tags"], ["review", "architecture"])

    def test_full_lifecycle_worktree_branch_guard_and_rework(self) -> None:
        t1 = self.svc.create_task(title="First task", project="demo", priority="P0")["task"]
        t2 = self.svc.create_task(
            title="Dependent task", project="demo", priority="P0", depends_on=[t1["id"]]
        )["task"]

        # Dependent task cannot be claimed before t1 is done
        with self.assertRaises(HubError):
            self.svc.claim_task(task_id=t2["id"], agent="worker-1")

        # Claim t1 with isolated git worktree & semantic branch
        claimed = self.svc.claim_task(
            task_id=t1["id"],
            agent="worker-1",
            setup_worktree=True,
            branch="feat/first-task",
        )
        self.assertTrue(claimed["claimed"])
        self.assertEqual(claimed["task"]["status"], "active")
        self.assertEqual(claimed["task"]["branch"], "feat/first-task")
        wt_path = Path(claimed["task"]["worktree_path"])
        self.assertTrue(wt_path.exists())

        # An independent task in the same project is eligible while t1 is active.
        t3 = self.svc.create_task(title="Concurrent task", project="demo")["task"]
        next_res = self.svc.claim_task(pick_next=True, agent="worker-2")
        self.assertEqual(next_res["task"]["id"], t3["id"])

        # Reject internal branch leak on review
        with self.assertRaises(HubError):
            self.svc.submit_review(
                t1["id"], mr_url="https://gitlab.example/demo/-/merge_requests/1", branch=f"local/{t1['id']}"
            )

        # Submit valid review
        rev = self.svc.submit_review(
            t1["id"],
            mr_url="https://gitlab.example/demo/-/merge_requests/1",
            branch="feat/first-task",
            summary="Implemented first feature",
            agent="worker-1",
        )
        self.assertEqual(rev["task"]["status"], "review")

        # Rework increments rework_count and preserves branch/MR
        rew = self.svc.rework_task(t1["id"], feedback="Add edge case test", actor="human")
        self.assertEqual(rew["task"]["status"], "ready")
        self.assertEqual(rew["task"]["rework_count"], 1)
        self.assertEqual(rew["task"]["mr_url"], "https://gitlab.example/demo/-/merge_requests/1")

        # Re-claim, re-submit, and auto-archive via tick --check-mr
        self.svc.claim_task(task_id=t1["id"], agent="worker-1")
        self.svc.submit_review(
            t1["id"],
            mr_url="https://gitlab.example/demo/-/merge_requests/1",
            branch="feat/first-task",
            summary="Added edge case tests",
            agent="worker-1",
        )

        with mock.patch(
            "root_helper.service.check_mr_status",
            return_value=(True, "merged", "2000-01-07T12:00:00+08:00", "abcdef123456"),
        ):
            tick_res = self.svc.tick(check_mr=True)

        self.assertEqual(len(tick_res["auto_merged"]), 1)
        self.assertEqual(tick_res["auto_merged"][0]["id"], t1["id"])
        self.assertFalse(wt_path.exists())

        # Now t2's dependency is satisfied and claim --next picks t2
        nxt = self.svc.claim_task(pick_next=True, agent="worker-2")
        self.assertTrue(nxt["claimed"])
        self.assertEqual(nxt["task"]["id"], t2["id"])

        # Reap expired lease on t2 via tick
        past = (dt.datetime.now().astimezone() - dt.timedelta(minutes=60)).isoformat(timespec="seconds")
        with self.svc._conn() as conn:
            conn.execute("UPDATE tasks SET lease_until = ? WHERE id = ?", (past, t2["id"]))
        reap_res = self.svc.tick(check_mr=False)
        self.assertIn(t2["id"], reap_res["recovered_stale"])
        self.assertEqual(self.svc.get_task(t2["id"])["task"]["status"], "ready")
        self.assertEqual(self.svc.get_task(t3["id"])["task"]["status"], "active")

    def test_metrics_export_import_and_legacy_migration(self) -> None:
        t = self.svc.create_task(
            title="Weekly deliverable",
            project="demo",
            epic="Core Platform",
            tags=["sqlite", "kanban"],
        )["task"]
        self.svc.claim_task(task_id=t["id"], agent="worker-1")
        self.svc.submit_review(
            t["id"],
            mr_url="https://gitlab.example/demo/-/merge_requests/9",
            branch="feat/weekly-deliverable",
            summary="Shipped SQLite + Kanban",
        )
        self.svc.complete_task(t["id"], summary="Shipped SQLite + Kanban")

        for period in ("daily", "weekly", "monthly", "quarterly", "yearly", "all"):
            m = self.svc.get_metrics(period=period)
            self.assertEqual(m["totals"]["completed"], 1)
            self.assertEqual(m["totals"]["mr_merged"], 1)
            self.assertEqual(m["breakdowns"]["completed_by_epic"]["Core Platform"], 1)
            self.assertEqual(m["breakdowns"]["completed_by_tag"]["sqlite"], 1)

        # Export -> fresh hub -> idempotent import
        exported = self.svc.export_jsonl()
        hub2 = HubService(get_hub_paths(str(self.tmp_root / "hub2")))
        res1 = hub2.import_jsonl(exported)
        res2 = hub2.import_jsonl(exported)
        self.assertEqual(res1["imported"]["tasks"], 1)
        self.assertEqual(res2["imported"]["events"], 0)  # Deduplicated on second import
        self.assertEqual(hub2.get_task(t["id"])["task"]["epic"], "Core Platform")

        # Legacy markdown migration
        leg_dir = self.tmp_root / "legacy"
        (leg_dir / "tasks" / "done" / "2000-01").mkdir(parents=True)
        (leg_dir / "projects.json").write_text(
            json.dumps(
                {
                    "projects": {
                        "demo-app": {
                            "path": str(self.repo_dir),
                            "aliases": ["demo-alias"],
                            "vcs": "git",
                            "forge": "gitlab",
                            "target_branch": "main",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (leg_dir / "tasks" / "done" / "2000-01" / "TASK-20000104-001.md").write_text(
            "---\n"
            "id: TASK-20000104-001\n"
            'title: "Legacy task"\n'
            "project: demo-alias\n"
            "type: code\n"
            "priority: P1\n"
            "status: done\n"
            "created_at: \"2000-01-04T10:00:00+08:00\"\n"
            "updated_at: \"2000-01-04T11:00:00+08:00\"\n"
            "---\n\n"
            "## 需求背景与验收标准\nLegacy body\n\n"
            "## 执行日志与交付摘要\n"
            "- `2000-01-04T10:00:00+08:00` [tester] 创建任务\n"
            "- `2000-01-04T11:00:00+08:00` [tester] 任务审阅完成并归档至 done。 备注：全部通过\n",
            encoding="utf-8",
        )
        hub3 = HubService(get_hub_paths(str(self.tmp_root / "hub3")))
        mig = migrate_legacy_root(
            hub3,
            projects_file=leg_dir / "projects.json",
            tasks_dir=leg_dir / "tasks",
        )
        self.assertEqual(mig["projects"], 1)
        self.assertEqual(mig["tasks"], 1)
        self.assertEqual(mig["events"], 2)
        self.assertEqual(hub3.get_task("TASK-20000104-001")["task"]["project_key"], "demo-app")

    def test_web_kanban_http_api(self) -> None:
        server = create_server(self.svc, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # Index HTML
            with urllib.request.urlopen(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn("root-helper", html)
                self.assertNotIn("focus-console", html)
                card = html.split("function renderCard(t)", 1)[1].split("</article>", 1)[0]
                badges = card.split('<div class="badges">', 1)[1].split("</div>", 1)[0]
                self.assertIn("t.project_key", badges)
                self.assertIn("t.epic", badges)
                self.assertNotIn("t.tags", badges)
                self.assertNotIn("t.type", badges)

            # Create task via Web API
            req = urllib.request.Request(
                f"{base}/api/tasks",
                data=json.dumps(
                    {
                        "title": "Created in Web Kanban",
                        "project_key": "demo",
                        "type": "code",
                        "priority": "P0",
                        "epic": "WebUI",
                        "tags": ["ui", "kanban"],
                        "description": "End-to-end test from browser API",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                created = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 201)
                tid = created["task"]["id"]
                self.assertEqual(created["task"]["source"], "web")

            # Patch metadata
            req = urllib.request.Request(
                f"{base}/api/tasks/{tid}",
                data=json.dumps({"summary": "Done via Web UI"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="PATCH",
            )
            with urllib.request.urlopen(req) as resp:
                updated = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(updated["task"]["summary"], "Done via Web UI")

            # Action: done
            req = urllib.request.Request(
                f"{base}/api/tasks/{tid}/action",
                data=json.dumps({"action": "done", "note": "Shipped"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                done_res = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(done_res["task"]["status"], "done")

            # Metrics API
            with urllib.request.urlopen(f"{base}/api/metrics?period=weekly") as resp:
                metrics = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(metrics["totals"]["completed"], 1)

            # Export API
            with urllib.request.urlopen(f"{base}/api/export") as resp:
                ndjson = resp.read().decode("utf-8")
                self.assertIn(tid, ndjson)
        finally:
            server.shutdown()
            server.server_close()

    def test_schema_v2_auto_migration_and_charter_reference(self) -> None:
        root_repo = Path(__file__).resolve().parent.parent
        self.assertTrue((root_repo / "AGENTS.md").is_file())
        claude_md = (root_repo / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertEqual(claude_md.strip(), "@AGENTS.md")

        v2_hub = self.tmp_root / "v2-hub"
        v2_db = v2_hub / ".local" / "hub.db"
        v2_db.parent.mkdir(parents=True)
        import sqlite3

        conn = sqlite3.connect(str(v2_db))
        conn.executescript(
            """
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY,
                uid TEXT NOT NULL UNIQUE,
                project_key TEXT,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL DEFAULT 'code',
                priority TEXT NOT NULL DEFAULT 'P1',
                status TEXT NOT NULL DEFAULT 'ready',
                epic TEXT,
                tags_json TEXT NOT NULL DEFAULT '[]',
                owner TEXT,
                claimed_at TEXT,
                lease_until TEXT,
                worktree_path TEXT,
                branch TEXT,
                mr_url TEXT,
                mr_merged_at TEXT,
                blocked_reason TEXT,
                summary TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'cli',
                rework_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            INSERT INTO tasks (id, uid, title, created_at, updated_at)
            VALUES ('TASK-20000101-001', 'u1', 'Pre-v3 task', '2000-01-01T10:00:00+08:00', '2000-01-01T10:00:00+08:00');
            """
        )
        conn.commit()
        conn.close()

        migrated_svc = HubService(get_hub_paths(str(v2_hub)))
        info = migrated_svc.init_hub()
        self.assertEqual(info["meta"]["schema_version"], "5")
        fetched = migrated_svc.get_task("TASK-20000101-001")["task"]
        self.assertEqual(fetched["title"], "Pre-v3 task")
        self.assertIsNone(fetched["owner_role"])
        self.assertFalse(fetched["pinned"])
        self.assertIsNone(fetched["job_key"])

    def test_multi_agent_blackboard_join_handoff_and_tick_protection(self) -> None:
        t = self.svc.create_task(title="Multi-agent feature", project="demo", priority="P0")["task"]
        tid = t["id"]

        # 1. Agent A claims for research without setting up git worktree
        c_res = self.svc.claim_task(task_id=tid, agent="antigravity", role="research")
        self.assertEqual(c_res["task"]["owner"], "antigravity")
        self.assertEqual(c_res["task"]["owner_role"], "research")
        self.assertIsNone(c_res["task"]["worktree_path"])

        # Write plan.md to out-of-repo blackboard
        w_art = self.svc.write_task_artifact(
            tid,
            name="plan.md",
            content="# Design Plan\n1. Add atomic handoff\n",
            actor="antigravity",
            role="plan",
            note="Initial architecture draft",
        )
        self.assertEqual(w_art["name"], "plan.md")

        # Path traversal guard
        with self.assertRaises(HubError):
            self.svc.read_task_artifact(tid, "../hub.db")
        with self.assertRaises(HubError):
            self.svc.write_task_artifact(tid, name=".hidden", content="nope")

        # Expired lease should NOT be reaped while blackboard directory was recently active
        past = (dt.datetime.now().astimezone() - dt.timedelta(minutes=60)).isoformat(timespec="seconds")
        with self.svc._conn() as conn:
            conn.execute("UPDATE tasks SET lease_until = ? WHERE id = ?", (past, tid))
        tick_busy = self.svc.tick(check_mr=False, idle_minutes=15)
        self.assertIn(tid, tick_busy["busy_expired_warnings"])
        self.assertEqual(self.svc.get_task(tid)["task"]["owner"], "antigravity")

        # 2. Agent B joins read-only for review without stealing write lock
        joined = self.svc.join_task(tid, agent="codex", role="review", note="Reviewing plan.md")
        self.assertTrue(joined["joined"])
        self.assertEqual(joined["collaboration"]["writer"]["owner"], "antigravity")
        self.svc.add_note(
            tid,
            actor="codex",
            role="review",
            to_actor="claude-code",
            verdict="approved",
            artifacts=["plan.md"],
            message="Plan looks solid, proceed to implementation.",
        )

        # 3. Agent C takes over write lock via handoff and attaches git worktree on demand
        ho = self.svc.handoff_task(
            tid,
            to_agent="claude-code",
            role="implement",
            artifacts=["plan.md"],
            message="Taking over implementation",
            setup_worktree=True,
            branch="feat/multi-agent-collab",
        )
        self.assertTrue(ho["handed_off"])
        self.assertEqual(ho["task"]["owner"], "claude-code")
        self.assertEqual(ho["task"]["owner_role"], "implement")
        wt_path = Path(ho["task"]["worktree_path"])
        self.assertTrue(wt_path.exists())

        # Target repo git working tree stays completely clean despite blackboard artifacts
        brief = self.svc.get_task_brief(tid)
        self.assertFalse(brief["worktree_git"]["dirty"])
        self.assertEqual(len(brief["collaboration"]["artifacts"]), 1)
        actors = [p["actor"] for p in brief["collaboration"]["participants"]]
        self.assertEqual(actors[0], "claude-code")
        self.assertIn("antigravity", actors)
        self.assertIn("codex", actors)

    def test_cross_cli_peer_consult_and_web_collab_endpoints(self) -> None:
        import sys

        # Configure a local deterministic mock peer CLI in .local/peers.json
        mock_peer_script = self.tmp_root / "mock_peer.py"
        mock_peer_script.write_text(
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = sys.stdin.read()\n"
            "sid = 'sess-round-1'\n"
            "if '--resume' in args:\n"
            "    idx = args.index('--resume')\n"
            "    sid = args[idx + 1]\n"
            "    reply = f'Follow-up confirmed on {sid}.\\nVERDICT: approved'\n"
            "else:\n"
            "    reply = f'Reviewed {len(prompt)} chars.\\nVERDICT: changes_requested'\n"
            "print(json.dumps({'result': reply, 'session_id': sid}))\n",
            encoding="utf-8",
        )
        self.svc.paths.peers_config_path.write_text(
            json.dumps(
                {
                    "mockpeer": {
                        "driver": "generic_json",
                        "command": [sys.executable, str(mock_peer_script)],
                        "args": ["--readonly"],
                        "resume_args": ["--resume", "{session_id}"],
                        "prompt_mode": "stdin",
                        "description": "Local test peer",
                    }
                }
            ),
            encoding="utf-8",
        )

        t = self.svc.create_task(title="Consult test task", project="demo")["task"]
        tid = t["id"]
        self.svc.claim_task(task_id=tid, agent="antigravity", role="plan")
        self.svc.write_task_artifact(tid, name="plan.md", content="中文方案内容 UTF-8 测试")

        # Round 1 consultation
        r1 = self.svc.consult_peer(
            tid,
            peer="mockpeer",
            role="review",
            actor="antigravity",
            artifacts=["plan.md"],
            question="请检查中文编码与并发安全性",
        )
        self.assertEqual(r1["thread"], 1)
        self.assertEqual(r1["round"], 1)
        self.assertEqual(r1["verdict"], "changes_requested")
        self.assertEqual(r1["peer_session_id"], "sess-round-1")
        self.assertTrue(Path(r1["artifact_path"]).exists())

        # Round 2 multi-turn continuation on thread 1
        r2 = self.svc.consult_peer(
            tid,
            peer="mockpeer",
            thread_id=1,
            actor="antigravity",
            question="已按意见补充锁边界，请复核",
        )
        self.assertEqual(r2["thread"], 1)
        self.assertEqual(r2["round"], 2)
        self.assertEqual(r2["verdict"], "approved")
        self.assertIn("sess-round-1", r2["reply"])

        # Verify Web API endpoints for brief, artifacts, peers, and handoff
        server = create_server(self.svc, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/api/peers") as resp:
                peers_data = json.loads(resp.read().decode("utf-8"))
                names = {p["name"]: p for p in peers_data["peers"]}
                self.assertTrue(names["mockpeer"]["available"])

            with urllib.request.urlopen(f"{base}/api/tasks/{tid}/brief") as resp:
                brief_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(brief_data["collaboration"]["artifacts"]), 3)

            with urllib.request.urlopen(f"{base}/api/tasks/{tid}/artifacts/plan.md") as resp:
                art_data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("中文方案内容", art_data["content"])

            req = urllib.request.Request(
                f"{base}/api/tasks/{tid}/action",
                data=json.dumps(
                    {
                        "action": "handoff",
                        "to_agent": "claude-code",
                        "role": "implement",
                        "artifacts": ["plan.md"],
                        "message": "Approved, go implement",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                ho_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ho_data["task"]["owner"], "claude-code")
                self.assertEqual(ho_data["task"]["owner_role"], "implement")
        finally:
            server.shutdown()
            server.server_close()

    def test_progressive_instructions_guides_sync_and_doctor(self) -> None:
        import io
        import re
        from contextlib import redirect_stderr, redirect_stdout

        from root_helper.cli import main

        ws = self.tmp_root / "progressive-ws"

        def run_cli(*args: str, expected_code: int = 0) -> dict:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(["--home", str(ws), *args])
            self.assertEqual(code, expected_code, err.getvalue() or out.getvalue())
            return json.loads((out if expected_code == 0 or out.getvalue() else err).getvalue())

        init_res = run_cli("init")
        expected_guides = [
            ".local/guides/capabilities.md",
            ".local/guides/collab.md",
            ".local/guides/environment.md",
            ".local/guides/ops.md",
            ".local/guides/reporting.md",
        ]
        for rel in ("AGENTS.md", "CLAUDE.md", *expected_guides):
            self.assertIn(rel, init_res["instructions"]["updated"])
            self.assertTrue((ws / rel).is_file(), f"Missing {rel}")

        agents_text = (ws / "AGENTS.md").read_text(encoding="utf-8")
        managed_block = agents_text.split("<!-- root-helper:begin -->\n", 1)[1].split(
            "\n<!-- root-helper:end -->", 1
        )[0]
        # Managed AGENTS.md block stays compact and points cleanly to every guide.
        self.assertLessEqual(len(managed_block.splitlines()), 70)
        self.assertNotIn("backup.jsonl", managed_block)
        self.assertNotIn("peers.json", managed_block)
        self.assertNotIn("严禁自动合入主干", managed_block)
        self.assertNotIn("严禁执行 `glab mr merge`", managed_block)
        self.assertIn("未经用户要求不自行合入主干", managed_block)
        self.assertIn("以用户指令为准", managed_block)
        linked_guides = sorted(set(re.findall(r"\(\.local/guides/[a-z0-9_-]+\.md\)", managed_block)))
        self.assertEqual(linked_guides, [f"({g})" for g in expected_guides])

        # Low-frequency details live in the managed on-demand guides.
        self.assertIn("peers.json", (ws / ".local/guides/collab.md").read_text(encoding="utf-8"))
        self.assertIn("pack:", (ws / ".local/guides/capabilities.md").read_text(encoding="utf-8"))
        self.assertIn("v_task_metrics", (ws / ".local/guides/reporting.md").read_text(encoding="utf-8"))
        self.assertIn("backup.jsonl", (ws / ".local/guides/ops.md").read_text(encoding="utf-8"))
        self.assertIn("job register", (ws / ".local/guides/ops.md").read_text(encoding="utf-8"))

        health_ok = run_cli("doctor")
        self.assertTrue(health_ok["ok"], health_ok["issues"])
        self.assertEqual(run_cli("sync")["instructions"]["updated"], [])

        # Simulate upgrading an older verbose AGENTS.md with personal rules + drifted guide.
        personal_rule = "- 提交评审前自查分支与验证结果"
        (ws / "AGENTS.md").write_text(
            "<!-- root-helper:begin -->\n# 旧版冗长规范\n<!-- root-helper:end -->\n\n"
            f"## 个人补充\n\n{personal_rule}\n",
            encoding="utf-8",
        )
        (ws / ".local/guides/reporting.md").unlink()

        drifted = run_cli("doctor", expected_code=1)
        self.assertFalse(drifted["ok"])
        self.assertTrue(any("AGENTS.md" in msg for msg in drifted["issues"]))
        self.assertTrue(any(".local/guides/reporting.md" in msg for msg in drifted["issues"]))

        synced = run_cli("sync")
        self.assertEqual(
            synced["instructions"]["updated"],
            ["AGENTS.md", ".local/guides/reporting.md"],
        )
        refreshed_agents = (ws / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("中低频能力按需索引", refreshed_agents)
        self.assertIn(personal_rule, refreshed_agents)
        self.assertNotIn("旧版冗长规范", refreshed_agents)
        self.assertTrue(run_cli("doctor")["ok"])

    def test_monitoring_lifecycle_pin_stickiness_job_link_and_tick_merge(self) -> None:
        job_dir = self.tmp_root / "job-def"
        job_dir.mkdir()
        (job_dir / "watch.py").write_text("# daemon\n", encoding="utf-8")
        (job_dir / "job.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "key": "bridge-daemon",
                    "title": "Local Bridge Daemon",
                    "scheduler": "cron",
                    "project_key": "demo",
                    "files": ["watch.py"],
                    "health_check": "http://127.0.0.1:9000/health",
                }
            ),
            encoding="utf-8",
        )
        self.svc.jobs.register(job_dir / "job.json")

        # Create a pinned task linked to a job, plus a downstream dependent task
        created = self.svc.create_task(
            title="Deploy local bridge daemon",
            project="demo",
            priority="P0",
            pinned=True,
            job_key="bridge-daemon",
        )
        tid = created["task"]["id"]
        self.assertTrue(created["task"]["pinned"])
        self.assertEqual(created["task"]["job_key"], "bridge-daemon")
        self.assertEqual(created["linked_job"]["title"], "Local Bridge Daemon")
        sentinel = self.svc.paths.task_artifact_dir(tid) / ".pin"
        self.assertTrue(sentinel.is_file())

        dep = self.svc.create_task(
            title="Downstream integration",
            project="demo",
            depends_on=[tid],
        )["task"]

        # Claim, attach worktree, submit review, then auto-merge via tick
        claimed = self.svc.claim_task(
            task_id=tid,
            agent="worker-1",
            setup_worktree=True,
            branch="feat/bridge-daemon",
        )
        wt_path = Path(claimed["task"]["worktree_path"])
        self.assertTrue(wt_path.exists())
        self.svc.submit_review(
            tid,
            mr_url="https://gitlab.example/demo/-/merge_requests/42",
            branch="feat/bridge-daemon",
            summary="Bridge daemon rolled out",
            agent="worker-1",
        )

        with mock.patch(
            "root_helper.service.check_mr_status",
            return_value=(True, "merged", "2000-02-01T10:00:00+08:00", "deadbeef1234"),
        ):
            tick_res = self.svc.tick(check_mr=True)

        # Pinned review task routes to 'monitoring' instead of 'done' on MR merge
        self.assertEqual(tick_res["auto_merged"][0]["target_status"], "monitoring")
        self.assertFalse(wt_path.exists())
        mon_detail = self.svc.get_task(tid)
        self.assertEqual(mon_detail["task"]["status"], "monitoring")
        self.assertTrue(mon_detail["task"]["pinned"])
        self.assertIsNone(mon_detail["task"]["owner"])
        self.assertIsNotNone(mon_detail["task"]["completed_at"])

        # Monitoring satisfies downstream dependencies, and claim --next picks dep (never monitoring)
        picked = self.svc.claim_task(pick_next=True, agent="worker-2")
        self.assertEqual(picked["task"]["id"], dep["id"])
        self.assertFalse(self.svc.claim_task(pick_next=True, agent="worker-3")["claimed"])

        # Unpinning is rejected while in monitoring
        with self.assertRaises(HubError):
            self.svc.update_task(tid, pinned=False)

        # Direct claim from monitoring -> active -> monitor without reopen
        reclaimed = self.svc.claim_task(task_id=tid, agent="worker-1", role="implement")
        self.assertEqual(reclaimed["task"]["status"], "active")
        back_to_mon = self.svc.monitor_task(tid, note="Expanded LAN subnet", actor="worker-1")
        self.assertEqual(back_to_mon["task"]["status"], "monitoring")

        # Metrics counts monitoring deliverables and exposes monitoring_tasks
        metrics = self.svc.get_metrics(period="all")
        self.assertEqual(metrics["totals"]["completed"], 1)
        self.assertEqual(metrics["totals"]["monitoring"], 1)
        self.assertEqual(metrics["monitoring_tasks"][0]["id"], tid)

        # Closing monitoring -> done keeps pinned=True by default until explicit unpin
        closed = self.svc.complete_task(tid, note="Retired service")
        self.assertEqual(closed["task"]["status"], "done")
        self.assertTrue(closed["task"]["pinned"])
        self.assertTrue(sentinel.is_file())

        # Export & import round-trips pinned + job_key + monitoring state
        mon2 = self.svc.create_task(
            title="Standing SLO monitor",
            project="demo",
            status="monitoring",
            job_key="bridge-daemon",
        )["task"]
        exported = self.svc.export_jsonl()
        hub_copy = HubService(get_hub_paths(str(self.tmp_root / "hub-mon-copy")))
        hub_copy.import_jsonl(exported)
        imported_mon = hub_copy.get_task(mon2["id"])["task"]
        self.assertEqual(imported_mon["status"], "monitoring")
        self.assertTrue(imported_mon["pinned"])
        self.assertEqual(imported_mon["job_key"], "bridge-daemon")
        self.assertTrue((hub_copy.paths.task_artifact_dir(mon2["id"]) / ".pin").is_file())

    def test_controlled_clean_and_heavy_artifact_filtering(self) -> None:
        from root_helper import update

        old_ts = "2000-01-01T10:00:00+08:00"

        def make_done_task(title: str, *, pinned: bool = False, aged: bool = True) -> str:
            tid = self.svc.create_task(title=title, project="demo", pinned=pinned)["task"]["id"]
            self.svc.write_task_artifact(tid, name="plan.md", content=f"# {title}\n")
            self.svc.complete_task(tid, summary=f"Summary for {title}")
            if aged:
                with self.svc._conn() as conn:
                    conn.execute(
                        "UPDATE tasks SET created_at=?, updated_at=?, completed_at=? WHERE id=?",
                        (old_ts, old_ts, old_ts, tid),
                    )
            return tid

        t_mon = self.svc.create_task(title="Active monitoring task", project="demo")["task"]["id"]
        self.svc.write_task_artifact(t_mon, name="notes.md", content="keep")
        self.svc.monitor_task(t_mon, summary="Watching")
        with self.svc._conn() as conn:
            conn.execute(
                "UPDATE tasks SET created_at=?, updated_at=?, completed_at=? WHERE id=?",
                (old_ts, old_ts, old_ts, t_mon),
            )

        t_pinned_done = make_done_task("Pinned done task", pinned=True, aged=True)
        t_job_dir = make_done_task("Done task with job.json", pinned=False, aged=True)
        (self.svc.paths.task_artifact_dir(t_job_dir) / "job.json").write_text("{}", encoding="utf-8")
        t_pid_dir = make_done_task("Done task with pid file", pinned=False, aged=True)
        priv_dir = self.svc.paths.task_artifact_dir(t_pid_dir) / "private"
        priv_dir.mkdir(parents=True, exist_ok=True)
        (priv_dir / "daemon.pid").write_text("1234", encoding="utf-8")
        t_recent_done = make_done_task("Recent done task", pinned=False, aged=False)
        t_cleanable = make_done_task("Disposable aged done task", pinned=False, aged=True)

        # Heavy nested dirs inside t_pinned_done should be ignored by artifact listing and self-update backup
        pinned_art_dir = self.svc.paths.task_artifact_dir(t_pinned_done)
        (pinned_art_dir / "node_modules" / "pkg").mkdir(parents=True)
        (pinned_art_dir / "node_modules" / "pkg" / "index.js").write_text("module.exports={}", encoding="utf-8")
        (pinned_art_dir / ".venv" / "lib").mkdir(parents=True)
        (pinned_art_dir / ".venv" / "lib" / "site.py").write_text("# venv", encoding="utf-8")
        (pinned_art_dir / "devkit" / ".git").mkdir(parents=True)
        (pinned_art_dir / "devkit" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (pinned_art_dir / "devkit" / "src.js").write_text("// nested repo file\n", encoding="utf-8")

        listed_names = [a["name"] for a in self.svc.list_task_artifacts(t_pinned_done)]
        self.assertEqual(listed_names, ["plan.md"])
        self.assertEqual(self.svc.get_task(t_pinned_done)["task"]["artifact_count"], 1)

        backup_dest = self.tmp_root / "backup-test"
        update._backup(self.svc.paths, backup_dest)
        self.assertTrue((backup_dest / "tasks" / t_pinned_done / "plan.md").is_file())
        self.assertTrue((backup_dest / "tasks" / t_pinned_done / "devkit" / "src.js").is_file())
        self.assertFalse((backup_dest / "tasks" / t_pinned_done / "node_modules").exists())
        self.assertFalse((backup_dest / "tasks" / t_pinned_done / ".venv").exists())

        # Dry-run clean previews only t_cleanable and does not delete files
        dry = self.svc.clean_artifacts(older_than_days=30, apply=False)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([c["task_id"] for c in dry["candidates"]], [t_cleanable])
        self.assertTrue(self.svc.paths.task_artifact_dir(t_cleanable).is_dir())
        reasons = {p["task_id"]: p["reason"] for p in dry["protected"]}
        self.assertEqual(reasons[t_mon], "status:monitoring")
        self.assertEqual(reasons[t_pinned_done], "pinned")
        self.assertEqual(reasons[t_job_dir], "contains_job_json")
        self.assertEqual(reasons[t_pid_dir], "contains_pid_file")
        self.assertEqual(reasons[t_recent_done], "within_retention_window")

        # Apply clean removes only t_cleanable directory while retaining DB record & summary
        applied = self.svc.clean_artifacts(older_than_days=30, apply=True)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["cleaned_count"], 1)
        self.assertFalse(self.svc.paths.task_artifact_dir(t_cleanable).exists())
        self.assertEqual(
            self.svc.get_task(t_cleanable)["task"]["summary"],
            "Summary for Disposable aged done task",
        )
        for kept in (t_mon, t_pinned_done, t_job_dir, t_pid_dir, t_recent_done):
            self.assertTrue(self.svc.paths.task_artifact_dir(kept).is_dir())

        # Explicit unpin makes t_pinned_done eligible once backdated
        self.svc.update_task(t_pinned_done, pinned=False)
        self.assertFalse((pinned_art_dir / ".pin").exists())
        with self.svc._conn() as conn:
            conn.execute(
                "UPDATE tasks SET updated_at=?, completed_at=? WHERE id=?",
                (old_ts, old_ts, t_pinned_done),
            )
        applied2 = self.svc.clean_artifacts(older_than_days=30, apply=True)
        self.assertEqual([c["task_id"] for c in applied2["candidates"]], [t_pinned_done])
        self.assertFalse(pinned_art_dir.exists())

        # Web Kanban HTTP endpoints for monitoring, pin/unpin, jobs, and clean
        server = create_server(self.svc, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            with urllib.request.urlopen(f"{base}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn('id="monitoring-zone"', html)
                self.assertIn("长期监测 / 常驻运行 (Monitoring)", html)

            req = urllib.request.Request(
                f"{base}/api/tasks/{t_recent_done}/action",
                data=json.dumps({"action": "monitor", "note": "Promoted via Web UI"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                mon_web = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(mon_web["task"]["status"], "monitoring")
                self.assertTrue(mon_web["task"]["pinned"])

            req = urllib.request.Request(
                f"{base}/api/clean",
                data=json.dumps({"older_than_days": 30, "apply": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                clean_web = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(clean_web["dry_run"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
