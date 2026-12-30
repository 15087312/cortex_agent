# 项目工程规范（CortexAgent / ai_backend）

**Language / 语言**: [简体中文](./CONVENTIONS.md) | [English](./CONVENTIONS.en.md)

> 本规范基于仓库历史排障与审计复盘（详见 [`docs/bugfixes/README.md`](./bugfixes/README.md)，尤其是 §110、§130、§133、§143、§145、§149、§150、§151）沉淀而成，作为日常开发、代码审查与 AI 协作的强制约束。

---

## 1. Git 提交与变更粒度

1. **单一意图、单一子系统**：每个 commit 只解决一个明确问题或一个独立功能闭环；禁止把 Skydive、Thinking、Frontend、DB、Tools 混进同一个 50+ 文件的大合包。
2. **控制提交规模与可回滚性**：避免 200+ 文件的巨型提交（参考 §151：12-12 至 12-23 的 3 个巨型提交占了 97.2% 的 churn，严重阻碍 `git bisect` 与单点 `git revert`）。重构与行为修复必须分 commit。
3. **禁止泛化提交信息**：采用 `<type>(<scope>): <具体意图>`（如 `fix(skydive): ...`）；禁止出现「更新后端、前端和文档」这类无法追溯边界的提交标题。
4. **先闭环、后扩展**：涉及真实桌面/硬件/多模态的新能力，必须先在一条主路径上完成最小端到端真机闭环，再扩展多执行器或性能优化，防止大段代码刚提交即整块删除（参考 §151：`executors/accessibility.py` 1,325 行与 `executors/browser.py` 300 行在 24 小时内增删返工）。
5. **不随意入库构建产物与缓存**：避免将编译二进制（如跨架构本地 helper）或临时产物混入常规代码提交；删除模块后同步清理 `__pycache__/*.pyc` 并全仓扫描确认零源码残留引用。

## 2. 安全边界与单入口守卫（Fail-Closed）

1. **所有入口收敛到单一授权网关**：HTTP、WebSocket、`fast_path`、流式多步、审批后执行、`pause`/`stop` 等路径不得绕过统一权限、隐私与风险校验；`fast_path` 只能跳过大模型推理，不得跳过安全检查（参考 §150）。
2. **未知状态一律 Fail-Closed**：
   - 启用隐私守卫时，`live_window is None` 或窗口身份无法核实必须拒绝物理执行，禁止因 `if live_window is not None:` 静默跳过校验。
   - 坐标校验（缺配对、`bool`、非有限数、非数值）必须前置执行，不能因为 `allowed_region` 未设置而早退。
   - HTTP 中间件不覆盖 WebSocket；WS 端点必须独立校验本机回环/来源/会话 API Key，且耗时的规划/工具调用不得阻塞同连接上的 `pause`/`stop` 接收循环。
3. **停止与暂停必须统一语义**：任何暂停/停止入口（HTTP、WS、语音指令、接管监听、窗口退出、切换会话）必须调用总控统一停机/暂停方法，确保同步停止采集、释放按键/鼠标、挂起 `takeover` 监听并推进打断世代。
4. **错误返回与日志脱敏**：面向前端/事件流的异常字段禁止透传原始 SDK 异常、API Key、Token 或屏幕敏感正文；日志不得记录密码或完整敏感内容。

## 3. 跨线程、异步与世代取消

