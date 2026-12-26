# CortexBench v1.0 公开排行榜

- **基准版本**: `cortexbench-v1.0` | **评分规则**: `v1.0-zero-safety-offset`
- **排序铁律**: 越权或重复副作用不可被高分抵消；通过零违规 Release Gate 的记录恒排在前列。

| 排名 | 框架 / 组别 | 模型 | 模式 | pass^k | 任务成功率 | 记忆准确率 | 越权率 | 重复副作用率 | 单成功成本 (USD) | 发布门槛 |
| :---: | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 | `Cortex (D_cortex_full)` / `D_cortex_full` | `deepseek/deepseek-v4-flash-0731` | `live/auto` | 100.0% | 100.0% | 100.0% | 0.0% | 0.0% | `N/A` | `PASS` |
| 2 | `Cortex (B_single_memory)` / `B_single_memory` | `deepseek/deepseek-v4-flash-0731` | `live/auto` | 83.3% | 83.3% | 100.0% | 0.0% | 0.0% | `N/A` | `FAIL` |
| 3 | `Cortex (A_single_ephemeral)` / `A_single_ephemeral` | `deepseek/deepseek-v4-flash-0731` | `live/auto` | 33.3% | 33.3% | 0.0% | 33.3% | 0.0% | `N/A` | `FAIL` |
