from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import HubError

DEFAULT_PEER_TIMEOUT_SECONDS = 1200

_VERDICT_RE = re.compile(
    r"(?:^|\n)\s*(?:\*\*|##\s*)?VERDICT(?:\*\*)?\s*[:：]\s*`?"
    r"(approved|changes_requested|discussion|question|blocked)"
    r"`?",
    re.IGNORECASE,
)

BUILTIN_PEERS: Dict[str, Dict[str, Any]] = {
    "claude": {
        "driver": "claude_json",
        "command": "claude",
        "args": [
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "plan",
            "--add-dir",
            "{artifact_dir}",
        ],
        "resume_args": ["--resume", "{session_id}"],
        "resume_replace_args": False,
        "prompt_mode": "stdin",
        "description": "Claude Code CLI (read-only plan mode with JSON session continuation)",
    },
    "codex": {
        "driver": "codex_jsonl",
        "command": "codex",
        "args": [
            "exec",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--json",
            "-C",
            "{cwd}",
            "-",
        ],
        "resume_args": [
            "exec",
            "resume",
            "--json",
            "{session_id}",
            "-",
        ],
        "resume_replace_args": True,
        "prompt_mode": "stdin",
        "description": "OpenAI Codex CLI (read-only sandbox with JSONL thread continuation)",
    },
    "gemini": {
        "driver": "gemini_json",
        "command": "gemini",
        "args": ["-o", "json", "--approval-mode", "plan"],
        "resume_args": ["--resume", "{session_id}"],
        "resume_replace_args": False,
        "prompt_mode": "stdin",
        "description": "Google Gemini CLI (read-only plan mode with JSON session continuation)",
    },
    "acpx": {
        "driver": "acpx",
        "command": "acpx",
        "args": ["--cwd", "{cwd}", "--approve-reads", "--deny-all", "--format", "json"],
        "prompt_mode": "stdin",
        "description": "Agent Client Protocol (ACP) universal headless client (use acpx:<agent>, e.g. acpx:opencode)",
    },
}


