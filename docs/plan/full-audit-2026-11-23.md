# 全量审核计划（2026-11-23）

## 0. 目标与原则

对全仓做一次**分模块、分步、可跟踪**的审核，聚焦三件事：

1. **mock 测试**：尽量换成真端到端测试；不能换的要证明"替身没有替掉结论层"。
2. **死代码 / 不规范代码**：未使用的函数/变量/import、无效表达式、过期注释、重复常量、静默异常、分层违规、截断隔离键等。
3. **经验落地**：逐条对照 `docs/bugfixes/09-process-docs.md` §130/§133 与 §115（测试假绿）的教训。

### 判定标准（比 `docs/MOCK_AUDIT.md` 更严格）

旧报告（2026-11-22）结论是"7412 处 mock 全部保留、未发现需删除"，但随后实际发现 7 处 monkeypatch 目标打空、多个只断言 `assert_called_once` 的假绿用例。故本轮采用：

- **必须替换**：mock 掉了被测链路的结论层（事件最终是否送达、状态是否真的变化、Future 是否真的 resolve）；monkeypatch 目标与生产实际取值路径不一致（打空）；只断言调用次数而不断言结果。
- **优先替换**：进程内可真实运行的组件（MessageBus、pending_requests、ToolSecurityGate、Suspension、store/DB tmp_path、真实 WebSocket/SSE）——用真实实现 + 假 LLM/假外部 IO 即可，不依赖外网。
- **允许保留**：外部进程、网络、文件系统平台分支、LLM 调用、计时器、用户配置隔离等确实不可控的依赖；但必须同时断言返回值/状态，不能只断言"被调用"。
- **黄金问题**：把最近一次修复回滚，这条测试会不会失败？不会 → 假绿，必须加强。

### 真端到端手段（已有可复用脚本）

- 双会话并行 WS：`/private/var/folders/.../dual_session_intent_test.py`（真实后端 + 真实模型，验证 A/B 提问不串台、各自作答闭环）
- 真实浏览器可视化：`frontend/test-results/real-app-visual.mjs`（Playwright + 真实前端 8765 + 真实后端 8080，截图并断言提问框可见）
- SSE 请求：`GET /stream/sse/{sid}?question=...` + `X-API-Key`
- 组件级 Playwright：`frontend/e2e/*.spec.js`（真实 Chromium + 真实 CSS）
- pytest 内部真链路：真实 MessageBus + tmp_path DB + 真门控，只替换 LLM 客户端

## 1. 模块与步骤

每个模块统一执行：**扫描清单 → 逐条复核（亲自读代码/跑用例）→ 按主题小步修复提交 → 验证（相关单测 + 至少一条真 E2E）→ 更新本计划状态表**。

| 阶段 | 模块 | 重点 | 状态 |
|---|---|---|---|
| P0 | 基线 | 记录当前 HEAD、后端健康、全量测试基线；建立"回滚会不会失败"复核模板 | 已完成：HEAD `02936cbc`、health ok；基线 866 后端 + 680 前端用例通过；工作区仅有本计划未提交 |
| P1 | 测试体系 | 重扫 422 个 Python 测试 + 59 个前端 spec：结论层 mock、打空 monkeypatch、只断言调用次数、缺并行场景、状态污染；逐项替换/加强 | 待开始 |
| P2 | thinking 核心 | model_runner / workflow_thinker / orchestrator / delegation / message_bus / addressing：死代码、无效表达式、重复常量、截断键、静默丢弃 | 待开始 |
| P3 | 安全与基础设施 | security_gate / tool_security_gate / permission_controller / infra 门面：fail-open、签名不一致、超时兜底、分层违规、缓存 key | 待开始 |
| P4 | 实时链路 | api_stream / connection_manager / pending_requests / SSE：出口归属、断开清理、事件路由、卡片登记 | 待开始 |
| P5 | 前端 | vitest spec / Playwright e2e：假绿断言、直接调内部方法绕过注册链路、死组件/死样式、过期 i18n | 待开始 |
| P6 | 文档与规范一致性 | docs/bugfixes 经验是否与代码一致；过期注释（如 addressing 的 session[:8]）、`docs/MOCK_AUDIT.md` 结论修订 | 待开始 |
| P7 | 收尾 | 全量单测 + 双 E2E + 浏览器可视化；产出最终审核报告与新经验条目 | 待开始 |

## 2. 经验对照清单（每阶段结束自检）

- §130-1 真链路复现优先于 mock 推理
- §130-2 成功/失败时间线对齐
- §130-3 "本该出现的日志没出现"是静默失败证据
- §130-4 状态被谁消费/覆盖（破坏性消费、多消费者）
- §130-5 版本对比：为什么老版本能跑通
- §130-6 区分表象与根因
- §130 制作 1 隔离键必须完整、不能截断
- §130 制作 2 收发两端成对改造
- §130 制作 3 前端连接不作后端执行门槛
- §130 制作 4 每层都要有最坏情况兜底输出
- §130 制作 5 静默失败要兜底 + 显式告警
- §130 制作 6 getattr 兜底测试替身
- §130 验证闭环 "改完必须真跑一条端到端链路"
- §133 出口归属要校验具体实例；同构入口逐个核对；替身签名一致；门面重构后扫 mock 目标；测试要问"回滚会不会失败"

## 3. 风险与纪律

- 每次只提交一个主题，提交前跑相关用例；不把无关改动混在一起。
- 替换 mock 为真实现时，防止全局单例/类级状态跨测试污染：用 fixture 在前后 reset。
- 真 E2E 依赖后端服务与模型额度：只在每个阶段结束跑一次，不进 CI。
- 发现"设计选择"而非明确 bug 的项（例如断开即拒绝待审批），先记录到 `docs/BUGS_REQUIRING_CONFIRMATION.md`，不擅自改语义。
- 所有结论必须给出 `文件:行号` 与复核证据（实际跑过的命令/日志/截图），不凭扫描报告直接下结论。
