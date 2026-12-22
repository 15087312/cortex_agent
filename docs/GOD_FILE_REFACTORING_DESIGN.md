# 超级上帝文件架构评估与拆分设计（God File Refactoring Design）

> 日期：2026-12-21  
> 范围：排除 `.venv` / `.venv311` / `_mptlibs` 后的核心大文件及根目录外部仓库 `_vidres/MoneyPrinterTurbo/`  
> 原则：**以扇入耦合度、职责内聚度、改动频率和单函数复杂度为依据**，不做“为了降行数而强拆”的表面拆分；所有拆改通过 **Facade + Re-export** 保持既有 `import` 路径与测试 monkeypatch 100% 向后兼容。

---

## 一、架构判断矩阵

| 目标文件/目录 | 当前规模 | 扇入引用 | 近期活跃度 | 架构判定 | 优先级 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `_vidres/MoneyPrinterTurbo/` | 338 `.py` / 102,103 行 | 0 处代码导入 | 静态外部仓库 | **必须隔离**：已 gitignore 但 `pyproject.toml` mypy exclude 缺失，拖垮静态检查与检索 | **P0** |
| `api/main.py` | 2,022 行 / 63 函数 | 30 文件 | 高频（20+ commits） | **必须拆分**：装配、生命周期、5 个中间件、4 个异常处理器、4 组业务路由强混 | **P1** |
| `modules/thinking/core/model_runner.py` | 5,203 行 / 2 类 101 方法 | 59 文件 | 高频（20+ commits） | **必须分期拆分**：`ModelRunner`（4,332 行，单方法 839 行）+ `ModelRunnerManager`（692 行）混装 | **P1** |
| `modules/thinking/api_stream.py` | 2,506 行 / 2 类 27 函数 | 61 文件 | 高频（20+ commits） | **应当拆分**：传输连接层、692 行 `think()` 编排层、HTTP/WS 路由层三层混装 | **P2** |
| `modules/desktop_pet/skydive_runtime/orchestrator.py` | 2,646 行 / 45 方法 | 10 文件 | 活跃开发中 | **应当趁早拆**：当前扇入仅 10 文件，四条执行路径（单步、快路径、审批执行、自思考）挤在一类 | **P2** |
| `modules/desktop_pet/pet_engine.py` | 1,241 行 / 39 方法 | 34 文件 | 高频 | **轻度抽离**：仅需剥离 `_AudioPlayer` 与语音路由桥接，主体保持 ~900 行内 | **P3** |
| `modules/desktop_pet/react_loop.py` | 1,179 行 / `CustomLoop` 1,038 行 | 20 文件 | 中频 | **暂缓拆分**：单一职责（ReAct 循环），方法均匀（最大 142 行），扩展新策略时再抽 helper | **P3** |
| `modules/desktop_pet/api.py` | 861 行 / 29 端点 | 28 文件 | 中频 | **不拆文件**：路由聚合可读性高，仅将 `pet_chat_stream`（142 行）核心组装下沉至引擎层 | **不拆** |
| `modules/desktop_pet/store.py` | 828 行 / 30 方法 | 25 文件 | 中频 | **不拆文件**：单一 SQLite 仓储类，共用连接与事务边界，强拆易引入碎片与循环依赖 | **不拆** |

---

## 二、分模块拆分架构设计

### 1. P0：外部仓库与静态检查边界治理
- **现状**：`_vidres/MoneyPrinterTurbo/` 未被 git 跟踪（`.gitignore` 已忽略），也无任何 Python 模块 `import`；但 `pyproject.toml` 的 `[tool.mypy]` `exclude` 未包含 `_vidres/`、`_mptlibs/`、`dist/`、`build/`。
- **架构动作**：
  1. 立即在 `pyproject.toml` 的 `[tool.mypy]` `exclude` 中补充 `_vidres/`、`_mptlibs/`、`dist/`、`build/`。
  2. `_vidres/` 与 `_mptlibs/` 属于本地外部素材/工具，不做静默删除，建议迁至仓库外部目录并通过路径配置引用。

### 2. P1-A：`api/main.py` 路由与横切关注点分层
- **目标架构**：将 `api/main.py` 收缩为“应用装配与兼容性门面”，横切层与业务路由按领域拆到同级子模块：
  - `api/errors.py`：集中注册 4 个全局异常处理器（`AppError`、`HTTPException`、`RequestValidationError`、`Exception`）。
  - `api/routers/knowledge.py`：`/knowledge/docs`、`/knowledge/ingest`、`/knowledge/search`、`/knowledge/reindex`、`/knowledge/stats` 及请求模型与 `_kb_service()`。
  - `api/routers/management.py`：`/management/orchestration/agents/*` 与 `/management/persona-presets/*`。
  - `api/routers/system.py`：`/`、`/.well-known/agent.json`、`/observability/traces*`、`/health`、`/system/doctor`、`/system/licenses`、`/system/legal`、`/system/latest-version` 及版本比较工具函数。
  - `api/routers/config.py`：`/config`、`/config/personas`、`/config/memory-libs*`、`/config/persona/{role}`、`/config/tools/{role}`、`/config/model-params/{role}`、`/config/api-key`、`/config/client-session`、`/config/{key}`。
  - `api/main.py`：保留 `lifespan`、中间件（认证、请求 ID、日志、限流）、静态目录挂载、`register_module_routers(app)`，并 re-export 被单测直接引用或 monkeypatch 的符号（如 `_fetch_latest_release_version`、`_parse_tag_version`、`_cmp_versions`、`_kb_service`、`_SIMPLE_API_KEY`、`request_counts` 等）。
