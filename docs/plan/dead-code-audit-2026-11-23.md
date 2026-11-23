# 全项目死代码审计报告（2026-11-23）

> 依据：`docs/plan/full-module-checklist.md`（398 Python / 131 前端 / 423 测试文件清单）
> 配套纪律：`docs/plan/full-audit-2026-11-23.md` §0/§3、`docs/bugfixes/09-process-docs.md` §130/§133
> 结论标准：每条给出 `文件:行号` + 实际读码/全仓 grep 证据；**未删除任何代码**，删除需单独确认。
> 复现：`python docs/plan/deadcode_scan.py . > /tmp/raw.txt`（前端用 `js_deadcode_scan.py .`），
> 原始输出存档 `docs/plan/deadcode-scan-raw.txt`（含全部 311 个初筛候选与假阳性）。
> **后续决策**：`docs/plan/dead-code-keep-or-wire-2026-11-23.md`（逐函数正反理由与 KEEP/WIRE/DELETE/CONFIRM 建议）。

## 0. 范围与方法

| 项 | 数值 |
|---|---|
| 生产 Python 文件（api/config/cortex/infra/modules/utils/cli_tui + bootstrap/main） | 332 |
| 前端源码文件（frontend/src） | 124 |
| 测试 Python 文件 | 423 |
| AST 扫描到的函数/方法定义 | 3533 |
| 初筛候选 | 311（零引用 93 / 仅测试引用 218） |
| 前端导出符号 | 36（初筛未引用 1） |

方法：
1. AST 全仓扫描：收集函数定义、`Name`/`Attribute` 加载、字符串字面量（覆盖 `getattr`/配置字符串/工具名）、装饰器名；分别统计生产引用与测试引用。
2. 框架钩子识别：FastAPI `middleware`/`exception_handler`、Textual `on_*`/`compose`/`action_*`/`render`/`watch_*`/`BINDINGS`、Pydantic `field_validator`/`model_post_init`、SQLAlchemy `listens_for`、`HTMLParser` 回调等按命名/装饰器识别，并逐个确认注册点或实例化点。
3. 人工复核：对全部 93 个零引用候选及关键「仅测试引用」项，逐函数读实现 + 全仓 grep（含 YAML/JSON/文档/字符串/端口名），给出 CONNECTED / DEAD / NEEDS-CONFIRMATION 判定。
4. 修正说明：首版扫描脚本误把嵌套目录 `infra/tool_manager/tools` 当顶层 `tools` 排除，导致工具调用被误判；已修正后重跑（本文件数据为修正后结果）。

## 1. 结论摘要

| 判定 | 数量 | 说明 |
|---|---|---|
| CONNECTED（框架钩子/动态入口，非死代码） | 约 70 | 零引用是 AST 假阳性：装饰器、命名约定、基类回调、同文件调用 |
| **DEAD（确认死代码）** | **约 55 个函数 + 9 个常量 + 4 个 import + 1 个前端导出** | 无任何生产/测试/动态引用，或被同文件死分支取代 |
| TEST-ONLY（生产链路未连接，仅测试调用） | 约 60+ | 公共 API/测试替身，删除属于 API 决策，需确认 |
| NEEDS-CONFIRMATION | 约 15 | 设计选择（生命周期/公共查询 API），按 §3 风险纪律先登记不改 |

---

## 2. 确认死代码（逐函数，含证据）

### 2.1 cli_tui / api / config（group A 复核）

