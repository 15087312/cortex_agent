# 死代码逐函数「留存 / 接线 / 删除」决策分析（2026-11-23）

> 前置报告：`docs/plan/dead-code-audit-2026-11-23.md`（哪些是死代码）
> 本文件回答：**每一处是否值得留存或接线，正反理由与建议**。
> 纪律：每条正/反理由必须给出 `文件:行号` 或明确事实依据；不为凑篇幅编造用途。
> 状态：**未修改任何生产代码**，仅做决策分析。

## 0. 决策口径

| 判定 | 含义 |
|---|---|
| **KEEP** | 保持现状（含测试专用 API / 明确兼容用途），不接线、不删除 |
| **WIRE** | 值得接入真实链路（补 schema / 补周期任务 / 补调用点 / 修复潜在 bug） |
| **DELETE** | 确认无价值，可删除（连同死测试/常量/doc 引用同步清理） |
| **CONFIRM** | 属产品/API 取舍或外部调用方未知，先登记 `docs/BUGS_REQUIRING_CONFIRMATION.md`，不擅自改 |

判断维度（每条理由至少命中其一并给出证据）：
- 功能价值：是否承载真实能力（回滚/恢复/配置/诊断/扩展点）
- 接线成本：补接需要改几处、是否触及安全/并发/提示词
- 替代路径：是否已有更优实现（重复即删除理由）
- 外部契约：README/API/i18n/测试是否承诺该能力
- 风险：曝光给模型/用户后的误用与越权面

---

## 1. cli_tui / api / config / tool_manager