- **依赖方向**：`api/main.py` → `api/errors.py` & `api/routers/*` → `config.settings` / `infra.*` / `modules.*`（严格单向，无环）。注意对 `_SIMPLE_API_KEY`、`_is_loopback_client`、`_apply_prevent_sleep`、`_should_auto_launch_pet_window` 等测试常 patch 的状态，路由内通过轻量回调或 `api.main` 运行期读取保持 monkeypatch 生效。

### 3. P1-B：`modules/thinking/core/model_runner.py` 分阶段拆解
因扇入高达 59 个文件，采用**分阶段零破坏拆分**：
- **Phase 1（本批次实施，立减 ~800 行）**：
  - 新建 `modules/thinking/core/runner_manager.py`，迁出：
    - `ModelRunnerManager`（692 行）
    - 全局注册表 `_runner_managers`、`_runner_managers_lock`、`_session_memory_context`、`_session_extra_context`
    - 顶层函数 `get_runner_manager`、`remove_runner_manager`、`reject_session_user_responses`
  - `model_runner.py` 保留全部上述符号的 re-export，保证 59 个调用方及单测（如 `mr._runner_managers`、`mr.get_runner_manager`、`mr.reject_session_user_responses`）零改动通过。
- **Phase 2（后续批次）**：
  - `runner_tool_executor.py`：拆分 839 行的 `_execute_react_turn_tools` 与 203 行的 `_generate_with_tools` 为独立工具执行器。
  - `runner_prompt_context.py`：迁出提示词构建与上下文滚动摘要（`_maybe_summarize_context`、`_build_awakening_prompt`、`_build_system_prompt_for_mode`、`_load_structured_history`）。
  - `runner_control_handlers.py`：迁出角色与委托控制处理器（`_handle_create_agent`、`_handle_update_persona`、`_handle_query_delegation`、`_handle_resume_delegation`、`_handle_inspect_delegation`）。

### 4. P2：`api_stream.py` 与 `skydive_runtime/orchestrator.py`（第二批次规划）
- **`modules/thinking/api_stream.py`**：
  - 拆出 `connection_manager.py`（WS/SSE 连接与事件信封）与 `stream_thinking_system.py`（将 692 行 `think()` 拆为 4 阶段），`api_stream.py` 保留路由与 re-export。
- **`modules/desktop_pet/skydive_runtime/orchestrator.py`**：
  - 拆出 `fast_executor.py`（流式快路径 471 行）、`action_executor.py`（派发/审批/校验 421 行）、`autothink_runner.py`（后台自思考与工具 ReAct 288 行），`SkydiveOrchestrator` 收敛至 700~900 行。

---

## 三、备份、验证与回滚策略

1. **代码备份**：重构前已将 `pyproject.toml`、`api/`、`modules/thinking/core/model_runner.py`、`modules/thinking/api_stream.py`、`modules/desktop_pet/` 打包备份至 `data/temp/refactor_backup_20261221/pre_refactor_snapshot.tar.gz`（位于 `.gitignore` 忽略路径，不污染 git 状态）。
2. **验证标准**：每个子批次完成后使用 `.venv311/bin/pytest` 运行相关单元测试及契约测试，确保 0 回归后再推进下一批次。
3. **回滚命令**：如需一键恢复到重构前状态，执行 `tar -xzf data/temp/refactor_backup_20261221/pre_refactor_snapshot.tar.gz` 并清理新增的拆分文件即可。


---

## 执行结果总览（Batch 1 – Batch 3 已完成）

备份快照：`data/temp/refactor_backup_20261221/pre_refactor_snapshot.tar.gz`

| 目标文件 | 拆分前 | 拆分后 | 降幅 | 拆出子模块 |
| --- | ---: | ---: | ---: | --- |
| `api/main.py` | 2,017L | **1,014L** | -49.7% | `api/errors.py` (85L), `api/routers/{system,config,knowledge,management}.py` |
| `modules/thinking/core/model_runner.py` | 5,203L | **1,681L** | -67.7% | `runner_manager.py` (687L), `runner_control_handlers.py` (489L), `runner_tool_executor.py` (868L), `runner_wakeup.py` (605L), `runner_context_prompt.py` (963L) |
| `modules/thinking/api_stream.py` | 2,506L | **1,076L** | -57.1% | `connection_manager.py` (246L), `stream_thinking_system.py` (1,251L) |
| `modules/desktop_pet/skydive_runtime/orchestrator.py` | 2,646L | **1,445L** | -45.4% | `fast_executor.py` (505L), `action_executor.py` (373L), `autothink_runner.py` (407L) |
| `modules/desktop_pet/pet_engine.py` | 1,237L | **537L** | -56.6% | `pet_voice_mixin.py` (417L), `pet_context_mixin.py` (328L) |
| `modules/desktop_pet/react_loop.py` | 1,179L | **860L** | -27.1% | `react_loop_tools.py` (339L) |
| `modules/desktop_pet/api.py` & `store.py` | 861L / 828L | 保持未拆 | — | 单一职责高内聚，按设计决策保留 |
| `pyproject.toml` | — | 已更新 | — | `[tool.mypy]` `exclude` 新增 `_vidres/`、`_mptlibs/`、`dist/`、`build/` |
