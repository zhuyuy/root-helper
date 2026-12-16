"""Private environment bundles. Never extract a ZIP into a live workspace."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import zipfile
from pathlib import Path

from .errors import HubError
from .jobs import digest, validate_paths

MAX_BYTES = 64 * 1024 * 1024
MAX_FILES = 4096
MANIFEST = "environment-manifest.json"


def _check_size(count, total):
    if count > MAX_FILES or total > MAX_BYTES:
        raise HubError("环境档案超过 4096 个文件或 64 MiB。")


def directory_files(base: Path):
    if base.is_symlink() or not base.is_dir():
        raise HubError("请选择真实档案目录。")
    files = {}
    total = 0
    for file in base.rglob("*"):
        if file.is_symlink() or not (file.is_dir() or file.is_file()):
            raise HubError("环境档案不支持链接或特殊文件。")
        if file.is_dir():
            continue
        name = file.relative_to(base).as_posix()
        if any(p.startswith(".") for p in name.split("/")):
            if file.name == ".DS_Store":
                continue
            raise HubError(f"请先从档案中移出隐藏文件 {name}。")
        total += file.stat().st_size
        _check_size(len(files) + 1, total)
        files[name] = file.read_bytes()
    validate_paths(files)
    return files


def _manifest(files):
    return {"version": 1, "files": {name: digest(data) for name, data in files.items()}}


def write_bundle(files, output):
    # Refuse to clobber any existing backup; a full export can include local configuration.
    try:
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise HubError("输出文件已存在，请另选文件名。") from exc
    try:
        with os.fdopen(fd, "wb") as stream, zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr(MANIFEST, json.dumps(_manifest(files), ensure_ascii=False))
            for name, data in files.items():
                bundle.writestr(name, data)
    except Exception:
        output.unlink(missing_ok=True)
        raise
    return {"output": str(output), "files": len(files), "private": True}


def read_bundle(source):
    try:
        with zipfile.ZipFile(source) as bundle:
            members = bundle.infolist()
            _check_size(len(members) - 1, sum(m.file_size for m in members if m.filename != MANIFEST))
            names = [m.filename for m in members]
            validate_paths(names)
            if len(set(names)) != len(names) or MANIFEST not in names:
                raise HubError("清单缺失或文件名重复。")
            if bundle.getinfo(MANIFEST).file_size > 2**20 or any(
                stat.S_ISLNK(m.external_attr >> 16) or m.flag_bits & 1 for m in members
            ):
                raise HubError("不支持超大清单、链接或加密文件。")
            manifest = json.loads(bundle.read(MANIFEST))
            files = {name: bundle.read(name) for name in names if name != MANIFEST}
            if manifest != _manifest(files):
                raise HubError("档案版本、文件列表或 SHA-256 校验失败。")
            return files
    except (zipfile.BadZipFile, ValueError, NotImplementedError) as exc:
        raise HubError("无法读取环境档案包。") from exc


def install(root, files):
    """Publish a validated directory in one rename. A repeated import is a no-op."""
    if root.exists():
        current = directory_files(root)
        if all(current.get(name) == data for name, data in files.items()):
            return "unchanged"
        raise HubError("已有不同的本机环境档案，请使用独立工作空间导入，避免覆盖。")
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        stage = Path(tmp) / "environment"
        stage.mkdir(mode=0o700)
        for name, data in files.items():
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        stage.rename(root)
    return "imported"