| 候选（文件:行） | 正方（留存/接线证据） | 反方（删除证据） | 建议 |
|---|---|---|---|
| `repl.py:1237 REPL._rollback_file_changes` | 提供 git 级回滚兜底：`git status → checkout -- . → clean -fd`（:1242-1286），理论可覆盖非文件历史场景。 | 实际回滚统一走 `_rollback_and_delete_session`(:1175) → `history.rollback_session()`(:1191)；全仓零调用；且 `checkout -- .`+`clean -fd`(:1270/1279) 会误删无关未提交改动，有破坏性。 | **DELETE** — 已被按会话精确回滚取代且实现危险。 |
| `repl.py:1292 REPL._fork_session` | 功能完整：建新会话→`copy_messages_to_session`→切换（:1297-1322）；`SessionActionMenu` 类文档明确承诺"分叉"（session_action_menu.py:11）。 | 菜单仅有 delete/rollback/continue/cancel 四个按钮（:49-52/:61-66），`commands.py:46-57` 无 `/fork`，零调用。 | **WIRE** — 在菜单加按钮并在 :1134-1144 分派；文档已承诺该功能。 |
| `api_client.py:71 APIClient.get_memory` | 后端 `GET /management/memory` 存活（management/api.py:902-917），契约测试覆盖（test_api_contract.py:209-225）；QUICKSTART.md:44 承诺 `/memory` 查看记忆状态。 | `commands.py:46-57` 未注册 `/memory`，`_handle_command`(:864-948) 无分支；TUI 只调 get_status/get_sessions/get_config（repl.py:958/972/1404），本方法零调用。 | **WIRE** — 注册 `/memory` 命令调用本方法，兑现文档承诺。 |
| `cordex_store.py:24 write_debug_log` | 按时间戳+会话标签落盘调试日志（:25-28），`DIRS["debug"]`(:10) 目录已建。 | 仅定义；调试面板走内存 `state.debug_events`（state.py:74、debug_panel.py:54）由 WS 填充（repl.py:299-307），无文件读取方；真正落盘的是 `write_edit_history`(:31, repl.py:1070)。 | **DELETE** — 无写入方/读取方，调试展示已改内存态。 |
| `cordex_store.py:46 read_todo` | 提供读取 `~/.cordex/todos/todos.json` 的能力（:47-53）。 | 仅定义；repl.py:260 明确"todos 在终端里没有面板，不凭空造一个"，无写入方与消费方。 | **DELETE** — TUI 明确不展示 todos，可连同 `DIRS["todos"]`(:13) 清理。 |
| `prompt_input.py:52 PromptInput.set_approval_mode` | 配套 CSS `PromptInput.approval-mode` 仍在（repl.py:102-105），审批流程存活（repl.py:334-354）。 | 零调用；`_approval_mode` 仅在 __init__(:28) 与本方法(:54) 出现且无读者；审批已由独立 `ApprovalSelect` 承载（repl.py:337-354），"输入 y/n"占位是旧设计。 | **DELETE** — 输入框内审批交互被 ApprovalSelect 取代，CSS 一并死。 |
| `registry.py:52 _spec_format` | 抽取了"按 api_format 取类并回退 OpenAI"逻辑（:53-54），可作统一入口。 | 仅定义处出现；`create()`(:99) 与 `get_provider_class_by_name`(:78-81) 均内联同一 `_FORMAT_MAP.get(...) or _DEFAULT`。 | **DELETE** — 私有且逻辑已内联。 |
| `registry.py:61 ProviderRegistry.resolve_spec` | 公共注册表方法，按供应商名解析目录条目（:62-63），可供插件/外部方使用。 | 全仓零调用含测试；`create()` 直接 `get_spec(provider_name)`(:97)，`get_provider_class_by_name`(:78) 也直查目录。 | **CONFIRM** — 公共 API 语义完整但无内部引用，确认外部无依赖后删。 |
| `settings.py:449 Settings.set_persona` | 公共配置 setter，单测保护（test_settings_ext.py:170/175-176/331/342），文档列为 setter 家族（03-backend-config-security.md:261/283）。 | 生产写入改用原子 `set_persona_and_override`（api/main.py:1370-1373）；`delete_custom_agent` 已合并单次写（settings.py:664）；无生产调用。 | **CONFIRM** — 公共 API+测试保护，确认兼容需求后决定。 |
| `settings.py:546 Settings.set_system_override` | 公共 setter，单测覆盖（test_settings_ext.py:180/182），文档列为配置 API（03-backend-config-security.md:261/283）。 | 生产走 `set_persona_and_override`（api/main.py:1370）及 schema+save_user_config（:1631-1665）；TEST_ONLY。 | **CONFIRM** — 与 set_persona 同理，确认外部调用方后删或保留兼容。 |
| `settings.py:697 Settings.deactivate_same_tier` | 实现"同层只留一个激活"规则（:698-709），bugfix 文档记录过该语义（01-backend-thinking.md:451/461）。 | 已被原子 `deactivate_and_set_active` 取代并真实使用（api/main.py:1521-1524、model_runner.py:2305）；仅单测引用（test_settings_ext.py:273-282），文档描述的是旧实现。 | **DELETE** — 被原子版完全取代，保留只会误导。 |
| `settings.py:744 Settings.get_persona_preset` | 预设管理 API 存活：`get_persona_presets` 用于 `/management/persona-presets`（api/main.py:1537-1540），getter 有单测（test_settings_ext.py:295-296）。 | `apply_persona_preset` 自己内联查字典（settings.py:771-772），API 无单条 GET 路由（api/main.py:1537-1546），除测试外零调用。 | **CONFIRM** — 要补单条 GET 则 WIRE，否则删。 |
| `settings.py:1515 Settings.sqlite_url` | 常规 ORM 配置属性，有单测（test_settings_ext.py:65-67、test_database.py:157）。 | DB 层自建 URL（modules/database/connection.py:31-38），本属性无生产引用。 | **DELETE** — 与 DatabaseConfig.get_url 重复且无人调用。 |
| `tool_manager.py:207 ToolManager.call_from_json` | 提供 JSON 解析调用并打 `source=json`（:214-224），单测覆盖（test_tool_manager.py:192-202、test_tool_manager_api.py:242-267）。 | `/tools/call-json` 端点自行解析（tool_name/name、params/arguments，api.py:109-118）并直调 call_tool_sync，且带安全门（:117）；本方法零生产调用，字段协议还不一致（方法用 `tool`:215 vs 端点 `tool_name`:112）。 | **DELETE** — 端点自带解析+安全门，本方法属重复旧路径。 |
| `tool_registry.py:484 unregister_by_plugin` | ARCHITECTURE.md:894 将其列为注册表公开 API（按 plugin_name 批量注销，:484-499），单测覆盖（test_tool_registry_ext.py:180-190）。 | 全仓无生产调用；插件现用 scope effect / `ToolRegistry.provide` 随作用域生灭（plugin_api.py:197-214），卸载不走批量注销。 | **CONFIRM** — 文档承诺的公共 API，确认无第三方插件依赖后删。 |
| `tool_registry.py:707 ToolRegistry.clear_dynamic` | 一键清理 source=dynamic 工具（:707-721），冒烟脚本做隔离用（scripts/test_ai_tools_full.py:286）。 | 生产零调用，仅测试/脚本引用（test_tool_registry_ext.py:306-311）；工具生命周期由 `unregister`/scope 管理（ai_tools.py:445/525、plugin_api.py:210）。 | **DELETE** — 纯测试夹具价值，可用具体 unregister 替代。 |
| `context_budget.py`（:112/:127/:136/:155/:190 整模块） | 完整子系统（分配/角色分档/推荐），14 项单测（test_context_budget.py:63-111）；`estimate_tokens` 已接 context_controller 端口（:87-92）。 | 除这些方法自身外生产零调用；预算未被上下文装配使用，`allocate` 中 :56 的减法结果甚至未使用。 | **CONFIRM** — 有设计与测试但整模块未接线，确认是否纳入 prompt 装配，否则连同测试删。 |
| `tool_discovery.py`（:180/:194/:219 整模块） | 模块 docstring 规划 Phase1-3 工具发现（:1-19），9 项单测（test_tool_discovery.py:49-66/108-136）；plugin_api.py:205 仍将 tool_discovery 列为 `_tools` 读者。 | 生产零调用；`recommend_tools_for_task`(:194-210) 仅包装 search，`get_tools_by_category`(:180-188) 可由注册表直接过滤，全局单例无消费者。 | **CONFIRM** — 规划中 API+测试齐全但未接线，确认是否落地，否则删。 |

## 2. infra / database / model / knowledge / data_process