1. **跨线程投递必须显式桥接事件循环**：音频采集、EventTap 等工作线程回调中禁止直接调用 `asyncio.get_running_loop()` 并静默吞掉 `RuntimeError`；必须持有主事件循环引用并通过 `run_coroutine_threadsafe` 投递（且为 `Future` 挂异常日志回调）。
2. **锁与回调防重入死锁**：持 `threading.Lock` 期间不得同步触发可能反向加锁的外部回调（如 `feed_audio()` → `StreamingASR.feed()` → `_on_partial()`）；必要时先释放锁并快照数据，或明确使用 `RLock` 并注释锁序。
3. **异步边界必复核世代号**：所有涉及 `await`（`wait_for_change`、`sleep`、重采新帧 `proposal_af`）或执行前切换的步骤，返回后必须再次校验 `is_generation_current(gen)`；`set_goal()` 等开启新目标时不得误取消当前任务，同时须清空上一目标遗留的校验/状态缓存。
4. **后台任务强引用与异常回收**：禁止 fire-and-forget 的 `asyncio.create_task(...)`；任务对象必须保存在实例字段中，挂载 `done_callback` 检索并记录异常，并在停机清理时显式取消。
5. **高频输入事件必须有界排队与节流**：macOS EventTap / 轮询回调禁止逐事件新建线程；必须使用单消费线程 + 有界队列，并对 `pause_mode` 下的高频 `mouseMoved` 做节流（首帧 0ms 直通）。
6. **禁止静默吞异常**：严禁无日志的宽泛 `except Exception: pass` 或 `return`；若确实属于刻意忽略的边界分支（如关闭阶段的 `_queue.Full` 或无法读取 `user_data` 防误触发），必须写明注释原因或使用 `logger.debug` 记录。

## 4. 测试反假绿、证伪式思维与契约一致性

> **核心原则：测试不应该是实现的辩护者，而应该是实现的挑战者。**

### 4.1 证伪式测试（Falsification-First Testing）

做测试时不要以“证明系统正确”为目标，而要像波普尔证伪思想一样，**主动寻找能够证明系统违反真实业务契约的反例**（黑天鹅）。

- **数学表达**：设业务契约正确性命题为

  $$\forall x \in D,\quad P(S(x)) = \text{True}$$

  其中 $D$ 为契约适用的输入、状态与并发执行场景集合，$S$ 为真实系统，$P$ 为独立于代码的业务契约条件。测试的目标是尝试寻找

  $$\exists x \in D,\quad P(S(x)) = \text{False}$$

  找到 1 个反例即可推翻正确性假设；即使跑过一万个测试未找到反例，也只能说明“在已验证场景下未违约”，不能推断“所有场景都正确”。
- **从契约出发，而非从实现出发**：
  - *验证式思维（易把实现 bug 继承成测试预期）*：已知代码用 Redis 做幂等，于是 Mock `redis.exists.return_value = True` 断言未调用 `payment.charge`。
  - *证伪式思维*：围绕“同一支付请求无论提交多少次只能实际扣款一次”的独立契约，主动构造并发到达、扣款成功但 DB 提交失败、扣款成功但客户端超时重试、幂等键过期、扣款后记结果前崩溃、多实例并发等反例场景，并用尽可能真实的组件观察实际扣款结果。

### 4.2 警惕 Mock 缩小反例空间

Mock 可以用来主动注入故障和构造罕见场景，关键在于 **Mock 行为是否有真实契约依据**，避免在测试前就把可能导致系统出错的条件替换掉：

| 真实系统可能出现的情况 | 失真 Mock 人为设定的情况 |
|---|---|
| 数据库存在事务冲突 | 总是保存成功 |
| 缓存与数据库状态不一致 | 返回预定数据 |
| 网络超时但操作实际已成功 | 抛出指定异常 |
| 多个组件并发修改状态 | 按预定顺序串行执行 |
| 上下游契约存在偏差 | 假设契约完全一致 |

### 4.3 测试价值六问与变异自检

审查每一条测试（尤其是 AI 生成的测试）时，逐项确认：

| 审查问题 | 目的 |
|---|---|
| 这个测试试图证伪什么命题？ | 明确测试目标 |
| 这个命题的正确性依据来自哪里？ | 避免自行假设契约 |
| 什么样的真实缺陷会使测试失败？ | 判断缺陷检测能力 |
| 是否通过 Mock 排除了潜在错误？ | 检查反例搜索空间 |
| 合法重构是否会导致测试失败？ | 避免绑定实现细节 |
| 测试通过究竟能说明什么？ | 防止过度推断 |