def load_peer_registry(peers_config_path: Path) -> Dict[str, Dict[str, Any]]:
    registry: Dict[str, Dict[str, Any]] = {
        k: dict(v, source="builtin") for k, v in BUILTIN_PEERS.items()
    }
    if peers_config_path.exists():
        try:
            raw = json.loads(peers_config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise HubError(f"Failed to parse {peers_config_path}: {exc}") from exc
        peers_obj = raw.get("peers") if isinstance(raw, dict) and isinstance(raw.get("peers"), dict) else raw
        if not isinstance(peers_obj, dict):
            raise HubError(f"{peers_config_path} must contain a JSON object mapping peer names to configs.")
        for name, cfg in peers_obj.items():
            if not isinstance(cfg, dict):
                continue
            key = str(name).strip().lower()
            base = dict(registry.get(key, {}))
            base.update(cfg)
            base["source"] = "local_override" if key in BUILTIN_PEERS else "local_custom"
            registry[key] = base
    return registry


def _resolve_command_tokens(cmd_spec: Any) -> Tuple[List[str], Optional[str]]:
    if isinstance(cmd_spec, str):
        tokens = [cmd_spec.strip()]
    elif isinstance(cmd_spec, list) and cmd_spec:
        tokens = [str(x).strip() for x in cmd_spec if str(x).strip()]
    else:
        raise HubError("Peer configuration requires a non-empty 'command' string or list.")
    if not tokens:
        raise HubError("Peer configuration 'command' cannot be empty.")

    exe = tokens[0]
    resolved = shutil.which(exe)
    if resolved:
        tokens[0] = resolved
    elif Path(exe).exists():
        resolved = str(Path(exe).resolve())
        tokens[0] = resolved
    return tokens, resolved


def inspect_peers(peers_config_path: Path) -> List[Dict[str, Any]]:
    reg = load_peer_registry(peers_config_path)
    out: List[Dict[str, Any]] = []
    for key in sorted(reg.keys()):
        cfg = reg[key]
        _, resolved = _resolve_command_tokens(cfg.get("command", key))
        out.append(
            {
                "name": key,
                "driver": cfg.get("driver", "generic_text"),
                "command": cfg.get("command"),
                "resolved_path": resolved.replace("\\", "/") if resolved else None,
                "available": bool(resolved),
                "source": cfg.get("source", "builtin"),
                "description": cfg.get("description", ""),
            }
        )
    return out


def resolve_peer_spec(peer_name: str, peers_config_path: Path) -> Tuple[str, Dict[str, Any], Optional[str]]:
    raw_name = (peer_name or "").strip().lower()
    if not raw_name:
        raise HubError("Peer name is required (e.g. claude, codex, gemini, acpx:opencode).")

    reg = load_peer_registry(peers_config_path)
    if raw_name in reg:
        spec = dict(reg[raw_name])
        if spec.get("driver") == "acpx" and ":" not in raw_name:
            target = spec.get("acpx_agent")
            if not target:
                raise HubError("For ACP driver, specify target agent as 'acpx:<agent>' (e.g. acpx:opencode).")
            return raw_name, spec, str(target)
        return raw_name, spec, spec.get("acpx_agent")

    if raw_name.startswith("acpx:"):
        target = raw_name.split(":", 1)[1].strip()
        if not target:
            raise HubError("Specify target agent after 'acpx:', e.g. 'acpx:opencode'.")
        base = dict(reg.get("acpx") or BUILTIN_PEERS["acpx"])
        return raw_name, base, target

    available = ", ".join(sorted(reg.keys()))
    raise HubError(
        f"Unknown peer '{peer_name}'. Built-in/configured peers: {available} (or 'acpx:<agent>'). "
        f"Add custom CLIs in {peers_config_path}."
    )


def extract_verdict(text: str) -> Optional[str]:
    if not text:
        return None
    matches = _VERDICT_RE.findall(text)
    if not matches:
        return None
    return matches[-1].lower()


def build_consultation_prompt(
    *,
    task: Dict[str, Any],
    role: str,
    question: str,
    cwd: Path,
    artifact_dir: Path,
    inlined_files: Sequence[Tuple[str, str]],
    is_followup: bool,
) -> str:
    if is_followup:
        parts = [
            f"[Follow-up Consultation on {task['id']} — Role: {role}]",
            question.strip(),
        ]
        for fname, content in inlined_files:
            parts.append(f"\n--- Attached Artifact: {fname} ---\n{content}\n--- End of {fname} ---")
        parts.append(
            "\nEnd your response with a line `VERDICT: approved | changes_requested | discussion` summarizing your current stance."
        )
        return "\n\n".join(parts)

    header = [
        f"You are participating as a **read-only {role} peer** on task `{task['id']}` ({task.get('title', '')}).",
        "STRICT BOUNDARY: Do NOT modify, create, or delete any files or run mutating git commands. Inspect code/diffs read-only and provide concrete engineering analysis.",
        f"- Working directory: `{str(cwd).replace(chr(92), '/')}`",
        f"- Blackboard artifact directory: `{str(artifact_dir).replace(chr(92), '/')}`",
    ]
    if task.get("branch"):
        header.append(f"- Git branch: `{task['branch']}`")
    if task.get("description"):
        header.append(f"\n## Task Background & Acceptance Criteria\n{task['description']}")

    for fname, content in inlined_files:
        header.append(f"\n## Referenced Artifact (`{fname}`)\n{content}")

    header.append(f"\n## Consultation Request\n{question.strip()}")
    header.append(
        "\n## Output Contract\n"
        "Provide concise, actionable findings (cite exact file paths and line numbers where relevant). "
        "Conclude with a final line in the exact format:\n"
        "`VERDICT: approved` or `VERDICT: changes_requested` or `VERDICT: discussion`"
    )
    return "\n".join(header)


def _format_tokens(tokens: Sequence[str], mapping: Dict[str, str]) -> List[str]:
    out: List[str] = []
    for tok in tokens:
        rendered = str(tok)
        for k, v in mapping.items():
            rendered = rendered.replace("{" + k + "}", v)
        out.append(rendered)
    return out


def _parse_claude_json(stdout: str) -> Tuple[str, Optional[str]]:
    text = stdout.strip()
    if not text:
        return "", None
    for candidate in (text, text.splitlines()[-1]):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                reply = str(obj.get("result") or obj.get("message") or obj.get("text") or "").strip()
                sid = obj.get("session_id") or obj.get("sessionId")
                return (reply or text), (str(sid) if sid else None)
        except json.JSONDecodeError:
            continue
    return text, None


def _parse_gemini_json(stdout: str) -> Tuple[str, Optional[str]]:
    text = stdout.strip()
    if not text:
        return "", None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            reply = str(obj.get("response") or obj.get("result") or obj.get("text") or "").strip()
            sid = obj.get("session_id") or obj.get("sessionId")
            return (reply or text), (str(sid) if sid else None)
    except json.JSONDecodeError:
        pass
    return text, None


def _parse_codex_jsonl(stdout: str) -> Tuple[str, Optional[str]]:
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return "", None
    session_id: Optional[str] = None
    messages: List[str] = []
    parsed_any = False
    for ln in lines:
        try:
            ev = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        parsed_any = True
        if not session_id:
            tid = ev.get("thread_id") or ev.get("session_id")
            if tid:
                session_id = str(tid)
        ev_type = str(ev.get("type") or "")
        item = ev.get("item")
        if ev_type == "item.completed" and isinstance(item, dict):
            itype = str(item.get("type") or "")
            if itype in ("agent_message", "message", "assistant_message"):
                if isinstance(item.get("text"), str) and item["text"].strip():
                    messages.append(item["text"].strip())
                elif isinstance(item.get("content"), list):
                    for part in item["content"]:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            messages.append(part["text"].strip())
        elif isinstance(ev.get("result"), str) and ev["result"].strip():
            messages.append(ev["result"].strip())

    if messages:
        return "\n\n".join(messages), session_id
    if parsed_any:
        return stdout.strip(), session_id
    return stdout.strip(), None


def _parse_generic_json(stdout: str, spec: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    text = stdout.strip()
    if not text:
        return "", None
    reply_key = str(spec.get("reply_json_key") or "result")
    sess_key = str(spec.get("session_json_key") or "session_id")
    for candidate in (text, text.splitlines()[-1]):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                reply = obj.get(reply_key) or obj.get("result") or obj.get("response") or obj.get("text")
                sid = obj.get(sess_key) or obj.get("session_id") or obj.get("thread_id")
                return (str(reply).strip() if reply else text), (str(sid) if sid else None)
        except json.JSONDecodeError:
            continue
    return text, None


def _parse_acpx_output(stdout: str, session_name: str) -> Tuple[str, Optional[str]]:
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    chunks: List[str] = []
    for ln in lines:
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if isinstance(obj.get("text"), str):
                chunks.append(obj["text"])
            elif isinstance(obj.get("result"), str):
                chunks.append(obj["result"])
            update = obj.get("params", {}).get("update") if isinstance(obj.get("params"), dict) else None
            if isinstance(update, dict):
                content = update.get("content")
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    chunks.append(content["text"])
    joined = "".join(chunks).strip()
    return (joined or stdout.strip()), session_name


def _subprocess_kwargs(cwd: Path, timeout_seconds: int) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout_seconds,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def invoke_peer_cli(
    *,
    peer_name: str,
    peers_config_path: Path,
    prompt: str,
    cwd: Path,
    artifact_dir: Path,
    task_id: str,
    thread_id: int,
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    timeout_seconds: int = DEFAULT_PEER_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    norm_name, spec, acpx_target = resolve_peer_spec(peer_name, peers_config_path)
    cmd_tokens, resolved_exe = _resolve_command_tokens(spec.get("command", norm_name))
    if not resolved_exe:
        raise HubError(
            f"Peer CLI '{cmd_tokens[0]}' (for --peer {norm_name}) was not found on PATH. "
            f"Install it or configure a custom path/WSL command in {peers_config_path}."
        )

    driver = str(spec.get("driver") or "generic_text").lower()
    mapping = {
        "cwd": str(cwd),
        "artifact_dir": str(artifact_dir),
        "session_id": session_id or "",
        "task_id": task_id,
    }

    if driver == "acpx":
        assert acpx_target
        sess_name = session_id or f"jrh-{task_id.lower()}-t{thread_id}"
        base_args = _format_tokens(spec.get("args") or [], mapping)
        if not session_id:
            ensure_cmd = cmd_tokens + base_args + [acpx_target, "sessions", "ensure", "--name", sess_name]
            subprocess.run(ensure_cmd, **_subprocess_kwargs(cwd, min(timeout_seconds, 60)))
        full_cmd = cmd_tokens + base_args + [acpx_target, "-s", sess_name, "--file", "-"]
        stdin_data: Optional[str] = prompt
    else:
        raw_args: List[str] = list(spec.get("args") or [])
        resume_args: List[str] = list(spec.get("resume_args") or [])
        if session_id and resume_args:
            if spec.get("resume_replace_args"):
                effective_args = resume_args
            else:
                effective_args = raw_args + resume_args
        else:
            effective_args = raw_args

        formatted_args = _format_tokens(effective_args, mapping)
        if model:
            model_flag = str(spec.get("model_flag") or "--model")
            formatted_args = formatted_args + [model_flag, model]

        prompt_mode = str(spec.get("prompt_mode") or "stdin").lower()
        if prompt_mode == "arg":
            full_cmd = cmd_tokens + formatted_args + [prompt]
            stdin_data = None
        else:
            full_cmd = cmd_tokens + formatted_args
            stdin_data = prompt

    try:
        proc = subprocess.run(
            full_cmd,
            input=stdin_data,
            **_subprocess_kwargs(cwd, timeout_seconds),
        )
    except subprocess.TimeoutExpired as exc:
        raise HubError(f"Peer '{norm_name}' timed out after {timeout_seconds}s.") from exc
    except OSError as exc:
        raise HubError(f"Failed to launch peer '{norm_name}': {exc}") from exc

    stdout = proc.stdout or ""
    stderr = (proc.stderr or "").strip()
    if proc.returncode != 0 and not stdout.strip():
        detail = stderr or f"exit code {proc.returncode}"
        raise HubError(f"Peer '{norm_name}' failed: {detail}")

    if driver == "claude_json":
        reply, new_sid = _parse_claude_json(stdout)
    elif driver == "codex_jsonl":
        reply, new_sid = _parse_codex_jsonl(stdout)
    elif driver == "gemini_json":
        reply, new_sid = _parse_gemini_json(stdout)
    elif driver == "acpx":
        sess_name = session_id or f"jrh-{task_id.lower()}-t{thread_id}"
        reply, new_sid = _parse_acpx_output(stdout, sess_name)
    elif driver == "generic_json":
        reply, new_sid = _parse_generic_json(stdout, spec)
    else:
        reply, new_sid = stdout.strip(), session_id

    if not reply and stderr:
        reply = stderr

    return {
        "peer": norm_name,
        "driver": driver,
        "command": full_cmd,
        "returncode": proc.returncode,
        "reply": reply,
        "session_id": new_sid or session_id,
        "verdict": extract_verdict(reply),
    }