| 函数 | 证据（全仓 grep 只有定义处，无调用/字符串/动态入口） |
|---|---|
| `cli_tui/screens/repl.py:1237 REPL._rollback_file_changes` | 实际回滚走 `_rollback_and_delete_session`(:1175) → `history.rollback_session()`(:1191)；本 git 回滚方法无调用 |
| `cli_tui/screens/repl.py:1292 REPL._fork_session` | `SessionActionMenu` 无 fork 动作（:62-66 仅 delete/rollback/continue/cancel），无 `/fork` 命令 |
| `cli_tui/services/api_client.py:71 APIClient.get_memory` | 兄弟方法 `get_status`/`get_sessions` 有调用；本方法仅定义 |
| `cli_tui/services/cordex_store.py:24 write_debug_log` | 仅定义；实际写的是 `write_edit_history`（repl.py:795 等） |
| `cli_tui/services/cordex_store.py:46 read_todo` | 仅定义；`DIRS["todos"]` 无消费方 |
| `cli_tui/widgets/prompt_input.py:52 PromptInput.set_approval_mode` | 非框架钩子；`_approval_mode` 只在 `__init__`(:28) 与本方法(:54) 出现 |
| `config/providers/registry.py:52 _spec_format` | `create()`(:99) 内联了同样的 `_FORMAT_MAP.get(...) or _DEFAULT` 逻辑 |
| `config/providers/registry.py:61 ProviderRegistry.resolve_spec` | `create()` 直接调 `get_spec(provider_name)`(:97) |

### 2.2 infra / data / database / knowledge（group B 复核）

| 函数 | 证据 |
|---|---|
| `infra/watchdog.py:185 require_cortex_sys_path` | 仅定义；`cortex/watchdog.py:15-22` 转发层刻意未导出它 |
| `modules/database/session_repo.py:61 SessionRepository.get_messages_after_id` | 实际按水位线取消息走 `get_messages(after_created_at, after_id)`（model_runner.py:1732-1736 → dialog_memory.py:127-131） |
| `modules/database/session_repo.py:579 SessionRepository.clear_context_summary` | 6 处失效路径全走内部 `_clear_context_summary_in_session`（:377/390/410/639/671/695） |
| `modules/desktop_pet/pet_engine.py:885 _AudioPlayer.playing` | 生产只用 `stop()`（:139/220/283）与 `play_async()`(:826)，属性无人读 |
| `modules/desktop_pet/task_queue.py:130 PetTaskQueue.running_kind` | 仅写 `_running_kind`（:85/151/192/201/206），属性无读者 |
| `modules/knowledge/store.py:150 KnowledgeStore.reset_instance` | 全仓仅定义 1 处（连测试都没有） |
| `utils/startup_timer.py:27 elapsed_since_t0` | `report` 自己从 `_T0` 算耗时（:37/:43），本函数无调用 |
| `infra/model/base_model.py:317 _build_headers` | 仅定义 + 测试；生产 header 由 provider 层构造 |
| `infra/model/base_model.py:330 _messages_to_anthropic` | 仅定义 + 测试；生产走 provider 适配 |
| `infra/model/base_model.py:369 _parse_anthropic_response` | 仅定义 + 测试；生产走 provider 解析 |
| `infra/model/base_model.py:420 _update_usage_stats` | 仅定义 + 测试；`generate`/`chat` 主链路不调用 |
| `infra/model/base_model.py:465 _log_response` | 被 `_log_response_body` 取代（large_model_client.py:140/297/414） |
| `infra/tool_manager/tools/web_search.py:201 _DDGHTMLFallbackParser` | 类仅测试实例化（test_web_search.py:93/103/117/1201）；生产默认 `_DDGHTMLParser`（:248）。其 3 个 handler 随类一起死 |

### 2.3 thinking / memory / desktop_pet（group C 复核）

