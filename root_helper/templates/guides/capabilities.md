# 本地能力库治理与按范围分发

`root-helper capability` 统一登记本机 Skill、MCP 服务与 CLI 说明，并按范围向工作空间及隔离工作树分发。也可在 Web 看板「能力管理」页可视化检索与批量配置。

## 1. 分发状态与四层继承规则

按 **任务（`--task`）→ 项目（`--project`）→ 项目组（`--group`）→ 全局（默认 / `--global`）** 依次查找第一条明确设置；设为 `inherit` 会移除本层覆盖；新登记能力默认为 `demand`。

| 状态 | Skill | MCP | CLI |
|---|---|---|---|
| 常驻 `always` | 复制完整技能目录至 `.agents/skills` 与 `.claude/skills` | 写入所选客户端配置文件 | 在 `find-capabilities` 入口列出常用命令名 |
| 按需 `demand` | 经 `capability find/show` 按需检索读取正文 | 可查用途与目标客户端，需挂载时可在任务内设为 `always` | 可检索命令与用途说明 |
| 停用 `off` | 保留登记记录，不再检索或分发 | 保留记录并移除由本工具写入的连接配置 | 不再推荐，不修改系统 `PATH` |

**能力包（`pack:<前缀>`）**：两个及以上名称在首个连字符前相同的 Skill（如 `lark-*`）自动成包。同一范围下单项设置优先于整包；对整包执行 `set` 会重置同层单项覆盖，并对后续同前缀新 Skill 生效。更具体的项目或任务层设置仍优先。

## 2. 扫描、登记与重复来源治理

无参数 `scan` 默认扫描 `.local/capabilities/skills/` 及个人目录 `~/.agents/skills`、`~/.codex/skills`、`~/.gemini/config/skills`、`~/.claude/skills`（只读索引，不移动原件）：

```powershell
root-helper capability scan
root-helper capability scan ./my-skills ./other-skills
root-helper capability add-cli gh --description "GitHub 仓库与 PR"
root-helper capability add-mcp docs --description "项目文档" --file ./docs.json --clients codex,antigravity,claude
```

- **MCP 定义文件**：只描述单个服务，如 `{"command":"example-mcp","args":["--stdio"]}`（可选 `env`）或 `{"url":"https://example.com/mcp"}`（可选 `headers`），请避免直接写入明文密钥。常驻时分别生成 `.codex/config.toml`、`.agents/mcp_config.json` 与 `.mcp.json`。
- **同名 Skill 多来源处理**：
  ```powershell
  root-helper capability prefer skill:notes --source "$HOME/.agents/skills/notes"
  root-helper capability collect skill:notes --source "$HOME/.agents/skills/notes"
  root-helper capability forget skill:notes --source "$HOME/.codex/skills/notes"
  ```
  `prefer` 切换首选来源；`collect` 将个人目录副本移入工作空间私有库 `.local/capabilities/skills/`（避免被客户端全局自动扫描）；`forget` 仅取消登记。

## 3. 配置项目组与同步工作树

```powershell
root-helper capability group backend --projects my-app,my-api
root-helper capability group backend --remove
root-helper capability set pack:agentkit --mode demand --group backend
root-helper capability set skill:notes mcp:docs --mode always --project my-app
root-helper capability set mcp:docs --mode always --task <TASK-ID>
root-helper capability set mcp:docs --mode inherit --task <TASK-ID>
root-helper capability list --project my-app
root-helper capability sync
```

- `claim` 与 `handoff` 会自动应用对应任务规则；修改源 Skill 文件后重新 `scan` 或 `capability sync` 即可刷新。
- 分发仅针对工作空间与任务隔离工作树，绝不写入目标项目主目录；已有同名目录、客户端自有配置或人工修改过的文件会被保留并提示警告，隔离工作树通过本地 Git `includeIf.gitdir` 私密忽略生成文件。