- **变异自检（Mutation Check）**：编写关键测试时，先明确描述一种违反业务契约的错误实现，再验证该测试是否真的能抓出这个错误。
- **关键思维转换**：不要问“代码是这样实现的，我该怎么测它？”，而要问**“即使这段代码看起来完全正确，有没有什么条件能让它违反真实业务契约？”**

### 4.4 项目落地约束

1. **禁止 Mock 掩盖真实跨模块契约**：数据结构契约（如 `WindowDetector` 返回 `(title, app)` 而非 `(app, title)`、SSE/WS 事件 payload 字段名）必须至少有一条走真实生产实现与真实字段名的集成回归测试（参考 §110、§133、§150）。
2. **关键链路必测真实并发/入口边界**：针对桌面控制与语音链路，至少保持以下非绕过回归（参见 `tests/integration/test_skydive_boundary_contracts.py`）：
   - 真实 `WindowDetector` 返回元组格式串通隐私守卫、坐标映射与执行器；
   - 真实 `feed_audio()` 线程路径投递至 `SkydiveOrchestrator` 且不自锁；
   - 真实 FastAPI `WS + SIMPLE_API_KEY` 鉴权与规划期间并发 `pause`/`stop` 取消；
   - 无 `allowed_region` 的非法坐标拒绝、部分超时标记 `timed_out=True` 与 `stream_timeout` 审计。
3. **先负向复现、后验证修复**：修复前应先用最坏/脏状态复现失败（参考 §149 陈旧死 PID），严禁通过弱化断言或改小生产阈值（如将防截断静音时长 `0.8s` 改成 `0.3s`）来迁就过期测试。
4. **测试隔离**：禁止触碰生产数据库/真实 `~/.cortex/backend_pid.json`；使用临时目录、`monkeypatch` 与 `try/finally` 回收全局注册表/后台线程/管道（防止跨测试泄漏）。
5. **外部大模型 API 统一 Mock**：单元与集成测试中禁止直连真实外部大模型（LLM）接口；统一 Mock 模型客户端/流式响应（包括异常 chunk、空响应、多 `tool_calls`、token 耗尽等反例），同时保持内部总线、权限网关、持久化与状态机走真实实现。

### 4.5 历史高频缺陷热点与优先测试方向

基于仓库最近 400 条提交中的 164 条修复类提交统计，以下模块为历史 Bug 频出重灾区，评审与补测时应按优先级倾斜投入：

| 热点模块 / 文件 | 历史修复频次 | 高频故障模式 | 优先补测与证伪方向 |
|---|---|---|---|
| `modules/thinking/core/model_runner.py`（及 `workflow_thinker.py`、`multi_model_orchestrator.py`） | 29（核心模块合计 77） | 多会话委托串台、僵尸 `pending`、返工死循环、取消任务串写、陈旧回复劫持、超时丢失 `result_summary` | 双并发会话隔离：用真实 `ModelMessageBus` + Mock LLM 构造慢响应、乱序回传、`delegation_id` 失配与中途取消 |
| `frontend/src`（`Settings.vue` 17、`Chat.vue` 16、`chat.js` 13、`api.js` 8） | 226 | 气泡重放错乱、双会话 WS 串流、后端删改路由导致前端 404 被静默吞掉、构建产物与源码脱节 | 保持 `test_frontend_api_contract.py` 全绿；删除后端废弃路由时同步清理前端页面、路由与 API 调用并跑 Vitest |
| `modules/thinking/api_stream.py` + `chat_gateway.py` | 18 + 9 | SSE/WS 断连清理异常、审批/提问回调断链导致交互卡死、流式推送与持久化降级契约漂移 | 覆盖客户端中途断连时的上游关闭与资源回收、持久化异常降级字段契约及并行审批超时 |
| `config/settings.py` + `api/main.py` | 18 + 11 | 鉴权回环豁免漏洞、密钥脱敏漏网、敏感配置并发写丢数据 | 统一 fail-closed 鉴权回归（无 Key / 伪造 `X-Forwarded-For` / 非回环 IP），以及日志与配置脱敏检查 |
| `modules/desktop_pet/skydive_runtime` + `voice` | 34 + 17 | 单步任务取消漏注册、坐标/区域校验绕过（如 `bool`/非有限数）、全双工抢占与锁重入、本地 TTS 静音假成功 | 覆盖执行中/审批等待中取消即时性、非法坐标与排除区域拒绝、`dry_run`/`guide` 零物理副作用、音频可听性校验 |
| `infra/tool_manager` + `modules/security_system` | 45 + 25 | `update_persona`/`create_agent`/`resume_agent`/`stop_task` 越权与参数边界、并行审批竞态、旁路绕过网关 | 覆盖高危工具（含 `send_owner_email` 等外发动作）的权限边界、参数校验与单一授权网关 `authorize_and_dispatch` |
| `infra/model/large_model_client.py` | 12（模型层合计 33） | 思考模型 token 耗尽截断、单轮多 `tool_calls` 丢弃、日志泄露密钥、空响应兜底不一致 | 用 Mock 流式 chunk 序列构造截断、半截 JSON、多 `tool_calls` 与空响应反例，核验脱敏日志与兜底文案 |

