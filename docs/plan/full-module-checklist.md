# 全项目模块功能与文件检查清单
> 生成方式：按目录扫描源码（排除缓存/构建/数据/日志目录）。每条带 `- [ ]` 的项用于逐步排查跟踪。
> 配套纪律：`docs/plan/full-audit-2026-11-23.md` 与 `docs/bugfixes/09-process-docs.md` §130/§133/§134。
>
> **死代码审计结果（2026-11-23）已产出**：`docs/plan/dead-code-audit-2026-11-23.md`。
> 本清单的 `- [ ]` 仍是后续逐项跟踪用；死代码维度的结论（确认死代码 / 仅测试引用 /
> 框架钩子假阳性）与 `文件:行号` 证据见该报告；逐函数「留存/接线/删除」正反理由见
> `docs/plan/dead-code-keep-or-wire-2026-11-23.md`。**未删除任何代码**。
## 总览
- Python 源码文件：**398**
- 前端源码文件：**131**
- 测试文件：**423**（unit/integration/external/leak）
- 文档：`docs/`（bugfixes 按模块拆分的 §1–§135 经验记录）

## 一、按功能模块的源码与检查项
### `modules/thinking`
**功能：** 多模型思考主链：编排器、ReAct/工作流、模型 runner、委托、消息总线、上下文/记忆、控制工具、技能、探针、轻思考器

**排查状态：** 已深度排查（思考链/委托/消息总线/事件端点/工作流）

**关联测试：** 114 个（示例：`test_external_adapters.py`, `test_external_api_stream.py`, `test_external_probe_tools.py`, `test_external_scheduled_tasks.py`, `test_api_stream.py`, `test_api_stream_system.py`, `test_blackboard_repo.py`, `test_chat_gateway.py`, `test_conscience.py`, `test_frontend_channel.py`, `test_identity_loader.py`, `test_skills_manager.py`, `test_thinking_e2e.py`, `test_leak_blackboard_state.py`, `test_leak_connection_manager.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/thinking/__init__.py` — 27 行
- [ ] `modules/thinking/adapters.py` — 78 行
- [ ] `modules/thinking/api_stream.py` — 2260 行
- [ ] `modules/thinking/attachment_handler.py` — 194 行
- [ ] `modules/thinking/chat_gateway.py` — 1097 行
- [ ] `modules/thinking/chat_light/__init__.py` — 0 行
- [ ] `modules/thinking/chat_light/context_slicer.py` — 57 行
- [ ] `modules/thinking/chat_light/continuous_thinker.py` — 361 行
- [ ] `modules/thinking/chat_light/model_runner.py` — 92 行
- [ ] `modules/thinking/chat_light/prompt_composer.py` — 133 行
- [ ] `modules/thinking/cognition/__init__.py` — 19 行
- [ ] `modules/thinking/cognition/blackboard.py` — 951 行
- [ ] `modules/thinking/cognition/context_slicer.py` — 250 行
- [ ] `modules/thinking/communication/__init__.py` — 16 行
- [ ] `modules/thinking/communication/addressing.py` — 68 行
- [ ] `modules/thinking/communication/interface.py` — 24 行
- [ ] `modules/thinking/communication/message_bus.py` — 460 行
- [ ] `modules/thinking/conscience.py` — 515 行
- [ ] `modules/thinking/context/__init__.py` — 24 行
- [ ] `modules/thinking/context/compression.py` — 66 行
- [ ] `modules/thinking/context/controller.py` — 193 行
- [ ] `modules/thinking/context/dialog_memory.py` — 280 行
- [ ] `modules/thinking/context/manager.py` — 104 行
- [ ] `modules/thinking/context/pool.py` — 149 行
- [ ] `modules/thinking/context/sources/event_memory_source.py` — 32 行
- [ ] `modules/thinking/context/sources/perception_source.py` — 35 行
- [ ] `modules/thinking/core/__init__.py` — 49 行
- [ ] `modules/thinking/core/continuous_thinker.py` — 80 行
- [ ] `modules/thinking/core/control_tools.py` — 670 行
- [ ] `modules/thinking/core/delegation_port.py` — 297 行
- [ ] `modules/thinking/core/model_runner.py` — 5265 行
- [ ] `modules/thinking/core/process_collector.py` — 187 行
- [ ] `modules/thinking/core/workflow_checkpoint.py` — 204 行
- [ ] `modules/thinking/core/workflow_orchestration.py` — 829 行
- [ ] `modules/thinking/core/workflow_projection.py` — 90 行
- [ ] `modules/thinking/core/workflow_react.py` — 624 行
- [ ] `modules/thinking/core/workflow_streaming.py` — 366 行
- [ ] `modules/thinking/core/workflow_thinker.py` — 1457 行
- [ ] `modules/thinking/frontend_channel.py` — 303 行
- [ ] `modules/thinking/identity.py` — 441 行
- [ ] `modules/thinking/identity_loader.py` — 174 行
- [ ] `modules/thinking/model_factory.py` — 422 行
- [ ] `modules/thinking/multi_model_orchestrator.py` — 932 行
- [ ] `modules/thinking/pending_requests.py` — 183 行
- [ ] `modules/thinking/ports.py` — 32 行
- [ ] `modules/thinking/probes/__init__.py` — 6 行
- [ ] `modules/thinking/probes/probe_permission.py` — 265 行
- [ ] `modules/thinking/probes/probe_tools.py` — 190 行
- [ ] `modules/thinking/projections.py` — 237 行
- [ ] `modules/thinking/runtime_expert.py` — 808 行
- [ ] `modules/thinking/scheduled_tasks.py` — 263 行
- [ ] `modules/thinking/session_graph.py` — 152 行
- [ ] `modules/thinking/skills/__init__.py` — 30 行
- [ ] `modules/thinking/skills/manager.py` — 388 行
- [ ] `modules/thinking/skills/skill.py` — 49 行
- [ ] `modules/thinking/tool_events.py` — 184 行
- [ ] `modules/thinking/tool_view.py` — 493 行
- [ ] `modules/thinking/turn_images.py` — 28 行
- [ ] `modules/thinking/value_formatter.py` — 62 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/security_system`
**功能：** 工具安全门控、权限控制器、审批 Future、安全审计、安全 API

**排查状态：** 已深度排查（门控/权限/审批 Future/自限范围）

**关联测试：** 11 个（示例：`test_audit_logger.py`, `test_content_validator.py`, `test_core_interfaces.py`, `test_core_validator.py`, `test_management_interface.py`, `test_output_validator.py`, `test_security_interface.py`, `test_security_level.py`, `test_switch_manager.py`, `test_tool_permission_controller.py`, `test_tool_permission_controller_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/security_system/__init__.py` — 151 行
- [ ] `modules/security_system/api.py` — 132 行
- [ ] `modules/security_system/audit_logger.py` — 74 行
- [ ] `modules/security_system/interface.py` — 55 行
- [ ] `modules/security_system/security_level.py` — 78 行
- [ ] `modules/security_system/switch_manager.py` — 44 行
- [ ] `modules/security_system/tool_permission_controller.py` — 574 行
- [ ] `modules/security_system/tool_security_gate.py` — 774 行
- [ ] `modules/security_system/validators/__init__.py` — 12 行
- [ ] `modules/security_system/validators/content_validator.py` — 40 行
- [ ] `modules/security_system/validators/core_validator.py` — 98 行
- [ ] `modules/security_system/validators/output_validator.py` — 24 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/perception`
**功能：** 屏幕/语音/文件/环境/CDP 感知采集、检测、注入与路由

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 33 个（示例：`test_perception_density.py`, `test_perception_real_screen.py`, `test_perception_pipeline.py`, `test_change_event.py`, `test_context_budget.py`, `test_context_dialog_memory.py`, `test_context_manager.py`, `test_context_pool_ext.py`, `test_context_slicer.py`, `test_database_models.py`, `test_detectors.py`, `test_difference_detector.py`, `test_mcp_screen_source.py`, `test_mcp_screen_source_ext.py`, `test_ocr_detector_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/perception/__init__.py` — 106 行
- [ ] `modules/perception/change_event.py` — 46 行
- [ ] `modules/perception/detectors/__init__.py` — 4 行
- [ ] `modules/perception/detectors/base.py` — 50 行
- [ ] `modules/perception/detectors/hotkey_voice_detector.py` — 345 行
- [ ] `modules/perception/detectors/ocr_detector.py` — 194 行
- [ ] `modules/perception/detectors/touchpoint_detector.py` — 94 行
- [ ] `modules/perception/detectors/voice_detector.py` — 265 行
- [ ] `modules/perception/detectors/window_detector.py` — 168 行
- [ ] `modules/perception/difference/__init__.py` — 30 行
- [ ] `modules/perception/difference/api.py` — 185 行
- [ ] `modules/perception/difference/detector.py` — 238 行
- [ ] `modules/perception/difference/heartbeat.py` — 126 行
- [ ] `modules/perception/difference/intensity.py` — 102 行
- [ ] `modules/perception/difference/models.py` — 46 行
- [ ] `modules/perception/difference/repository.py` — 115 行
- [ ] `modules/perception/difference/sources/__init__.py` — 1 行
- [ ] `modules/perception/difference/sources/_stderr_drain.py` — 79 行
- [ ] `modules/perception/difference/sources/base.py` — 95 行
- [ ] `modules/perception/difference/sources/mcp_screen_source.py` — 543 行
- [ ] `modules/perception/difference/sources/screen_monitor_source.py` — 380 行
- [ ] `modules/perception/difference/sources/time_source.py` — 108 行
- [ ] `modules/perception/events/__init__.py` — 8 行
- [ ] `modules/perception/events/bus.py` — 239 行
- [ ] `modules/perception/events/types.py` — 53 行
- [ ] `modules/perception/integration.py` — 158 行
- [ ] `modules/perception/pool.py` — 126 行
- [ ] `modules/perception/screen/__init__.py` — 17 行
- [ ] `modules/perception/screen/context.py` — 96 行
- [ ] `modules/perception/screen/router.py` — 190 行
- [ ] `modules/perception/screen/touchpoint_backend.py` — 91 行
- [ ] `modules/perception/screen/vision_backend.py` — 120 行
- [ ] `modules/perception/setup.py` — 268 行
- [ ] `modules/perception/state/__init__.py` — 6 行
- [ ] `modules/perception/state/world_state.py` — 154 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/memory`
**功能：** 记忆提炼、因果图、深度回忆、情绪记忆、记忆工具

**排查状态：** 部分排查（因果图 schema 迁移已修，其余待逐项）

**关联测试：** 31 个（示例：`test_external_event_reducer.py`, `test_causal_graph_comprehensive.py`, `test_memory_search.py`, `test_causal_graph_edit.py`, `test_causal_graph_ops.py`, `test_causal_graph_ops_ext.py`, `test_causal_tree.py`, `test_causal_tree_ops.py`, `test_causal_tree_ops_ext.py`, `test_depth_recall_ext.py`, `test_depth_recall_scheduler.py`, `test_embedding.py`, `test_embedding_ext.py`, `test_event_reducer.py`, `test_event_reducer_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/memory/__init__.py` — 37 行
- [ ] `modules/memory/causal_graph.py` — 880 行
- [ ] `modules/memory/causal_tree.py` — 619 行
- [ ] `modules/memory/depth_recall.py` — 639 行
- [ ] `modules/memory/embedding.py` — 228 行
- [ ] `modules/memory/event_reducer.py` — 768 行
- [ ] `modules/memory/event_retrieval.py` — 463 行
- [ ] `modules/memory/event_store.py` — 636 行
- [ ] `modules/memory/event_validation.py` — 203 行
- [ ] `modules/memory/result_fusion.py` — 121 行
- [ ] `modules/memory/threshold_extract.py` — 158 行
- [ ] `modules/memory/utils/__init__.py` — 1 行
- [ ] `modules/memory/utils/task_notebook.py` — 67 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/database`
**功能：** 会话/消息/黑板/事件/因果等持久化仓储与连接管理