| 候选（文件:行） | 正方（留存/接线证据） | 反方（删除证据） | 建议 |
|---|---|---|---|
| `infra/watchdog.py:185 require_cortex_sys_path` | docstring(:185-190) 自述用于 `python frontend/xxx.py` 直跑时补 `sys.path`，有防护意图。 | 全仓仅定义；转发壳 `cortex/watchdog.py:15-22` 的 import 与 `__all__` 刻意不含它；无生产/测试/字符串引用。 | **DELETE** — 转发层已刻意不导出，所谓用途从未接线。 |
| `session_repo.py:61 get_messages_after_id` | `:63-66` 定义 `(created_at, id)` 复合水位线，语义完整；兄弟方法 :84 用同思路。 | 全仓零调用含测试；生产水位线走 `get_messages(after_created_at, after_id)`：model_runner.py:1732-1736 → dialog_memory.py:127-131。 | **DELETE** — 已被 `get_messages` 水位线参数取代。 |
| `session_repo.py:579 clear_context_summary` | docstring(:580) 覆盖真实需求（编辑/删除/清空消息时摘要失效），有非致命保护。 | 仅定义；6 处失效路径全调内部事务版 `_clear_context_summary_in_session`（:377/390/410/639/671/695）。 | **DELETE** — 公开包装零调用，实际清理由内部方法完成。 |
| `pet_engine.py:885 _AudioPlayer.playing` | 提供"TTS 是否仍在播"状态，直觉可用于防重入。 | 全仓无读者；`play_async`:889-894 先 `stop()` 已保证互斥。 | **DELETE** — 属性无读者，互斥已由 `play_async→stop` 实现。 |
| `task_queue.py:130 PetTaskQueue.running_kind` | :85 注释标注"诊断用"，:192/201/206 持续维护状态。 | 只有写没有读（:85/130-131/151/192/201/206），诊断属性无消费者。 | **DELETE** — 只写不读的诊断 getter。 |
| `knowledge/store.py:150 KnowledgeStore.reset_instance` | docstring(:151)"释放单例（切换配置/测试隔离用）"，配套 `close()`:157。 | 全仓仅定义，**连测试都没有**；单例切换/测试隔离均未使用。 | **DELETE** — 零引用（含测试），声称用途未落地。 |
| `startup_timer.py:27 elapsed_since_t0` | 暴露进程起点耗时的简单诊断工具。 | 仅定义；`report`:31-44 自己用 `_T0` 计算（:37/:43），本函数零调用。 | **DELETE** — `report` 已内联同样计算。 |
| `base_model.py:317 _build_headers` | 集中处理 anthropic 与 Bearer 两种头，测试 `test_base_model_ext.py:300/306` 保护。 | 仅定义+测试；生产头由 provider 构造 `config/providers/anthropic.py:16-21 build_headers`。 | **DELETE** — 被 provider 层重复实现取代。 |
| `base_model.py:330 _messages_to_anthropic` | 完整转换 system/tool_result/tool_use，测试 :314-346。 | 仅定义+测试；生产走 `AnthropicProvider.build_request`:24-56。 | **DELETE** — 生产请求构造在 provider，本方法仅测试。 |
| `base_model.py:369 _parse_anthropic_response` | 解析 content blocks → ChatResponse，测试 :353-381。 | 仅定义+测试；生产用 `AnthropicProvider.parse_response`:79-112（同逻辑）。 | **DELETE** — provider 自带解析，重复实现。 |
| `base_model.py:420 _update_usage_stats` | 维护请求计数/耗时/token 统计，测试 :407-420。 | 仅定义+测试；`generate`/`chat` 主链路不调用 → 线上统计值恒为 0。 | **DELETE** — 私有统计写入无生产调用；若要保留统计需先 WIRE 主链路。 |
| `base_model.py:465 _log_response` | 记录 status/elapsed/tokens 摘要，测试 :466-468。 | 被 `_log_response_body`:461 取代，生产 3 处均调新版（large_model_client.py:140/297/414）。 | **DELETE** — 旧版日志被明确取代。 |
| `web_search.py:201 _DDGHTMLFallbackParser`（含 3 handler） | docstring"备用解析器"，`_parse_html_results`:246 有 `parser_class` 注入点；测试实例化（test_web_search.py:93/103/1201）。 | 生产默认 `_DDGHTMLParser`(:248)，引擎注册 :971-976 不含 fallback；3 个 handler 零引用。 | **WIRE** — 在主解析器异常分支接上 fallback（已有注入点+测试），否则整类删除。 |
| `infra/mcp/factory.py:93 shutdown_mcp` | 关闭所有 MCP 连接并清全局(:95-104)，`MCPServerManager.shutdown`:297-306 已实现，测试覆盖正常/异常/重复；审计 §6.4 已登记"生命周期缺口"。 | 生产零调用；`api/main.py` 关闭栈 :140-199/:322-326 注册了 DB/PID/子进程/桌宠/模型，独缺 MCP。 | **WIRE** — 在 `api/main.py` AsyncExitStack 注册它，修复关闭时连接泄漏。 |
| `infra/mcp/server_manager.py:287 replace_server` | README.md:307/310、README.en.md:307/310、ARCHITECTURE.md:625/631 **对外公开承诺**的热插拔 API；测试 :283/:295。 | 生产零调用；仅 `remove_server`/`add_server` 被内部使用；文档承诺未兑现。 | **KEEP** — 删除需同步改文档；可后续 WIRE 到管理端点兑现承诺。 |
| `base_model.py:471 get_usage_stats` / `:483 reset_usage_stats` | 公共统计 API，测试保护（test_base_model_ext.py:409/415/421-422）。 | 仅测试；无管理端点暴露，且 `_update_usage_stats` 无生产调用 → 线上值恒为 0。 | **CONFIRM** — 统计三件套整体未接线：要么接管理端点+主链路计数，要么一起删。 |
| `file_history.py:149 get_version` / `:158 get_latest` / `:201 get_all_versions` / `:212 rollback_file` | 带 `@link:block Retrieve` 标记，构成完整查询/回滚 API；测试密集。 | 生产工具只用 `get_initial` + 手写回滚（file_history_tools.py:87/116/139）与 `rollback_session`(repl.py:1191)；4 方法仅测试。 | **CONFIRM** — 公共查询/回滚 API 仅测试，删除属 API 决策；`rollback_file` 与工具内手写回滚明显重复。 |
| `disk_cache.py:172 hset`/`:192 hget`/`:209 hgetall`/`:244 add_to_recent`/`:248 get_recent`/`:252 flush_prefix` | DiskCache 单例在生产**是活的**（management/api.py:1406-1409、collector.py:238-241 调 `get_stats`）；6 方法形成 hash/最近访问 API，测试充分。 | 6 方法生产零调用；线上只用到 `get_stats`。 | **CONFIRM** — 活对象上的死方法：确认无外部调用方后可删，否则作为公共缓存 API 保留。 |
| `knowledge/store.py:355 get_chunk` | 与 `get_chunks`:360、`list_chunks_by_doc`:371 构成完整读取 API，测试 :117/:126。 | 仅测试；生产检索用 `retrieval.py:88 store.get_chunks(...)`，单条读取无需求。 | **CONFIRM** — 公共读取 API 的自然补齐且有测试，但无生产调用方。 |
| 未用 import：`speaker_classifier.py:8 io`、`video_analyzer.py:19 math`、`screen_diff_server.py:18 subprocess`/`:20 tempfile` | 仅是 import，保留无行为收益；对照 `image_analyzer.py:151/185 import llava` 带 `# noqa: F401` 且是可选依赖探测——本 4 项无此类标记。 | `io` 文件内仅此一处（:9 tempfile 才在 :101 使用）；`math` 仅此一处；`subprocess`/`tempfile` 在 screen_diff_server 仅此两处。 | **DELETE** — 4 个 import 全无引用且无 noqa 兼容理由。 |
| `security_gate.py:42 PORT_EVENT_SINK` | 与 :39-47 的 PORT_GATE/PORT_PERMISSION/PORT_API 并列，看似公共端口命名表的一部分。 | 常量名与字符串值全仓仅定义；`security_system/__init__.py:56/57/113/146` 注册的是 callback installer/emitter 等，无 event_sink provider；`mcp/tool_service.py:42 event_sink` 是另一概念。 | **DELETE** — 端口常量从未注册任何 provider，纯命名残留。 |