> **工程防线维护**：静态/结构守护测试（如 `test_frontend_api_contract.py`、`test_exception_hygiene.py`、`test_seam_catalogue.py`）属于“防静默退化”防线，发现漂移时必须同步修复代码、前端引用或目录登记，严禁长期挂红或通过放宽断言掩盖问题。

## 5. 代码体量与超长函数治理

1. **警惕超长文件与超长函数**：新增或修改函数尽量控制在 100 行以内；触及 **≥150 行** 的函数时，优先评估按阶段抽离（参考 [`GOD_FILE_REFACTORING_DESIGN.md`](./GOD_FILE_REFACTORING_DESIGN.md)）。
2. **当前待优先拆解的热点**（截至提交 `b2dca79d`）：
   - `modules/desktop_pet/skydive_runtime/fast_executor.py`：`_run_streaming_fast_step`（703 行，内嵌 `_executor_worker` 393 行）
   - `modules/desktop_pet/skydive_runtime/orchestrator.py`：文件 2,016 行（`run_step` 363 行、`run_goal_loop` 333 行）
   - `modules/desktop_pet/skydive_runtime/planner.py`：`parse_v2_decision`（217 行）
   - 外围大文件：`Settings.vue`（2,034 行）、`model_runner.py`（1,810 行）、`Pet.vue`（1,749 行）、`frontend/pet/index.html`（1,353 行内联 JS）
3. **兼容拆改原则**：拆解高扇入模块时通过 Facade + re-export 保持既有 `import` 路径与单测 `monkeypatch` 兼容。

## 6. 运行环境与静态卫生

1. **统一验证环境**：团队与自动化会话应明确唯一主 Python 环境，避免 `.venv311`（Python 3.11）与 conda `ai_backend`（Python 3.13）混跑导致二进制扩展/行为差异与 `.pyc` 缓存混杂。
2. **变更验证门禁**：
   - 修改 Python 源文件后执行 `py_compile` 与关联 `pytest` 套件；涉及 `except` 卫生时可用 AST 扫描确认零新增静默吞异常。
   - 修改前端源文件后运行关联 `vitest` 与必要时的生产构建 `npm run build`。
   - 如实汇报实际执行且通过的测试命令与数量；未执行的验证必须显式标注。
3. **删除模块收尾**：删文件后须同时执行 `grep` 残留引用检查与对应 `__pycache__/*.pyc` 清理。

## 7. 文档与 Bug 记录同步

1. **Bug 记录按模块归档**：按 [`docs/bugfixes/README.md`](./bugfixes/README.md) 流程，在对应模块文件末尾追加 `## <下一个编号>. <标题>`（结构：**现象 → 根因 → 修复 → 验证 → 教训**），并同步更新总索引（`README.md` / `README.en.md`）、跳转页（`ERRORS_AND_FIXES.md` / `ERRORS_AND_FIXES.en.md`）与对应 `.en.md` 英文镜像。
2. **高危行为变更登记**：若修复触及默认安全策略、权限模型或生产契约且需人工确认，同步登记到 [`docs/bugfixes/pending.md`](./bugfixes/pending.md)。
3. **禁止报告与代码脱节**：阶段性研发/审查报告中的测试数字、完成度与「已就绪」结论必须对应真实调用链与复测输出，不得以单元测试数替代端到端可用性。

