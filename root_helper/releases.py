"""Resolve and verify the official platform-independent wheel without Git."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .errors import HubError

REPO = "zhuyuy/root-helper"
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES = f"https://github.com/{REPO}/releases"
MAX_WHEEL = 16 * 1024 * 1024


def _read(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": f"root-helper/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            target = urlsplit(response.geturl())
            if target.scheme != "https" or target.hostname not in (
                "api.github.com", "github.com", "release-assets.githubusercontent.com",
                "objects.githubusercontent.com",
            ):
                raise HubError("发布资源重定向到了未受信任的地址。")
            data = response.read(limit + 1)
            if len(data) > limit:
                raise HubError("发布资源过大，已停止。")
            return data
    except urllib.error.HTTPError as exc:
        message = "找不到稳定发布版" if exc.code == 404 else f"GitHub HTTP {exc.code}"
        raise HubError(f"{message}，请稍后重试或用 --wheel 指定离线包。") from exc
    except OSError as exc:
        raise HubError(f"无法访问 GitHub Releases，请检查网络或使用离线包。{exc}") from exc


def _parts(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", version):
        raise HubError("仅支持稳定的三段数字版本。")
    return tuple(map(int, version.split(".")))


def check_release():
    try:
        release = json.loads(_read(LATEST, 2 * 1024 * 1024))
        tag = release["tag_name"]
        if not tag.startswith("v") or release["draft"] or release["prerelease"]:
            raise HubError("发布版本未通过稳定版检查。")
        version = tag[1:]
        newer = _parts(version) > _parts(__version__)
        filename = f"root_helper-{version}-py3-none-any.whl"
        asset, = [a for a in release["assets"] if a["name"] == filename]
        url = f"{RELEASES}/download/{tag}/{filename}"
        if (asset["state"] != "uploaded" or asset["browser_download_url"] != url
                or not 0 < asset["size"] <= MAX_WHEEL
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"])):
            raise HubError("发布包地址、大小或 SHA-256 摘要不符合要求。")
        return {"current": __version__, "latest": version, "update_available": newer,
                "release_url": f"{RELEASES}/tag/{tag}", "filename": filename, "url": url,
                "sha256": asset["digest"][7:], "size": asset["size"]}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise HubError("GitHub Release 缺少唯一的通用 wheel 或有效的 SHA-256 元数据。") from exc


def download(release, folder: Path) -> Path:
    data = _read(release["url"], release["size"])
    if len(data) != release["size"] or hashlib.sha256(data).hexdigest() != release["sha256"]:
        raise HubError("发布包大小或 SHA-256 校验失败，工作空间未更新。")
    path = folder / release["filename"]
    with path.open("xb") as output:
        output.write(data)
    return path
