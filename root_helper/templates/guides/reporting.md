# 周期报告与研发效能指标协议

当人类要求汇总日 / 周 / 月 / 季 / 年研发进展、复盘吞吐与周期耗时时，使用内置 `metrics` 数据协议获取结构化统计。

## 1. 标准周期查询命令（`metrics`）

```powershell
root-helper metrics --period <daily|weekly|monthly|quarterly|yearly|all> [--date <YYYY-MM-DD|YYYY-Www|YYYY-MM|YYYY-Qn|YYYY>] [--project <项目Key或别名>] [--epic "<主题>"]
```

- `--date` 省略时默认取当前本地日期所在周期。
- 返回 JSON 包含：
  - `totals`：周期内新建、完成、取消、已合并 MR、返工事件数、触达任务数与当前全量状态快照（`current_snapshot`）。
  - `cycle_time`：平均开发时长（`avg_dev_hours`）、平均审阅时长（`avg_review_hours`）与平均端到端交付周期（`avg_lead_hours`）。
  - `breakdowns`：按项目（`completed_by_project`）、类型（`completed_by_type`）、优先级（`completed_by_priority`）、主题（`completed_by_epic`）与标签（`completed_by_tag`）的完成量分布。
  - 已完成任务明细（含当期转入 `monitoring` 的阶段交付任务、`summary`、`mr_url`、`rework_count`、各阶段耗时）、当前长期监测清单（`monitoring_tasks`）及当前进行中任务清单（`in_progress_tasks`）。

## 2. 提升报告质量的建单与收口字段

- 若任务需按专项或专题归集到周期报告，可在 `add` 或 `update` 时传入 `--epic "<主题名>"` 与 `--tags "tag1,tag2"`。
- 执行 `review` 或 `done` 时请填写简明高信噪比的 `--summary "<核心改动与验证结果>"`，以便生成周期报告时直接提取交付亮点。

## 3. 自定义只读分析边界

- 如需 `metrics` 标准输出之外的跨维度统计，仅允许以**只读连接**查询 `.local/hub.db` 中的 `v_task_metrics` 视图。
- 严禁绕过 `root-helper` CLI 对 `.local/hub.db` 执行任何写入、更新或 DDL 操作。
