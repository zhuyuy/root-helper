import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from root_helper import background, environment_collect as probes, releases, update
from root_helper.cli import build_parser
from root_helper.config import get_hub_paths
from root_helper.errors import HubError
from root_helper.web.server import create_server
from root_helper.workspace import sync_dashboard_launcher


def metadata(version="1.10.0"):
    name = f"root_helper-{version}-py3-none-any.whl"
    return {"tag_name": "v" + version, "draft": False, "prerelease": False,
            "assets": [{"name": name, "state": "uploaded", "size": 4,
                        "digest": "sha256:" + hashlib.sha256(b"mock").hexdigest(),
                        "browser_download_url": f"{releases.RELEASES}/download/v{version}/{name}"}]}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def check(self, obj):
        with patch.object(releases, "_read", return_value=json.dumps(obj).encode()):
            return releases.check_release()

    @patch.object(releases, "__version__", "1.9.9")
    def test_version_order_and_download(self):
        for version in ("1.8.0", "1.9.9"):
            self.assertFalse(self.check(metadata(version))["update_available"])
        result = self.check(metadata())
        self.assertTrue(result["update_available"])
        for corrupt in (b"bad", b"evil"):
            with patch.object(releases, "_read", return_value=corrupt), self.assertRaises(HubError):
                releases.download(result, self.root)
        self.assertFalse(list(self.root.iterdir()))
        with patch.object(releases, "_read", return_value=b"mock"):
            self.assertEqual(releases.download(result, self.root).read_bytes(), b"mock")

    def test_reject_invalid_release(self):
        for change in ({"draft": True}, {"prerelease": True}, {"assets": []},
                       {"tag_name": "v1.0.0-rc1"}, {"assets": metadata()["assets"] * 2}):
            with self.assertRaises(HubError):
                self.check({**metadata(), **change})
        for field, value in (("browser_download_url", "https://example.org"), ("size", 0),
                             ("state", "starter"), ("digest", None), ("digest", "md5:00")):
            obj = metadata()
            obj["assets"][0][field] = value
            with self.assertRaises(HubError):
                self.check(obj)

    def test_noop_never_builds_or_stops_server(self):
        paths = get_hub_paths(str(self.root))
        paths.ensure_dirs()
        paths.db_path.touch()
        runtime = self.root / ".runtime"
        with patch.object(sys, "prefix", str(runtime)), \
                patch.object(update, "__file__", str(runtime / "update.py")), \
                patch.object(update, "check_release", return_value={"update_available": False}), \
                patch.object(update, "_build") as build, patch.object(update, "manage_server") as server:
            runtime.mkdir()
            self.assertFalse(update.update_workspace(Mock(paths=paths))["updated"])
            build.assert_not_called()
            server.assert_not_called()

    def test_launcher_preserves_existing_file(self):
        paths = get_hub_paths(str(self.root))
        launcher = sync_dashboard_launcher(paths, requested=True)
        self.assertIn(b"serve --background --open", launcher.read_bytes())
        if os.name != "nt":
            self.assertTrue(os.access(launcher, os.X_OK))
            self.assertNotIn(b"\r", launcher.read_bytes())
        launcher.write_bytes(b"custom")
        sync_dashboard_launcher(paths, requested=True)
        self.assertEqual(launcher.read_bytes(), b"custom")

    def test_dashboard_bind_never_blocks_on_reverse_dns(self):
        with patch("socket.getfqdn", side_effect=AssertionError("unexpected DNS lookup")):
            with create_server(Mock()) as server:
                self.assertEqual(server.server_name, "127.0.0.1")
                self.assertGreater(server.server_port, 0)

    def test_open_existing_environment_view(self):
        args = build_parser().parse_args(["serve", "--background", "--open", "--view", "environment"])
        running = {"running": True, "url": "http://127.0.0.1:5555", "pid": 1}
        with patch.object(background, "_server_status", return_value=running), \
                patch.object(background.webbrowser, "open") as browser:
            background.manage_server(get_hub_paths(str(self.root)), args)
            browser.assert_called_once_with(running["url"] + "/#environment")

    def test_linux_packages_and_config(self):
        (self.root / ".bashrc").write_text("private")
        with patch.object(Path, "home", return_value=self.root), \
                patch.object(probes.platform, "system", return_value="Linux"), \
                patch.object(probes.platform, "freedesktop_os_release", return_value={"NAME": "Example"}), \
                patch.object(probes, "_python_versions", return_value={}), \
                patch.object(probes.shutil, "which", side_effect=lambda n: n if n == "dpkg-query" else None), \
                patch.object(probes, "_probe", return_value="pkg 2 installed\nold 1 config-files"):
            snap = probes.collect()
        self.assertEqual(snap["sections"]["dpkg-query"], {"pkg": "2"})
        self.assertIn(".bashrc", snap["sections"]["configs"])
        self.assertNotIn("private", json.dumps(snap))

    def test_windows_registry_and_python(self):
        with patch.object(probes.platform, "system", return_value="Windows"), \
                patch.object(Path, "home", return_value=self.root), \
                patch.dict(sys.modules, {"winreg": Mock()}), \
                patch.object(probes, "_registry_versions", side_effect=[{"Editor": "1"}, {"3.13": "3.13.2"}]), \
                patch.object(probes.shutil, "which", side_effect=lambda n: n if n == "python" else None), \
                patch.object(probes, "_probe", return_value="Python 3.13.2"):
            snap = probes.collect()
        self.assertEqual(snap["sections"]["tools"]["python3"], "Python 3.13.2")
        self.assertEqual(snap["sections"]["applications"], {"Editor": "1"})
        self.assertIn("3.13", snap["sections"]["pythons"])
