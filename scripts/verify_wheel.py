"""Exercise the exact release wheel away from the source tree on every runner."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
import venv
from pathlib import Path


def main(dist):
    wheel, = dist.resolve().glob("root_helper-*-py3-none-any.whl")
    checksum, name = (dist / "SHA256SUMS").read_text(encoding="ascii").split()
    assert name == wheel.name and checksum == hashlib.sha256(wheel.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="demo hub ") as folder:
        home = Path(folder)
        runtime = home / ".runtime"
        venv.create(runtime, with_pip=True)
        windows = os.name == "nt"
        python = runtime / ("Scripts/python.exe" if windows else "bin/python")
        tool = python.parent / ("root-helper.exe" if windows else "root-helper")
        subprocess.run([python, "-I", "-m", "pip", "install", "--no-index", "--no-deps", wheel],
                       cwd=home, check=True)

        def run(*args):
            raw = subprocess.check_output([tool, "--home", home, *args], cwd=home, timeout=150)
            return json.loads(raw)

        run("init")
        health = run("doctor")
        assert health["ok"] and health["version"] == name.split("-")[1]
        assert run("sync")["instructions"]["updated"] == []
        run("env", "collect")
        assert run("env", "history")["history"]
        run("env", "export", "--output", home / "test.zip")
        try:
            url = run("serve", "--background")["url"]
            assert run("serve", "--status")["running"]
            result = run("self", "update", "--wheel", wheel)
            assert result["health"]["ok"] and result["server"]["url"] == url
            assert (Path(result["backup"]) / "environment/snapshots").is_dir()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url + "/api/environment", timeout=8) as response:
                assert json.load(response)["snapshot"]["platform"]
            assert run("doctor")["ok"]
        finally:
            run("serve", "--stop")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
