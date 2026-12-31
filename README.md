# root-helper

用本地 SQLite 数据库协调个人开发和多个 Agent 的任务。支持项目登记、原子认领、独立 Git 工作树、任务交接、只读审阅、周期报告和本地 Web 看板。运行环境为 Python 3.10 或以上版本，仅使用标准库。

## 安装和初始化

从 [GitHub Releases](https://github.com/zhuyuy/root-helper/releases/latest) 下载最新版 `root_helper-<版本>-py3-none-any.whl` 和 `SHA256SUMS` 到同一空目录。三种系统使用同一个 wheel，无需克隆源码。请先对照摘要，再从下载目录执行安装命令。下面使用 uv 管理独立工作空间的 Python 环境。

### macOS 和 Linux

```sh
shasum -a 256 -c SHA256SUMS  # 也可用 sha256sum -c SHA256SUMS
hub="$HOME/my-hub"
uv venv --python 3.13 --seed "$hub/.runtime"
uv pip install --python "$hub/.runtime/bin/python" --no-index --no-deps ./root_helper-*.whl
cd "$hub"
. .runtime/bin/activate
root-helper init
root-helper doctor
root-helper serve --background --open
```

### Windows PowerShell

```powershell
$wheel = Get-Item .\root_helper-*.whl
if ((Get-FileHash $wheel.FullName -Algorithm SHA256).Hash -ne ((Get-Content .\SHA256SUMS -Raw) -split '\s+')[0]) { throw "SHA-256 mismatch" }
$hub = Join-Path $HOME "my-hub"
uv venv --python 3.13 --seed "$hub/.runtime"
uv pip install --python "$hub/.runtime/Scripts/python.exe" --no-index --no-deps $wheel.FullName
Set-Location $hub
$env:Path = "$hub/.runtime/Scripts;$env:Path"
root-helper init
root-helper doctor
root-helper serve --background --open
```

也可以使用已安装的 Python 3.10+ 运行 `python -m venv <工作空间>/.runtime`，然后用该环境的 `python -m pip install --no-index --no-deps <wheel路径>` 安装。若已有工作空间，请直接按下方升级步骤操作。

命令按顺序使用 `--home <目录>`、`ROOT_HELPER_HOME`、`COORD_ROOT`、名为 `.runtime` 的虚拟环境所在的工作空间或当前目录定位工作空间。使用普通虚拟环境从其他目录运行时请显式选择工作空间。初始化会创建 `.local/hub.db`、`.local/tasks/`、`.local/guides/` 和 `.worktrees/`，并生成协作规范与按需专题手册。数据库、日志和附件留在工作空间。日常使用无需保留开发仓库。

## 工作空间维护

| 命令 | 功能 |
|---|---|
| `root-helper init` | 初始化目录、创建或迁移数据库，同步协作规范与按需专题手册并生成 Windows 看板入口 |
| `root-helper doctor` | 只读检查目录、解释器、数据库完整性和版本、规范与专题手册是否同步。发现问题时返回非零退出码 |
| `root-helper sync` | 同步协作规范与 `.local/guides/*.md` 专题手册，并为已有 Windows 工作空间补齐看板入口。能力分发仍使用 `root-helper capability sync` |
| `root-helper self check` | 查询 GitHub 最新稳定版、当前版本及校验值，不下载软件包 |
| `root-helper self update` | 下载并校验最新稳定版 wheel，有新版本时备份并升级 |
| `root-helper self update --git` | 显式从登记的源码仓库构建目标分支的 wheel |
| `root-helper self update --wheel <文件路径>` | 直接安装本地 wheel，适用于离线环境或未登记源码仓库的工作空间 |

### AGENTS.md 与按需专题手册

`AGENTS.md` 中 `<!-- root-helper:begin -->` 和 `<!-- root-helper:end -->` 之间的标准规范由安装包内的 `templates/workspace.md` 提供，仅常驻五条红线、日常单任务高频闭环和按需索引表；多 Agent 接力与跨 CLI 咨询、能力库治理、周期报告与工作空间运维等中低频说明同步至 `.local/guides/*.md`，由 Agent 命中对应场景时按需读取。把个人规则写在标记外的「个人补充」区，更新时会保留。按 [Claude Code 的导入方式](https://code.claude.com/docs/en/memory#share-one-file-with-other-coding-tools)，`CLAUDE.md` 只写一行 `@AGENTS.md`。

首次同步会将旧模板切换成带标记的标准区，并把两份文件中的额外内容集中到 `AGENTS.md`。无法识别的旧文本会作为个人补充保留。如果曾经直接改写旧模板正文，首次同步后请核对个人区是否含有重复的旧规则。

### 升级当前工作空间

请在工作空间自己的 `.runtime` 中使用安装版命令。从 1.3.0 及更早的支持本地 wheel 的版本迁移时，先从 Releases 下载并核对安装包，运行一次 `root-helper self update --wheel <wheel路径>`。此后运行 `root-helper self check` 查询，`root-helper self update` 默认使用 GitHub 正式发布版。需要环境内的 pip 或 PATH 中的 uv；无需 GitHub 登录。只接受与稳定标签一致的通用 wheel，并核对 GitHub 资源大小及 SHA-256。网络或校验失败时停止更新，当前版本相同或更高时跳过。离线包由使用者自行核验来源。

仅 `--git` 升级需要登记键名为 `root-helper` 的项目，并设置正确的 `origin` 和目标分支。升级使用远端提交的快照，本地检出分支与未提交的文件保持原状。源码构建需要 Git 和可用的 Python 构建依赖。

升级前暂停正在写入工作空间的其他任务。工具会先准备新包，再停止本工作空间跟踪的后台看板。它把 SQLite 在线备份、任务黑板、长期任务附件、能力库、本机环境档案、专题手册、协作规范、Peer 配置和旧程序包存入 `.local/backups/self-update-<时间>/`，随后切换程序包，执行新版本的 `init` 和 `doctor`。原来运行的后台看板会在原端口重启。前台看板需要自行停止。输出包含备份位置和检查结果，Git 升级还会显示提交号。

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

# 自动检查已合并 MR 并清理 worktree（带 --pin 保护标记的审阅单合并后自动进入 monitoring）
root-helper tick

# 将常驻服务或长期观察任务转入独立长期监测区（自动开启防回收保护，后续可直接 claim 维护）
root-helper monitor <TASK-ID> --job rotate-logs --summary "服务已上线进入持续监测"

# 预览或回收超过 30 天的未保护历史黑板目录（自动豁免 monitoring、--pin、job.json 与 *.pid 目录）
root-helper clean --older-than 30
root-helper clean --older-than 30 --apply

# 查询周期指标（供 Agent 写日/周/月/季/年报）
root-helper metrics --period weekly --date YYYY-MM-DD
```

## 本机开发环境

在已初始化的工作空间运行 `root-helper env collect` 建立快照。如果已有旧档案，先执行 `root-helper env import ./dev-environment`。通过看板「开发环境」浏览清单、对比快照和查看决策。采集使用当前 PATH 的工具版本，三平台均采集配置摘要、VS Code 扩展和运行时信息。macOS 支持应用及 Homebrew，Linux 支持发行版与 dpkg、RPM、Pacman，Windows 支持注册表应用和 Python。

```sh
root-helper env history
root-helper env show
root-helper env decisions
root-helper env diff
root-helper env diff --from <基准ID> --to <目标ID>
root-helper env export --output ./environment.zip
root-helper --home ./new-hub env import ./environment.zip
```

`env diff` 默认实时检查且不保存快照。指定两个 ID 时只读历史。档案位于 `.local/environment/`，不随任务 JSONL 导出。ZIP 包含私有配置和历史原件，请妥善保存。操作范围和恢复方式见 [开发环境手册](root_helper/templates/guides/environment.md)。

## 能力管理

在看板的「能力管理」页选择全局、项目组、项目或临时任务，可以按名称、描述或来源搜索，查看重复来源，单独或批量调整状态。每个项目可以加入一个组，按 **任务 → 项目 → 项目组 → 全局** 查找第一条明确设置。「继承」移除本层设置。新登记的能力默认按需。

| 状态 | Skill | MCP | CLI |
| --- | --- | --- | --- |
| 常驻 `always` | 分发完整技能目录 | 写入所选客户端的项目配置 | 在检索入口列出命令名称 |
| 按需 `demand` | 检索后读取正文 | 可查用途和客户端，使用前可在任务内改为常驻 | 可查命令与说明 |
| 停用 `off` | 保留记录，不再检索或分发 | 保留记录，移除由本工具分发的连接 | 不再推荐，不修改 PATH |

### 登记和查询

在本地库 `.local/capabilities/skills/<名称>/SKILL.md` 添加技能，或登记已有目录。扫描只读取指定目录本身或它的直接子目录，记录来源，不移动原件。无参数时扫描本地库和个人目录 `~/.agents/skills`、`~/.codex/skills`、`~/.gemini/config/skills`、`~/.claude/skills`。技能元数据支持常见的单行名称和单行或折行描述。

```powershell
root-helper capability scan
root-helper capability scan ./my-skills ./other-skills
root-helper capability add-cli gh --description "GitHub 仓库与 PR"
root-helper capability add-mcp docs --description "项目文档" --file ./docs.json --clients codex,antigravity
root-helper capability list --global
root-helper capability find "项目 文档" --project my-app --limit 3
root-helper capability show skill:notes --task <任务号>
```

MCP 文件只描述单个服务。例如 `{"command":"example-mcp","args":["--stdio"]}` 或 `{"url":"https://example.com/mcp"}`。前者可选 `env`，后者可选 `headers`，值均为字符串映射。默认分发给 codex、antigravity 和 claude。定义保存在本机数据库，常驻时会写入工作树，避免直接填写密钥。看板与检索结果不返回连接参数。客户端自行处理连接、信任及授权。

同名 Skill 合并展示，可切换首选来源。仅比较入口文件，其他脚本和引用仍可能不同。个人目录仍由客户端独立扫描。如果希望某项只在指定项目出现，核对路径后用 `collect` 将原目录移入本地库。每个副本需要单独收纳，链接目录请在原安装工具中处理。`forget` 只移除登记，重新扫描可以找回。

```powershell
root-helper capability prefer skill:notes --source "$HOME/.agents/skills/notes"
root-helper capability collect skill:notes --source "$HOME/.agents/skills/notes"
root-helper capability forget skill:notes --source "$HOME/.codex/skills/notes"
```

### 手动归档与长期监测

在任务卡片或详情中点击「归档」可收起待认领、开发中、阻塞或待审阅的任务。归档释放认领锁，停止巡检跟踪，保留工作树、MR 和历史记录。正在运行的进程需单独停止。归档不计入完成或取消，也不满足下游任务的依赖。勾选「只看归档」可搜索并恢复到待认领。命令行可用 `root-helper list --status archived` 查询。

对于阶段交付已完成但仍需持续观察或周期性维护的常驻任务，可使用 `root-helper monitor <任务号> [--job <job键>]`（或在看板点击「转入长期监测」）放入看板顶部的独立长期监测区：自动释放写锁、满足下游依赖、按首次交付时间计入周期产出，并开启 `pinned` 防回收保护（同步写入黑板 `.pin` 哨兵）。日常调优可直接 `claim <任务号>` 接手（`claim --next` 不会误抢），维护后再次 `monitor` 放回；彻底结单执行 `done` 后默认仍保留 `pinned` 保护，仅在显式执行 `update <任务号> --unpin`（或 `done --unpin`）后才允许被 `root-helper clean --apply` 回收黑板目录。黑板产物枚举与自升级备份会自动忽略 `node_modules`、`.venv`、`__pycache__` 及嵌套 Git 检出目录。

### 能力包

两个及以上 Skill 的名称在首个连字符前相同时自动成包，例如 `agentkit-*` 和 `lark-*`。展开可单独设置成员。在同一范围，单项优先于包。整包设置会重置本层单项设置，并适用于后续加入的同前缀 Skill。更具体的项目或任务设置仍优先。

### 配置项目组和工作树

```powershell
root-helper capability group backend --projects my-app,my-api
root-helper capability set pack:agentkit --mode demand --group backend
root-helper capability set skill:notes mcp:docs --mode always --group backend
root-helper capability set mcp:docs --mode off --project my-api
root-helper capability set mcp:docs --mode always --task <任务号>
root-helper capability set mcp:docs --mode inherit --task <任务号>
root-helper capability list --project my-api
root-helper capability sync
```

`group --projects` 替换组成员，移入的项目会离开原组。`group backend --remove` 解散项目组，保留项目单独设置。`set` 省略范围时设置本工作空间的全局默认。`list`、`find`、`show` 省略范围时从当前工作树或已登记的项目目录识别，其他位置使用全局默认。跨项目对话建议显式传 `--task`。

保存规则后同步到工作空间与已有隔离工作树。`claim`、`handoff` 自动应用任务规则，`brief` 显示常驻项及检索命令。存在可用能力时会生成轻量的 `find-capabilities` 入口。修改源文件后重新扫描或执行 `sync`。已打开的客户端可能需要刷新或新开会话。

Skill 复制到 `.agents/skills` 和 `.claude/skills`，MCP 分别写入 `.codex/config.toml`、`.agents/mcp_config.json`、`.mcp.json`。不会向登记项目的主目录分发。已有同名技能目录、已有客户端配置和手工改过的文件会保留并提示，冲突项不会自动合并。通过仓库本地 Git 配置的 `includeIf.gitdir` 仅在对应工作树忽略生成文件，保留原有用户忽略规则。正常回收时移除对应设置和生成文件。能力来源、分组及偏好只留在本机，不随任务 JSONL 快照导出。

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

运行 `root-helper serve --background --open --view environment` 可直达开发环境页，刷新保留选中的页面。macOS 和 Linux 可按需执行 `root-helper sync --launcher` 生成 `Open Dashboard.command` 或 `Open Dashboard.sh`，已有入口会保留。Windows 用户可以双击工作空间根目录的 `Open Dashboard.cmd`。它会在后台启动看板并打开默认浏览器。再次双击会打开同一个后台看板。已有工作空间安装新版后可运行 `root-helper sync` 补齐入口。

看板默认监听在本机回环地址。启动时由系统分配一个可用的高位端口，也可以用 `--port <端口>` 指定。前台启动用 `root-helper serve`。可将虚拟环境中的 `root-helper --home <工作空间> tick --log` 配置为系统计划任务，运行结果保存在 `.local/tick-last.json`。Windows 静默运行可选虚拟环境的 `pythonw.exe -I -m root_helper --home <工作空间> tick --log`。

## 发布与验证

[GitHub Actions 工作流](.github/workflows/release.yml) 在 PR、master 和版本标签上构建一次通用 wheel，并在 Windows、macOS 和 Linux 安装同一份构建产物。验证包含单元测试、独立环境初始化、环境采集、看板启停、备份和原端口升级。Linux 还覆盖最低支持版本 Python 3.10 和 Python 3.14。

发布时更新 `root_helper/__init__.py` 中的版本，合并并验证后向通过验证的提交推送对应的 `vX.Y.Z` 标签。仅版本匹配且所有平台验证通过的标签会将 wheel 与 `SHA256SUMS` 发布到 GitHub Releases。仅发布作业具有写权限。

## 开发

在单独的工作树中运行源码，显式指定开发专用的临时工作空间，避免使用日常数据。

```powershell
python -m root_helper --home ./.tmp/dev init
python -m root_helper --home ./.tmp/dev serve --port 8788
python -m unittest discover -s tests -v
```
