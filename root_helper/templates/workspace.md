# root-helper 工作空间协作规范

本目录是日常任务工作空间。用已安装的 `root-helper` 管理项目、工单、协作和看板。数据库位于 `.local/hub.db`，黑板位于 `.local/tasks/`，隔离工作树默认位于 `.worktrees/`。这些目录仅供本机使用。

在工作空间根目录运行命令，或在子命令前加 `--home <DIR>`。也可为当前会话指定 `ROOT_HELPER_HOME`。对工具本身的开发也应当作为独立项目登记和认领，使用隔离工作树和单独的测试数据。

---

## 1. 五条绝对红线（Hard Redlines）

1. **严禁扫描或操作未白名单注册的目录**：只允许开发 `root_helper` 数据库中显式注册的目标项目路径（`root-helper project list`）。严禁自行遍历磁盘猜测项目路径；遇到未注册项目建单后会自动进入 `blocked`，须立即停手请人类确认注册路径。
2. **严禁未登记、未认领直接执行交办任务（Default Register-Then-Claim）**：当人类在对话中向 Agent 交办任何目标项目的任务（开发、修复、重构、文档维护、专项扫描/调研/诊断等）时，默认**必须**先建单（`root-helper add ...`）并按单号原子认领（`root-helper claim <TASK-ID> ...`），再开始实质性作业；严禁跳过协调中枢直接开工。（仅对本工作空间的本地规则维护、纯状态查询，或人类显式声明免登记的场景例外。）
3. **严禁绕过 CLI 直接修改 `.local/hub.db`**：所有建单、认领、接力交接、伴飞审阅、咨询留痕、续期、阻塞、提审、返工、归档与导出/导入**必须**通过 `root-helper` 执行（内部采用 SQLite WAL + `BEGIN IMMEDIATE` 单事务保障并发原子性）。只读分析/出周期报告时允许通过 `metrics` 命令或只读 SQL 查询 `v_task_metrics` 视图。
4. **严禁污染目标仓库主工作区或混入阶段草稿**：所有涉及文件修改的 Git 仓库任务必须在独立 Git Worktree（`claim/handoff --setup-worktree` 自动创建隔离工作目录）中开发与测试，绝不在目标项目主目录直接切分支或改代码；调研报告、设计方案、审阅意见等中间协作产物**必须**存放在仓外任务黑板目录 `.local/tasks/<TASK-ID>/`（严禁写进目标项目 `worktree_path` 污染 `git status`）；**同时严禁将内部任务编号（如 `TASK-YYYYMMDD-NNN`）或 `agent/`、`local/`、`wip/` 等临时前缀带入目标项目的远程分支、Commit Message 或 MR/PR 标题与描述**。
5. **严禁自动合入主干（No Auto-Merge）**：完成开发并跑通测试后，只允许 push 特性分支并通过 `glab mr create`（或 `gh pr create`）提交 MR 供人类审阅，**严禁执行 `glab mr merge` / `gh pr merge` 或直接向 `target_branch` 推送代码**。

---

## 2. 标准任务执行与多 Agent 协作 SOP（跨 Agent 通用）

### 2.1 入口：对话直派任务（先登记，后认领）

1. **先登记建单（Register）**：
   ```powershell
   root-helper add --title "<简明任务标题>" --project <项目Key或别名> --type <code|doc|research|ops|personal> --priority <P0|P1|P2> --epic "<可选主题>" --tags "<可选逗号标签>" --source chat --actor "<YOUR_AGENT_ID>" --body "<需求背景与验收标准>"
   ```
   - `personal` 类型用于非代码仓个人事务/评审/调研决策，可不绑定项目。
   - 若目标项目未在白名单注册，任务会自动进入 `blocked`，此时停手请人类通过 CLI 或 Web 看板注册项目后解阻。

