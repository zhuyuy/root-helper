"""Portable long-running job definitions and their explicitly listed files."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PureWindowsPath

from .db import write_tx
from .errors import HubError


def canonical(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def validate_paths(names) -> None:
    seen = {}
    for name in names:
        if not isinstance(name, str):
            raise HubError("File names must be strings.")
        parts = name.split("/")
        for index, part in enumerate(parts):
            if (part in ("", ".", "..") or part.endswith((" ", "."))
                    or re.search(r'[<>:"\\|?*\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()):
                raise HubError(f"Expected a portable relative file name: {name!r}")
            path = "/".join(parts[:index + 1])
            entry = (path, index == len(parts) - 1)
            previous = seen.setdefault(path.casefold(), entry)
            if previous != entry:
                raise HubError(f"Conflicting file paths: {previous[0]} and {name}")


def validate_manifest(spec: dict) -> dict:
    if not isinstance(spec, dict) or type(spec.get("version")) is not int or spec["version"] != 1:
        raise HubError("Expected a version 1 job manifest.")
    for field in ("key", "title", "scheduler"):
        if not isinstance(spec.get(field), str) or not spec[field].strip():
            raise HubError(f"Missing or invalid job {field}.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", spec["key"]):
        raise HubError("Use a lowercase, portable job key (letters, digits, dot, dash or underscore).")
    if spec.get("project_key") is not None and not isinstance(spec["project_key"], str):
        raise HubError("project_key must be a string.")
    files = spec.get("files", {})
    if not isinstance(files, dict):
        raise HubError("Expected a mapping of file names to SHA-256 digests.")
    validate_paths(files)
    for name, checksum in files.items():
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum):
            raise HubError(f"Invalid SHA-256 for {name!r}.")
    return {**spec, "files": files}


def list_manifests(conn: sqlite3.Connection) -> list[dict]:
    return [json.loads(row[0]) for row in conn.execute("SELECT manifest FROM jobs ORDER BY key")]


def save_manifest(conn: sqlite3.Connection, spec: dict, replace: bool) -> str:
    spec = validate_manifest(spec)
    key = spec["key"]
    encoded = canonical(spec)
    row = conn.execute("SELECT manifest FROM jobs WHERE key = ?", (key,)).fetchone()
    if row:
        if row[0] == encoded:
            return "unchanged"
        if not replace:
            def formatted(data):
                return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).splitlines()

            changes = difflib.unified_diff(formatted(json.loads(row[0])), formatted(spec),
                                           fromfile="registered", tofile="incoming", lineterm="")
            raise HubError(f"Job {key!r} differs. Use --replace to accept changes.\n" + "\n".join(changes))
    conn.execute("INSERT INTO jobs(key, manifest) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET manifest = excluded.manifest", (key, encoded))
    return "replaced" if row else "created"


class JobRegistry:
    def __init__(self, local_dir, connect):
        self.assets = local_dir / "job-files"
        self.connect = connect

    def _directory(self, spec: dict) -> Path:
        return self.assets / digest(canonical(spec["files"]).encode("utf-8"))

    def _result(self, spec: dict) -> dict:
        directory = self._directory(spec)
        return {"job": spec, "files_dir": str(directory) if spec["files"] and directory.is_dir() else None}

    def show(self, key: str) -> dict:
        with self.connect() as conn:
            row = conn.execute("SELECT manifest FROM jobs WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise HubError(f"Unknown job: {key}", http_status=404)
        return self._result(json.loads(row[0]))

    def list(self, project: str | None = None) -> dict:
        with self.connect() as conn:
            specs = list_manifests(conn)
        fields = ("key", "title", "scheduler", "project_key")
        return {"jobs": [
            {field: spec.get(field) for field in fields}
            for spec in specs if project is None or spec.get("project_key") == project
        ]}

    def _store(self, spec: dict, payload: dict[str, bytes], replace: bool) -> dict:
        for name, data in payload.items():
            if digest(data) != spec["files"][name]:
                raise HubError(f"Checksum mismatch: {name}")
        directory = self._directory(spec)
        with self.connect() as conn, write_tx(conn):
            status = save_manifest(conn, spec, replace)
            files_added = 0
            if payload and not directory.exists():
                self.assets.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=self.assets) as temp:
                    staging = Path(temp) / "files"
                    for name, data in payload.items():
                        target = staging / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
                    staging.rename(directory)
                    files_added = len(payload)
            elif payload:
                for name, checksum in spec["files"].items():
                    if digest((directory / name).read_bytes()) != checksum:
                        raise HubError(f"Stored job file has changed: {directory / name}")
        return {"status": status, "files_added": files_added, **self._result(spec)}

    def register(self, manifest: Path, replace: bool = False) -> dict:
        manifest = manifest.resolve()
        spec = json.loads(manifest.read_text(encoding="utf-8-sig"))
        if not isinstance(spec, dict):
            raise HubError("Expected a JSON object for the job definition.")
        names = spec.get("files", [])
        if not isinstance(names, list):
            raise HubError("Register expects a list of relative files.")
        validate_paths(names)
        if len(names) != len(set(names)):
            raise HubError("Duplicate file in manifest.")
        payload = {}
        for name in names:
            source = (manifest.parent / name).resolve()
            if not source.is_relative_to(manifest.parent) or not source.is_file():
                raise HubError(f"Missing file or path outside manifest directory: {name}")
            payload[name] = source.read_bytes()
        spec = validate_manifest({**spec, "files": {name: digest(data) for name, data in payload.items()}})
        return self._store(spec, payload, replace)

    def export(self, key: str, output: Path) -> dict:
        spec = self.show(key)["job"]
        directory = self._directory(spec)
        if spec["files"] and not directory.is_dir():
            raise HubError("Only metadata is available. Import the job ZIP to restore files.")
        output = output.resolve()
        if output.is_relative_to(self.assets.resolve()):
            raise HubError("Choose an export location outside the job file store.")
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent) as temp:
            archive = Path(temp) / "export.zip"
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                bundle.writestr("manifest.json", canonical(spec).encode("utf-8"))
                for name, checksum in spec["files"].items():
                    data = (directory / name).read_bytes()
                    if digest(data) != checksum:
                        raise HubError(f"Stored job file has changed: {name}")
                    bundle.writestr(f"files/{name}", data)
            os.replace(archive, output)
        return {"exported_to": str(output), "key": key, "files": len(spec["files"])}

    def import_bundle(self, archive: Path, replace: bool = False) -> dict:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.namelist()
            if members.count("manifest.json") != 1:
                raise HubError("Job ZIP requires exactly one manifest.json.")
            spec = validate_manifest(json.loads(bundle.read("manifest.json")))
            expected = {"manifest.json", *("files/" + name for name in spec["files"])}
            if len(members) != len(expected) or set(members) != expected:
                raise HubError("ZIP members do not match the manifest.")
            payload = {name: bundle.read("files/" + name) for name in spec["files"]}
        return self._store(spec, payload, replace)
