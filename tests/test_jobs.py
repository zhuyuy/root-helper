import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from root_helper.cli import main


class PortableJobsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "source"
        self.dst = self.root / "destination"
        self.script = self.root / "scripts" / "rotate.py"
        self.script.parent.mkdir()
        self.script.write_bytes(b"# rotate\n")
        self.spec = {"version": 1, "key": "rotate", "title": "Rotate logs", "scheduler": "cron",
                     "project_key": "tools", "files": ["scripts/rotate.py"]}
        self.definition = self.root / "job.json"
        self.definition.write_text(json.dumps(self.spec), encoding="utf-8")
        self.archive = self.root / "rotate.zip"

    def cli(self, home, *args, success=True):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--home", str(home), *map(str, args)])
        if not success:
            self.assertNotEqual(code, 0)
            return json.loads(err.getvalue())["error"]
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_snapshot_then_bundle_and_repeated_import(self):
        self.cli(self.src, "job", "register", self.definition)
        self.assertEqual(len(self.cli(self.src, "job", "list", "--project", "tools")["jobs"]), 1)
        self.cli(self.src, "job", "export", "rotate", "--output", self.archive)
        snapshot = self.root / "hub.jsonl"
        self.cli(self.src, "export", "--output", snapshot)
        for expected in (1, 0):
            self.assertEqual(self.cli(self.dst, "import", snapshot)["imported"]["jobs"], expected)
        self.assertIsNone(self.cli(self.dst, "job", "show", "rotate")["files_dir"])
        self.assertIn("metadata", self.cli(self.dst, "job", "export", "rotate", "--output", self.archive,
                                           success=False))
        for expected_added in (1, 0):
            result = self.cli(self.dst, "job", "import", self.archive)
            self.assertEqual(result["status"], "unchanged")
            self.assertEqual(result["files_added"], expected_added)
            self.assertEqual((Path(result["files_dir"]) / "scripts/rotate.py").read_bytes(),
                             self.script.read_bytes())
        self.assertEqual(len(self.cli(self.dst, "job", "list")["jobs"]), 1)
        self.assertEqual(len(list((self.dst / ".local/job-files").iterdir())), 1)

    def test_import_conflicts_and_replacement(self):
        self.cli(self.src, "job", "register", self.definition)
        self.cli(self.src, "job", "export", "rotate", "--output", self.archive)
        self.assertEqual(self.cli(self.dst, "job", "import", self.archive)["status"], "created")
        self.script.write_bytes(b"# changed\n")
        self.assertIn("--replace", self.cli(self.src, "job", "register", self.definition, success=False))
        self.cli(self.src, "job", "register", self.definition, "--replace")
        self.cli(self.src, "job", "export", "rotate", "--output", self.archive)
        self.assertIn("--replace", self.cli(self.dst, "job", "import", self.archive, success=False))
        result = self.cli(self.dst, "job", "import", self.archive, "--replace")
        self.assertEqual(result["status"], "replaced")
        self.assertEqual((Path(result["files_dir"]) / "scripts/rotate.py").read_bytes(), self.script.read_bytes())

    def test_snapshot_job_conflict_is_atomic(self):
        self.cli(self.dst, "job", "register", self.definition)
        spec = self.cli(self.dst, "job", "show", "rotate")["job"]
        incoming = [dict(spec, key="another"), dict(spec, title="Changed")]
        snapshot = self.root / "conflict.jsonl"
        snapshot.write_text("".join(json.dumps({"kind": "job", "data": item}) + "\n"
                                    for item in incoming), encoding="utf-8")
        self.assertIn("--replace", self.cli(self.dst, "import", snapshot, success=False))
        self.assertEqual(len(self.cli(self.dst, "job", "list")["jobs"]), 1)
        self.assertEqual(self.cli(self.dst, "import", snapshot, "--replace")["imported"]["jobs"], 2)
        self.assertEqual(self.cli(self.dst, "import", snapshot)["imported"]["jobs"], 0)

    def test_bundle_integrity_and_metadata_only_job(self):
        self.spec["files"] = []
        self.definition.write_text(json.dumps(self.spec), encoding="utf-8")
        self.cli(self.src, "job", "register", self.definition)
        self.cli(self.src, "job", "export", "rotate", "--output", self.archive)
        self.assertEqual(self.cli(self.dst, "job", "import", self.archive)["status"], "created")
        with zipfile.ZipFile(self.archive, "w") as bundle:
            self.spec["files"] = {"data": hashlib.sha256(b"correct").hexdigest()}
            bundle.writestr("manifest.json", json.dumps(self.spec))
            bundle.writestr("files/data", b"corrupted")
        self.assertIn("Checksum", self.cli(self.dst, "job", "import", self.archive, "--replace", success=False))
        self.assertEqual(self.cli(self.dst, "job", "show", "rotate")["job"]["files"], {})
