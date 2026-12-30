# 待确认的高危行为变更

**Language / 语言**: [简体中文](./pending.md) | [English](./pending.en.md)

[← 返回总索引](./README.md)

> 补测过程中发现的**可能影响生产行为**的问题。修复前需人工确认。
> 非高危/非预期的普通错误 bug 已在测试补全过程中直接修复（见 [`docs/bugfixes/`](./README.md)）。

**当前状态（2026-11 复核）**：§85、§87、§88、§89、§90、§91、§92、§93、§94 已全部

落实修复并有回归测试；§86 只剩"历史数据是在哪丢的"这一待观察项，后端写入/读取路径与
跨进程锁均已就位。仍建议保留本表作为行为变更的追溯记录。

| # | 模块 | 问题 | 影响 | 建议修复 | 状态 |
|---|------|------|------|----------|------|
| 85 | chat.js 专家气泡 | 同一 AI 多次发言合并为一个气泡（同身份复用已有气泡并覆盖 content） | 对话历史丢失：思考过程、工具调用、前次输出被覆盖，仅保留最后一次 | `addExpertMessage` 改为每次输出新建气泡；重放路径对齐 | ✅ 已修（`addExpertMessage` 每次新建气泡；专家推理/工具统一进过程流，气泡内缓冲已移除，见 §101/§101.1） |
| 86 | personas.yaml 持久化 | personas.yaml 内容被整体覆盖/丢失（agent_active、custom agents 全部消失） | 所有编排配置（启停、人设、覆盖、工具权限、模型参数）重启后失效 | 后端写入路径已验证正确；需排查早期数据丢失的触发场景（并发写竞态？打包 app HOME 不同？）；建议增加写入日志或文件变更监控 | 🔍 写入路径已加固（§96 跨进程锁 + §102 拒绝基于空字典写入），历史触发场景仍待观察 |
| 87 | config/settings.py | personas.yaml 并发写丢失更新（14+ 个 set_* 无锁） | 两个并发请求修改同一文件，后者覆盖前者；极端导致 §86 数据丢失 | 加文件级锁或合并单次 read-modify-write | ✅ 已修（§96：线程锁 + `faiss_file_lock` 跨进程锁包住整个 read-modify-write；全部 `set_*` 都走 `_modify_personas_yaml`） |
| 88 | config/settings.py | settings.json 并发写丢失更新（save_user_config 无锁） | Settings 页面快速操作或双 tab 并发修改，后者覆盖前者 | 加文件级锁或乐观锁 | ✅ 已修（§96 同款双锁；另修「解析失败当空文件写回」的整文件清空路径，见 §102） |
| 89 | api/main.py | delete_custom_agent 五次独立 read-modify-write 级联 | 删除 agent 后配置不一致（残留 persona/override/tools/params） | 合并为单次 read-modify-write | ✅ 已修（`Settings.delete_custom_agent` 单次 `_modify_personas_yaml` 清理全部键） |
| 90 | config/settings.py | _save_personas_yaml 吞异常，调用方假设成功 | 写入失败时 API 返回 success toast，用户以为保存成功但实际没落盘 | 返回 success/failure，调用方据此告知用户 | ✅ 已修（失败清理 tmp 后 `raise`，API 层转错误响应） |
| 91 | chat.js switchToSession | 重放路径合并同一身份的多次输出 | 切换会话后只显示最后一次输出，中间版本丢失 | 重放路径每次输出新建气泡 | ✅ 已修（§101：恢复 `entry_type` 后逐条新建气泡、缓冲随输出消耗） |
| 92 | multi_model_orchestrator | _session_dialog_history 并发覆盖 | 同 session 快速两条消息，展开面板显示错误历史 | per-session 锁或独立存储 | ✅ 已修（`_session_dialog_history_lock` 保护写入） |
| 93 | context/pool.py | TurnContext fragments 按 source 覆盖 | 同源不同模块的上下文被后者覆盖丢失 | 改为 list 或复合 key | ✅ 已修（`source` / `source#2`… 复合 key + 内容哈希去重） |
| 94 | chat.js thinking | 子串去重误杀（includes 匹配） | "分析需求" 被 "分析需求并制定方案" 包含，后者跳过 | 改为精确匹配（Set 或 trim 比较） | ✅ 已修（`_thinkingSeen` Set 精确匹配） |

