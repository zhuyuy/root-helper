import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from root_helper import environment_collect as probes
from root_helper.cli import main
from root_helper.config import get_hub_paths
from root_helper.environment import Environment, LEGACY
from root_helper.errors import HubError
from root_helper.service import HubService
from root_helper.web.server import create_server


def sample(day, **tools):
    return {"collected_at": f"2025-01-{day:02}T10:00:00+08:00", "platform": "Darwin",
            "release": "15", "architecture": "arm64", "source": "collect",
            "sections": {"tools": tools}, "warnings": []}


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.paths = get_hub_paths(str(self.tmp / "test"))
        self.env = Environment(self.paths)
        self.legacy = self.tmp / "dev-environment"
        (self.legacy / "inventory").mkdir(parents=True)
        (self.legacy / "inventory/snapshot.json").write_text(json.dumps({
            "collected_at": "2024-01-01T01:00:00+08:00", "architecture": "arm64",
            "versions": {"git": {"exit_code": 0, "stdout": "git version 2.1\n"}},
            "homebrew": {"formulae": {"exit_code": 0, "stdout": "sqlite 3.46.0\n"}},
            "process_path": ["private-value"],
        }))
        (self.legacy / "04-decisions-to-confirm.md").write_text(
            "| 项目 | 选择 | 备注 |\n| --- | --- | --- |\n| Python | uv | 保留旧项目 |\n", encoding="utf-8")
        (self.legacy / "scripts").mkdir()
        (self.legacy / "scripts/test.py").write_text("raise RuntimeError('do not execute')")

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = main(["--home", str(self.paths.root), "env", *map(str, args)])
        self.assertEqual(status, code, err.getvalue())
        return json.loads((err if code else out).getvalue())

    def test_history_compare_and_live_diff_without_write(self):
        self.assertEqual(self.cli("history")["history"], [])
        self.assertIn("env collect", self.cli("show", code=1)["error"])
        with patch.object(probes, "collect", side_effect=[
            sample(2, npm="1", git="2"), sample(3, git="3", uv="4"), sample(4, uv="4")]):
            old = self.cli("collect")["id"]
            new = self.cli("collect")["id"]
            self.assertEqual(self.cli("show")["id"], new)
            self.assertEqual(self.cli("show", old)["id"], old)
            diff = self.cli("diff", "--from", old, "--to", new)
            self.assertEqual([c["kind"] for c in diff["changes"]], ["changed", "removed", "added"])
            self.assertEqual(self.cli("diff")["changes"][0]["name"], "git")
            self.assertEqual([r["id"] for r in self.cli("history")["history"]], [new, old])
        self.assertIn("error", self.cli("show", "../bad", code=1))

    def test_update_decisions_and_export_without_snapshot(self):
        self.cli("decisions", "--set", "Python", "uv", "--note", "new")
        changed = self.cli("decisions", "--set", "Python", "uvx")
        self.assertEqual(changed["decisions"], [{"name": "Python", "decision": "uvx", "note": "new"}])
        target = self.tmp / "choices.zip"
        self.env.export(target)
        other = Environment(get_hub_paths(str(self.tmp / "other")))
        other.restore(target)
        self.assertEqual(other.decisions(), self.env.decisions())
        self.assertIn("error", self.cli("decisions", "--note", "missing", code=1))

    def test_legacy_runtimes_and_config_checksum(self):
        files = {"inventory/snapshot.json": json.dumps({
            "collected_at": "2024-03-01T12:00:00+00:00",
            "python": [{"label": "3.11", "info": {"version": "3.11.4 (test)"}}],
            "java": [{"path": "/example/openjdk/Contents/Home", "version": {
                "stderr": 'openjdk version "17.0.7"'}}],
        }).encode()}
        sections = probes.legacy_snapshot(files)["sections"]
        self.assertEqual(sections["pythons"], {"3.11": "3.11.4"})
        self.assertEqual(sections["jdks"], {"openjdk": "17.0.7"})
        files["configs/sources.json"] = b'[{"source":"/test/.zshrc","snapshot":"sample","sha256":"bad"}]'
        with self.assertRaises(HubError):
            probes.legacy_snapshot(files)

    def test_legacy_roundtrip_and_private_data(self):
        self.assertEqual(self.cli("import", self.legacy)["status"], "imported")
        self.assertEqual(self.cli("import", self.legacy)["status"], "unchanged")
        self.assertEqual(self.cli("decisions")["decisions"][0]["decision"], "uv")
        sections = self.cli("show")["sections"]
        self.assertEqual(sections["tools"], {"git": "git version 2.1"})
        self.assertEqual(sections["formulae"], {"sqlite": "3.46.0"})
        with patch.object(probes, "collect", return_value=sample(4, git="2")):
            self.env.collect()
        a, b = self.env.history()
        self.assertEqual(self.env.diff(b["id"], a["id"])["uncompared"], ["formulae"])
        self.assertEqual(self.env.restore(self.legacy)["status"], "unchanged")
        target = self.tmp / "env.zip"
        self.cli("export", "--output", target)
        self.assertIn("error", self.cli("export", "--output", target, code=1))
        env = Environment(get_hub_paths(str(self.tmp / "restored")))
        self.assertEqual(env.restore(target)["snapshots"], 2)
        self.assertEqual(env.dashboard(), self.env.dashboard())
        for src in self.legacy.rglob("*"):
            if src.is_file():
                self.assertEqual((env.root / LEGACY / src.relative_to(self.legacy)).read_bytes(), src.read_bytes())
        self.assertNotIn("private-value", json.dumps(env.dashboard()))
        self.assertNotIn("do not execute", json.dumps(env.dashboard()))

    def test_invalid_archive_or_conflict_leaves_destination_intact(self):
        self.env.restore(self.legacy)
        initial = self.env.history()
        (self.legacy / "README.md").write_text("different")
        with self.assertRaises(HubError):
            self.env.restore(self.legacy)
        self.assertEqual(initial, self.env.history())
        valid = self.tmp / "env.zip"
        self.env.export(valid)
        env = Environment(get_hub_paths(str(self.tmp / "empty")))
        for extra in ("../escape", "decisions.json", "C:/bad", "/absolute"):
            invalid = self.tmp / "invalid.zip"
            with zipfile.ZipFile(valid) as source, zipfile.ZipFile(invalid, "w") as changed:
                for name in source.namelist():
                    if name != extra:
                        changed.writestr(name, source.read(name))
                changed.writestr(extra, b"corrupt")
            with self.assertRaises(HubError):
                env.restore(invalid)
            self.assertFalse(env.root.exists())
        self.assertFalse((self.tmp / "escape").exists())

    def test_bad_legacy_and_tampered_snapshot(self):
        file = self.legacy / "inventory/snapshot.json"
        original = file.read_bytes()
        for bad in (b"{}", b"invalid", b'{"collected_at":"bad"}'):
            file.write_bytes(bad)
            with self.assertRaises(HubError):
                self.env.restore(self.legacy)
            self.assertFalse(self.env.root.exists())
        file.write_bytes(original)
        self.env.restore(self.legacy)
        snapshot, = self.env.snapshots.glob("*.json")
        snapshot.write_bytes(snapshot.read_bytes().replace(b"arm64", b"other"))
        with self.assertRaises(HubError):
            self.env.history()

    def test_generic_and_macos_probes(self):
        with patch.object(probes.shutil, "which", return_value=None), \
                patch.object(probes.platform, "system", return_value="ExampleOS"):
            self.assertEqual(probes.collect()["sections"], {"tools": {}})
        with patch.object(probes.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 1)):
            warnings = []
            self.assertIsNone(probes._probe(["test", "--version"], warnings))
            self.assertTrue(warnings)
        with patch.object(probes.platform, "system", return_value="Darwin"), \
                patch.object(probes.shutil, "which", return_value=None), \
                patch.object(probes, "PLATFORM_PROBES", {"Darwin": lambda s, w: s.update(configs={})}):
            self.assertIn("configs", probes.collect()["sections"])

    def test_web_is_read_only_and_restricted_to_snapshots(self):
        svc = HubService(self.paths)
        svc.init_hub()
        server = create_server(svc)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def get(path):
            with opener.open(base + path, timeout=5) as response:
                return response.read().decode()

        self.assertIn('data-view="environment"', get("/"))
        self.assertIn("loadEnvironment", get("/environment.js"))
        self.assertIn("#view-environment", get("/environment.css"))
        self.assertIsNone(json.loads(get("/api/environment"))["snapshot"])
        self.env.restore(self.legacy)
        key = self.env.show()["id"]
        with patch.object(probes, "collect", side_effect=AssertionError("web must not probe")):
            raw = get(f"/api/environment?id={key}&base={key}")
            self.assertEqual(json.loads(raw)["diff"]["changes"], [])
            self.assertNotIn("private-value", raw)
            with self.assertRaises(urllib.error.HTTPError) as err:
                get("/api/environment?id=../../bad")
            self.assertEqual(err.exception.code, 404)
        self.assertNotIn("private-value", svc.export_jsonl())
