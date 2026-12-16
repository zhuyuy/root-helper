"""Read-only platform probes and normalization of the original macOS inventory."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from .errors import HubError

CONFIGS = (".zshrc", ".zprofile", ".bash_profile", ".config/wezterm/wezterm.lua")
COMMANDS = {
    "python3": ("--version",), "node": ("--version",), "npm": ("--version",),
    "java": ("-version",), "git": ("--version",), "go": ("version",),
    "uv": ("--version",), "poetry": ("--version",), "podman": ("--version",),
    "ruby": ("--version",), "gh": ("--version",), "bash": ("--version",),
    "zsh": ("--version",), "brew": ("--version",), "clang": ("--version",),
}


def _line(value):
    return value.strip().splitlines()[0][:200] if value.strip() else ""


def _packages(text):
    result = {}
    for line in text.splitlines():
        name, _, version = line.strip().partition(" ")
        if name:
            result[name] = version
    return result


def _probe(args, warnings):
    # No project scripts, shell interpolation or commands supplied by imported files.
    env = dict(os.environ, HOMEBREW_NO_AUTO_UPDATE="1", HOMEBREW_NO_ANALYTICS="1",
               UV_OFFLINE="1", UV_NO_CACHE="1", GOTOOLCHAIN="local",
               npm_config_update_notifier="false", npm_config_offline="true")
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=8, env=env, text=True, errors="replace")
        if not result.returncode:
            return result.stdout or result.stderr
    except (OSError, subprocess.TimeoutExpired):
        pass
    warnings.append(f"{Path(args[0]).name} {' '.join(args[1:])} 查询失败")
    return None


def _applications(warnings):
    result = {}
    for base in (Path("/Applications"), Path.home() / "Applications"):
        if not base.is_dir():
            continue
        folders = [base] + [d for d in base.iterdir() if d.suffix != ".app"
                            and not d.is_symlink() and d.is_dir()]
        for folder in folders:
            for app in folder.glob("*.app"):
                if app.is_symlink():
                    continue
                try:
                    with (app / "Contents/Info.plist").open("rb") as stream:
                        info = plistlib.load(stream)
                    result[app.stem] = str(info.get("CFBundleShortVersionString")
                                           or info.get("CFBundleVersion") or "—")
                except (OSError, ValueError, plistlib.InvalidFileException):
                    warnings.append(f"{app.name} 版本未知")
    return result


def _python_versions(warnings, folders=(Path("/opt/homebrew/bin"), Path("/usr/local/bin"))):
    # Inspect known system and Homebrew interpreters without loading user/site packages.
    result = {}
    candidates = [Path("/usr/bin/python3")]
    for folder in folders:
        candidates.extend(p for p in folder.glob("python3.*") if re.fullmatch(r"python3\.\d+", p.name))
    for path in candidates:
        if not path.is_file():
            continue
        text = _probe([str(path), "-I", "-S", "--version"], warnings)
        if text and (match := re.match(r"Python ((3\.\d+)\.\S+)", text)):
            result[match[2]] = match[1]
    return result


def _macos(sections, warnings):
    sections["pythons"] = _python_versions(warnings)
    sections["nvm"] = {d.name: d.name for d in (Path.home() / ".nvm/versions/node").glob("v*")
                       if (d / "bin/node").is_file()}
    sections["applications"] = _applications(warnings)
    if brew := shutil.which("brew"):
        for key, option in (("formulae", "--formula"), ("casks", "--cask")):
            text = _probe([brew, "list", option, "--versions"], warnings)
            if text is not None:
                sections[key] = _packages(text)
    sections["broken_links"] = {
        str(p): "失效" for folder in (Path("/usr/local/bin"), Path("/opt/homebrew/bin"),
                                    Path.home() / ".local/bin")
        for p in folder.glob("*") if p.is_symlink() and not p.exists()
    }
    jdks = {}
    for base in (Path("/Library"), Path.home() / "Library"):
        for f in (base / "Java/JavaVirtualMachines").glob("*/Contents/Info.plist"):
            try:
                with f.open("rb") as stream:
                    info = plistlib.load(stream)
                jdks[f.parents[1].name] = str(info.get("JavaVM", {}).get("JVMVersion") or "—")
            except (OSError, ValueError, plistlib.InvalidFileException):
                warnings.append("未能读取一项 JDK 元数据")
    sections["jdks"] = jdks


def _user_metadata(system, sections, warnings):
    config_files = {
        "Darwin": CONFIGS,
        "Linux": (".bashrc", ".profile", ".zshrc", ".config/fish/config.fish"),
        "Windows": ("Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
                    "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1", ".gitconfig"),
    }
    configs = {}
    for name in config_files.get(system, ()):
        path = Path.home() / name
        try:
            if path.is_file() and path.stat().st_size <= 2**20:
                configs[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            elif path.exists():
                warnings.append(f"{name} 跳过非常规或超大文件")
        except OSError:
            warnings.append(f"{name} 无法读取")
    sections["configs"] = configs
    extensions = {}
    for file in (Path.home() / ".vscode/extensions").glob("*/package.json"):
        try:
            meta = json.loads(file.read_text(encoding="utf-8"))
            extensions[f"{meta['publisher']}.{meta['name']}"] = str(meta["version"])
        except (KeyError, OSError, ValueError, TypeError):
            warnings.append("未能读取一项 VS Code 扩展元数据")
    sections["extensions"] = extensions


def _linux(sections, warnings):
    try:
        fields = platform.freedesktop_os_release()
        sections["distribution"] = {fields.get("NAME", "Linux"): fields.get("VERSION_ID", "—")}
    except OSError:
        warnings.append("未找到 Linux 发行版元数据")
    sections["pythons"] = _python_versions(warnings, (Path("/usr/bin"), Path("/usr/local/bin")))
    sections["nvm"] = {d.name: d.name for d in (Path.home() / ".nvm/versions/node").glob("v*")
                       if (d / "bin/node").is_file()}
    sections["jdks"] = _jdk_releases([Path("/usr/lib/jvm"), Path("/opt/java")], warnings)
    for tool, args in (("dpkg-query", ["-W", "-f=${binary:Package} ${Version} ${db:Status-Status}\\n"]),
                       ("rpm", ["-qa", "--qf", "%{NAME}.%{ARCH} %{VERSION}-%{RELEASE}\\n"]),
                       ("pacman", ["-Q"])):
        if exe := shutil.which(tool):
            output = _probe([exe, *args], warnings)
            if output is not None:
                if tool == "dpkg-query":
                    output = "\n".join(s.removesuffix(" installed") for s in output.splitlines()
                                       if s.endswith(" installed"))
                sections[tool] = _packages(output)
                break


def _jdk_releases(roots, warnings):
    result = {}
    for base in roots:
        for path in base.glob("*/release"):
            if path.parent.is_symlink():
                continue
            try:
                match = re.search(r'^JAVA_VERSION="([^"]+)"', path.read_text(encoding="utf-8"), re.M)
                if match:
                    result[path.parent.name] = match[1]
            except (OSError, UnicodeError):
                warnings.append("未能读取 JDK 版本")
    return result


def _registry_versions(reg, key, name_field, version_field):
    values = {}
    for hive in (reg.HKEY_LOCAL_MACHINE, reg.HKEY_CURRENT_USER):
        for view in (reg.KEY_WOW64_64KEY, reg.KEY_WOW64_32KEY):
            try:
                with reg.OpenKey(hive, key, 0, reg.KEY_READ | view) as root:
                    for index in range(reg.QueryInfoKey(root)[0]):
                        try:
                            item = reg.EnumKey(root, index)
                            with reg.OpenKey(root, item) as sub:
                                name = reg.QueryValueEx(sub, name_field)[0] if name_field else item
                                version = reg.QueryValueEx(sub, version_field)[0]
                                values[str(name)] = str(version)
                        except OSError:
                            continue
            except OSError:
                continue
    return values


def _windows(sections, warnings):
    import winreg

    sections["applications"] = _registry_versions(
        winreg, r"Software\Microsoft\Windows\CurrentVersion\Uninstall", "DisplayName", "DisplayVersion")
    sections["pythons"] = _registry_versions(winreg, r"Software\Python\PythonCore", None, "Version")
    roots = [Path(os.environ[k]) / vendor for k in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(k)
             for vendor in ("Java", "Eclipse Adoptium", "Microsoft", "Amazon Corretto")]
    sections["jdks"] = _jdk_releases(roots, warnings)


PLATFORM_PROBES = {"Darwin": _macos, "Linux": _linux, "Windows": _windows}


def collect():
    system = platform.system()
    warnings = []
    tools = {}
    for name, flags in COMMANDS.items():
        path = shutil.which(name)
        if system == "Windows" and name == "python3":
            path = shutil.which("python") or path
            if path and "windowsapps" in path.lower():
                path = None  # Avoid launching the Microsoft Store alias.
        if path:
            output = _probe([path, *flags], warnings)
            tools[name] = _line(output) if output else "版本未知"
    sections = {"tools": tools}
    if probe := PLATFORM_PROBES.get(system):
        _user_metadata(system, sections, warnings)
        probe(sections, warnings)
    return {"collected_at": datetime.now().astimezone().isoformat(timespec="microseconds"),
            "platform": system, "architecture": platform.machine(),
            "release": platform.mac_ver()[0] if system == "Darwin" else platform.release(),
            "source": "collect", "sections": sections, "warnings": warnings}


def legacy_snapshot(files):
    """Only normalize known fields. Retain the full source separately for reference."""
    def read(name, default=None):
        return json.loads(files[name]) if name in files else default

    def version(item):
        return _line(item.get("stdout") or item.get("stderr") or "")

    raw = read("inventory/snapshot.json")
    if not isinstance(raw, dict) or not raw.get("collected_at"):
        raise HubError("缺少旧档案 inventory/snapshot.json 或采集时间。")
    versions = raw.get("versions", {})
    tools = {}
    for name in COMMANDS:
        result = versions.get("java_default" if name == "java" else name, {})
        if result.get("exit_code") == 0:
            tools[name] = version(result)
    nodes = raw.get("node", [])
    if nodes:
        tools.update(node=version(nodes[0]["version"]), npm=version(nodes[0]["npm"]))
    default_python = raw.get("commands", {}).get("python3", {}).get("realpath")
    for entry in raw.get("python", []):
        if default_python and entry["label"] in default_python and entry["info"].get("version"):
            tools["python3"] = "Python " + entry["info"]["version"].split()[0]
    sections = {"tools": tools}
    if "python" in raw:
        sections["pythons"] = {p["label"]: p["info"]["version"].split()[0]
                               for p in raw["python"] if p["info"].get("version")}
    if "node" in raw:
        sections["nvm"] = {version(n["version"]): version(n["version"]) for n in nodes}
    for key in ("formulae", "casks"):
        item = raw.get("homebrew", {}).get(key, {})
        if item.get("exit_code") == 0:
            sections[key] = _packages(item["stdout"])
    if "inventory/applications.json" in files:
        sections["applications"] = {app["name"]: str(app.get("version") or app.get("build") or "—")
                                    for app in read("inventory/applications.json")}
    if "inventory/vscode-extensions.json" in files:
        sections["extensions"] = {e["id"]: str(e["version"]) for e in read("inventory/vscode-extensions.json")}
    if "java" in raw:
        sections["jdks"] = {}
        for jdk in raw["java"]:
            reported = re.search(r'version "([^"]+)"', version(jdk.get("version", {})))
            value = jdk.get("release", {}).get("JAVA_VERSION") or (reported[1] if reported else "—")
            sections["jdks"][Path(jdk["path"]).parents[1].name] = value
    if "broken_symlinks" in raw:
        sections["broken_links"] = {link["path"]: "失效" for link in raw["broken_symlinks"]}
    if "configs/sources.json" in files:
        configs = {}
        for item in read("configs/sources.json"):
            for name in CONFIGS:
                if item["source"].endswith("/" + name):
                    reference = files.get("configs/" + item["snapshot"])
                    if reference is None or hashlib.sha256(reference).hexdigest() != item["sha256"]:
                        raise HubError(f"{name} 配置参考副本缺失或校验失败。")
                    configs[name] = item["sha256"]
        sections["configs"] = configs
    release = re.search(r"ProductVersion:\s*(\S+)", versions.get("macos", {}).get("stdout", ""))
    return {"collected_at": raw["collected_at"], "source": "legacy", "platform": "Darwin",
            "architecture": raw.get("architecture", ""), "release": release[1] if release else "",
            "sections": sections, "warnings": []}
