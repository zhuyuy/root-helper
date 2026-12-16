# 多 Agent 黑板接力与跨 CLI 对抗咨询

同一个交付需求（例如 A 调研出方案 → B 只读审阅 → C 接管写锁实现）共用**同一个 `<TASK-ID>`、同一个隔离 `worktree_path` 与同一个仓外黑板 `.local/tasks/<TASK-ID>/`**，严禁为同一交付物重复拆单。

## 1. 一写多读与上下文恢复

- 同一时刻只有 `task.owner` 持有唯一写锁可修改 `worktree_path` 代码或执行写状态 Git 操作。
- 收到“看下 / 接手 / 审阅 `<TASK-ID>`”指令时，第一步先拉取上下文快照（含任务背景、当前写锁持有者、黑板产物清单、最近协作留言、生效能力与工作树 `git status/diff`）：
  ```powershell
  root-helper brief <TASK-ID>
  ```

## 2. 只读伴飞与结构化审阅（`join` + `artifact` + `note`）

审阅或辅助分析 Agent 以只读身份接入，不抢占写锁；将详细审阅意见写入黑板目录，并留下带 `verdict` 的结构化结论：

```powershell
root-helper join <TASK-ID> --agent "<YOUR_AGENT_ID>" --role review
root-helper artifact read <TASK-ID> plan.md
root-helper artifact write <TASK-ID> review-1.md --content "<审阅详情>" --actor "<YOUR_AGENT_ID>" --role review
root-helper note <TASK-ID> --actor "<YOUR_AGENT_ID>" --role review --to "<WRITER_AGENT>" --verdict <approved|changes_requested|question|info|answer|discussion> --artifact review-1.md --message "<核心审阅结论>"
```

## 3. 写锁接力移交或接管（`handoff`）

前序 Agent 完成调研/方案后主动交出写锁，或接手 Agent 按人类指令直接接管 `active` / `ready` 任务的写锁（若前序为纯调研未建工作树，可同步传 `--setup-worktree --branch` 原地补建）：

```powershell
root-helper handoff <TASK-ID> --to "<NEXT_AGENT_ID>" --role implement --setup-worktree --branch "<type>/<concise-slug>" --artifact plan.md --message "按 plan.md 实现并补齐单测"
```

## 4. 直调本机异构 CLI 对抗审阅与多轮追问（`peers` + `consult`）

无需切窗口或释放写锁，当前主控 Agent 可在后台以只读模式调用本机其他 CLI（内置支持 `claude`、`codex`、`gemini`、`acpx:<agent>`），对话全文自动归档至黑板目录并写入时间线，支持按 `--thread <N>` 续接原会话多轮追问：

```powershell
root-helper peers
root-helper consult <TASK-ID> --peer claude --role review --actor "<YOUR_AGENT_ID>" --artifact plan.md --question "重点检查并发事务边界与向后兼容性"
root-helper consult <TASK-ID> --peer claude --thread 1 --actor "<YOUR_AGENT_ID>" --question "针对第 2 点建议，保留旧字段兼容是否更稳妥？"
```

### 自定义 Peer 节点（`.local/peers.json`）

可在工作空间的 `.local/peers.json` 中覆盖内置命令路径（如 WSL 包装）或通过 `generic_json` 接入其他无头 CLI：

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