**排查状态：** 部分排查（session_events 落库告警已修）

**关联测试：** 15 个（示例：`test_blackboard_repo.py`, `test_database.py`, `test_disk_cache.py`, `test_session_repo.py`, `test_leak_connection_manager.py`, `test_leak_session_repo.py`, `test_blackboard_repo_ext.py`, `test_database_models.py`, `test_db_connection.py`, `test_disk_cache_ext.py`, `test_session_events.py`, `test_session_events_ext.py`, `test_session_projections.py`, `test_session_projections_ext.py`, `test_session_repo_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/database/__init__.py` — 18 行
- [ ] `modules/database/blackboard_repo.py` — 152 行
- [ ] `modules/database/chat_models.py` — 124 行
- [ ] `modules/database/connection.py` — 191 行
- [ ] `modules/database/disk_cache.py` — 330 行
- [ ] `modules/database/models.py` — 1 行
- [ ] `modules/database/session_events.py` — 257 行
- [ ] `modules/database/session_projections.py` — 208 行
- [ ] `modules/database/session_repo.py` — 726 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/knowledge`
**功能：** 知识库检索、知识服务、知识工具

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 21 个（示例：`test_api_log_store.py`, `test_knowledge_ai_call.py`, `test_knowledge_flow.py`, `test_api_log_store_ext.py`, `test_database_models.py`, `test_event_retrieval_ops.py`, `test_event_retrieval_ops_ext.py`, `test_event_store_ext.py`, `test_event_store_ops.py`, `test_knowledge_ai_access.py`, `test_knowledge_api.py`, `test_knowledge_chunker.py`, `test_knowledge_ingestor.py`, `test_knowledge_retrieval.py`, `test_knowledge_service.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/knowledge/__init__.py` — 21 行
- [ ] `modules/knowledge/chunker.py` — 380 行
- [ ] `modules/knowledge/ingestor.py` — 332 行
- [ ] `modules/knowledge/models.py` — 136 行
- [ ] `modules/knowledge/retrieval.py` — 219 行
- [ ] `modules/knowledge/service.py` — 132 行
- [ ] `modules/knowledge/store.py` — 683 行
- [ ] `modules/knowledge/warmup.py` — 99 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/management`
**功能：** 管理 API：会话、待办、编排、技能、工具、配置等管理端点

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 13 个（示例：`test_api_log_store.py`, `test_api_log_store_ext.py`, `test_collector.py`, `test_collector_ext.py`, `test_core_interfaces.py`, `test_error_bus_ext.py`, `test_error_reporter.py`, `test_management_api.py`, `test_management_api_ext.py`, `test_management_api_ext2.py`, `test_management_interface.py`, `test_process_collector_ext.py`, `test_security_interface.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/management/__init__.py` — 24 行
- [ ] `modules/management/api.py` — 1839 行
- [ ] `modules/management/api_log_store.py` — 233 行
- [ ] `modules/management/core/__init__.py` — 14 行
- [ ] `modules/management/core/collector.py` — 287 行
- [ ] `modules/management/core/error_bus.py` — 14 行
- [ ] `modules/management/core/error_reporter.py` — 24 行
- [ ] `modules/management/core/interfaces.py` — 59 行
- [ ] `modules/management/interface.py` — 17 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/output_system`
**功能：** 输出分发、TTS、UI 交互、动作执行

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 6 个（示例：`test_input_controller.py`, `test_output_distributor.py`, `test_output_distributor_ext.py`, `test_output_system.py`, `test_ui_interactor.py`, `test_ui_interactor_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/output_system/__init__.py` — 31 行
- [ ] `modules/output_system/api.py` — 369 行
- [ ] `modules/output_system/core.py` — 197 行
- [ ] `modules/output_system/distributor.py` — 93 行
- [ ] `modules/output_system/input_controller.py` — 190 行
- [ ] `modules/output_system/tts.py` — 185 行
- [ ] `modules/output_system/ui_interactor.py` — 303 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/desktop_pet`
**功能：** 桌宠循环、语音、记忆、人设、窗口、动作

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 34 个（示例：`test_external_pet_engine.py`, `test_api_log_store.py`, `test_causal_memory.py`, `test_memory_search.py`, `test_perception_pipeline.py`, `test_speech_injection_flow.py`, `test_visualization_pipeline.py`, `test_leak_module_memory.py`, `test_api_log_store_ext.py`, `test_context_dialog_memory.py`, `test_conversation_memory.py`, `test_event_memory_source.py`, `test_event_store_ext.py`, `test_event_store_ops.py`, `test_knowledge_store.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/desktop_pet/actions.py` — 87 行
- [ ] `modules/desktop_pet/api.py` — 494 行
- [ ] `modules/desktop_pet/memory.py` — 122 行
- [ ] `modules/desktop_pet/memory_bank.py` — 315 行
- [ ] `modules/desktop_pet/pet_engine.py` — 951 行
- [ ] `modules/desktop_pet/proactive.py` — 87 行
- [ ] `modules/desktop_pet/react_loop.py` — 737 行
- [ ] `modules/desktop_pet/speech.py` — 54 行
- [ ] `modules/desktop_pet/store.py` — 709 行
- [ ] `modules/desktop_pet/task_queue.py` — 206 行
- [ ] `modules/desktop_pet/voice/__init__.py` — 9 行
- [ ] `modules/desktop_pet/voice/asr.py` — 128 行
- [ ] `modules/desktop_pet/voice/mic_listener.py` — 360 行
- [ ] `modules/desktop_pet/voice/pipeline.py` — 176 行
- [ ] `modules/desktop_pet/voice/streaming_asr.py` — 127 行
- [ ] `modules/desktop_pet/voice/tts.py` — 234 行
- [ ] `modules/desktop_pet/voice/turn_manager.py` — 114 行
- [ ] `modules/desktop_pet/voice/vad.py` — 81 行
- [ ] `modules/desktop_pet/voice/ws_handler.py` — 94 行
- [ ] `modules/desktop_pet/window_supervisor.py` — 419 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/shared`
**功能：** 插件创作、共享基础设施

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 7 个（示例：`test_leak_viz_events.py`, `test_plugin_api.py`, `test_plugin_authoring.py`, `test_plugin_authoring_entries.py`, `test_session_events.py`, `test_session_events_ext.py`, `test_tool_events.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/shared/__init__.py` — 5 行
- [ ] `modules/shared/events.py` — 29 行
- [ ] `modules/shared/plugin_api.py` — 314 行
- [ ] `modules/shared/plugin_authoring.py` — 532 行
- [ ] `modules/shared/plugin_authoring_api.py` — 134 行
- [ ] `modules/shared/plugin_authoring_tools.py` — 222 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `modules/cortex`
**功能：** 模块侧 cortex 辅助入口

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 4 个（示例：`test_cortex_main.py`, `test_cortex_version.py`, `test_file_history.py`, `test_file_history_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `modules/cortex/file_history.py` — 278 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra/tool_manager`
**功能：** 工具注册表、内置工具、MCP 工具、能力注册、工具 API

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 44 个（示例：`test_external_api_stream.py`, `test_ui_perception_tools.py`, `test_tool_registry_enabled.py`, `test_ai_tools.py`, `test_ai_tools_ext.py`, `test_api_stream_web_search.py`, `test_audit_tools_ext.py`, `test_blackboard_history.py`, `test_bootstrap_ai_tools.py`, `test_browser_control.py`, `test_calculator_ext.py`, `test_causal_graph_edit.py`, `test_context_budget.py`, `test_cortexflow_tools.py`, `test_create_skill_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/tool_manager/__init__.py` — 30 行
- [ ] `infra/tool_manager/api.py` — 282 行
- [ ] `infra/tool_manager/context_budget.py` — 196 行
- [ ] `infra/tool_manager/service_registry.py` — 79 行
- [ ] `infra/tool_manager/tool_discovery.py` — 225 行
- [ ] `infra/tool_manager/tool_manager.py` — 369 行
- [ ] `infra/tool_manager/tool_registry.py` — 739 行
- [ ] `infra/tool_manager/tools/__init__.py` — 37 行
- [ ] `infra/tool_manager/tools/ai_tools.py` — 562 行
- [ ] `infra/tool_manager/tools/audit_tools.py` — 117 行
- [ ] `infra/tool_manager/tools/blackboard_history.py` — 76 行
- [ ] `infra/tool_manager/tools/browser_control.py` — 326 行
- [ ] `infra/tool_manager/tools/calculator.py` — 173 行
- [ ] `infra/tool_manager/tools/causal_graph_edit.py` — 141 行
- [ ] `infra/tool_manager/tools/cortexflow_tools.py` — 798 行
- [ ] `infra/tool_manager/tools/create_skill.py` — 69 行
- [ ] `infra/tool_manager/tools/dev_tools.py` — 1096 行
- [ ] `infra/tool_manager/tools/event_query.py` — 74 行
- [ ] `infra/tool_manager/tools/exec_command.py` — 776 行
- [ ] `infra/tool_manager/tools/external_api.py` — 135 行
- [ ] `infra/tool_manager/tools/file_history_tools.py` — 153 行
- [ ] `infra/tool_manager/tools/git_tools.py` — 87 行
- [ ] `infra/tool_manager/tools/knowledge_tools.py` — 232 行
- [ ] `infra/tool_manager/tools/list_windows.py` — 154 行
- [ ] `infra/tool_manager/tools/mcp_tools.py` — 136 行
- [ ] `infra/tool_manager/tools/memory_manage.py` — 244 行
- [ ] `infra/tool_manager/tools/memory_matcher.py` — 515 行
- [ ] `infra/tool_manager/tools/mouse_keyboard.py` — 236 行
- [ ] `infra/tool_manager/tools/open_app.py` — 151 行
- [ ] `infra/tool_manager/tools/perception_tools.py` — 299 行
- [ ] `infra/tool_manager/tools/phone_control.py` — 656 行
- [ ] `infra/tool_manager/tools/plan_tools.py` — 121 行
- [ ] `infra/tool_manager/tools/security_tools.py` — 119 行
- [ ] `infra/tool_manager/tools/skill_tools.py` — 61 行
- [ ] `infra/tool_manager/tools/todo.py` — 168 行
- [ ] `infra/tool_manager/tools/tools_search.py` — 70 行
- [ ] `infra/tool_manager/tools/value_tools.py` — 228 行
- [ ] `infra/tool_manager/tools/web_fetch.py` — 137 行
- [ ] `infra/tool_manager/tools/web_search.py` — 1001 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra/model`
**功能：** 模型客户端抽象与 OpenAI/Anthropic 等 provider

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 20 个（示例：`test_base_model_ext.py`, `test_config_fingerprint.py`, `test_core_interfaces.py`, `test_database_models.py`, `test_large_model_client_ext.py`, `test_management_interface.py`, `test_medium_model_client.py`, `test_model_client_chat.py`, `test_model_clients.py`, `test_model_factory.py`, `test_model_factory_ext.py`, `test_model_runner.py`, `test_model_runner_core.py`, `test_model_runner_ext.py`, `test_model_runner_ext2.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/model/__init__.py` — 14 行
- [ ] `infra/model/base_model.py` — 492 行
- [ ] `infra/model/config_fingerprint.py` — 46 行
- [ ] `infra/model/interface.py` — 9 行
- [ ] `infra/model/large_model_client.py` — 987 行
- [ ] `infra/model/medium_model_client.py` — 240 行
- [ ] `infra/model/small_model_client.py` — 272 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra/data_process`
**功能：** 数据处理：分析器、分类、提取、投影

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 8 个（示例：`test_cdp_scanner.py`, `test_data_process_api.py`, `test_image_analyzer.py`, `test_image_analyzer_ext.py`, `test_speaker_classifier.py`, `test_speech_recognizer.py`, `test_speech_recognizer_ext.py`, `test_video_analyzer.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/data_process/__init__.py` — 14 行
- [ ] `infra/data_process/api.py` — 523 行
- [ ] `infra/data_process/core/__init__.py` — 8 行
- [ ] `infra/data_process/core/cdp_scanner.py` — 266 行
- [ ] `infra/data_process/core/image_analyzer.py` — 1063 行
- [ ] `infra/data_process/core/speaker_classifier.py` — 241 行
- [ ] `infra/data_process/core/speech_recognizer.py` — 234 行
- [ ] `infra/data_process/core/video_analyzer.py` — 425 行
- [ ] `infra/data_process/utils/__init__.py` — 3 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra/mcp`
**功能：** MCP 传输（stdio/HTTP）、服务器管理、工具发现

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 15 个（示例：`test_mcp_combined_provider.py`, `test_mcp_factory.py`, `test_mcp_ports.py`, `test_mcp_screen_diff.py`, `test_mcp_screen_monitor.py`, `test_mcp_screen_source.py`, `test_mcp_screen_source_ext.py`, `test_mcp_server_manager.py`, `test_mcp_system.py`, `test_mcp_tools_ext.py`, `test_mcp_transport.py`, `test_model_factory.py`, `test_model_factory_ext.py`, `test_screen_diff_server.py`, `test_screen_monitor_server.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/mcp/__init__.py` — 18 行
- [ ] `infra/mcp/combined_provider.py` — 391 行
- [ ] `infra/mcp/factory.py` — 111 行
- [ ] `infra/mcp/in_memory.py` — 94 行
- [ ] `infra/mcp/ports.py` — 46 行
- [ ] `infra/mcp/server_manager.py` — 306 行
- [ ] `infra/mcp/server_registry.py` — 133 行
- [ ] `infra/mcp/servers/screen_diff_server.py` — 415 行
- [ ] `infra/mcp/servers/screen_monitor_server.py` — 438 行
- [ ] `infra/mcp/tool_service.py` — 92 行
- [ ] `infra/mcp/transport.py` — 544 行
- [ ] `infra/mcp/types.py` — 102 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra/hardware_input`
**功能：** 硬件输入（鼠标/键盘/屏幕）底层封装

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 5 个（示例：`test_hardware_controller.py`, `test_hardware_controller_ext.py`, `test_input_controller.py`, `test_tool_permission_controller.py`, `test_tool_permission_controller_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/hardware_input/__init__.py` — 16 行
- [ ] `infra/hardware_input/controller.py` — 273 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `infra`
**功能：** 通用/辅助模块

**排查状态：** 已深度排查 security_gate；其它子模块待逐项

**关联测试：** 9 个（示例：`test_screen_capture_daemon.py`, `test_error_bus_ext.py`, `test_mcp_ports.py`, `test_process_registry.py`, `test_screen_capture_daemon.py`, `test_screen_capture_daemon_client.py`, `test_security_gate.py`, `test_watchdog.py`, `test_workspace.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `infra/__init__.py` — 3 行
- [ ] `infra/auth.py` — 31 行
- [ ] `infra/component_paths.py` — 32 行
- [ ] `infra/context_types.py` — 35 行
- [ ] `infra/error_bus.py` — 198 行
- [ ] `infra/errors.py` — 82 行
- [ ] `infra/ports.py` — 124 行
- [ ] `infra/process_registry.py` — 58 行
- [ ] `infra/screen_capture_daemon.py` — 307 行
- [ ] `infra/security_gate.py` — 592 行
- [ ] `infra/text_cleanup.py` — 51 行
- [ ] `infra/tool_policy.py` — 55 行
- [ ] `infra/watchdog.py` — 199 行
- [ ] `infra/workspace.py` — 203 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `api`
**功能：** FastAPI 路由装配、静态代理、输出 API

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 17 个（示例：`test_api.py`, `test_api_contract.py`, `test_api_log_store.py`, `test_api_stream.py`, `test_api_stream_system.py`, `test_api_log_store_ext.py`, `test_api_main.py`, `test_api_stream_core.py`, `test_api_stream_ext.py`, `test_api_stream_ext2.py`, `test_api_stream_ext3.py`, `test_api_stream_ext4.py`, `test_api_stream_sse_fanout.py`, `test_api_stream_stage_ext.py`, `test_api_stream_think_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `api/__init__.py` — 3 行
- [ ] `api/doctor.py` — 168 行
- [ ] `api/main.py` — 1730 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `cortex`
**功能：** CLI 入口、进程注册、看门狗、启动编排

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 4 个（示例：`test_cortex_main.py`, `test_cortex_version.py`, `test_process_registry.py`, `test_watchdog.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `cortex/__init__.py` — 11 行
- [ ] `cortex/main.py` — 304 行
- [ ] `cortex/process_registry.py` — 21 行
- [ ] `cortex/version.py` — 84 行
- [ ] `cortex/watchdog.py` — 21 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `config`
**功能：** 全局设置、provider 注册、人设配置、热更新