## 3. thinking / memory / desktop_pet / output_system / perception

| 候选 | 正方（留存/接线证据） | 反方（删除证据） | 建议 |
|---|---|---|---|
| `controller.py:104 tokenize` | 同族 `count_tokens`/`estimate_tokens`/`count_messages_tokens`(:79/99/114) 活跃，单例由 context/__init__.py:14 导出；docstring(:105) 自述调试用。 | 全仓仅定义；测试只覆盖 `estimate_tokens`；生产走 compression.py:30/34、context_budget.py:92。 | **DELETE** — 无调用/测试，能力被 `count_tokens` 覆盖。 |
| `dialog_memory.py:266 get_dialog` | docstring(:271-274) 承诺"DB 优先 + 内存兜底、与前端同源"，语义比裸 `load_dialog_from_db` 完整。 | 全仓仅定义；生产全部直接调 `load_dialog_from_db`（chat_gateway.py:827/848、model_runner.py:1704/1733、api_stream.py:585、context_slicer.py:14）。 | **DELETE** — fallback 分支从未被需要，调用方已绕过。 |
| `model_runner.py:979 _are_all_delegations_done` | 语义清晰，与批量唤醒同文件(:1118-1129)，可复用。 | 仅定义；兄弟 `_count_pending_delegations`(:988) 在 :1118 被调用；编排器另有内联检查 multi_model_orchestrator.py:726。 | **DELETE** — 已被 :1118 的计数路径取代。 |
| `workflow_orchestration.py:777 get_active_pipeline` | `_active_pipelines` 注册表(:766)真实在用，getter 是配套只读面，与 cancel 系列(:781/:791)构成管理接口。 | 仅定义；调用方直接访问字典或走 cancel 系列（model_runner.py:3787/5222）。 | **DELETE** — 零调用的注册表 getter，注册表保留。 |
| `collector.py:86 ModuleRegistry.update_status` | :86-92 是 `ModuleInfo.status/last_check/info` 的唯一写入口，测试覆盖；管理 API 对外暴露模块状态(management/api.py:116/141/151)。 | `StatusCollector.collect_all()`(:123-136) 及 `_collect_*` 只返回临时 dict，从不写回注册表；管理 API 均未调用。 | **CONFIRM** — 公共状态写入 API，无外部集成则删，否则接进 `collect_all()`。 |
| `causal_graph.py:226 _update_metrics` | :226-235 是唯一重算 `node_count` 的路径，而 `get_metrics()`(:248-254) 由管理 API 暴露(management/api.py:1210-1211) → 现网 node_count 恒为 0(:147)，是真实指标 bug 的修复点。 | 仅测试调用；生产在 :782-783 内联维护 query_count/edge_count，被视作旧替代路径。 | **WIRE** — 在 `get_metrics()`/写路径补调用修复指标，**不要删**。 |
| `causal_graph.py:788 get_related_events` | :788-794 实现"节点→关联事件"反向查询；管理 API 节点详情(management/api.py:1219/1232-1243)存在同语义内联实现，可直接替换；测试 :269。 | 仅测试调用；管理 API 选择内联而非调用它；无 related-events 路由/工具。 | **WIRE** — 用它替换 management/api.py:1232-1243 的内联循环。 |
| `depth_recall.py:63 _get_min_confidence` | 读 `CAUSAL_MIN_CONFIDENCE`(settings.py:383)，与已接线的同族 `_get_confidence_max()`(:200→:592) 设计一致；配置静默失效属明确 bug（审计 §6.1）。 | 仅测试；`deep_recall` 把 min_confidence 硬编码 0.2(:209) 并逐处透传(:250-282)。 | **WIRE** — 默认值改为 `_get_min_confidence()`（详见 §4 同一决策）。 |
| `event_reducer.py:206 set_model` | docstring(:207)"兼容旧 API"，属向后兼容契约；测试 :87-89。 | 仅测试；生产全部走构造器 DI（memory_bank.py:215/267、continuous_thinker.py:332、threshold_extract.py:142）。 | **DELETE** — 兼容承诺仅存在于 docstring，无外部调用方。 |
| `actions.py:78 actions_by_category` | :68-70 已预建 `_BY_CATEGORY`，函数是零成本只读视图；测试 :48-49。 | 仅测试；API 暴露 `CATEGORIES`+`public_actions()`(desktop_pet/api.py:78-79) 与 `get_action()`(:134-141)。 | **DELETE** — 数据面已被 API 覆盖，保留 `_BY_CATEGORY` 即可。 |
| `pet_engine.py:853 _last_assistant_same_as_raw` | 返回命中内容而非 bool，docstring 自述"供测试审计…揭示为什么重复落库"，对排查有诊断价值。 | 仅测试；生产防重走兄弟方法 `_last_assistant_same_as`(:835)，定位已明确为测试专用。 | **DELETE** — 纯测试审计辅助，非产品功能。 |
| `pet_engine.py:939 _play_audio` | 独立音频播放实现，测试仍 monkeypatch 它，看似兼容回退。 | 仅定义+残留 monkeypatch；生产 `_after_reply` 走 `self._player.play_async(path)`(:826)，`_AudioPlayer` 更完整(可打断 :915-922)；测试 patch 的是死路径。 | **DELETE** — 连同 test_pet_engine.py:317 的无效 monkeypatch 一起清理。 |
| `react_loop.py:428 _messages_chars` | 命名清晰，docstring 标注"8k 预算粗估用"，测试 :883-887。 | 仅测试；兄弟 `_context_overflow`(:415-425) 已内联相同求和(:422-425)。 | **DELETE** — 或把 `_context_overflow` 改为调用它，保留单一实现。 |
| `react_loop.py:721 register_loop` | **有意设计的扩展钩子**：docstring"注册自定义循环（用户设计好后在此挂载）"，:122 说明挂载方式；`build_react_loop`(:727-734) 从 `_REGISTRY` 实例化，PetConfig 有 `loop_type`(store.py:109/248、api.py:37)；测试 :1015-1040。 | 仅测试调用；无内置插件实际注册，存在被滥用理论风险。 | **KEEP** — 用户扩展 API，消费端真实存在，勿按死代码删。 |
| `voice/pipeline.py:163 notify_tts_ready` / `:171 notify_tts_finished` | pipeline.py:8/:65 与 ws_handler.py:4 明确承诺"TTS 合成后推 URL / 状态"；:167/:173 分别是 tts_url 推送与 `on_speaking_end()→IDLE` 的唯一入口；测试 :343-359/682。 | 仅测试；WS handler 只驱动 start/feed_audio/stop(ws_handler.py:53/62/77)，无 TTS URL 推送路径。 | **WIRE** — 补齐 WS→TTS 通知链路，否则全双工语音永远回不到 IDLE（与 §4 同一决策）。 |
| `turn_manager.py:102 on_thinking_end` | :102-104 是唯一 `THINKING→SPEAKING` 转换，`_on_final()` 只调 `on_thinking_start()`(pipeline.py:161)，缺这环则卡在 THINKING；测试 :105/117/129/358。 | 仅测试；生产无人调用，状态机确实不完整。 | **WIRE** — 回复完成后调用它（与上行联动），不要删。 |
| `event_store.py:352 increment_mention` | 维护 `mention_count` 话题热度；docs/bugfixes/02:355 明确登记"P2 后续：无调用方"；测试 :113-120。 | 仅测试；EventReducer 合并路径未调用它；文档自认无调用方。 | **CONFIRM** — 已知 P2 待接线；若不做热度统计则删，勿无声删除。 |
| `event_store.py:596 search_by_importance` | 按 importance 排序查询，管理/探针场景可复用；测试 :136-139、test_memory_search.py:252/258。 | 仅测试；生产检索走 EventRetrieval.retrieve/retrieve_mixed，无路由/工具暴露。 | **CONFIRM 或 DELETE** — 无消费方的查询 API；若计划做管理端点则保留。 |
| `result_fusion.py:92 recall_and_fuse` | :92-122 是"深度优先→浅层回退"完整融合编排，设计上比生产路径更完整；同文件 `format_deep_recall_result`(:32) 是活跃的。 | 仅测试；生产用 `format_deep_recall_result` 手写编排（continuous_thinker.py:265-279、probe_tools.py:54/79）；docs/bugfixes/02:355 明确称 result_fusion 为死代码。 | **WIRE 或 DELETE** — 优先替换 :273-279 手写编排；否则删本方法（保留 :32）。 |
| `output_system/core.py` 等 9 个方法（:46/50/54/151/164/169/172/193/196） | :45 docstring 明确"公开 API（供管理接口/测试调用）"；:46-52 是 `validate()` 用到的校验开关；:169-196 是 InputController 透明转发层；测试全面覆盖。 | 仅测试；`/output/*` 端点只用 `output_text`(api.py:79/90)，键鼠端点直接调 input_controller(api.py:108/121/343/350)，转发层被绕过；无管理端点用这些开关。 | **CONFIRM** — 文档声明公开 API 但零生产消费；确认无外部集成后统一删，或接进管理端点。 |
| `output_system/distributor.py:42 register_callback` / `:87 distribute_stream` | :23 callbacks 会被 `distribute()`(:65-66) 真实消费，是完整回调/流式扩展面；测试覆盖。 | 仅测试；生产无回调注册点，流式输出走 `stream_output`(:45-57) 被 `process()`(:137) 直接使用。 | **CONFIRM** — 插件式回调但零注册方；无外部插件契约则删。 |
| `ui_interactor.py` 6 个语义动作（:96/117/179/260/283/292） | 模板匹配/元素级点击/输入/悬停/滚动的完整实现；ARCHITECTURE.md:844/.en:877 承诺语义动作 `click_element("保存按钮")` 运行时重检坐标；api.py:20 导入该模块。 | 仅测试；API 实际只调 capture_screen/detect_ui_elements/find_and_click/click_at_position(api.py:250/267/294/296)，且 `find_and_click`(:241-258) 本身是 mock stub；文档承诺的语义点击未接通。 | **CONFIRM** — 有文档背书但未接线；要么把 find_and_click 接到这些能力，要么连同文档收敛后删。 |
| `change_event.py:24 ChangeEvent.to_prompt` | :24-46 为文件/对话/屏幕/语音四类变化提供唯一格式化逻辑；perception/__init__.py:8 导出该公共类型；13 处测试引用。 | 生产无任何 `ChangeEvent(...)` 实例化；提示文本由别处生成；同类 `Skill.to_prompt_block` 在 composer.py:223 有真实调用，形成对照。 | **DELETE** — 零实例化的数据类型方法；若启用变化事件注入再恢复。 |
| `memory_bank.py:235 schedule_extract` | docs/bugfixes/07:161/.en:109 **明确"保留为兼容方法（测试仍用）"**，是有记录的兼容决策；测试 :164-191；去重逻辑完整。 | 同两份文档明确"生产不再调用"；生产走 should_extract/schedule_batch_extract(:215-233)；仅测试引用。 | **CONFIRM** — 有文档承诺，删除需同步移除测试并更新文档；若不再需要兼容则删。 |