详见 [`docs/bugfixes/`](./README.md) 中的 §85–§94、§96、§101–§102。

## 2026-11-23 死代码审计新增待确认项（§136–§141）

> 来源：全项目死代码审计的逐函数正反理由（方法与结论见 `09-process-docs.md` §142）；过程清单已删。
> 这些是 API/产品取舍，不是明确 bug，按纪律先登记、不擅自改语义。

| # | 模块 | 问题 | 影响 | 建议修复 | 状态 |
|---|------|------|------|----------|------|
| 136 | config/settings.py / providers.registry / tool_registry | 5 个公共 API 零生产调用（全链路调研结论并入 `09-process-docs.md` §142） | 仓库外消费者无法静态排除；文档曾承诺 unregister_by_plugin | ✅ 已删：`set_persona`/`set_system_override`（原子版取代）、`get_persona_preset`（列表已含全字段）、`resolve_spec`（从未接线）、`unregister_by_plugin`（与当前 undo 机制不兼容）；测试与文档已同步 | ✅ 已关闭 |
| 137 | infra/tool_manager/context_budget.py、tool_discovery.py | 两个子系统生产零调用（调研见 `docs/decision-136-to-139-2026-11-24.md 第一部分`） | 能力被现有机制覆盖；仓库外消费者无法静态排除 | ✅ 已删：两模块 + 29 单测 + 3 集成断言；文档同步；`context_controller` 端口注册未受影响 | ✅ 已关闭 |
| 138 | ui_interactor / 实时语音 / MCP replace_server | 三条线的功能调研见 `docs/decision-136-to-139-2026-11-24.md 第二部分` | 细化动作/全双工语音/热替换均为真代码但此前无产品入口 | ✅ 已接：5 个细化动作经 `ui_semantic_tools` 暴露给模型（修跨平台修饰键）；全双工 WS 修 TTS URL/回执/离线 VAD/串音/双播放/鉴权并加前端 PCM 客户端；`replace_server` 修 14 字段保真+失败回滚+在途排空并经 `mcp_replace_server` 工具暴露 | ✅ 已关闭 |
| 139 | control_tools.py:529 SET_MEMORY_FOCUS_TOOL | 半接线：schema 未注册、无校验、无重置（调研见 `docs/decision-136-to-139-2026-11-24.md 第三部分`） | 原"提示注入风险"实为模型自选记忆的自我导向；持续成本真实存在 | ✅ 已接：配比改为按权重分配条数（70/20/10 → 6/2/1，真实 FAISS 验证），schema 注册 + 仅 large 可见，权重校验 + 成功/失败回执 + reset + 任务边界清除，prompt 标注焦点；文档同步 | ✅ 已关闭 |
| 140 | full-audit P3/P4 遗留 | 全部关闭：`send_json_from_thread` 增加真实 ack 往返（require_ack 帧 + WS/HTTP 回执），握手优先 ack、超时回退存在性判断；日志脱敏、session_guidance 并发/清理均已修 | 已无遗留 | 已修 | ✅ 已关闭 |
| 141 | event_store.py:352 increment_mention | `mention_count` 话题热度统计无生产写入（旧审计已标 P2） | 热度字段恒为 0 | ✅ 已修：`EventReducer.reduce` 跨会话去重时调用 `store.increment_mention()`（event_reducer.py:313），热度信号生效 | ✅ 已关闭 |

## §161. 跨会话日报授权

用户已确认授权独立于对话记忆的原则。默认不签发授权。本机用户经认证并明确指定范围后，模型才可在清单内免重复审批归档。撤销仅针对该批未使用的编号，通用文件操作和其他工具沿用各自的权限控制。见[实现与验证](./01-backend-thinking.md)。
