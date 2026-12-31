from __future__ import annotations

import json
import os
import socketserver
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .. import __version__
from ..environment import Environment
from ..service import HubError, HubService

STATIC_DIR = Path(__file__).resolve().parent / "static"


class DashboardServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer resolves the host with getfqdn() before serving. A stalled
        # reverse lookup on macOS can exhaust the background startup deadline.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def create_server(service: HubService, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    index_html_path = STATIC_DIR / "index.html"

    class HubRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, data: Any) -> None:
            payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, payload, "application/json; charset=utf-8")

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            if length > 10 * 1024 * 1024:
                raise HubError("Request payload too large.", http_status=413)
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise HubError(f"Invalid JSON payload: {exc}", http_status=400) from exc
            if not isinstance(data, dict):
                raise HubError("JSON body must be an object.", http_status=400)
            return data

        def _parse_url(self) -> Tuple[str, Dict[str, str]]:
            parsed = urllib.parse.urlsplit(self.path)
            qs = {
                k: vals[-1]
                for k, vals in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()
                if vals
            }
            return parsed.path.rstrip("/") or "/", qs

        def _handle_safe(self, fn: Any) -> None:
            try:
                fn()
            except HubError as exc:
                self._send_json(exc.http_status, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_GET(self) -> None:
            def _run() -> None:
                path, qs = self._parse_url()
                if path in ("/", "/index.html"):
                    html = index_html_path.read_bytes()
                    self._send_bytes(HTTPStatus.OK, html, "text/html; charset=utf-8")
                    return

                if path in ("/capabilities.js", "/capabilities.css", "/environment.js", "/environment.css"):
                    mime = "text/javascript" if path.endswith(".js") else "text/css"
                    self._send_bytes(HTTPStatus.OK, (STATIC_DIR / path[1:]).read_bytes(), mime + "; charset=utf-8")
                    return

                if path == "/api/environment":
                    if self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise HubError("环境档案仅允许本机读取。", http_status=403)
                    data = Environment(service.paths).dashboard(qs.get("id"), qs.get("base"))
                    self._send_json(HTTPStatus.OK, data)
                    return

                if path == "/api/capabilities":
                    data = service.capabilities.catalog(**{k: qs.get(k) for k in ("group", "project", "task")})
                    self._send_json(HTTPStatus.OK, data)
                    return

                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok", "pid": os.getpid(), "version": __version__, **service.init_hub()})
                    return

                if path == "/api/peers":
                    self._send_json(HTTPStatus.OK, service.list_peers())
                    return

                if path == "/api/projects":
                    include_all = qs.get("all") in ("1", "true", "yes")
                    self._send_json(
                        HTTPStatus.OK,
                        {"projects": service.list_projects(include_archived=include_all)},
                    )
                    return

                if path == "/api/jobs":
                    self._send_json(
                        HTTPStatus.OK,
                        service.jobs.list(project=qs.get("project") or None),
                    )
                    return

                if path.startswith("/api/jobs/"):
                    job_key = urllib.parse.unquote(path[len("/api/jobs/") :])
                    self._send_json(HTTPStatus.OK, service.jobs.show(job_key))
                    return

                if path == "/api/tasks":
                    res = service.list_tasks(
                        status=qs.get("status") or None,
                        project=qs.get("project") or None,
                        task_type=qs.get("type") or None,
                        priority=qs.get("priority") or None,
                        epic=qs.get("epic") or None,
                        tag=qs.get("tag") or None,
                        job_key=qs.get("job") or None,
                        pinned_only=qs.get("pinned") in ("1", "true"),
                        query=qs.get("query") or None,
                        ready_only=qs.get("ready_only") in ("1", "true"),
                        include_cancelled=qs.get("include_cancelled") in ("1", "true"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path.startswith("/api/tasks/"):
                    tail = path[len("/api/tasks/") :]
                    parts = [urllib.parse.unquote(p) for p in tail.split("/") if p]
                    if len(parts) == 1:
                        self._send_json(HTTPStatus.OK, service.get_task(parts[0]))
                        return
                    if len(parts) == 2 and parts[1] == "brief":
                        self._send_json(HTTPStatus.OK, service.get_task_brief(parts[0]))
                        return
                    if len(parts) == 2 and parts[1] == "artifacts":
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "task_id": parts[0].strip().upper(),
                                "artifacts": service.list_task_artifacts(parts[0]),
                            },
                        )
                        return
                    if len(parts) >= 3 and parts[1] == "artifacts":
                        rel_name = "/".join(parts[2:])
                        self._send_json(
                            HTTPStatus.OK, service.read_task_artifact(parts[0], rel_name)
                        )
                        return

                if path == "/api/metrics":
                    res = service.get_metrics(
                        period=qs.get("period") or "weekly",
                        ref_date=qs.get("date") or None,
                        project=qs.get("project") or None,
                        epic=qs.get("epic") or None,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/export":
                    jsonl = service.export_jsonl().encode("utf-8")
                    self._send_bytes(
                        HTTPStatus.OK,
                        jsonl,
                        "application/x-ndjson; charset=utf-8",
                        extra_headers={
                            "Content-Disposition": 'attachment; filename="root-helper-snapshot.jsonl"'
                        },
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

            self._handle_safe(_run)

        def do_POST(self) -> None:
            def _run() -> None:
                path, _ = self._parse_url()
                body = self._read_json_body()
                if path == "/api/capabilities":
                    registry = service.capabilities
                    action = body.get("action")
                    if action == "scan":
                        res = registry.scan()
                    elif action == "group":
                        res = registry.group(body.get("name", ""), body.get("projects"), remove=body.get("remove") is True)
                    elif action == "set":
                        scope = {k: body.get(k) for k in ("group", "project", "task")}
                        res = registry.set_mode(body.get("keys"), body.get("mode"), **scope)
                    elif action == "prefer":
                        res = registry.source(body.get("key"), body.get("source"), action)
                    elif action == "sync":
                        res = registry.sync()
                    else:
                        raise HubError("Unknown capability action.")
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/projects":
                    proj = service.upsert_project(
                        key=str(body.get("key") or ""),
                        local_path=str(body.get("local_path") or ""),
                        display_name=body.get("display_name"),
                        aliases=body.get("aliases") or [],
                        vcs=str(body.get("vcs") or "git"),
                        forge=str(body.get("forge") or "gitlab"),
                        remote_url=body.get("remote_url"),
                        target_branch=str(body.get("target_branch") or "main"),
                        worktree_root=body.get("worktree_root") or None,
                        verify_commands=body.get("verify_commands") or [],
                        notes=str(body.get("notes") or ""),
                        archived=bool(body.get("archived", False)),
                        validate_path_exists=not bool(body.get("skip_path_check", False)),
                    )
                    self._send_json(HTTPStatus.CREATED, {"project": proj})
                    return

                if path == "/api/tasks":
                    res = service.create_task(
                        title=str(body.get("title") or ""),
                        project=body.get("project_key") or body.get("project") or None,
                        description=str(body.get("description") or ""),
                        task_type=str(body.get("type") or "code"),
                        priority=str(body.get("priority") or "P1"),
                        epic=body.get("epic") or None,
                        tags=body.get("tags") or [],
                        depends_on=body.get("depends_on") or [],
                        branch=body.get("branch") or None,
                        pinned=bool(body.get("pinned", False)),
                        job_key=body.get("job_key") or None,
                        source="web",
                        actor=str(body.get("actor") or "human"),
                        status=body.get("status") or None,
                    )
                    self._send_json(HTTPStatus.CREATED, res)
                    return

                if path.startswith("/api/tasks/") and path.endswith("/action"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") : -len("/action")])
                    action = str(body.get("action") or "").strip().lower()
                    actor = str(body.get("actor") or "human")
                    if action == "block":
                        res = service.block_task(
                            task_id, reason=str(body.get("reason") or ""), agent=actor
                        )
                    elif action == "unblock":
                        res = service.unblock_task(
                            task_id,
                            project=body.get("project_key") or body.get("project") or None,
                            note=str(body.get("note") or ""),
                            actor=actor,
                        )
                    elif action == "rework":
                        res = service.rework_task(
                            task_id,
                            feedback=str(body.get("feedback") or ""),
                            priority=body.get("priority") or None,
                            actor=actor,
                        )
                    elif action == "monitor":
                        res = service.monitor_task(
                            task_id,
                            note=str(body.get("note") or ""),
                            summary=body.get("summary") or None,
                            job_key=body.get("job_key") if "job_key" in body else None,
                            cleanup_worktree=bool(body.get("cleanup_worktree", True)),
                            actor=actor,
                        )
                    elif action in ("pin", "unpin"):
                        res = service.update_task(
                            task_id,
                            pinned=(action == "pin"),
                            actor=actor,
                        )
                    elif action == "done":
                        res = service.complete_task(
                            task_id,
                            note=str(body.get("note") or ""),
                            summary=body.get("summary") or None,
                            cleanup_worktree=bool(body.get("cleanup_worktree", True)),
                            unpin=bool(body.get("unpin", False)),
                            actor=actor,
                        )
                    elif action in ("archive", "restore"):
                        res = service.archive_task(task_id, restore=action == "restore", actor=actor)
                    elif action == "cancel":
                        res = service.cancel_task(
                            task_id,
                            reason=str(body.get("reason") or ""),
                            actor=actor,
                            cleanup_worktree=bool(body.get("cleanup_worktree", True)),
                        )
                    elif action == "reopen":
                        res = service.reopen_task(
                            task_id, note=str(body.get("note") or ""), actor=actor
                        )
                    elif action == "release":
                        res = service.release_task(
                            task_id, agent=actor, reason=str(body.get("reason") or "")
                        )
                    elif action == "handoff":
                        res = service.handoff_task(
                            task_id,
                            to_agent=str(body.get("to_agent") or body.get("to") or ""),
                            from_agent=body.get("from_agent") or actor,
                            role=str(body.get("role") or "implement"),
                            message=str(body.get("message") or ""),
                            artifacts=body.get("artifacts") or [],
                            setup_worktree=bool(body.get("setup_worktree", False)),
                            branch=body.get("branch") or None,
                        )
                    elif action == "join":
                        res = service.join_task(
                            task_id,
                            agent=str(body.get("agent") or actor),
                            role=str(body.get("role") or "review"),
                            note=str(body.get("note") or ""),
                        )
                    elif action == "note":
                        res = service.add_note(
                            task_id,
                            message=str(body.get("message") or ""),
                            actor=actor,
                            role=body.get("role") or None,
                            to_actor=body.get("to_actor") or body.get("to") or None,
                            verdict=body.get("verdict") or None,
                            artifacts=body.get("artifacts") or [],
                        )
                    else:
                        raise HubError(f"Unsupported action '{action}'.")
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path.startswith("/api/tasks/") and path.endswith("/artifacts"):
                    task_id = urllib.parse.unquote(
                        path[len("/api/tasks/") : -len("/artifacts")]
                    )
                    res = service.write_task_artifact(
                        task_id,
                        name=str(body.get("name") or ""),
                        content=str(body.get("content") or ""),
                        actor=str(body.get("actor") or "human"),
                        role=body.get("role") or None,
                        note=str(body.get("note") or ""),
                    )
                    self._send_json(HTTPStatus.CREATED, res)
                    return

                if path == "/api/tick":
                    check_mr = bool(body.get("check_mr", True))
                    self._send_json(HTTPStatus.OK, service.tick(check_mr=check_mr))
                    return

                if path == "/api/clean":
                    res = service.clean_artifacts(
                        older_than_days=int(body.get("older_than_days", 30)),
                        apply=bool(body.get("apply", False)),
                        include_cancelled=not bool(body.get("exclude_cancelled", False)),
                        actor=str(body.get("actor") or "human"),
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/import":
                    jsonl = str(body.get("jsonl") or "")
                    if not jsonl.strip():
                        raise HubError("JSONL content is empty.")
                    res = service.import_jsonl(
                        jsonl, include_projects=not bool(body.get("skip_projects", False)),
                        replace_jobs=body.get("replace_jobs") is True,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

            self._handle_safe(_run)

        def do_PATCH(self) -> None:
            def _run() -> None:
                path, _ = self._parse_url()
                body = self._read_json_body()
                if path.startswith("/api/tasks/"):
                    task_id = urllib.parse.unquote(path[len("/api/tasks/") :])
                    if "/" not in task_id and task_id:
                        res = service.update_task(
                            task_id,
                            title=body.get("title") if "title" in body else None,
                            description=body.get("description") if "description" in body else None,
                            project=body.get("project_key") if "project_key" in body else None,
                            task_type=body.get("type") if "type" in body else None,
                            priority=body.get("priority") if "priority" in body else None,
                            epic=body.get("epic") if "epic" in body else None,
                            tags=body.get("tags") if "tags" in body else None,
                            summary=body.get("summary") if "summary" in body else None,
                            depends_on=body.get("depends_on") if "depends_on" in body else None,
                            pinned=bool(body["pinned"]) if "pinned" in body and body["pinned"] is not None else None,
                            job_key=body.get("job_key") if "job_key" in body else None,
                            actor=str(body.get("actor") or "human"),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

            self._handle_safe(_run)

        def do_DELETE(self) -> None:
            def _run() -> None:
                path, qs = self._parse_url()
                if path.startswith("/api/projects/"):
                    key = urllib.parse.unquote(path[len("/api/projects/") :])
                    hard = qs.get("hard") in ("1", "true")
                    self._send_json(HTTPStatus.OK, service.remove_project(key, hard=hard))
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Route not found: {path}"})

            self._handle_safe(_run)

    return DashboardServer((host, port), HubRequestHandler)


def run_server(
    service: HubService,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = False,
    background: bool = False,
    view: Optional[str] = None,
) -> None:
    service.init_hub()
    server = create_server(service, host=host, port=port)
    try:
        port = server.server_port
        url = f"http://{host}:{port}"
        if background:
            from ..background import record_server

            record_server(service.paths, host, port)
        print(f"root-helper Web Kanban running at {url} (DB: {service.paths.db_path})", flush=True)
        if open_browser:
            webbrowser.open(url + (f"/#{view}" if view else ""))
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