| 函数 | 证据 |
|---|---|
| `modules/thinking/context/controller.py:104 ContextController.tokenize` | 仅定义；线上是 `count_tokens`/`estimate_tokens`（:79/:99 → compression.py:30/34、context_budget.py:92 端口） |
| `modules/thinking/context/dialog_memory.py:266 get_dialog` | 仅定义；生产直接调 `load_dialog_from_db`（chat_gateway.py:827/848、model_runner.py:1704/1733、api_stream.py:585、context_slicer.py:14） |
| `modules/thinking/core/model_runner.py:979 _are_all_delegations_done` | 仅定义；批量唤醒用兄弟方法 `_count_pending_delegations()`（:1118，定义 :988），编排器另有内联检查（multi_model_orchestrator.py:726） |
| `modules/thinking/core/workflow_orchestration.py:777 get_active_pipeline` | 仅定义；注册表本身在用，但直接访问 `_register_pipeline`(:468/:769)、`cancel_delegation_pipeline`(:781 ← model_runner.py:3787)、`cancel_session_pipelines`(:791 ← model_runner.py:5222)，getter 无调用 |
| `modules/management/core/collector.py:86 ModuleRegistry.update_status` | 仅测试；管理 API 用 `get_all_modules`/`get_module`/`collect_all`（management/api.py:49/115/149） |
| `modules/memory/causal_graph.py:226 _update_metrics` | 仅测试；`get_metrics()`(:237) 读 `_metrics`，但计数在 :782-783 内联维护，此方法是旧替代路径 |
| `modules/memory/causal_graph.py:788 get_related_events` | 仅测试；管理 API 只有 `get_causal_graph`/`get_causal_node_detail`/`get_causal_tree_from_node`（:1088/1168/1214），无 related-events 路由/工具 |
| `modules/memory/depth_recall.py:63 _get_min_confidence` | 仅测试；`deep_recall()` 用硬编码 `min_confidence: float = 0.2`(:209)，导致 `CAUSAL_MIN_CONFIDENCE`（config/settings.py:383）运行时不生效（**潜在 bug**） |
| `modules/memory/event_reducer.py:206 EventReducer.set_model` | 仅测试；docstring 自述"兼容旧 API"，生产用构造器 DI（memory_bank.py:215-220） |
| `modules/desktop_pet/actions.py:78 actions_by_category` | 仅测试；API 暴露 `CATEGORIES` + `public_actions()`（desktop_pet/api.py:77-78）和 `get_action()`(:134) |
| `modules/desktop_pet/pet_engine.py:853 _last_assistant_same_as_raw` | 仅测试；docstring"供测试审计"，生产用 `_last_assistant_same_as`(:835) |
| `modules/desktop_pet/pet_engine.py:939 _play_audio` | 仅定义 + 残留 monkeypatch；`_after_reply` 走 `self._player.play_async(path)`(:826) |
| `modules/desktop_pet/react_loop.py:428 _messages_chars` | 仅测试；兄弟方法 `_context_overflow` 内联了同样的求和（:422-425） |
| `modules/desktop_pet/voice/pipeline.py:163 notify_tts_ready` / `:171 notify_tts_finished` | 仅测试；WS handler 只驱动 `start`/`feed_audio`/`stop`（ws_handler.py:53/62/77），无 TTS URL 推送路径 |
| `modules/desktop_pet/voice/turn_manager.py:102 on_thinking_end` | 仅测试；`_on_final()` 只调 `on_thinking_start()`（pipeline.py:161），生产无人调 `on_thinking_end()` → 语音状态机停在 `THINKING`（**潜在 bug**） |
| `modules/memory/event_store.py:352 increment_mention` / `:596 search_by_importance`；`modules/memory/result_fusion.py:92 recall_and_fuse` | 仅测试；生产记忆路径用 `format_deep_recall_result`（continuous_thinker.py:266/279、probe_tools.py:54） |

**CONNECTED（勿删）**：`modules/memory/causal_graph.py:421 ensure_node` 被已注册工具 `memory_manage` 真实调用（memory_manage.py:163/195/206/207）；`workflow_checkpoint.py:179 get_checkpoint` 被 `scripts/verify_workflow_live.py:198` 调用（仅演示脚本，无生产调用方）。

### 2.4 未使用的模块级常量

| 常量 | 证据 |
|---|---|
| `infra/security_gate.py:42 PORT_EVENT_SINK = "security.event_sink"` | 字符串值与常量名全仓仅定义处 |
| `modules/memory/depth_recall.py:28 _TRIGGER_PATTERNS` | 全仓仅定义 |
| `modules/perception/difference/sources/mcp_screen_source.py:39 _CHANGE_THRESHOLD` / `:41 _IDLE_RESET_INTERVAL` | 全仓仅定义（阈值已内联在他处） |
| `modules/thinking/communication/message_bus.py:29 CLEANUP_INTERVAL` | 全仓仅定义；`full-audit-2026-11-23.md` §93 已登记"定义后从未被生产周期调用" |
| `modules/thinking/core/control_tools.py:529 SET_MEMORY_FOCUS_TOOL` | **半接线**：`_CONTROL_TOOL_SCHEMAS`(:634-654) 未收录它，模型看不到 schema；但 `model_runner.py:3716`/`workflow_react.py:39` 有处理分支 → 工具实际不可达 |
| `modules/thinking/projections.py:21 PROJECTION_KEYS` | 各 key 以字面量散落在 api_stream.py:1724 等处，常量无引用 |
| `modules/thinking/session_graph.py:18 _MAX_EDGES` / `:19 _MAX_NODES` | 全仓仅定义（会话图上限未实际生效） |