2. **指定单号原子认领（Claim）**：
   - **代码/文档修改类（`code` / `doc`）**——挂载隔离 Git Worktree，并优先传入符合目标项目规范的语义化分支名（`feat/...`、`fix/...`、`docs/...`、`refactor/...`、`chore/...`）：
     ```powershell
     root-helper claim <TASK-ID> --agent "<YOUR_AGENT_ID>" --role implement --setup-worktree --branch "<type>/<concise-slug>"
     ```
   - **纯只读扫描/调研/方案设计类（`research` / `plan`）**——不改目标仓库代码时无需 `--setup-worktree`，将阶段方案写入返回的 `task.artifact_dir`（即 `.local/tasks/<TASK-ID>/plan.md`）：
     ```powershell
     root-helper claim <TASK-ID> --agent "<YOUR_AGENT_ID>" --role research
     root-helper artifact write <TASK-ID> plan.md --file ./draft.md --actor "<YOUR_AGENT_ID>" --role plan
     ```
     - 输出结论即完结：`root-helper done <TASK-ID> --actor "<YOUR_AGENT_ID>" --summary "<交付摘要>" --note "<结论说明>"`
     - 需人类拍板后再动工：`root-helper block <TASK-ID> --agent "<YOUR_AGENT_ID>" --reason "<结论已输出至 plan.md，待拍板方案>"`
   - **空闲抢单模式**：`root-helper claim --next --agent "<YOUR_AGENT_ID>" --setup-worktree`（自动按优先级选出依赖全 `done` 的 `ready` 任务，绝不误抢他人 `active` 任务）。

### 2.2 多 Agent 围绕同一任务配合（一写多读 + 黑板接力 + 跨 CLI 咨询）

同一个需求（例如 A 调研出方案 → B 审阅挑刺 → C 实现代码）**共用同一个 `<TASK-ID>`、同一个隔离 `worktree_path` 与同一个仓外黑板 `.local/tasks/<TASK-ID>/`**，严禁为同一交付物重复拆单：

1. **一键恢复上下文（`brief`）**：
   当人类让你“看下 / 接手 / 审阅 `<TASK-ID>`”时，第一步先拉取高信噪比快照（含任务背景、当前写锁持有者、黑板产物清单、最近协作留言与 Worktree `git status/diff`）：
   ```powershell
   root-helper brief <TASK-ID>
   ```

2. **只读伴飞与审阅（`join` + `note`，不抢写锁）**：
   同一时刻只有 `task.owner` 持有唯一写锁可修改 `worktree_path` 代码。审阅或辅助分析 Agent 以只读身份接入，把详细审阅报告写入黑板目录并留结构化结论：
   ```powershell
   root-helper join <TASK-ID> --agent "<YOUR_AGENT_ID>" --role review
   root-helper artifact write <TASK-ID> review-1.md --content "<审阅详情>" --actor "<YOUR_AGENT_ID>" --role review
   root-helper note <TASK-ID> --actor "<YOUR_AGENT_ID>" --role review --to "<WRITER_AGENT>" --verdict <approved|changes_requested|question> --artifact review-1.md --message "<核心审阅结论>"
   ```

3. **写锁接力移交或接管（`handoff`）**：
   前序 Agent 完成调研/方案后主动交出写锁，或接手 Agent 按人类指令直接接管 `active`/`ready` 任务的写锁（前序未建 worktree 时可同步带 `--setup-worktree --branch` 原地补建）：
   ```powershell
   root-helper handoff <TASK-ID> --to "<NEXT_AGENT_ID>" --role implement --setup-worktree --branch "<type>/<concise-slug>" --artifact plan.md --message "按 plan.md 实现并补齐单测"
   ```

4. **主控 Agent 直调异构 CLI 对抗审阅与多轮追问（`consult`）**：
   无需切窗口或释放写锁，当前持有写锁的 Agent 可在后台以强制只读模式直接调用本机其他 CLI（先用 `root-helper peers` 查看可用 Peer，支持 `claude`、`codex`、`gemini`、`acpx:<agent>` 及 `.local/peers.json` 自定义配置），自动将对话全文归档至黑板目录并写入看板时间线，支持按 `--thread <N>` 多轮续接会话追问：
   ```powershell
   root-helper consult <TASK-ID> --peer claude --role review --actor "<YOUR_AGENT_ID>" --artifact plan.md --question "重点检查并发事务边界与向后兼容性"
   root-helper consult <TASK-ID> --peer claude --thread 1 --actor "<YOUR_AGENT_ID>" --question "针对第2点建议，如果保留旧字段兼容是否更稳妥？"
   ```

