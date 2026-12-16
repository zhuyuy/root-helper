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
from contextlib import contextmanager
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
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None
    return None


@contextmanager
def _server_lock(paths: HubPaths):
    # Serialize discovery, startup and stop across launcher processes.
    paths.local_dir.mkdir(parents=True, exist_ok=True)
    with (paths.local_dir / "serve.lock").open("ab") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _read_server(paths: HubPaths) -> Dict[str, Any]:
    try:
        state = json.loads((paths.local_dir / "serve-state.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def record_server(paths: HubPaths, host: str, port: int) -> None:
    _write_json(paths.local_dir / "serve-state.json",
                {"pid": os.getpid(), "host": host, "port": port, "url": f"http://{host}:{port}"})


def _server_status(paths: HubPaths, host: str, port: Optional[int]) -> Dict[str, Any]:
    url = f"http://{host}:{port}" if port else None
    health = _check_health(host, port) if port else None
    if not isinstance(health, dict) or health.get("root") != paths.root.as_posix():
        health = None
    return {"running": health is not None, "url": url, "pid": health.get("pid") if health else None,
            "health": health}


def manage_server(paths: HubPaths, args: argparse.Namespace) -> Dict[str, Any]:
    if args.status:
        state = _read_server(paths)
        if args.port:
            return _server_status(paths, args.host, args.port)
        return _server_status(paths, state.get("host", args.host), state.get("port"))
    with _server_lock(paths):
        return _start_or_stop(paths, args)


def _start_or_stop(paths: HubPaths, args: argparse.Namespace) -> Dict[str, Any]:
    state = _read_server(paths)
    host, port = state.get("host", args.host), state.get("port")
    tracked = _server_status(paths, host, port)

    if args.stop:
        current = _server_status(paths, args.host, args.port) if args.port else tracked
        if not current["running"]:
            return {"stopped": False, "still_listening": False}
        pid, url = current["pid"], current["url"]
        if not pid or state.get("pid") != pid or state.get("url") != url:
            raise HubError(f"{url} is not the tracked background server.")
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not _check_health(host, port, timeout=0.3):
                (paths.local_dir / "serve-state.json").unlink(missing_ok=True)
                return {"stopped": True, "pid": pid, "still_listening": False}
            time.sleep(0.15)
        raise HubError(f"Server still running at {url}.")

    current = tracked if tracked["running"] else _server_status(paths, args.host, args.port)
    suffix = f"/#{args.view}" if getattr(args, "view", None) else ""
    if current["running"]:
        if args.open:
            webbrowser.open(current["url"] + suffix)
        return {"status": "already_running", "url": current["url"], "pid": current["pid"]}

    cmd = [_python_bg_exe(), "-m", "root_helper", "--home", str(paths.root),
           "serve", "--host", args.host, "--port", str(args.port or 0), "--background-worker"]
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

    previous = state
    proc = subprocess.Popen(cmd, **popen_kwargs)
    for _ in range(80):  # Allow cold starts on busy hosts; exit on the first healthy response.
        time.sleep(0.15)
        state = _read_server(paths)
        if state and state != previous:
            current = _server_status(paths, state["host"], state["port"])
            if current["running"] and current["pid"] == state["pid"]:
                if args.open:
                    webbrowser.open(state["url"] + suffix)
                return {"status": "started", **state}
        if proc.poll() is not None:
            break
    if proc.poll() is None:
        proc.terminate()
    requested = f" on port {args.port}" if args.port else ""
    raise HubError(f"Server spawned (pid {proc.pid}) but did not respond{requested}.")
