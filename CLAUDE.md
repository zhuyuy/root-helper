# root-helper 开发规范

本仓库包含命令行工具、Web 看板、工作空间模板和测试。日常任务数据由安装后的实例管理。

- 在独立 Git 工作树中修改代码。遵守任务所属项目的分支、审阅和发布约定。
- 开发时使用 `python -m root_helper --home <临时目录>` 明确指定临时工作空间。不要对日常工作空间运行开发版、导入命令或巡检。
- 使用标准库实现运行时功能。改动 CLI 时同步检查 README、看板复制的命令和 `root_helper/templates/workspace.md`。
- 运行 `python -m unittest discover -s tests -v` 和 `git diff --check`。发布前将 wheel 安装到独立环境中验证。
- 示例和测试使用虚构项目与临时目录。提交前核对暂存内容，排除本机路径、私有地址、任务记录、数据库、导出和构建产物。