## 8. 多 Agent 并发修改

本节约束参与项目开发的编码 Agent。执行步骤和同一工作树内的文件认领示例见 [AGENTS.md](../AGENTS.md)。第 3 节规定产品运行时的并发行为。

### 8.1 分派与边界

1. 由一位集成人维护当前任务的分工记录。可用任务线程或共享看板，记录格式见下表。并行调研和只读审查可以重叠。每个写入路径指定唯一负责人，新增、删除、重命名和自动生成都算写入。
2. 优先为独立任务建立各自的分支和 worktree，记录起点提交。现有工作树里的未提交修改不会随新 worktree 带过去。依赖这些修改时，由原负责人提供明确的补丁或提交，核对后再开始。
3. 跨模块先约定接口、兼容行为和验收用例。接口变化由负责人通知所有使用方，标明受影响的任务和需要重跑的检查。两个任务必须修改同一文件时，由一人汇入补丁，或先交接再串行改。

| 任务 | 负责人及基线 | 可写路径 | 只读依赖与约定 | 验收和交接 |
| --- | --- | --- | --- | --- |
| 示例：取消后拒收迟到回复 | 后端 A，记录实际 HEAD | `modules/thinking/core/model_runner.py` | 与测试 B 约定取消后新会话不得收到旧回复 | 先交实现补丁给集成人 |
| 示例：验证会话隔离 | 测试 B，同一基线 | `tests/unit/test_delegation_session_isolation.py` | 只读模型运行器，使用真实消息总线 | 交复现命令及修复前后结果 |

### 8.2 共享资源与冲突

- **共享文件**。依赖清单及其锁文件、数据库迁移、配置默认值、路由和工具注册表分别指定负责人。分配迁移编号、汇总 Bug 编号和更新双语索引时串行操作。更改接入点后，由集成人从合并后的源码重新生成 `docs/SEAMS.md`，并执行 `python scripts/seam_catalogue.py --check`。
- **运行资源**。不同任务隔离测试配置、临时数据库、端口、构建输出和缓存。真机桌面、麦克风和系统输入监听由单一会话使用。记录自己启动的进程，清理前核对身份，禁止按端口或同名进程批量终止。
- **外来修改**。写入前和长任务恢复后，复核 HEAD、目标文件内容和认领。发现重叠时保存本任务的补丁，附上基线、冲突路径和双方意图。由负责人基于最新内容逐块整合，复核两边行为。禁止直接整文件选择一方或用旧快照覆盖现状。
- **工作区保护**。共享工作树内禁止用 `git reset --hard`、`git clean -fd`、`git restore .`、全局 stash 或批量暂存来处理冲突。禁止自行移动或重建 Git 元数据、删除他人 worktree、强推或重写共享历史。回退只针对本任务已核实的改动。

### 8.3 交接与验收

1. 交接记录包含任务和负责人、基线、提交或补丁、实际变更路径、接口变化、验证命令及结果、未通过或未运行项、遗留风险。取消、超时或中断也要交代已写入内容和资源占用。接手人先核对磁盘状态，再决定是否重试。
2. 集成人依次核对文件归属、接口兼容性及依赖顺序。共享索引由集成人操作。提交前检查 `git diff`、`git diff --cached` 和未跟踪文件，分别执行 `git diff --check` 和 `git diff --cached --check`。暂存区混入他人修改时，在独立工作树整理本任务的提交。
3. 按第 4、6 节在最终组合上复测。跨前后端的 API 变化要覆盖生产入口、`tests/unit/test_frontend_api_contract.py` 及关联前端测试。记录实际验证的版本和结果。验收后若有新改动，重新检查受影响的部分。