**排查状态：** 部分排查（配置并发/持久化历史章节已记录）

**关联测试：** 22 个（示例：`test_identity_loader.py`, `test_tool_registry_enabled.py`, `test_catalog.py`, `test_composer_ext.py`, `test_config.py`, `test_config_fingerprint.py`, `test_config_hot_reload.py`, `test_config_validation.py`, `test_dashscope.py`, `test_identity_loader_ext.py`, `test_process_registry.py`, `test_prompt_loader_ext.py`, `test_provider_anthropic.py`, `test_provider_gemini.py`, `test_registry_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `config/__init__.py` — 13 行
- [ ] `config/prompts/composer.py` — 328 行
- [ ] `config/prompts/loader.py` — 77 行
- [ ] `config/providers/__init__.py` — 27 行
- [ ] `config/providers/anthropic.py` — 140 行
- [ ] `config/providers/azure.py` — 35 行
- [ ] `config/providers/base.py` — 122 行
- [ ] `config/providers/bedrock.py` — 150 行
- [ ] `config/providers/catalog.py` — 373 行
- [ ] `config/providers/cohere.py` — 144 行
- [ ] `config/providers/dashscope.py` — 110 行
- [ ] `config/providers/gemini.py` — 215 行
- [ ] `config/providers/ollama.py` — 28 行
- [ ] `config/providers/openai.py` — 158 行
- [ ] `config/providers/registry.py` — 123 行
- [ ] `config/settings.py` — 1529 行
- [ ] `config/values_store.py` — 250 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `utils`
**功能：** 日志、挂起、电源、文件、时间等通用工具

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 17 个（示例：`test_screen_capture_daemon.py`, `test_activity_clock.py`, `test_async_utils.py`, `test_audit_logger.py`, `test_autostart.py`, `test_error_reporter.py`, `test_faiss_lock.py`, `test_json_utils.py`, `test_logger.py`, `test_ocr_utils.py`, `test_port_discovery.py`, `test_power.py`, `test_screen_capture_daemon.py`, `test_screen_capture_daemon_client.py`, `test_screen_capture_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `utils/__init__.py` — 3 行
- [ ] `utils/activity.py` — 113 行
- [ ] `utils/async_utils.py` — 57 行
- [ ] `utils/autostart.py` — 72 行
- [ ] `utils/error_reporter.py` — 151 行
- [ ] `utils/exceptions.py` — 84 行
- [ ] `utils/faiss_lock.py` — 90 行
- [ ] `utils/json_utils.py` — 30 行
- [ ] `utils/logger.py` — 163 行
- [ ] `utils/ocr_utils.py` — 54 行
- [ ] `utils/port_discovery.py` — 73 行
- [ ] `utils/power.py` — 107 行
- [ ] `utils/screen_capture.py` — 225 行
- [ ] `utils/screen_capture_daemon_client.py` — 148 行
- [ ] `utils/startup_timer.py` — 45 行
- [ ] `utils/suspension.py` — 134 行
- [ ] `utils/time_utils.py` — 61 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `cli_tui`
**功能：** 终端 TUI 客户端：WS 解析、状态、会话界面

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 3 个（示例：`test_leak_blackboard_state.py`, `test_tui_state.py`, `test_ws_client.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `cli_tui/__init__.py` — 1 行
- [ ] `cli_tui/app.py` — 37 行
- [ ] `cli_tui/commands.py` — 80 行
- [ ] `cli_tui/main.py` — 72 行
- [ ] `cli_tui/screens/__init__.py` — 0 行
- [ ] `cli_tui/screens/help_screen.py` — 67 行
- [ ] `cli_tui/screens/history_editor.py` — 41 行
- [ ] `cli_tui/screens/repl.py` — 1494 行
- [ ] `cli_tui/screens/session_action_menu.py` — 71 行
- [ ] `cli_tui/screens/session_picker.py` — 46 行
- [ ] `cli_tui/services/__init__.py` — 0 行
- [ ] `cli_tui/services/api_client.py` — 117 行
- [ ] `cli_tui/services/cordex_store.py` — 52 行
- [ ] `cli_tui/services/ws_client.py` — 901 行
- [ ] `cli_tui/state.py` — 184 行
- [ ] `cli_tui/version_check.py` — 168 行
- [ ] `cli_tui/widgets/__init__.py` — 0 行
- [ ] `cli_tui/widgets/approval_select.py` — 247 行
- [ ] `cli_tui/widgets/command_suggestions.py` — 193 行
- [ ] `cli_tui/widgets/debug_panel.py` — 69 行
- [ ] `cli_tui/widgets/header.py` — 96 行
- [ ] `cli_tui/widgets/message_list.py` — 103 行
- [ ] `cli_tui/widgets/prompt_input.py` — 85 行
- [ ] `cli_tui/widgets/status_line.py` — 60 行
- [ ] `cli_tui/widgets/tool_panel.py` — 88 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `frontend/src`
**功能：** Vue 前端：页面、组件、store、WS 客户端、i18n、工具函数

**排查状态：** 已深度排查（WS 客户端/聊天页/组件死代码/i18n）

**关联测试：** 36 个（示例：`test_api_log_store.py`, `test_pet_voice_real_audio.py`, `test_session_repo.py`, `test_leak_client_rebuild.py`, `test_leak_session_repo.py`, `test_api_log_store_ext.py`, `test_config.py`, `test_config_fingerprint.py`, `test_config_hot_reload.py`, `test_config_validation.py`, `test_delegation_session_isolation.py`, `test_event_store_ext.py`, `test_event_store_ops.py`, `test_knowledge_store.py`, `test_large_model_client_ext.py`）

**文件清单（行数仅用于体量参考）：**

- [ ] `frontend/src/App.spec.js` — 133 行
- [ ] `frontend/src/App.vue` — 177 行
- [ ] `frontend/src/api.js` — 327 行
- [ ] `frontend/src/api.spec.js` — 197 行
- [ ] `frontend/src/assets/hljs-dark.css` — 10 行
- [ ] `frontend/src/components/ChatInput.spec.js` — 449 行
- [ ] `frontend/src/components/ChatInput.vue` — 487 行
- [ ] `frontend/src/components/ChatMessage.spec.js` — 198 行
- [ ] `frontend/src/components/ChatMessage.vue` — 225 行
- [ ] `frontend/src/components/CodeBlock.spec.js` — 46 行
- [ ] `frontend/src/components/CodeBlock.vue` — 43 行
- [ ] `frontend/src/components/DeepThinking.spec.js` — 34 行
- [ ] `frontend/src/components/DeepThinking.vue` — 80 行
- [ ] `frontend/src/components/DialogHost.spec.js` — 71 行
- [ ] `frontend/src/components/DialogHost.vue` — 81 行
- [ ] `frontend/src/components/ErrorBoundary.spec.js` — 42 行
- [ ] `frontend/src/components/ErrorBoundary.vue` — 20 行
- [ ] `frontend/src/components/Icon.spec.js` — 26 行
- [ ] `frontend/src/components/Icon.vue` — 96 行
- [ ] `frontend/src/components/LoadingState.spec.js` — 23 行
- [ ] `frontend/src/components/LoadingState.vue` — 27 行
- [ ] `frontend/src/components/Modal.spec.js` — 35 行
- [ ] `frontend/src/components/Modal.vue` — 19 行
- [ ] `frontend/src/components/ModelSelector.spec.js` — 35 行
- [ ] `frontend/src/components/ModelSelector.vue` — 45 行
- [ ] `frontend/src/components/RunnerNode.spec.js` — 57 行
- [ ] `frontend/src/components/RunnerNode.vue` — 59 行
- [ ] `frontend/src/components/SessionList.spec.js` — 127 行
- [ ] `frontend/src/components/SessionList.vue` — 121 行
- [ ] `frontend/src/components/SessionSettings.spec.js` — 250 行
- [ ] `frontend/src/components/SessionSettings.vue` — 179 行
- [ ] `frontend/src/components/Sidebar.spec.js` — 78 行
- [ ] `frontend/src/components/Sidebar.vue` — 93 行
- [ ] `frontend/src/components/StatusBar.spec.js` — 49 行
- [ ] `frontend/src/components/StatusBar.vue` — 21 行
- [ ] `frontend/src/components/ThinkingIndicator.spec.js` — 16 行
- [ ] `frontend/src/components/ThinkingIndicator.vue` — 13 行
- [ ] `frontend/src/components/ThinkingStatusPanel.spec.js` — 87 行
- [ ] `frontend/src/components/ThinkingStatusPanel.vue` — 61 行
- [ ] `frontend/src/components/Toast.spec.js` — 39 行
- [ ] `frontend/src/components/Toast.vue` — 31 行
- [ ] `frontend/src/components/TrajectoryTimeline.spec.js` — 150 行
- [ ] `frontend/src/components/TrajectoryTimeline.vue` — 216 行
- [ ] `frontend/src/components/tools/DiffCard.vue` — 51 行
- [ ] `frontend/src/components/tools/GenericCard.vue` — 20 行
- [ ] `frontend/src/components/tools/ReadCard.vue` — 43 行
- [ ] `frontend/src/components/tools/SearchCard.vue` — 32 行
- [ ] `frontend/src/components/tools/TerminalCard.vue` — 31 行
- [ ] `frontend/src/components/tools/ToolCard.spec.js` — 175 行
- [ ] `frontend/src/components/tools/ToolCard.vue` — 70 行
- [ ] `frontend/src/components/tools/WebCard.vue` — 42 行
- [ ] `frontend/src/components/tools/cards.spec.js` — 60 行
- [ ] `frontend/src/composables/index.js` — 3 行
- [ ] `frontend/src/composables/index.spec.js` — 17 行
- [ ] `frontend/src/composables/useDialog.js` — 55 行
- [ ] `frontend/src/composables/useDialog.spec.js` — 50 行
- [ ] `frontend/src/composables/useGeolocation.js` — 73 行
- [ ] `frontend/src/composables/useGeolocation.spec.js` — 75 行
- [ ] `frontend/src/composables/useWakeLock.js` — 67 行
- [ ] `frontend/src/composables/useWakeLock.spec.js` — 91 行
- [ ] `frontend/src/i18n/i18n.spec.js` — 176 行
- [ ] `frontend/src/i18n/index.js` — 7 行
- [ ] `frontend/src/i18n/init.js` — 28 行
- [ ] `frontend/src/i18n/locales/en.js` — 1271 行
- [ ] `frontend/src/i18n/locales/zh.js` — 1289 行
- [ ] `frontend/src/main.js` — 26 行
- [ ] `frontend/src/pages/Causal.spec.js` — 123 行
- [ ] `frontend/src/pages/Causal.vue` — 542 行
- [ ] `frontend/src/pages/Chat.spec.js` — 1314 行
- [ ] `frontend/src/pages/Chat.vue` — 783 行
- [ ] `frontend/src/pages/Dashboard.spec.js` — 230 行
- [ ] `frontend/src/pages/Dashboard.vue` — 494 行
- [ ] `frontend/src/pages/Graph.spec.js` — 85 行
- [ ] `frontend/src/pages/Graph.vue` — 213 行
- [ ] `frontend/src/pages/Memory.spec.js` — 365 行
- [ ] `frontend/src/pages/Memory.vue` — 146 行
- [ ] `frontend/src/pages/Modules.spec.js` — 84 行
- [ ] `frontend/src/pages/Modules.vue` — 72 行
- [ ] `frontend/src/pages/Orchestration.spec.js` — 486 行
- [ ] `frontend/src/pages/Orchestration.vue` — 821 行
- [ ] `frontend/src/pages/Perception.spec.js` — 71 行
- [ ] `frontend/src/pages/Perception.vue` — 78 行
- [ ] `frontend/src/pages/Pet.spec.js` — 968 行
- [ ] `frontend/src/pages/Pet.vue` — 1408 行
- [ ] `frontend/src/pages/ScheduledTasks.spec.js` — 291 行
- [ ] `frontend/src/pages/ScheduledTasks.vue` — 184 行
- [ ] `frontend/src/pages/Security.spec.js` — 77 行
- [ ] `frontend/src/pages/Security.vue` — 92 行
- [ ] `frontend/src/pages/Settings.spec.js` — 885 行
- [ ] `frontend/src/pages/Settings.vue` — 1527 行
- [ ] `frontend/src/pages/Skills.spec.js` — 202 行
- [ ] `frontend/src/pages/Skills.vue` — 511 行
- [ ] `frontend/src/pages/System.spec.js` — 98 行
- [ ] `frontend/src/pages/System.vue` — 80 行
- [ ] `frontend/src/pages/Tools.spec.js` — 206 行
- [ ] `frontend/src/pages/Tools.vue` — 187 行
- [ ] `frontend/src/router.js` — 119 行
- [ ] `frontend/src/router.spec.js` — 84 行
- [ ] `frontend/src/stores/chat.js` — 1139 行
- [ ] `frontend/src/stores/chat.spec.js` — 1279 行
- [ ] `frontend/src/stores/config.js` — 31 行
- [ ] `frontend/src/stores/config.spec.js` — 71 行
- [ ] `frontend/src/stores/health.js` — 41 行
- [ ] `frontend/src/stores/health.spec.js` — 60 行
- [ ] `frontend/src/stores/locale.js` — 37 行
- [ ] `frontend/src/stores/session.js` — 89 行
- [ ] `frontend/src/stores/session.spec.js` — 85 行
- [ ] `frontend/src/stores/theme.js` — 28 行
- [ ] `frontend/src/stores/theme.spec.js` — 40 行
- [ ] `frontend/src/stores/toast.js` — 19 行
- [ ] `frontend/src/stores/toast.spec.js` — 40 行
- [ ] `frontend/src/test/helpers.js` — 48 行
- [ ] `frontend/src/test/setup.js` — 46 行
- [ ] `frontend/src/utils/audio.js` — 19 行
- [ ] `frontend/src/utils/audio.spec.js` — 25 行
- [ ] `frontend/src/utils/escape.js` — 5 行
- [ ] `frontend/src/utils/escape.spec.js` — 20 行
- [ ] `frontend/src/utils/format.js` — 6 行
- [ ] `frontend/src/utils/format.spec.js` — 19 行
- [ ] `frontend/src/utils/markdown.js` — 143 行
- [ ] `frontend/src/utils/markdown.spec.js` — 98 行
- [ ] `frontend/src/ws/client.js` — 142 行
- [ ] `frontend/src/ws/client.spec.js` — 178 行
- [ ] `frontend/src/ws/store.js` — 45 行
- [ ] `frontend/src/ws/store.spec.js` — 50 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

### `frontend/e2e`
**功能：** 通用/辅助模块

**排查状态：** 未深度排查（按清单逐项执行）

**关联测试：** 0 个

**文件清单（行数仅用于体量参考）：**

- [ ] `frontend/e2e/chat-input.html` — 12 行
- [ ] `frontend/e2e/chat-input.js` — 24 行
- [ ] `frontend/e2e/chat-input.spec.js` — 102 行
- [ ] `frontend/e2e/intent-banner.html` — 12 行
- [ ] `frontend/e2e/intent-banner.js` — 51 行
- [ ] `frontend/e2e/intent-banner.spec.js` — 44 行

**通用检查项：**
- [ ] 无未使用的函数/常量/import、无效表达式、不可达分支
- [ ] 无 `except: pass` / debug 级吞掉关键失败（事件注册、落库、审批回退等须 warning）
- [ ] 跨会话状态均带 session_id 且使用完整 ID（禁止 `[:8]` 截断做隔离键）
- [ ] 等待用户/审批的 Future 有超时兜底 + 断线取消 + 挂起引用计数配对
- [ ] 相关测试断言的是结论层（状态/Future/事件/落库），不是只断言 mock 被调用
- [ ] 测试替身 monkeypatch 目标与生产实际取值路径一致（门面重构后尤其要查）
- [ ] 文档经验与本模块实现一致，无过期描述

## 一（续）、根目录入口、脚本与支撑文件

### 根目录 Python 入口（2 个）

- [ ] `bootstrap.py` — 462 行
- [ ] `main.py` — 19 行

### 根配置/构建/依赖声明（11 个）

- [ ] `.pre-commit-config.yaml` — 12 行
- [ ] `app.link` — 90 行
- [ ] `docker-compose.yml` — 39 行
- [ ] `link.toml` — 55 行
- [ ] `openapi.json` — 6330 行
- [ ] `pyinstaller.spec` — 402 行
- [ ] `pyproject.toml` — 95 行
- [ ] `pytest.ini` — 13 行
- [ ] `requirements-dev.txt` — 35 行
- [ ] `requirements-voice.txt` — 8 行
- [ ] `requirements.txt` — 87 行

### `scripts`（24 个）

- [ ] `scripts/__init__.py`
- [ ] `scripts/autostart_launcher.py`
- [ ] `scripts/build.sh`
- [ ] `scripts/cleanup_data.py`
- [ ] `scripts/deploy.py`
- [ ] `scripts/eval_retrieval_effect.py`
- [ ] `scripts/fix_macos_libomp.py`
- [ ] `scripts/import_deepseek_chats.py`
- [ ] `scripts/leak_check.py`
- [ ] `scripts/make_release_zip.py`
- [ ] `scripts/release.py`
- [ ] `scripts/render_cortex_video.py`
- [ ] `scripts/seam_catalogue.py`
- [ ] `scripts/setup_models.py`
- [ ] `scripts/setup_phone_control.sh`
- [ ] `scripts/start_all.py`
- [ ] `scripts/stop_all.py`
- [ ] `scripts/test_ai_tools_full.py`
- [ ] `scripts/test_cov.sh`
- [ ] `scripts/test_ocr.py`
- [ ] `scripts/test_ui_detect.py`
- [ ] `scripts/test_vision.py`
- [ ] `scripts/verify_leak_detection.py`
- [ ] `scripts/verify_workflow_live.py`

### `tools`（2 个）

- [ ] `tools/mock_backend.py`
- [ ] `tools/token_counter.py`

### `skills`（37 个）

- [ ] `skills/architecture_design/SKILL.md`
- [ ] `skills/chrome_search/SKILL.md`
- [ ] `skills/code_review/SKILL.md`
- [ ] `skills/cortexflow/SKILL.md`
- [ ] `skills/frontend-design/SKILL.md`
- [ ] `skills/gsap-skills/.claude-plugin/marketplace.json`
- [ ] `skills/gsap-skills/.claude-plugin/plugin.json`
- [ ] `skills/gsap-skills/.cursor-plugin/marketplace.json`
- [ ] `skills/gsap-skills/.cursor-plugin/plugin.json`
- [ ] `skills/gsap-skills/.github/copilot-instructions.md`
- [ ] `skills/gsap-skills/.github/instructions/react.instructions.md`
- [ ] `skills/gsap-skills/.github/instructions/scrolltrigger.instructions.md`
- [ ] `skills/gsap-skills/AGENTS.md`
- [ ] `skills/gsap-skills/CLAUDE.md`
- [ ] `skills/gsap-skills/GEMINI.md`
- [ ] `skills/gsap-skills/README.md`
- [ ] `skills/gsap-skills/examples/README.md`
- [ ] `skills/gsap-skills/examples/nuxt/package.json`
- [ ] `skills/gsap-skills/examples/react/package.json`
- [ ] `skills/gsap-skills/examples/react/vite.config.js`
- [ ] `skills/gsap-skills/examples/vanilla/main.js`
- [ ] `skills/gsap-skills/examples/vue/main.js`
- [ ] `skills/gsap-skills/examples/vue/package.json`
- [ ] `skills/gsap-skills/examples/vue/vite.config.js`
- [ ] `skills/gsap-skills/skills/gsap-core/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-frameworks/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-performance/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-plugins/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-react/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-scrolltrigger/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-timeline/SKILL.md`
- [ ] `skills/gsap-skills/skills/gsap-utils/SKILL.md`
- [ ] `skills/gsap_animation/SKILL.md`
- [ ] `skills/motionsites_prompt/SKILL.md`
- [ ] `skills/problem_diagnosis/SKILL.md`
- [ ] `skills/ui_design/SKILL.md`
- [ ] `skills/video_production/SKILL.md`

### `logiclink`（37 个）

- [ ] `logiclink/README.md`
- [ ] `logiclink/docs/AUDIT_LESSONS.md`
- [ ] `logiclink/docs/CHECKER_AUDIT.md`
- [ ] `logiclink/docs/V2_DESIGN.md`
- [ ] `logiclink/examples/agent_react/react.py`
- [ ] `logiclink/src/logiclink/__init__.py`
- [ ] `logiclink/src/logiclink/arch.py`
- [ ] `logiclink/src/logiclink/ast_terms.py`
- [ ] `logiclink/src/logiclink/check.py`
- [ ] `logiclink/src/logiclink/cli.py`
- [ ] `logiclink/src/logiclink/collect.py`
- [ ] `logiclink/src/logiclink/config.py`
- [ ] `logiclink/src/logiclink/evidence.py`
- [ ] `logiclink/src/logiclink/lexicon.py`
- [ ] `logiclink/src/logiclink/parser.py`
- [ ] `logiclink/src/logiclink/recall.py`
- [ ] `logiclink/src/logiclink/v2_datav.py`
- [ ] `logiclink/src/logiclink/v2_flow.py`
- [ ] `logiclink/src/logiclink/v2_graph.py`
- [ ] `logiclink/src/logiclink/v2_state.py`
- [ ] `logiclink/src/logiclink/viz.py`
- [ ] `logiclink/src/logiclink/viz_all.py`
- [ ] `logiclink/src/logiclink/viz_detail.py`
- [ ] `logiclink/tests/conftest.py`
- [ ] `logiclink/tests/test_cli_extra.py`
- [ ] `logiclink/tests/test_config_wiring.py`
- [ ] `logiclink/tests/test_datav.py`
- [ ] `logiclink/tests/test_equal.py`
- [ ] `logiclink/tests/test_evidence.py`
- [ ] `logiclink/tests/test_flow.py`
- [ ] `logiclink/tests/test_graph.py`
- [ ] `logiclink/tests/test_integration.py`
- [ ] `logiclink/tests/test_parser.py`
- [ ] `logiclink/tests/test_pet_chain.py`
- [ ] `logiclink/tests/test_rules_e007_e008_e009.py`
- [ ] `logiclink/tests/test_state.py`
- [ ] `logiclink/tests/test_viz.py`

### `docker`（4 个）

- [ ] `docker/README.md`
- [ ] `docker/docker-compose.yml`
- [ ] `docker/run.sh`
- [ ] `docker/searxng/settings.yml`

### `.github`（2 个）

- [ ] `.github/workflows/ci.yml`
- [ ] `.github/workflows/release.yml`

### 文档体系

- `docs/` 共 45 个 Markdown 文件；其中 `docs/bugfixes/` 收录 §1–§135 经验记录，按 01 后端思考 / 02 记忆 / 03 配置安全 / 04 前端聊天 / 05 前端 UI / 06 实时链路 / 07 桌宠 / 08 测试 CI / 09 流程方法论 分册。

- [ ] 每个经验章节的现象/根因/修复/验证/教训完整，且中英文一致
- [ ] 合并章节保留全部案例并更新全部交叉引用

## 二、测试体系清单（按目录）
### `tests/unit` — 356 个文件

- [ ] `activity_clock` — 1 个文件：`test_activity_clock.py`
- [ ] `adapters` — 1 个文件：`test_adapters.py`
- [ ] `agent_tools` — 1 个文件：`test_agent_tools.py`
- [ ] `ai_tools` — 2 个文件：`test_ai_tools.py`, `test_ai_tools_ext.py`
- [ ] `api_log_store` — 1 个文件：`test_api_log_store_ext.py`
- [ ] `api_main` — 1 个文件：`test_api_main.py`
- [ ] `api_stream` — 5 个文件：`test_api_stream_core.py`, `test_api_stream_ext.py`, `test_api_stream_ext2.py`, `test_api_stream_ext3.py`, `test_api_stream_ext4.py`
- [ ] `api_stream_sse_fanout` — 1 个文件：`test_api_stream_sse_fanout.py`
- [ ] `api_stream_stage` — 1 个文件：`test_api_stream_stage_ext.py`
- [ ] `api_stream_think` — 1 个文件：`test_api_stream_think_ext.py`
- [ ] `api_stream_web_search` — 1 个文件：`test_api_stream_web_search.py`
- [ ] `async_utils` — 1 个文件：`test_async_utils.py`
- [ ] `attachment_contract` — 1 个文件：`test_attachment_contract.py`
- [ ] `attachment_handler` — 1 个文件：`test_attachment_handler.py`
- [ ] `audit_logger` — 1 个文件：`test_audit_logger.py`
- [ ] `audit_tools` — 1 个文件：`test_audit_tools_ext.py`
- [ ] `auth` — 1 个文件：`test_auth.py`
- [ ] `autostart` — 1 个文件：`test_autostart.py`
- [ ] `base_model` — 1 个文件：`test_base_model_ext.py`
- [ ] `blackboard` — 1 个文件：`test_blackboard.py`
- [ ] `blackboard_history` — 1 个文件：`test_blackboard_history.py`
- [ ] `blackboard_repo` — 1 个文件：`test_blackboard_repo_ext.py`
- [ ] `bootstrap_ai_tools` — 1 个文件：`test_bootstrap_ai_tools.py`
- [ ] `browser_control` — 1 个文件：`test_browser_control.py`
- [ ] `calculator` — 1 个文件：`test_calculator_ext.py`
- [ ] `catalog` — 1 个文件：`test_catalog.py`
- [ ] `causal_graph_edit` — 1 个文件：`test_causal_graph_edit.py`
- [ ] `causal_graph_ops` — 2 个文件：`test_causal_graph_ops.py`, `test_causal_graph_ops_ext.py`
- [ ] `causal_tree` — 1 个文件：`test_causal_tree.py`
- [ ] `causal_tree_ops` — 2 个文件：`test_causal_tree_ops.py`, `test_causal_tree_ops_ext.py`
- [ ] `cdp_scanner` — 1 个文件：`test_cdp_scanner.py`
- [ ] `change_event` — 1 个文件：`test_change_event.py`
- [ ] `chat_gateway` — 2 个文件：`test_chat_gateway_ext.py`, `test_chat_gateway_ext2.py`
- [ ] `chat_gateway_ws` — 1 个文件：`test_chat_gateway_ws_ext.py`
- [ ] `chat_light` — 2 个文件：`test_chat_light.py`, `test_chat_light_ext.py`
- [ ] `chat_light_knowledge` — 1 个文件：`test_chat_light_knowledge.py`
- [ ] `chat_light_prompt` — 1 个文件：`test_chat_light_prompt.py`
- [ ] `chat_light_skill_inject` — 1 个文件：`test_chat_light_skill_inject.py`
- [ ] `chat_light_slicer` — 1 个文件：`test_chat_light_slicer.py`
- [ ] `chat_light_thinker` — 3 个文件：`test_chat_light_thinker.py`, `test_chat_light_thinker_ext.py`, `test_chat_light_thinker_ext2.py`
- [ ] `cleanup_data` — 1 个文件：`test_cleanup_data.py`
- [ ] `cognition_blackboard` — 1 个文件：`test_cognition_blackboard_ext.py`
- [ ] `cognition_slicer` — 1 个文件：`test_cognition_slicer.py`
- [ ] `collector` — 2 个文件：`test_collector.py`, `test_collector_ext.py`
- [ ] `composer` — 1 个文件：`test_composer_ext.py`
- [ ] `compression` — 2 个文件：`test_compression.py`, `test_compression_ext.py`
- [ ] `config` — 1 个文件：`test_config.py`
- [ ] `config_fingerprint` — 1 个文件：`test_config_fingerprint.py`
- [ ] `config_hot_reload` — 1 个文件：`test_config_hot_reload.py`
- [ ] `config_validation` — 1 个文件：`test_config_validation.py`
- [ ] `conscience` — 2 个文件：`test_conscience_ext.py`, `test_conscience_ext2.py`
- [ ] `content_validator` — 1 个文件：`test_content_validator.py`
- [ ] `context_budget` — 1 个文件：`test_context_budget.py`
- [ ] `context_dialog_memory` — 1 个文件：`test_context_dialog_memory.py`
- [ ] `context_manager` — 1 个文件：`test_context_manager.py`
- [ ] `context_pool` — 1 个文件：`test_context_pool_ext.py`
- [ ] `context_slicer` — 1 个文件：`test_context_slicer.py`
- [ ] `control_mode` — 1 个文件：`test_control_mode.py`
- [ ] `control_tools` — 1 个文件：`test_control_tools.py`
- [ ] `conversation_memory` — 1 个文件：`test_conversation_memory.py`
- [ ] `core_continuous_thinker` — 4 个文件：`test_core_continuous_thinker.py`, `test_core_continuous_thinker_ext.py`, `test_core_continuous_thinker_ext2.py`, `test_core_continuous_thinker_ext3.py`
- [ ] `core_interfaces` — 1 个文件：`test_core_interfaces.py`
- [ ] `core_validator` — 1 个文件：`test_core_validator.py`
- [ ] `cortex_main` — 1 个文件：`test_cortex_main.py`
- [ ] `cortex_version` — 1 个文件：`test_cortex_version.py`
- [ ] `cortexflow_tools` — 1 个文件：`test_cortexflow_tools.py`
- [ ] `create_skill` — 1 个文件：`test_create_skill_ext.py`
- [ ] `custom_agent` — 1 个文件：`test_custom_agent.py`
- [ ] `dashscope` — 1 个文件：`test_dashscope.py`
- [ ] `data_process_api` — 1 个文件：`test_data_process_api.py`
- [ ] `database_models` — 1 个文件：`test_database_models.py`
- [ ] `db_connection` — 1 个文件：`test_db_connection.py`
- [ ] `delegation_payload` — 1 个文件：`test_delegation_payload_ext.py`
- [ ] `delegation_port` — 1 个文件：`test_delegation_port.py`
- [ ] `delegation_session_isolation` — 1 个文件：`test_delegation_session_isolation.py`
- [ ] `delegation_workdir` — 1 个文件：`test_delegation_workdir.py`
- [ ] `depth_recall` — 1 个文件：`test_depth_recall_ext.py`
- [ ] `depth_recall_scheduler` — 1 个文件：`test_depth_recall_scheduler.py`
- [ ] `detectors` — 1 个文件：`test_detectors.py`
- [ ] `dev_tools` — 2 个文件：`test_dev_tools.py`, `test_dev_tools_ext.py`
- [ ] `difference` — 1 个文件：`test_difference.py`
- [ ] `difference_api` — 2 个文件：`test_difference_api.py`, `test_difference_api_ext.py`
- [ ] `difference_detection_scenarios` — 1 个文件：`test_difference_detection_scenarios.py`
- [ ] `difference_detector` — 1 个文件：`test_difference_detector.py`
- [ ] `disk_cache` — 1 个文件：`test_disk_cache_ext.py`
- [ ] `embedding` — 2 个文件：`test_embedding.py`, `test_embedding_ext.py`
- [ ] `error_bus` — 1 个文件：`test_error_bus_ext.py`
- [ ] `error_reporter` — 1 个文件：`test_error_reporter.py`
- [ ] `event_memory_source` — 1 个文件：`test_event_memory_source.py`
- [ ] `event_query` — 1 个文件：`test_event_query.py`
- [ ] `event_reducer` — 3 个文件：`test_event_reducer.py`, `test_event_reducer_ext.py`, `test_event_reducer_ext2.py`
- [ ] `event_reducer_feedback` — 1 个文件：`test_event_reducer_feedback.py`
- [ ] `event_reducer_parse` — 1 个文件：`test_event_reducer_parse.py`
- [ ] `event_retrieval_ops` — 2 个文件：`test_event_retrieval_ops.py`, `test_event_retrieval_ops_ext.py`
- [ ] `event_store` — 1 个文件：`test_event_store_ext.py`
- [ ] `event_store_ops` — 1 个文件：`test_event_store_ops.py`
- [ ] `event_validation` — 1 个文件：`test_event_validation.py`
- [ ] `exec_command` — 1 个文件：`test_exec_command.py`
- [ ] `exec_command_safety` — 1 个文件：`test_exec_command_safety.py`
- [ ] `expert_cli_mode` — 1 个文件：`test_expert_cli_mode.py`
- [ ] `external_api` — 1 个文件：`test_external_api_ext.py`
- [ ] `faiss_lock` — 1 个文件：`test_faiss_lock.py`
- [ ] `file_history` — 2 个文件：`test_file_history.py`, `test_file_history_ext.py`
- [ ] `frontend_api_contract` — 1 个文件：`test_frontend_api_contract.py`
- [ ] `frontend_channel` — 2 个文件：`test_frontend_channel_deep.py`, `test_frontend_channel_ext.py`
- [ ] `frontend_server` — 1 个文件：`test_frontend_server.py`
- [ ] `git_tools` — 1 个文件：`test_git_tools.py`
- [ ] `hardware_controller` — 2 个文件：`test_hardware_controller.py`, `test_hardware_controller_ext.py`
- [ ] `identity` — 1 个文件：`test_identity_ext.py`
- [ ] `identity_full_chain` — 1 个文件：`test_identity_full_chain.py`
- [ ] `identity_loader` — 1 个文件：`test_identity_loader_ext.py`
- [ ] `identity_model_params` — 1 个文件：`test_identity_model_params.py`
- [ ] `image_analyzer` — 2 个文件：`test_image_analyzer.py`, `test_image_analyzer_ext.py`
- [ ] `import` — 1 个文件：`test_import_deepseek_chats.py`
- [ ] `input_controller` — 1 个文件：`test_input_controller.py`
- [ ] `json_utils` — 1 个文件：`test_json_utils.py`
- [ ] `knowledge_ai_access` — 1 个文件：`test_knowledge_ai_access.py`
- [ ] `knowledge_api` — 1 个文件：`test_knowledge_api.py`
- [ ] `knowledge_chunker` — 1 个文件：`test_knowledge_chunker.py`
- [ ] `knowledge_ingestor` — 1 个文件：`test_knowledge_ingestor.py`
- [ ] `knowledge_retrieval` — 1 个文件：`test_knowledge_retrieval.py`
- [ ] `knowledge_service` — 1 个文件：`test_knowledge_service.py`
- [ ] `knowledge_store` — 1 个文件：`test_knowledge_store.py`
- [ ] `knowledge_tools` — 1 个文件：`test_knowledge_tools.py`
- [ ] `knowledge_warmup` — 1 个文件：`test_knowledge_warmup.py`
- [ ] `large_model_client` — 1 个文件：`test_large_model_client_ext.py`
- [ ] `large_model_stream` — 1 个文件：`test_large_model_stream.py`
- [ ] `list_windows` — 1 个文件：`test_list_windows.py`
- [ ] `logger` — 1 个文件：`test_logger.py`
- [ ] `management_api` — 3 个文件：`test_management_api.py`, `test_management_api_ext.py`, `test_management_api_ext2.py`
- [ ] `management_interface` — 1 个文件：`test_management_interface.py`
- [ ] `mcp_combined_provider` — 1 个文件：`test_mcp_combined_provider.py`
- [ ] `mcp_factory` — 1 个文件：`test_mcp_factory.py`
- [ ] `mcp_ports` — 1 个文件：`test_mcp_ports.py`
- [ ] `mcp_screen_diff` — 1 个文件：`test_mcp_screen_diff.py`
- [ ] `mcp_screen_monitor` — 1 个文件：`test_mcp_screen_monitor.py`
- [ ] `mcp_screen_source` — 2 个文件：`test_mcp_screen_source.py`, `test_mcp_screen_source_ext.py`
- [ ] `mcp_server_manager` — 1 个文件：`test_mcp_server_manager.py`
- [ ] `mcp_system` — 1 个文件：`test_mcp_system.py`
- [ ] `mcp_tools` — 1 个文件：`test_mcp_tools_ext.py`
- [ ] `mcp_transport` — 1 个文件：`test_mcp_transport.py`
- [ ] `medium_model_client` — 1 个文件：`test_medium_model_client.py`
- [ ] `memory_chain` — 1 个文件：`test_memory_chain.py`
- [ ] `memory_manage` — 1 个文件：`test_memory_manage.py`
- [ ] `memory_matcher` — 2 个文件：`test_memory_matcher.py`, `test_memory_matcher_ext.py`
- [ ] `memory_threshold` — 1 个文件：`test_memory_threshold_extract.py`
- [ ] `message_bus` — 2 个文件：`test_message_bus.py`, `test_message_bus_ext.py`
- [ ] `model_client_chat` — 1 个文件：`test_model_client_chat.py`
- [ ] `model_clients` — 1 个文件：`test_model_clients.py`
- [ ] `model_factory` — 2 个文件：`test_model_factory.py`, `test_model_factory_ext.py`
- [ ] `model_runner` — 4 个文件：`test_model_runner.py`, `test_model_runner_core.py`, `test_model_runner_ext.py`, `test_model_runner_ext2.py`
- [ ] `model_runner_manager` — 1 个文件：`test_model_runner_manager.py`
- [ ] `model_runner_methods` — 1 个文件：`test_model_runner_methods.py`
- [ ] `model_runner_workflow_dual_track` — 1 个文件：`test_model_runner_workflow_dual_track.py`
- [ ] `mouse` — 1 个文件：`test_mouse_external.py`
- [ ] `mouse_keyboard` — 1 个文件：`test_mouse_keyboard.py`
- [ ] `multi_model_orchestrator` — 4 个文件：`test_multi_model_orchestrator.py`, `test_multi_model_orchestrator_deep.py`, `test_multi_model_orchestrator_ext.py`, `test_multi_model_orchestrator_ext2.py`
- [ ] `multi_model_utils` — 1 个文件：`test_multi_model_utils.py`
- [ ] `narrow_my_tools` — 1 个文件：`test_narrow_my_tools_ext.py`
- [ ] `ocr_detector` — 1 个文件：`test_ocr_detector_ext.py`
- [ ] `ocr_utils` — 1 个文件：`test_ocr_utils.py`
- [ ] `open_app` — 2 个文件：`test_open_app.py`, `test_open_app_ext.py`
- [ ] `output_api` — 2 个文件：`test_output_api.py`, `test_output_api_ext.py`
- [ ] `output_core` — 1 个文件：`test_output_core_ext.py`
- [ ] `output_distributor` — 2 个文件：`test_output_distributor.py`, `test_output_distributor_ext.py`
- [ ] `output_system` — 1 个文件：`test_output_system.py`
- [ ] `output_tts` — 1 个文件：`test_output_tts_ext.py`
- [ ] `output_validator` — 1 个文件：`test_output_validator.py`
- [ ] `pending_requests` — 1 个文件：`test_pending_requests.py`
- [ ] `perception` — 1 个文件：`test_perception.py`
- [ ] `perception_cdp` — 1 个文件：`test_perception_cdp.py`
- [ ] `perception_init` — 1 个文件：`test_perception_init.py`
- [ ] `perception_injection` — 1 个文件：`test_perception_injection.py`
- [ ] `perception_integration` — 2 个文件：`test_perception_integration.py`, `test_perception_integration_ext.py`
- [ ] `perception_misc` — 1 个文件：`test_perception_misc.py`
- [ ] `perception_pool` — 1 个文件：`test_perception_pool_ext.py`
- [ ] `perception_setup` — 1 个文件：`test_perception_setup_ext.py`
- [ ] `perception_tools` — 1 个文件：`test_perception_tools.py`
- [ ] `perception_voice` — 1 个文件：`test_perception_voice_ext.py`
- [ ] `perception_window` — 1 个文件：`test_perception_window_ext.py`
- [ ] `pet_actions` — 1 个文件：`test_pet_actions.py`
- [ ] `pet_api` — 1 个文件：`test_pet_api.py`
- [ ] `pet_engine` — 2 个文件：`test_pet_engine.py`, `test_pet_engine_ext.py`
- [ ] `pet_loop_leak` — 1 个文件：`test_pet_loop_leak.py`
- [ ] `pet_memory` — 1 个文件：`test_pet_memory.py`
- [ ] `pet_memory_bank` — 1 个文件：`test_pet_memory_bank.py`
- [ ] `pet_mic_listener` — 1 个文件：`test_pet_mic_listener.py`
- [ ] `pet_queue_engine_integration` — 1 个文件：`test_pet_queue_engine_integration.py`
- [ ] `pet_react_custom_loop` — 1 个文件：`test_pet_react_custom_loop.py`
- [ ] `pet_store_personas` — 1 个文件：`test_pet_store_personas.py`
- [ ] `pet_task_queue` — 1 个文件：`test_pet_task_queue.py`
- [ ] `pet_voice` — 1 个文件：`test_pet_voice.py`
- [ ] `pet_voice_realtime` — 1 个文件：`test_pet_voice_realtime.py`
- [ ] `pet_voice_tts_chain` — 1 个文件：`test_pet_voice_tts_chain.py`
- [ ] `pet_window_supervisor` — 1 个文件：`test_pet_window_supervisor.py`
- [ ] `phone_control` — 1 个文件：`test_phone_control.py`
- [ ] `plugin_api` — 1 个文件：`test_plugin_api.py`
- [ ] `plugin_authoring` — 1 个文件：`test_plugin_authoring.py`
- [ ] `plugin_authoring_entries` — 1 个文件：`test_plugin_authoring_entries.py`
- [ ] `port_discovery` — 1 个文件：`test_port_discovery.py`
- [ ] `post_format` — 1 个文件：`test_post_format.py`
- [ ] `power` — 1 个文件：`test_power.py`
- [ ] `probe_permission` — 2 个文件：`test_probe_permission.py`, `test_probe_permission_ext.py`
- [ ] `probe_tools` — 2 个文件：`test_probe_tools.py`, `test_probe_tools_ext.py`
- [ ] `process_collector` — 1 个文件：`test_process_collector_ext.py`
- [ ] `process_registry` — 1 个文件：`test_process_registry.py`
- [ ] `prompt_loader` — 1 个文件：`test_prompt_loader_ext.py`
- [ ] `provider` — 1 个文件：`test_provider_ext.py`
- [ ] `provider_anthropic` — 1 个文件：`test_provider_anthropic.py`
- [ ] `provider_gemini` — 1 个文件：`test_provider_gemini.py`
- [ ] `providers` — 1 个文件：`test_providers.py`
- [ ] `reasoning_content` — 1 个文件：`test_reasoning_content.py`
- [ ] `registry` — 1 个文件：`test_registry_ext.py`
- [ ] `reject_session_interactions` — 1 个文件：`test_reject_session_interactions.py`
- [ ] `release` — 1 个文件：`test_release.py`
- [ ] `resolve_active_large_role` — 1 个文件：`test_resolve_active_large_role.py`
- [ ] `result_fusion` — 1 个文件：`test_result_fusion.py`
- [ ] `result_fusion_ops` — 1 个文件：`test_result_fusion_ops.py`
- [ ] `runtime_expert` — 3 个文件：`test_runtime_expert.py`, `test_runtime_expert_ext.py`, `test_runtime_expert_ext2.py`
- [ ] `scheduled_tasks` — 3 个文件：`test_scheduled_tasks.py`, `test_scheduled_tasks_ext.py`, `test_scheduled_tasks_ext2.py`
- [ ] `screen_capture` — 1 个文件：`test_screen_capture_ext.py`
- [ ] `screen_capture_daemon` — 1 个文件：`test_screen_capture_daemon.py`
- [ ] `screen_capture_daemon_client` — 1 个文件：`test_screen_capture_daemon_client.py`
- [ ] `screen_diff_server` — 1 个文件：`test_screen_diff_server.py`
- [ ] `screen_monitor_and_vision` — 1 个文件：`test_screen_monitor_and_vision.py`
- [ ] `screen_monitor_server` — 1 个文件：`test_screen_monitor_server.py`
- [ ] `screen_monitor_source` — 1 个文件：`test_screen_monitor_source_ext.py`
- [ ] `screen_router` — 2 个文件：`test_screen_router.py`, `test_screen_router_ext.py`
- [ ] `seam_catalogue` — 1 个文件：`test_seam_catalogue.py`
- [ ] `security_api` — 1 个文件：`test_security_api.py`
- [ ] `security_event_to_card_chain` — 1 个文件：`test_security_event_to_card_chain.py`
- [ ] `security_gate` — 1 个文件：`test_security_gate.py`
- [ ] `security_interface` — 1 个文件：`test_security_interface.py`
- [ ] `security_level` — 1 个文件：`test_security_level.py`
- [ ] `security_tools` — 1 个文件：`test_security_tools.py`
- [ ] `service_registry` — 1 个文件：`test_service_registry.py`
- [ ] `session_events` — 2 个文件：`test_session_events.py`, `test_session_events_ext.py`
- [ ] `session_graph` — 1 个文件：`test_session_graph.py`
- [ ] `session_projections` — 2 个文件：`test_session_projections.py`, `test_session_projections_ext.py`
- [ ] `session_repo` — 1 个文件：`test_session_repo_ext.py`
- [ ] `settings` — 1 个文件：`test_settings_ext.py`
- [ ] `settings_file_lock` — 1 个文件：`test_settings_file_lock.py`
- [ ] `skill_event` — 1 个文件：`test_skill_event.py`
- [ ] `skill_manager` — 2 个文件：`test_skill_manager_ext.py`, `test_skill_manager_ext2.py`
- [ ] `skill_tools` — 1 个文件：`test_skill_tools.py`
- [ ] `small_model_client` — 1 个文件：`test_small_model_client_ext.py`
- [ ] `spatial` — 1 个文件：`test_spatial.py`
- [ ] `speaker_classifier` — 1 个文件：`test_speaker_classifier.py`
- [ ] `speech_recognizer` — 2 个文件：`test_speech_recognizer.py`, `test_speech_recognizer_ext.py`
- [ ] `start_all` — 1 个文件：`test_start_all.py`
- [ ] `stderr_drain` — 1 个文件：`test_stderr_drain.py`
- [ ] `stop_all` — 1 个文件：`test_stop_all.py`
- [ ] `suspension` — 1 个文件：`test_suspension.py`
- [ ] `switch_manager` — 1 个文件：`test_switch_manager.py`
- [ ] `system_doctor` — 1 个文件：`test_system_doctor.py`
- [ ] `system_settings` — 1 个文件：`test_system_settings.py`
- [ ] `task_notebook` — 1 个文件：`test_task_notebook.py`
- [ ] `todo` — 1 个文件：`test_todo.py`
- [ ] `tool_discovery` — 1 个文件：`test_tool_discovery.py`
- [ ] `tool_events` — 1 个文件：`test_tool_events.py`
- [ ] `tool_manager` — 1 个文件：`test_tool_manager.py`
- [ ] `tool_manager_api` — 1 个文件：`test_tool_manager_api.py`
- [ ] `tool_permission` — 1 个文件：`test_tool_permission_ext.py`
- [ ] `tool_permission_controller` — 2 个文件：`test_tool_permission_controller.py`, `test_tool_permission_controller_ext.py`
- [ ] `tool_registry` — 1 个文件：`test_tool_registry_ext.py`
- [ ] `tool_view` — 2 个文件：`test_tool_view.py`, `test_tool_view_ext.py`
- [ ] `tool_visibility` — 1 个文件：`test_tool_visibility.py`
- [ ] `toolgate` — 2 个文件：`test_toolgate.py`, `test_toolgate_ext.py`
- [ ] `tools_batch` — 1 个文件：`test_tools_batch.py`
- [ ] `tools_init` — 1 个文件：`test_tools_init.py`
- [ ] `tools_search` — 1 个文件：`test_tools_search.py`
- [ ] `touchpoint` — 1 个文件：`test_touchpoint_ext.py`
- [ ] `touchpoint_backend` — 1 个文件：`test_touchpoint_backend.py`
- [ ] `tts` — 1 个文件：`test_tts.py`
- [ ] `tui_state` — 1 个文件：`test_tui_state.py`
- [ ] `turn_images` — 1 个文件：`test_turn_images.py`
- [ ] `turn_lifecycle` — 1 个文件：`test_turn_lifecycle.py`
- [ ] `ui_interactor` — 2 个文件：`test_ui_interactor.py`, `test_ui_interactor_ext.py`
- [ ] `utils` — 1 个文件：`test_utils.py`
- [ ] `value_formatter` — 2 个文件：`test_value_formatter.py`, `test_value_formatter_ext.py`
- [ ] `value_tools` — 1 个文件：`test_value_tools.py`
- [ ] `values_store` — 1 个文件：`test_values_store.py`
- [ ] `video_analyzer` — 1 个文件：`test_video_analyzer.py`
- [ ] `voice_hotkey` — 1 个文件：`test_voice_hotkey.py`
- [ ] `watchdog` — 1 个文件：`test_watchdog.py`
- [ ] `web_fetch` — 1 个文件：`test_web_fetch.py`
- [ ] `web_search` — 1 个文件：`test_web_search.py`
- [ ] `workflow_checkpoint` — 1 个文件：`test_workflow_checkpoint.py`
- [ ] `workflow_pipeline` — 1 个文件：`test_workflow_pipeline.py`
- [ ] `workflow_projection` — 1 个文件：`test_workflow_projection.py`
- [ ] `workflow_react` — 1 个文件：`test_workflow_react.py`
- [ ] `workflow_streaming` — 1 个文件：`test_workflow_streaming.py`
- [ ] `workflow_thinker` — 1 个文件：`test_workflow_thinker.py`
- [ ] `workspace` — 1 个文件：`test_workspace.py`
- [ ] `ws_auth` — 1 个文件：`test_ws_auth.py`
- [ ] `ws_client` — 1 个文件：`test_ws_client.py`

### `tests/integration` — 34 个文件

- [ ] `api` — 1 个文件：`test_api.py`
- [ ] `api_contract` — 1 个文件：`test_api_contract.py`
- [ ] `api_log_store` — 1 个文件：`test_api_log_store.py`
- [ ] `api_stream` — 1 个文件：`test_api_stream.py`
- [ ] `api_stream_system` — 1 个文件：`test_api_stream_system.py`
- [ ] `blackboard_repo` — 1 个文件：`test_blackboard_repo.py`
- [ ] `causal_graph_comprehensive` — 1 个文件：`test_causal_graph_comprehensive.py`
- [ ] `causal_memory` — 1 个文件：`test_causal_memory.py`
- [ ] `causal_semantic` — 1 个文件：`test_causal_semantic.py`
- [ ] `causal_system` — 1 个文件：`test_causal_system.py`
- [ ] `chat_gateway` — 1 个文件：`test_chat_gateway.py`
- [ ] `conscience` — 1 个文件：`test_conscience.py`
- [ ] `database` — 1 个文件：`test_database.py`
- [ ] `disk_cache` — 1 个文件：`test_disk_cache.py`
- [ ] `frontend_channel` — 1 个文件：`test_frontend_channel.py`
- [ ] `frontend_proxy_stream` — 1 个文件：`test_frontend_proxy_stream.py`
- [ ] `identity_loader` — 1 个文件：`test_identity_loader.py`
- [ ] `knowledge_ai_call` — 1 个文件：`test_knowledge_ai_call.py`
- [ ] `knowledge_flow` — 1 个文件：`test_knowledge_flow.py`
- [ ] `memory_search` — 1 个文件：`test_memory_search.py`
- [ ] `module_architecture` — 1 个文件：`test_module_architecture.py`
- [ ] `module_coverage` — 1 个文件：`test_module_coverage_ext.py`
- [ ] `perception_pipeline` — 1 个文件：`test_perception_pipeline.py`
- [ ] `pet` — 1 个文件：`test_pet.py`
- [ ] `pet_custom_loop_e2e` — 1 个文件：`test_pet_custom_loop_e2e.py`
- [ ] `pet_voice_real_audio` — 1 个文件：`test_pet_voice_real_audio.py`
- [ ] `screen_capture_daemon` — 1 个文件：`test_screen_capture_daemon.py`
- [ ] `session_repo` — 1 个文件：`test_session_repo.py`
- [ ] `skills_manager` — 1 个文件：`test_skills_manager.py`
- [ ] `speech_injection_flow` — 1 个文件：`test_speech_injection_flow.py`
- [ ] `thinking_e2e` — 1 个文件：`test_thinking_e2e.py`
- [ ] `todo` — 1 个文件：`test_todo.py`
- [ ] `tool_registry_enabled` — 1 个文件：`test_tool_registry_enabled.py`
- [ ] `visualization_pipeline` — 1 个文件：`test_visualization_pipeline.py`

### `tests/external` — 12 个文件

- [ ] `conftest` — 1 个文件：`conftest.py`
- [ ] `external_adapters` — 1 个文件：`test_external_adapters.py`
- [ ] `external_api_stream` — 1 个文件：`test_external_api_stream.py`
- [ ] `external_chat_light_thinker` — 1 个文件：`test_external_chat_light_thinker.py`
- [ ] `external_event_reducer` — 1 个文件：`test_external_event_reducer.py`
- [ ] `external_output_api` — 1 个文件：`test_external_output_api.py`
- [ ] `external_pet_engine` — 1 个文件：`test_external_pet_engine.py`
- [ ] `external_probe_tools` — 1 个文件：`test_external_probe_tools.py`
- [ ] `external_scheduled_tasks` — 1 个文件：`test_external_scheduled_tasks.py`
- [ ] `perception_density` — 1 个文件：`test_perception_density.py`
- [ ] `perception_real_screen` — 1 个文件：`test_perception_real_screen.py`
- [ ] `ui_perception_tools` — 1 个文件：`test_ui_perception_tools.py`

### `tests/leak` — 19 个文件

- [ ] `leak_blackboard_state` — 1 个文件：`test_leak_blackboard_state.py`
- [ ] `leak_bytes_raw` — 1 个文件：`test_leak_bytes_raw.py`
- [ ] `leak_client_rebuild` — 1 个文件：`test_leak_client_rebuild.py`
- [ ] `leak_connection_manager` — 1 个文件：`test_leak_connection_manager.py`
- [ ] `leak_conscience_dialogs` — 1 个文件：`test_leak_conscience_dialogs.py`
- [ ] `leak_files_resources` — 1 个文件：`test_leak_files_resources.py`
- [ ] `leak_frontend_proxy` — 1 个文件：`test_leak_frontend_proxy.py`
- [ ] `leak_global_cache` — 1 个文件：`test_leak_global_cache.py`
- [ ] `leak_module_database` — 1 个文件：`test_leak_module_database.py`
- [ ] `leak_module_memory` — 1 个文件：`test_leak_module_memory.py`
- [ ] `leak_module_model` — 1 个文件：`test_leak_module_model.py`
- [ ] `leak_module_perception` — 1 个文件：`test_leak_module_perception.py`
- [ ] `leak_object_growth` — 1 个文件：`test_leak_object_growth.py`
- [ ] `leak_pet_loop` — 1 个文件：`test_leak_pet_loop.py`
- [ ] `leak_reference_cycle` — 1 个文件：`test_leak_reference_cycle.py`
- [ ] `leak_session_repo` — 1 个文件：`test_leak_session_repo.py`
- [ ] `leak_threads` — 1 个文件：`test_leak_threads.py`
- [ ] `leak_todo_persistence` — 1 个文件：`test_leak_todo_persistence.py`
- [ ] `leak_viz_events` — 1 个文件：`test_leak_viz_events.py`

## 三、横切关注点检查清单（按历史失败经验）
- [ ] **事件链路**：emit 与 register 作用同一状态；每会话回调按完整 session_id 路由；未知会话降级广播并告警
- [ ] **会话隔离**：消息总线、pending_requests、runner manager、黑板、自限范围、安全回调均按会话隔离
- [ ] **出口归属**：WS 接管/SSE 并存时清理只校验具体出口实例，且最后一个出口断开才清理
- [ ] **超时兜底**：工具审批/模式审批/提问用户/委托任务/工作流每轮都有确定性超时输出
- [ ] **fail-closed**：权限/门控/重复审批不因异常或未知而自动放行
- [ ] **静默失败**：卡片登记失败、事件落库失败、权限回退、emitter 故障均有告警
- [ ] **测试真实性**：每条与上述 bug 相关的测试都通过"回滚修复会不会失败"的变异推理
- [ ] **文档一致性**：经验文档 §编号与代码/现行语义一致，合并章节保留全部案例

## 四、收尾验收
- [ ] 相关单测全绿（后端 / 前端 vitest / Playwright）
- [ ] 真端到端：双会话并行 WS（提问不串台、均作答闭环）
- [ ] 真端到端：真实浏览器 + 真实模型可视化（提问框渲染/可点/无 JS 错误）
- [ ] 工作区干净，所有变更按主题小步提交

## 五、已执行的整体排查结论（跟踪基线）

以下结论来自本会话已完成的扫描与真实验证，作为后续逐项排查的基线（详见 `docs/plan/full-audit-2026-11-23.md` 与 `docs/bugfixes/09-process-docs.md` §131–§134）：

- **已确认并修复的真实代码问题**：安全事件全局单值回调覆盖、WS 接管时旧连接误清新连接、SSE 断开全局清理、自限范围跨会话 fail-open、模式切换审批无超时、提问用户无兜底（已改可配置）、门面 setter 失效、截断隔离键、无效表达式、不可达 except、旧库 schema 缺列迁移等。
- **已替换的关键假绿测试**：测试内自造推送逻辑、委托 recipient 假 bus、WS 响应只断言解析函数被调用、审批超时 patch `wait_for`、SSE 清理替换函数、前端绕过 WS 注册直调内部方法、跨会话 done 空转断言。
- **已清理的死代码/漂移**：未使用的 `_build_event` 构造、零引用 ProcessPanel 组件/spec/i18n、ChatMessage 死 CSS、编排器通道与审批超时常量副本；关键静默失败改 warning。
- **验证基线**：后端 911 用例、前端 675 vitest + 4 Playwright 通过；双会话 WS 与真实浏览器可视化两条真端到端链路 PASS。
- **待决策项（未擅改）**：日志中 payload 全量打印的隐私风险、`_session_guidance` 无锁与生命周期、MessageBus 清理周期未接线、`send_json_from_thread` fire-and-forget 返回语义。

## 六、logiclink 文件级覆盖结果（已完成）

- **覆盖：353 / 353 Python 源文件（100%）** 均有 `# @link:block <Name> = <Atom>`；纯结构/包文件用 `Structure` atom 声明，不伪造代码证据。
- `logiclink` 根项目检查：**0 error**（仅剩历史允许的 W304 循环告警与 6 条 W011 弱证据 info）。
- checker 扩展：`AtomRule.no_evidence` + `[atoms.Structure]`，配套 4 个新测试；logiclink 自身 **146 用例全过**。
- 新增标注只插入注释，未改任何业务代码；`compileall` 全通过。

