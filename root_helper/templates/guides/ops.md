# 项目治理、长期任务包、看板巡检与工作空间维护

## 1. 项目白名单维护（`project`）

```powershell
root-helper project list [--all]
root-helper project add my-app --path "../my-app" --aliases "app" --forge <gitlab|github|none> --target-branch main --verify-cmd "pytest -q" --verify-cmd "git diff --check"
root-helper project remove my-app [--hard]
```

- 建单时因项目未注册而自动进入 `blocked` 的工单，在完成 `project add` 后可用 `root-helper unblock <TASK-ID> --project my-app` 绑定项目并恢复至 `ready`。

## 2. 本地 Web 看板与定时巡检（`serve` / `tick`）

```powershell
# 启动或管理本地可视化看板（Windows 也可直接双击根目录 Open Dashboard.cmd）
root-helper serve --open
root-helper serve --background --open --view environment
root-helper serve --background --open
root-helper serve --status
root-helper serve --stop

# 巡检回收超时空闲租约，并自动检测 review 单远端已合并 MR 归档清理工作树
root-helper tick
root-helper tick --log
```

- `tick` 仅回收租约已过期**且**工作树与黑板目录均无近期修改活动的 `active` 任务；检测到远端 MR/PR 已合并（依赖已登录的 `glab` 或 `gh`）时自动记录 `mr_merged_at`、清理隔离工作树（保留黑板目录），并按任务是否带有 `--pin` 保护标记自动流转至 `monitoring`（长期监测）或 `done`。
- 配置系统定时任务时推荐使用 `root-helper --home "<工作空间>" tick --log`（Windows 无窗口静默运行可用虚拟环境 `pythonw.exe -I -m root_helper --home "<工作空间>" tick --log`），最近一次结果写入 `.local/tick-last.json`。
- 看板支持将未完结任务手动「归档」（释放锁并停止巡检，保留工作树与历史；命令行可用 `root-helper list --status archived` 查看）。

## 3. 长期监测任务、防回收保护与黑板清理（`monitor` / `--pin` / `clean`）

```powershell
# 建单或修改时提前标记长期保护并可选关联 job（MR 合并后自动进入 monitoring）
root-helper add --title "灰度策略长期观察" --project my-app --pin --job rotate-logs
root-helper update <TASK-ID> --pin --job rotate-logs

# 阶段实施完成后释放写锁转入「长期监测」独立分区（自动开启 pinned=1 与 .pin 磁盘哨兵）
root-helper monitor <TASK-ID> --summary "本机桥接已就绪" --job rotate-logs [--cleanup-worktree]

# 从 monitoring 直接接手维护（无需先 reopen；claim --next 不会误抢 monitoring）
root-helper claim <TASK-ID> --agent "<YOUR_AGENT_ID>" --role implement

# 监测彻底结束转入 done（默认仍保留 pinned=1 防回收；仅显式传 --unpin 才解除保护）
root-helper done <TASK-ID> --note "服务已下线"
root-helper update <TASK-ID> --unpin

# 受控清理超期历史黑板目录（默认 dry-run 只读预览，保留数据库记录与 summary）
root-helper clean --older-than 30
root-helper clean --older-than 30 --apply
```

- `clean` 仅面向超期的 `done` / `cancelled` 任务，遇到 `monitoring` 等非终态、`pinned=1`、绑定了 `job_key`，或目录内含有 `.pin`、`job.json`、`*.pid` 的任务均强制豁免。

## 4. 长期运维任务登记与迁移（`job`）

`job` 用于登记本机 cron / Windows 计划任务等长期运维作业及可迁移脚本模板（不参与工单认领与研发效能统计，登记或导入不会自动注册或启动系统调度器）。

在清单目录编写 `job.json`（必填 `version: 1`、小写唯一 `key`、`title`、`scheduler`；可选 `project_key` 与相对路径 `files`，严禁把实值密钥、私钥或运行日志列入 `files`）：

```json
{
  "version": 1,
  "key": "rotate-logs",
  "title": "轮转开发日志",
  "scheduler": "cron",
  "project_key": "my-app",
  "description": "定期归档开发日志",
  "components": [{"name": "rotate", "trigger": "每天 03:00", "purpose": "归档旧日志"}],
  "files": ["rotate.py"],
  "parameters": ["目标机器的日志目录"],
  "install": "配置本机 cron 运行 rotate.py",
  "health_check": "核对最近一次退出码及归档文件",
  "logs": "目标机的 cron 日志"
}
```

```powershell
root-helper job register ./job.json [--replace]
root-helper job list [--project my-app]
root-helper job show rotate-logs
root-helper job export rotate-logs --output ./rotate-logs.zip
root-helper --home ./new-hub job import ./rotate-logs.zip [--replace]
```

## 5. 全库便携导出与导入（`export` / `import`）

```powershell
root-helper export --output backup.jsonl
root-helper import backup.jsonl [--skip-projects] [--replace]
```

- JSONL 快照幂等包含项目、工单、事件时间线及 `job` 清单与附件校验值（能力来源与分组偏好仅留本机）；跨机恢复快照后可再通过 `job import <zip>` 补齐脚本附件。
- 历史旧版 `projects.json` + `tasks/*.md` 一次性迁移使用 `root-helper migrate-legacy --help`。

## 6. 工作空间健康检查、规范同步与自升级（`doctor` / `sync` / `self update`）

- `root-helper doctor`：只读检查目录、`.runtime` 解释器、数据库完整性与 Schema 版本、`AGENTS.md` / `CLAUDE.md` / `.local/guides/*.md` 是否同步；发现异常返回非零退出码。
- `root-helper sync`：同步 `AGENTS.md` 标准区、`CLAUDE.md` 引用、`.local/guides/*.md` 专题手册，并在 Windows 下补齐 `Open Dashboard.cmd`（保留 `AGENTS.md` 标准区标记之外的个人补充内容）。
- macOS 和 Linux 可用 `root-helper sync --launcher` 生成可执行的 `Open Dashboard.command` 或 `Open Dashboard.sh`。
- `root-helper self check` 只查询最新稳定版。默认更新下载 GitHub Releases 的通用 wheel，校验大小和 SHA-256。无新版本时跳过。离线包需自行核验，源码构建需显式使用 `--git`。
- `root-helper self update [--git | --wheel <本地wheel路径>]`：**仅在用户明确要求升级时执行**，且须通过当前工作空间 `.runtime` 内已安装的 `root-helper` 运行。升级前自动暂停受管后台看板并将数据库、黑板、Job 附件、能力库、环境档案、Peer 配置、规范与旧包备份至 `.local/backups/self-update-<时间>/`，随后切换新包、执行 `init` 与 `doctor`，并在原端口恢复后台看板。