## 4. 常量 / 模块级 / 前端 / 潜在 bug

| 候选 | 正方（留存/接线证据） | 反方（删除/维持证据） | 建议 |
|---|---|---|---|
| `control_tools.py:529 SET_MEMORY_FOCUS_TOOL`（半接线） | schema 完整(:529-551)；执行链完整 model_runner.py:3716-3719 + 分类 :3572/:3588；消费真实存在 workflow_thinker.py:138/:306/:489 → `retrieve_mixed()`（event_retrieval.py:180-226）按主题配比注入（MEMORY_INJECTION.md:105-106）；测试 test_model_runner_ext2.py:1167。 | `_CONTROL_TOOL_SCHEMAS`:634-654 未收录 → 模型拿不到 schema，工具不可达；`mix` 无 key/权重校验（:542-546、model_runner.py:3717），可借提示注入强制单一主题；`_memory_focus` 设置后无重置路径（:307），全会话持续并增加每次 retrieve 成本；tier 白名单曾因误暴露 `read_context` 出回归（bugfixes/01:359-365）。 | **CONFIRM（倾向 WIRE）** — 若接需同时补 schema+白名单（建议仅 large）+ `mix` 校验+重置；否则连执行分支一并删。 |
| `message_bus.py:29 CLEANUP_INTERVAL` | 模块承诺"TTL 自动清理"(:9)；`cleanup()`:382-403 能清过期消息与悬挂 Future；未读队列的过期消息会占位；总线使用面广（api_stream.py:793、blackboard.py:547、model_runner.py:721），maxlen=1000(:86)。 | 常量全仓仅定义(:29)，`cleanup()` 无生产调用（仅测试）；`request()` 超时自清 Future(:265-269)、`send_response` 已 pop(:283)、expired 消费时过滤(:65-66) → 无实际功能缺口；接周期任务要挂 lifespan 并处理跨事件循环锁(:98-120)。 | **DELETE（常量）** — 若确认内存问题再单独开单接周期清理，不为常量接线。 |
| `projections.py:21 PROJECTION_KEYS` | 覆盖真实发射 key：`todos`(model_runner.py:1927)、`runners`/`contextPressure`(projections.py:172-173)、`tokenUsage`(:210)、`workflow`(workflow_projection.py:15/:94)，可作 key 契约防拼写。 | 常量零引用；发射点用字面量且 `emit_projection()` 不校验 key(:27-38)；前端按 key 覆盖、未知忽略(:20-21)；`workflow` 已有独立常量；docstring 说"四个 key"(:7) 而常量列 5 个，已失同步。 | **DELETE** — 若真要契约，再 WIRE 成 `emit_projection` 的 key 校验并同步 docstring。 |
| `session_graph.py:18 _MAX_EDGES` / `:19 _MAX_NODES` | 注释明示"每会话上限"，但 `record()` 只增不减(:43-73)、`snapshot()/restore()` 全量持久化(:107-124)，长会话/多专家可能无界增长。 | 全仓仅定义；节点按 model_id(:44)、边按 `from\|to\|type`(:77) 去重，增长受专家实例数约束；强加 40/200 会丢历史边、改变 UI 图谱，`restore()` 的旧快照还可能被瞬间裁剪。 | **WIRE（低风险）** — 在 `record()`/`restore()` 按 `last_ts` 淘汰最旧节点/边；若产品要求全量保留则删常量。 |
| `depth_recall.py:28 _TRIGGER_PATTERNS` | 列出逻辑诉求词(:28-35)，docstring(:9-12) 把"逻辑词触发"列为触发条件。 | 零引用；实际走 `classify_intent()`(:116) → `_INTENT_PATTERNS`(:38-46)，后者已覆盖全部词；前者是过期副本；测试只验行为。 | **DELETE** — 保留 `_INTENT_PATTERNS` 为唯一真源。 |
| `mcp_screen_source.py:39 _CHANGE_THRESHOLD` / `:41 _IDLE_RESET_INTERVAL` | 分别代表最小变化面积与无变化后的强度复位；`consecutive_no_change` 已在维护(:88/:468/:477)，像预留策略参数。 | 二者零引用；真实阈值来自 `settings.SCREEN_DIFF_CHANGE_THRESHOLD`(:74, settings.py:1109)；兄弟常量 `_HIGH_CHANGE_THRESHOLD` 在 :474 真被使用，对照明显；无 idle-reset 行为，接线=新增功能而非修 bug。 | **DELETE 两者** — 若要 idle reset，作为独立功能设计。 |
| `security_gate.py:42 PORT_EVENT_SINK` | 与 :39-47 九个端口常量并列，名义上可接 `ToolEventSinkPort`(tool_service.py:37-42)。 | 零引用；其他 PORT_* 都有 register/resolve(:113-121/:149/:587)；安全事件实际走 `register_event_emitter`(:124)/`register_event_callback_installer`(:93)，刻意用固定 dispatcher 保证 per-session 分发（bugfixes/06:435-437 记录过串台回归），端口化会重新引入风险。 | **DELETE** |
| `desktop_pet/proactive.py` 整模块 | `ProactiveTrigger` 实现感知→截屏 VLM→`pool.add("screen.vision", ...)`(:34-88)，与现有感知注入同能力；曾被列为主动触发系统（EVALUATION_REPORT.md:99）。 | 无生产 import（仅 conftest 清理列表）；新路径 pet_engine.py:620-624 输出前视觉采集（8s 缓存/60s 失败冷却），:684 注释明确"替代旧的持续 proactive 后台检测"；两套并存=重复截屏/VLM 费用与重复注入，旧冷却/阈值(proactive.py:26-27)与新缓存冲突。 | **DELETE** — 确认无插件/外部调用后；若产品坚持要后台主动视觉，须先撤掉输出前采集，二选一。 |
| `frontend/src/test/helpers.js:22 silenceVueWarnings` | 与 createTestPinia/stubFetch/routeFetch 同属测试 helper(helpers.js:5/11/29)，可屏蔽 Vue 噪音告警。 | 全前端仅定义处；`config.global.config.warnHandler = () => {}`(:22-24) 是全局副作用，静默所有告警会掩盖真实 bug。 | **DELETE** — 将来需要时应在单个 spec 内局部设置并恢复。 |
| `depth_recall.py:209` 硬编码 `min_confidence`（潜在 bug） | `_get_min_confidence()`(:63) 读 `CAUSAL_MIN_CONFIDENCE`(settings.py:383) 却无生产调用；:209 硬编码 0.2 并传入 6 处图/树遍历(:249-282)；同类 `_get_confidence_max()`(:200) 已在 :592 接线，属明确不一致。 | 默认值恰好同为 0.2(settings.py:383)，当前行为无变化；改默认影响 result_fusion.py:113-115、continuous_thinker.py:277 的深度回忆门槛，需回归评测（曾出噪声假因果链，bugfixes/02:125）；显式传参应保留覆盖权。 | **WIRE** — 签名改 `min_confidence: Optional[float] = None`，缺省取 `_get_min_confidence()`，显式传参优先。 |
| `turn_manager.py:102 on_thinking_end`（潜在 bug） | 状态机 THINKING→SPEAKING(:5-7/:102-104)，`_on_final()` 只调 `on_thinking_start()`(pipeline.py:161)，WS 只驱动 start/feed_audio/stop(ws_handler.py:56/65/80) → 一轮结束停在 THINKING，前端状态与 TTS 无法闭环。 | 实时总开关 `PERCEPTION_VOICE_REALTIME=false`(settings.py:1047) 默认关闭，影响面仅 opt-in；`notify_tts_ready/finished`(pipeline.py:163-173) 同样无调用，只补 end 会推到 SPEAKING 后照样卡住，可能属整体重设计。 | **CONFIRM→WIRE（成组修）** — 回复完成时调 `on_thinking_end` + TTS ready/finished 并补 WS 推送；否则整套实时语音状态机一并停用/删除。 |
| `mcp/factory.py:93 shutdown_mcp` 生命周期 | 启动 `server_mgr.start_all()`(factory.py:83-87)，关闭链 api/main.py:140-181/:316-326 无 `shutdown_mcp()`(:93-104)，`shutdown_all_children`(:167-168) 只收编进程 → MCP session 未优雅关闭。 | `shutdown_mcp` 用 `asyncio.new_event_loop()`(factory.py:98)，在 lifespan 异步收尾调用会与运行 loop 冲突；`_manager` 只在 get_server_manager()(:39-48) 路径赋值，端口接管时可能 None；子进程已被 kill，进程级无泄漏，需先确认是否真有 client 资源。 | **CONFIRM（倾向 WIRE）** — 改 async `await manager.shutdown()` 挂进 lifespan AsyncExitStack，确认端口/单例路径后再接。 |