## 七、logiclink 函数级覆盖结果（已完成）

- **函数覆盖：3618 / 3618（100%）**：每个函数（含嵌套函数/方法）上方均有 `# @link:block Fn… = Structure`；
  文件级 353/353 仍保持 100%。纯 Structure 块是"该函数已纳入接线"的覆盖标记，
  不伪造逻辑组合声明。
- checker 语义扩展并回归：`Structure` 子块不参与 E004 父子组合、不截断父块区间、
  不触发 W010；新增 3 个测试，logiclink 自身 **149 用例全过**。
- 根项目 `logiclink`：**0 error**，仅历史 W304 + 6 条 W011 info。
- 全部改动只插入注释，`compileall` 全通过。

## 八、logiclink 函数级链路调查与外部分析器联动（已实现）

- 新增 `--orphans`：函数级调用图 + 入口可达性；区分 orphan / island / referenced-but-unreachable /
  ambiguous。当前 HEAD：3088 函数、478 入口、1451 可达（47%）；orphan 377、island 0、
  动态/按名引用 1260、歧义调用 1462（均为调查候选，非门禁错误）。
- 新增 `--audit`：联动 ruff / mypy / vulture / bandit（未安装自动 SKIPPED）。
  当前：ruff 199、mypy 15、vulture 747、bandit SKIPPED。
- `Structure` 覆盖标记不参与组合、不截断区间、不产生 W010；新增 7 个测试，logiclink **156 用例全过**。
- 原有架构门禁不受影响：`logiclink` 仍 0 error。
