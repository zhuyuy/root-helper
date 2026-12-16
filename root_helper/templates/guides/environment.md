# 本机开发环境

在工作空间终端使用已安装的 `root-helper`。环境档案只保存在本机 `.local/environment/`，不需把工作空间初始化为 Git 仓库。环境采集与升级、巡检、看板刷新分开执行。

## 首次使用

没有旧资料时，用 `root-helper env collect` 建立第一份快照。已有旧版开发环境档案时，先导入再采集。导入接受包含 `inventory/snapshot.json` 的目录，也接受 `env export` 生成的 ZIP。

```sh
root-helper env import ./dev-environment
root-helper env history
root-helper env show
root-helper env decisions
root-helper env diff
root-helper env collect
```

- `show` 默认显示最新快照，也可传入 `history` 列出的完整 ID。历史按采集时间倒序排列。
- `diff` 将最新快照与实时检查结果对比，不写文件。用 `--from <基准ID> --to <目标ID>` 对比两份已有快照，不运行采集。覆盖范围不同的分类列入 `uncompared`，命令失败等信息列入 `warnings`，核对后再判断变化。
- `collect` 保存新快照。按当前 PATH 查询常用工具的版本，结果可能受虚拟环境影响。macOS 另查 Homebrew、应用元数据、常见 Python 与 nvm 版本、JDK、VS Code 扩展、常见命令目录内的失效链接，以及 `.zshrc`、`.zprofile`、`.bash_profile`、`.config/wezterm/wezterm.lua` 的 SHA-256。不会遍历其他项目或自动修改本机配置。
- Linux 还读取发行版信息、常见的 Python 和 JDK 目录、nvm、VS Code 扩展、Shell 配置摘要以及 dpkg、RPM 或 Pacman 的已安装软件包。Windows 读取注册表中的应用与 Python、常见 JDK 目录、VS Code 扩展、PowerShell 配置和 Git 配置摘要。各项受当前账户权限与实际安装路径限制。
- 运行 `root-helper serve --background --open --view environment` 可直接打开此页。
- 本机看板「开发环境」可浏览、搜索和对比已保存的快照并查看决策。采集需在终端执行。不要把本机看板暴露到公网。

## 档案与备份

旧档案以文件形式保存在 `archive/dev-environment/`，含维护记录、配置参考与旧脚本。导入只读取数据，旧脚本仅供查阅。旧决策表转换为 `decisions.json` 的 `name`、`decision`、`note` 三列，使用 `env decisions` 查看。记录或更新一项决策可运行 `root-helper env decisions --set "Python" "uv" --note "新项目"`，省略备注会保留原备注。决策只提供参考，不会执行软件变更。旧快照中可对比的字段和新快照保存在 `snapshots/`，不执行旧档案中的命令或按其指定的路径采集。

```sh
root-helper env export --output ./environment.zip
root-helper --home ./new-hub env import ./environment.zip
```

ZIP 包含完整旧档案和配置副本，未加密，须保存在可信的私有位置。导入前校验文件路径、SHA-256 和格式，最多 4096 个数据文件、解压后合计 64 MiB。重复导入相同内容会跳过，遇到冲突则保留现有档案，请另选空工作空间。导出不会覆盖已有文件。全库任务 JSONL 不包含本机环境档案，迁机时请单独导出。