## 5. 汇总建议

### 5.1 判定分布（按四组决策行统计，含跨组同一决策的重复列示）

| 建议 | 行数 | 典型 |
|---|---|---|
| **DELETE** | 40 | 被取代的 setter/helper（`deactivate_same_tier`、`call_from_json`、`base_model` 五个旧 helper）、零读者属性/常量、4 个无引用 import、前端死 helper |
| **WIRE** | 12 | `shutdown_mcp`、`causal_graph._update_metrics`/`get_related_events`、`_get_min_confidence`、DDG fallback、voice 状态机、session_graph 上限 |
| **KEEP** | 3 | `react_loop.register_loop`（用户扩展钩子）、`MCPServerManager.replace_server`（README/ARCHITECTURE 公开承诺） |
| **CONFIRM** | 23 | 公共 setter/查询 API、文档承诺但未接线的能力（fork/memory/语义点击）、统计与缓存 API、实时语音成组修复 |

### 5.2 优先 WIRE（低成本、修真实缺陷）

1. **`shutdown_mcp` 接 lifespan**：MCP session 关闭泄漏（改 async 后挂 `AsyncExitStack`，注意端口/单例路径）。
2. **`causal_graph._update_metrics` 补调用**：管理 API 暴露的 `node_count` 现网恒为 0，属监控失真。
3. **`causal_graph.get_related_events` 替换管理 API 的内联循环**：消除同语义重复实现。
4. **`depth_recall._get_min_confidence` 缺省接线**：`CAUSAL_MIN_CONFIDENCE` 配置静默失效（签名改 `Optional[float]=None`）。
5. **`_DDGHTMLFallbackParser` 接主解析器异常分支**：已有 `parser_class` 注入点与测试，成本最低。
6. **`session_graph` 上限应用在 `record()`/`restore()`**：防长会话无界增长（若产品要全量则删常量）。