### 2.5 未使用的 import（去掉 `__init__.py` 再导出与 `from __future__` 后）

| 文件:行 | import |
|---|---|
| `infra/data_process/core/speaker_classifier.py:8` | `io`（文件内仅此一处） |
| `infra/data_process/core/video_analyzer.py:19` | `math`（文件内仅此一处） |
| `infra/mcp/servers/screen_diff_server.py:18` | `subprocess`（文件内仅此一处） |
| `infra/mcp/servers/screen_diff_server.py:20` | `tempfile`（文件内仅此一处） |

> `image_analyzer.py:151/185 import llava` 带 `# noqa: F401`，是可选依赖探测，保留。

### 2.6 前端

| 文件:行 | 符号 |
|---|---|
| `frontend/src/test/helpers.js:22 silenceVueWarnings` | 全前端仅定义处，未引用 |

---

## 3. 仅测试引用（生产链路未连接，需产品/API 决策）

代表性条目（完整 311 项初筛列表见 `docs/plan/deadcode-scan-raw.txt`）：

- `config/settings.py`: `set_persona`(:449)、`set_system_override`(:546)、`deactivate_same_tier`(:697)、`get_persona_preset`(:744)、`sqlite_url`(:1515) — 生产已改用 `set_persona_and_override` / 原子写入路径；仅 `test_settings_ext.py` 调用。
- `infra/tool_manager/tool_manager.py:207 call_from_json` — `/tools/call-json` 实际直接调 `call_tool_sync`（api.py:118）。
- `infra/tool_manager/tool_registry.py:484 unregister_by_plugin` / `:707 clear_dynamic` — 仅测试。
- `infra/tool_manager/context_budget.py` 全部方法（:112/:127/:136/:155/:190） — 生产无调用方，模块整体未接线。
- `infra/tool_manager/tool_discovery.py` 全部方法（:180/:194/:219） — 同上。
- `infra/mcp/factory.py:93 shutdown_mcp` — 应用关闭链（api/main.py:145/167-181/322-326）未调用；疑似生命周期接线缺口。
- `infra/mcp/server_manager.py:287 replace_server` — README/ARCHITECTURE 宣传的热插拔 API，仅测试调用。
- `infra/model/base_model.py:471 get_usage_stats` / `:483 reset_usage_stats` — 公共统计 API，仅测试。
- `modules/cortex/file_history.py:149 get_version` / `:158 get_latest` / `:201 get_all_versions` / `:212 rollback_file` — 生产工具用 `get_initial` + 手写回滚；这些查询/回滚方法仅测试。
- `modules/database/disk_cache.py` 的 `hset/hget/hgetall/add_to_recent/get_recent/flush_prefix` — 仅测试。
- `modules/output_system/core.py` 的 `enable_content_check`(:46)、`enable_format_check`(:50)、`set_interrupt`(:54)、`output_code`(:151)、`output_system_msg`(:164)、`move_mouse`(:169)、`click_mouse`(:172)、`pause_input`(:193)、`resume_input`(:196) — `/output/*` 端点只调 `output_text`（api.py:79/90）。
- `modules/output_system/distributor.py:42 register_callback` / `:87 distribute_stream` — 仅测试。
- `modules/output_system/ui_interactor.py` 的 `find_element_by_image`(:96)/`find_all_elements_by_image`(:117)/`click_element`(:179)/`type_at_element`(:260)/`hover_element`(:283)/`scroll_at_element`(:292) — 仅测试。
- `modules/perception/change_event.py:24 ChangeEvent.to_prompt` — 仅测试。
- `modules/desktop_pet/memory_bank.py:235 schedule_extract` — `docs/bugfixes/07-desktop-pet.md` §118 明确"兼容方法，生产不再调用"。
- `modules/desktop_pet/proactive.py` 整个模块（`ProactiveTrigger`） — 无生产导入；pet_engine.py:684 注释"替代旧的持续 proactive 后台检测"。仅测试 conftest 清理列表提到模块名。