### 2.3 心跳续期、本地验证与提审归档

1. **心跳续期与阻塞上报**：
   - 超过 25 分钟续期租约：`root-helper heartbeat <TASK-ID> --agent "<YOUR_AGENT_ID>" --note "已完成核心逻辑，正在跑测试"`
   - 遇需求歧义或环境阻塞上报：`root-helper block <TASK-ID> --agent "<YOUR_AGENT_ID>" --reason "<明确待拍板问题>"`
2. **本地验证、推送与创建 MR（禁止合入）**：
   - 跑通目标项目 `verify_commands` 及相关测试/Lint，确保 `worktree_path` 无多余脏文件。
   - 若处于临时分支 `local/<TASK-ID>`，推送前必须改名为符合项目规范的语义化分支：`git -C "<WORKTREE_PATH>" branch -m "<type>/<concise-slug>"`。
   - Commit Message、分支名、MR 标题与描述均遵循目标项目规范，**严禁泄露 `TASK-YYYYMMDD-NNN`**。
3. **回填 MR 链接并流转至 `review`**：
   ```powershell
   root-helper review <TASK-ID> --agent "<YOUR_AGENT_ID>" --branch "<BRANCH_NAME>" --mr-url "<MR_URL>" --summary "<核心改动与验证摘要（供周期报告提取）>"
   ```

---

### 2.4 按任务查找本地能力

已登记能力时，`claim`、`handoff` 和 `brief` 会给出当前任务的常驻项与检索入口。现有工具不足时，用 `root-helper capability find "关键词" --task <TASK-ID>` 查询，再用 `root-helper capability show <类型:名称> --task <TASK-ID>` 读取匹配项。按需使用 Skill 不改变默认配置。跨项目时始终选用当前任务的范围。

## 3. 定时巡检、实时 Web 看板与周期报告数据协议

- **自动 MR 合并同步（`tick`）**：
  ```powershell
  root-helper tick
  ```
  单次执行自动完成：回收超时且代码树与黑板目录均无近期活动的 `active` 任务回 `ready`；检测 `review` 任务的远端 MR/PR 状态，若已合并则记录 `mr_merged_at`、归档为 `done` 并清理隔离 worktree（保留 `.local/tasks/<TASK-ID>/` 轻量黑板档案供回溯）。计划任务可运行 `root-helper tick --log`。
- **实时可视化 Web 看板（`root-helper serve`）**：Windows 可双击根目录的 `Open Dashboard.cmd` 启动或打开已有后台看板。默认由系统分配可用高位端口。
  ```powershell
  # 前台启动
  root-helper serve --open
  # 或后台无黑框静默常驻（支持 --status / --stop / --open）
  root-helper serve --background --open
  ```
  内置置顶「正在执行焦点台」、防误触一键复制 `TASK-ID` / 接手指令 / 审阅指令、3 秒实时自动同步、抽屉内黑板产物在线预览、移交写锁（Handoff）、项目管理与周期指标面板。
- **日 / 周 / 月 / 季 / 年报告指标协议（供 Agent 生成报告）**：
  ```powershell
  root-helper metrics --period <daily|weekly|monthly|quarterly|yearly|all> [--date <YYYY-MM-DD|YYYY-Www|YYYY-MM|YYYY-Qn|YYYY>] [--project <key>] [--epic <name>]
  ```
- **便携导出与导入**：
  ```powershell
  root-helper export --output backup.jsonl
  root-helper import backup.jsonl [--skip-projects]
  ```

## 4. 工作空间维护

- `root-helper doctor` 只读检查目录、运行环境、数据库与协作规范。
- `root-helper sync` 同步本文件的标准区并补齐 Windows 看板入口。个人规范写在标准区之外。`CLAUDE.md` 只引用本文件。
- `root-helper self update` 从已登记的 root-helper 项目获取目标分支，备份、安装并迁移当前工作空间，按原状态恢复后台看板。仅在用户要求升级时执行。