### 5.3 优先 DELETE（无入口、无承诺、风险最低）

- 4 个无引用 import（`io`/`math`/`subprocess`/`tempfile`）；
- 无 provider 的 `PORT_EVENT_SINK`、失同步的 `PROJECTION_KEYS`、过期副本 `_TRIGGER_PATTERNS`/`_CHANGE_THRESHOLD`/`_IDLE_RESET_INTERVAL`；
- 被同文件更优实现取代的 `tokenize`/`get_dialog`/`_are_all_delegations_done`/`get_active_pipeline`/`clear_context_summary`/`get_messages_after_id`；
- `base_model` 5 个被 provider 层取代的旧 helper、`ToolManager.call_from_json`、`repl._rollback_file_changes`（且 `clean -fd` 有破坏性）。

### 5.4 文档已承诺、应 WIRE 或同步收敛文档

- `repl._fork_session`（SessionActionMenu 类文档承诺"分叉"）、`APIClient.get_memory`（QUICKSTART/契约测试承诺 `/memory`）；
- `MCPServerManager.replace_server`（README/ARCHITECTURE 承诺热插拔，故 KEEP，后续可接管理端点）；
- `ui_interactor` 语义动作（ARCHITECTURE.md:844 承诺 `click_element("保存按钮")`，当前 `find_and_click` 是 stub）；
- 全双工语音的 TTS URL 推送与状态回 IDLE（pipeline.py/ws_handler.py docstring 承诺）。

### 5.5 决策纪律

1. **本文件未改任何生产代码**；所有 CONFIRM 项按 `full-audit-2026-11-23.md` §3 先登记 `docs/BUGS_REQUIRING_CONFIRMATION.md`。
2. DELETE 时同步清理对应测试与文档引用（如 `prompt_input` CSS、`test_pet_engine.py:317` 无效 monkeypatch、`07-desktop-pet.md:161` 兼容说明）。
3. WIRE 时每项必须补一条真实链路测试（禁只断言 mock 被调用），并跑相关单测 + 一条端到端。
4. 跨组重复决策（深度回忆阈值、实时语音、`set_memory_focus`）按**一次决策**执行，不要分两次改。
