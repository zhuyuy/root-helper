# root-helper 工作空间协作规范

本目录是日常任务工作空间，用已安装的 `root-helper` 管理项目、工单、黑板和看板。`.local/hub.db`、`.local/tasks/`、`.local/guides/` 与 `.worktrees/` 均仅供本机使用。

在工作空间根目录运行命令，或在子命令前传 `--home <DIR>`（也可设置 `ROOT_HELPER_HOME`）。对 `root-helper` 自身的开发同样作为独立项目登记和认领，使用隔离工作树与临时 `--home` 测试数据。

---

## 1. 五条协作红线（Redlines）

1. **严禁扫描或操作未白名单注册的目录**：只允许操作 `root-helper project list` 已注册的目标项目路径，严禁自行遍历磁盘猜测路径；建单命中未注册项目会自动进入 `blocked`，须立即停手请人类确认注册路径。
2. **严禁未登记、未认领直接执行交办任务（Default Register-Then-Claim）**：对话交办任何目标项目任务（开发、修复、重构、文档维护、专项扫描/调研/诊断等）默认**必须**先 `add` 建单再 `claim` 原子认领（仅本工作空间本地规则维护、纯状态查询或人类显式免登记除外）。同一交付物的调研、审阅与实现**共用同一个 `<TASK-ID>`、同一个隔离工作树与同一个仓外黑板 `.local/tasks/<TASK-ID>/`**（唯一 `task.owner` 持写锁，其余只读伴飞），严禁重复拆单。
3. **严禁绕过 CLI 直接修改 `.local/hub.db`**：所有建单、认领、交接、审阅、咨询留痕、续期、阻塞、提审、返工、归档与导入导出**必须**通过 `root-helper` 执行。只读统计仅限 `metrics` 命令或只读 SQL 查询 `v_task_metrics` 视图。
4. **严禁污染目标仓库主工作区或泄露内部单号**：修改 Git 仓库文件必须在 `claim/handoff --setup-worktree` 创建的隔离工作树中进行，绝不在项目主目录切分支或改代码；调研报告、设计方案、审阅意见等中间产物**必须**存放在 `.local/tasks/<TASK-ID>/`；**严禁将内部单号（如 `TASK-YYYYMMDD-NNN`）或 `agent/`、`local/`、`wip/` 等临时前缀带入远程分支、Commit Message 或 MR/PR 标题与描述**。
5. **未经用户要求不自行合入主干（No Unsolicited Merge）**：开发并验证通过后，默认仅推送特性分支并通过 `glab mr create` 或 `gh pr create` 提审，不擅自执行 `glab mr merge` / `gh pr merge` 或直接向 `target_branch` 推送代码；**若用户明确要求合入主干、执行合并或直接推送，则以用户指令为准直接执行，不再拦截或要求二次确认**。

---

## 2. 日常单任务高频闭环（Core SOP）

1. **核对项目并登记建单**：先用 `root-helper project list` 确认项目 Key、分支与 `verify_commands`，再建单（非代码个人事务可用 `--type personal` 免绑项目；`--epic`、`--tags`、`--depends-on` 等可选参数见 `add --help`）：
   ```powershell
   root-helper add --title "<简明任务标题>" --project <项目Key或别名> --type <code|doc|research|ops|personal> --priority <P0|P1|P2> --source chat --actor "<YOUR_AGENT_ID>" --body "<需求背景与验收标准>"
   ```
2. **按任务形态原子认领**：
   - **代码 / 文档修改（`code` / `doc`）**——挂载隔离 Git Worktree 与符合目标项目规范的语义化分支（`feat/...`、`fix/...`、`docs/...`、`refactor/...`、`chore/...`）：
     ```powershell
     root-helper claim <TASK-ID> --agent "<YOUR_AGENT_ID>" --role implement --setup-worktree --branch "<type>/<concise-slug>"
     ```
   - **纯只读调研 / 方案设计（`research` / `plan`）**——不挂工作树，中间方案写入仓外黑板：
     ```powershell
     root-helper claim <TASK-ID> --agent "<YOUR_AGENT_ID>" --role research
     root-helper artifact write <TASK-ID> plan.md --file ./draft.md --actor "<YOUR_AGENT_ID>" --role plan
     ```
