from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Dict, Optional

from .config import HubPaths
from .service import HubError, HubService


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def logged_tick(svc: HubService, *, check_mr: bool, idle_minutes: Optional[int]) -> Dict[str, Any]:
    try:
        result = svc.tick(check_mr=check_mr, idle_minutes=idle_minutes)
    except Exception as exc:
        _write_json(svc.paths.tick_log_path, {"returncode": 1, "stdout": "", "stderr": str(exc)})
        raise
    _write_json(svc.paths.tick_log_path, {
        "returncode": 0, "stdout": json.dumps(result, ensure_ascii=False, indent=2),
        "stderr": "", "result": result,
    })
    return result


def _python_bg_exe() -> str:
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "python.exe":
        pw = exe.with_name("pythonw.exe")
        if pw.exists():
            return str(pw)
    return str(exe)


def _check_health(host: str, port: int, timeout: float = 0.8) -> Optional[Dict[str, Any]]:
    url = f"http://{host}:{port}/api/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None
    return None


def manage_server(paths: HubPaths, args: argparse.Namespace) -> Dict[str, Any]:
    state_file = paths.local_dir / "serve-state.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    url = f"http://{args.host}:{args.port}"
    health = _check_health(args.host, args.port)
    pid = health.get("pid") if health else None
    if health and health.get("root") != paths.root.as_posix():
        raise HubError(f"{url} belongs to a different workspace.")
    if args.status:
        return {"running": health is not None, "url": url, "pid": pid, "health": health}
    if args.stop:
        if not health:
            return {"stopped": False, "still_listening": False}
        if not pid or state.get("pid") != pid or state.get("url") != url:
            raise HubError(f"{url} is not the tracked background server.")
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not _check_health(args.host, args.port, timeout=0.3):
                state_file.unlink(missing_ok=True)
                return {"stopped": True, "pid": pid, "still_listening": False}
            time.sleep(0.15)
        raise HubError(f"Server still running at {url}.")
    if health:
        if args.open:
            webbrowser.open(url)
        return {"status": "already_running", "url": url, "pid": pid}

    cmd = [_python_bg_exe(), "-m", "root_helper", "--home", str(paths.root),
           "serve", "--host", args.host, "--port", str(args.port)]
    popen_kwargs: Dict[str, Any] = {
        "cwd": str(Path(__file__).resolve().parent.parent),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        new_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | no_win | new_grp
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    for _ in range(25):
        time.sleep(0.15)
        health = _check_health(args.host, args.port, timeout=0.5)
        if health and health.get("root") == paths.root.as_posix() and health.get("pid"):
            break
    else:
        raise HubError(f"Server spawned (pid {proc.pid}) but did not respond at {url}.")
    # On Windows a virtual environment can launch Python through a redirector.
    state = {"pid": health["pid"], "host": args.host, "port": args.port, "url": url}
    _write_json(state_file, state)
    if args.open:
        webbrowser.open(url)
    return {"status": "started", **state}
