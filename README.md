# root-helper

用本地 SQLite 数据库协调个人开发和多个 Agent 的任务。支持项目登记、原子认领、独立 Git 工作树、任务交接、只读审阅、周期报告和本地 Web 看板。运行环境为 Python 3.10 或以上版本，仅使用标准库。

## 安装和初始化

在开发仓库构建 wheel，然后将它安装到独立工作空间的虚拟环境。下面是 PowerShell 示例。

```powershell
$hub = Join-Path $HOME "my-hub"
python -m pip wheel . --no-deps --wheel-dir dist
$wheel = Get-ChildItem dist/root_helper-*.whl | Sort-Object LastWriteTime -Descending | Select-Object -First 1
python -m venv "$hub/.runtime"
& "$hub/.runtime/Scripts/python.exe" -m pip install $wheel.FullName
Set-Location $hub
$env:Path = "$hub/.runtime/Scripts;$env:Path"
$env:ROOT_HELPER_HOME = $hub
root-helper --version
root-helper init
root-helper serve --background --open
```

在 macOS 或 Linux 上，可以用 `python3 -m pip wheel . --no-deps -w dist` 构建，再用虚拟环境中的 `bin/python -m pip install <wheel>` 安装。激活虚拟环境，进入工作空间后运行 `root-helper init`。

命令按顺序使用 `--home <目录>`、`ROOT_HELPER_HOME`、`COORD_ROOT`、名为 `.runtime` 的虚拟环境所在的工作空间或当前目录定位工作空间。使用普通虚拟环境从其他目录运行时请显式选择工作空间。初始化会创建 `.local/hub.db`、`.local/tasks/` 和 `.worktrees/`，仅在协作规范文件缺失时写入 `AGENTS.md` 和 `CLAUDE.md`。数据库、日志和附件留在工作空间。安装后可以独立运行，无需保留开发仓库。

升级时先用 `root-helper export --output <备份文件>` 保存任务快照，并备份 `.local/` 内的附件和配置。停止使用该环境的后台看板，使用同一个虚拟环境的 `python -m pip install --upgrade <新 wheel>` 更新，再启动看板。换版本无需重建工作空间。

## 登记项目

```powershell
root-helper project add my-app --path "../my-app" --aliases "app" --forge github --target-branch main
root-helper project list
```

工作树操作依赖 Git。同步合并请求时，按项目选择已登录的 `gh` 或 `glab`。本地项目可使用 `--forge none`。

## 常用 CLI 命令

将尖括号中的占位符替换为实际值。任务编号由建单命令返回。

```powershell
# 创建与查询任务
root-helper add --title "修复登录态刷新问题" --project my-app --type code --priority P1 --epic "Auth" --tags "backend,bugfix"
root-helper list --status ready
root-helper brief <TASK-ID>

# 多 Agent 接力协作（A 调研出方案 -> B 只读审阅 -> C 接管写锁挂载 worktree 实现）
root-helper claim <TASK-ID> --agent "antigravity" --role research
root-helper artifact write <TASK-ID> plan.md --file ./plan.md --actor "antigravity" --role plan

root-helper join <TASK-ID> --agent "codex" --role review
root-helper note <TASK-ID> --actor "codex" --role review --to "antigravity" --verdict approved --artifact plan.md --message "方案可行"

root-helper handoff <TASK-ID> --to "claude-code" --role implement --setup-worktree --branch "fix/auth-refresh" --artifact plan.md --message "按 plan.md 落地并补单测"
root-helper review <TASK-ID> --agent "claude-code" --branch "fix/auth-refresh" --mr-url "<MR_URL>" --summary "修复刷新竞态并补齐单测"

# 主控 Agent 不切窗直调异构 CLI 对抗审阅与多轮追问
root-helper peers
root-helper consult <TASK-ID> --peer claude --role review --artifact plan.md --question "检查并发刷新边界"
root-helper consult <TASK-ID> --peer claude --thread 1 --question "补充确认异常重试幂等性"

# 自动检查已合并 MR 并清理 worktree
root-helper tick

# 查询周期指标（供 Agent 写日/周/月/季/年报）
root-helper metrics --period weekly --date YYYY-MM-DD
```

## 自定义扩展跨 CLI 节点（`.local/peers.json`）

除内置的 `claude`、`codex`、`gemini` 和 `acpx:<agent>` 外，可在 `.local/peers.json` 中覆盖可执行路径（如 WSL 包装）或接入任意新 CLI：

```json
{
  "codex": {
    "command": ["wsl", "codex"]
  },
  "opencode": {
    "driver": "generic_json",
    "command": "opencode",
    "args": ["run", "--format", "json"],
    "resume_args": ["--session", "{session_id}"],
    "prompt_mode": "stdin",
    "reply_json_key": "result",
    "session_json_key": "session_id",
    "description": "OpenCode headless JSON runner"
  }
}
```

## 长期任务登记与迁移

一条 `job` 登记一项可交接的运维工作，可以包含多个系统任务。登记数据保存在本机 `.local/hub.db`，不参与工单认领和开发指标。系统任务仍由原调度器执行。

将以下 `job.json` 和示例所指的 `rotate.py` 放在同一目录。必填字段为 `version`、唯一的 `key`、`title` 和 `scheduler`；`files` 列出相对清单目录的文件，不带附件时可省略。可选 `project_key` 用于筛选，即使目标机尚未注册该项目也能查看登记。

```json
{
  "version": 1, "key": "rotate-logs", "title": "轮转开发日志", "scheduler": "cron",
  "description": "定期归档开发日志",
  "components": [{"name": "rotate", "trigger": "每天 03:00", "purpose": "归档旧日志"}],
  "files": ["rotate.py"],
  "parameters": ["目标机器的日志目录"], "install": "配置本机 cron 运行 rotate.py",
  "health_check": "核对最近一次退出码及归档文件", "logs": "目标机的 cron 日志"
}
```

```powershell
root-helper job register ./job.json
root-helper job list
root-helper job show rotate-logs
root-helper job export rotate-logs --output ./rotate-logs.zip
root-helper --home ./new-hub job import ./rotate-logs.zip
```

单项 ZIP 包含清单和显式列出的文件。只列入可迁移的脚本和配置模板，实值配置、私钥和日志留在本机。导入返回清单和已校验的附件目录 `files_dir`。需要安装时，先把该目录的文件复制到运行目录，填入本机参数，再按 `install` 操作。登记和导入都不会启动或注册系统任务。

全库 JSONL 快照同时保存所有 job 的登记信息和附件校验值。单独恢复快照后，可再导入单项 ZIP 补齐附件。重复导入同一内容会跳过；同名不同内容会显示差异，确认后可在 `job register`、`job import` 或全库 `import` 后加 `--replace` 替换 job 定义。Web 看板的全库导入导出使用同一协议。

## 看板和定时巡检

```powershell
root-helper serve --background --open
root-helper serve --status
root-helper serve --stop
root-helper tick --log
```

看板默认监听本机回环地址的 8787 端口。前台启动用 `root-helper serve`。可将虚拟环境中的 `root-helper --home <工作空间> tick --log` 配置为系统计划任务，运行结果保存在 `.local/tick-last.json`。Windows 静默运行可选虚拟环境的 `pythonw.exe -I -m root_helper --home <工作空间> tick --log`。

## 开发

在单独的工作树中运行源码，显式指定开发专用的临时工作空间，避免使用日常数据。

```powershell
python -m root_helper --home ./.tmp/dev init
python -m root_helper --home ./.tmp/dev serve --port 8788
python -m unittest discover -s tests -v
```