---

## 4. 零引用但 CONNECTED（AST 假阳性，勿删）

- FastAPI：`api/main.py` 6 个 `@app.middleware`(:590/655/683/696/783/846) + 3 个 `@app.exception_handler`(:901/910/932)；各业务路由文件（`modules/management/api.py`、`output_system/api.py`、`perception/difference/api.py`、`security_system/api.py`、`chat_gateway.py`）的端点由 `@router.*` 装饰并在 `api/main.py:883-889` 挂载，AST 看不到按名调用。
- 同文件内调用：扫描器按"全仓名字出现次数"统计时会漏掉同文件相邻调用，复核确认 `causal_graph.py:256 record_query_time`（:549/562/575）、`event_store.py:472 add_embedding`/`:498 remove_embedding`（:330/:489）、`api_stream.py:51/63/71/135/1473`（:137/161/177/1941/503）、`blackboard.py:838 to_state_dict`（:931）等均在生产链路中。
- Textual：`cli_tui` 全部 `compose`/`on_*`/`action_*`（`BINDINGS` 如 repl.py:119-127）/ `render` / `watch_focus_index`(:178) / `@on` 回调(:228)，对应类均在 `repl.py compose()` 中实例化。
- Pydantic：`config/settings.py` 5 个 `field_validator`(:910-941) + `model_post_init`(:1179)。
- SQLAlchemy：`modules/database/connection.py:66 @event.listens_for(..., "connect")`。
- HTMLParser 回调：`web_search.py` `_DDGHTMLParser`/`_SogouParser`/`_BingCNParser`/`_BaiduParser` 的 `handle_starttag/endtag/data` 由 `parser.feed(html)` 触发（:250/425/536/631），引擎注册于 :971-976。
- 端口注册：`infra/security_gate.py:93 register_event_callback_installer` 由 `modules/security_system/__init__.py:56/95/98` 调用。

---

## 5. 说明与建议

1. **未删除任何代码**：死代码判定只针对"无入口、无动态引用"，公共 API/抽象接口一律归 NEEDS-CONFIRMATION。
2. `SET_MEMORY_FOCUS_TOOL` 是"半接线"：处理分支存在但 schema 未注册，模型不可见；建议要么补进 `_CONTROL_TOOL_SCHEMAS`，要么连同分支删除（属功能取舍）。
3. `modules/desktop_pet/proactive.py`、`infra/tool_manager/context_budget.py`、`tool_discovery.py` 是**整模块级**未接线；删除前确认是否有插件/外部调用方。
4. `scripts/`、`tools/`、`frontend/e2e/` 为按设计独立运行的工具/冒烟脚本，不参与服务链路，不计死代码。
5. 按 §3 纪律，设计取舍类项应先登记到 `docs/BUGS_REQUIRING_CONFIRMATION.md`，不擅自改语义。

## 6. 顺带发现的潜在 bug（非"删代码"范畴，建议单独开单）

1. **深度回忆阈值配置静默失效**：`modules/memory/depth_recall.py:209` 把 `min_confidence` 硬编码为 `0.2`，而 `_get_min_confidence()`（:63，读 `config/settings.py:383 CAUSAL_MIN_CONFIDENCE`）无生产调用方 → 用户配置不生效。同类 getter `_get_confidence_max()`(:200) 是接线的。
2. **桌宠语音状态机卡在 THINKING**：`modules/desktop_pet/voice/turn_manager.py:102 on_thinking_end` 无生产调用；`pipeline.py:161 _on_final()` 只调 `on_thinking_start()`，`notify_tts_finished`(:171) 也无人调用 → 一轮结束后不会回到 idle。
3. **`set_memory_focus` 工具半接线**：见 §2.4 —— 执行分支在，schema 不在可见工具表，模型无法调用。
4. **`shutdown_mcp` 生命周期缺口**：见 §3 —— 应用关闭链未调用 MCP 关闭函数。