3. **推进中上下文恢复、能力检索与租约维护**：
   - **查看或接手既有单号**：先运行 `root-helper brief <TASK-ID>` 拉取任务快照、黑板产物清单、工作树 Git 状态及当前生效能力。
   - **按需检索本地能力**：现有工具不足时，运行 `root-helper capability find "<关键词>" --task <TASK-ID>` 与 `root-helper capability show <类型:名称> --task <TASK-ID>`（跨项目时始终传当前 `--task`，按需读取不改变默认配置）。
   - **续租与阻塞上报**：耗时超 25 分钟运行 `root-helper heartbeat <TASK-ID> --agent "<YOUR_AGENT_ID>" --note "<当前进度>"`；待人类拍板方案或遇环境阻塞运行 `root-helper block <TASK-ID> --agent "<YOUR_AGENT_ID>" --reason "<明确待决问题>"`。
4. **本地验证与交付收口**：
   - **代码 / 文档修改单**：在 `worktree_path` 跑通目标项目 `verify_commands` 并确认无多余脏文件（若处于临时分支 `local/<TASK-ID>`，推送前须 `git -C "<WORKTREE_PATH>" branch -m "<type>/<concise-slug>"`），默认推送分支并创建 MR/PR 后流转至 `review`（用户明确要求直接合入或推送时以用户指令为准）：
     ```powershell
     root-helper review <TASK-ID> --agent "<YOUR_AGENT_ID>" --branch "<BRANCH_NAME>" --mr-url "<MR_URL>" --summary "<核心改动与验证摘要>"
     ```
   - **无 MR 的调研 / 运维 / 个人单**：输出结论后归档完结：`root-helper done <TASK-ID> --actor "<YOUR_AGENT_ID>" --summary "<交付摘要>" --note "<结论说明>"`（常驻服务或长期观察项改用 `root-helper monitor <TASK-ID> [--job <job-key>]` 转入长期监测并开启防回收保护）。

---

## 3. 中低频能力按需索引（Progressive Disclosure）

以下中低频与专题能力不在常驻规范展开；**命中对应场景时，先读取本工作空间下的专题手册或运行 `--help`**，再执行操作：

| 触发场景 | 涉及命令 | 按需查阅入口 |
|---|---|---|
| 多 Agent 只读伴飞审阅、写锁接力移交、直调异构 CLI 对抗咨询与自定义 Peer | `join`, `note`, `handoff`, `peers`, `consult` | 读取 [.local/guides/collab.md](.local/guides/collab.md) |
| 工单筛选查询、详情时间线、元数据/依赖修改、长期监测保护、空闲抢单及状态回退 | `list`, `show`, `update`, `monitor`, `claim --next`, `rework`, `unblock`, `release`, `cancel`, `reopen` | 运行 `root-helper <子命令> --help` |
| 本地 Skill / MCP / CLI 扫描登记、能力包 `pack:*` 与项目组常驻/按需规则配置 | `capability scan\|list\|set\|group\|add-mcp\|add-cli\|prefer\|collect\|forget\|sync` | 读取 [.local/guides/capabilities.md](.local/guides/capabilities.md) |
| 本机环境盘点、快照比较、环境决策查询与私有档案迁移 | `env` | 读取 [.local/guides/environment.md](.local/guides/environment.md) |
| 生成日 / 周 / 月 / 季 / 年报或统计研发周期指标 | `metrics`（及只读视图 `v_task_metrics`） | 读取 [.local/guides/reporting.md](.local/guides/reporting.md) |
| 项目白名单注册/归档、长期定时任务包登记与迁移、历史黑板受控回收、全库导出导入 | `project add\|remove`, `job`, `clean`, `export`, `import`, `migrate-legacy` | 读取 [.local/guides/ops.md](.local/guides/ops.md) |
| 本地 Web 看板启停、超时锁回收与已合并 MR 巡检、工作空间健康检查与自升级 | `serve`, `tick`, `doctor`, `sync`, `self check`, `self update` | 读取 [.local/guides/ops.md](.local/guides/ops.md)（仅在用户要求升级时执行 `self update`） |
