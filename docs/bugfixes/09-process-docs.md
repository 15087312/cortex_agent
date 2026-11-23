# 错误原因与修复记录 · 流程 · 审计方法论 / 文档治理

[← 返回总索引](./README.md) | [English](./09-process-docs.en.md)

> 由 `docs/ERRORS_AND_FIXES.md` 按模块拆分；章节编号沿用原文（§104–§107 为原文重复编号的修订，见总索引）。本文件收录流程/方法论类章节：§15、§38、§116、§125、§130。

---
## 15. 补充历史经验（此前未记录）

### 15.1 限流额度被高频轮询耗尽 → 正常操作 429（后端）

**现象：** 健康检查/桌宠轮询后，用户正常打开页面也报"请求频率超限"，日志刷 `限流触发: 127.0.0.1 (GET /xxx)`。

**根因：** `api/main.py` 限流中间件每 IP 每分钟 100 次，白名单只有 `/stream/pet/move`；`/health`（每秒多次）+ 桌宠轮询（`last-reply`/`state`）把额度耗尽，之后所有请求 429。

**修复：** ① 高频只读轮询端点（`/health`、`/stream/pet/*`、`/stream/status`、`/stream/sessions`、`/config`、`/dashboard`、`/metrics`）加入限流白名单；② 本地回环（127.0.0.1/::1）上限放宽到 1000/分钟，公网仍 100。

**同类排查：** 加新端点时区分"高频轮询（只读状态）"与"业务操作"——前者应进限流白名单/日志忽略名单，否则会互相挤占额度。

### 15.2 macOS 截图 could not create image from display（后端）

**现象：** 终端反复打印 `could not create image from display`（每次截图一次）。

**根因（两层）：**
1. macOS 上 `PIL ImageGrab.grab()` 走 X11，主动打印该错误到 fd（`except` 拦不住）；
2. 回退的 `screencapture` 子进程错误输出未捕获，直接继承到父终端。

**修复：** `utils/screen_capture.py` macOS 跳过 ImageGrab 直接用 `screencapture`，`subprocess.run(..., capture_output=True)` 捕获子进程输出；`_try_screencapture` 用 `try/finally` 删除临时文件（曾泄漏 3.8 万个临时 png）。

**同类排查：** 所有 `subprocess.run` 未捕获 stdout/stderr 的调用——子进程错误会泄漏到父进程终端。

### 15.3 时段判断用字符串比较 → 跨午夜永不触发（后端）

**现象：** 主动搭话 `time_windows` 配 `22:00-02:00`（跨午夜）永不触发。

**根因：** `_check_time_windows` 用 `start <= cur <= end` **字符串比较**——`"23:38" <= "02:00"` 恒 False。

**修复：** 改为分钟数数值比较，`end < start` 视为跨午夜（`cur >= s or cur <= e`）。

**同类排查：** 任何 `"HH:MM"` 时间比较都应转分钟数再比，字符串比较在跨天/整点边界必然出错。

### 15.4 模板误用未定义变量（前端）

**现象：** 打开因果图/编排图报 `Cannot read properties of undefined (reading 'type'/'color')` → ErrorBoundary 显示"页面加载失败"。

**根因：** 模板里 `v-for="node in ..."` 但表达式写 `{{ n.type }}` / `n.color`（变量名笔误 `n` vs `node`）——Vue 编译不报未定义变量，运行时渲染才崩。

**修复：** `n` → `node`（Causal.vue / Graph.vue 共 7 处）。

**同类排查：** 写脚本提取模板根标识符对照 script 定义 + v-for 局部变量，唯一真 bug 模式是"v-for 变量笔误"；`:style`/`:class` 对象键、箭头函数参数、`(v,k)` 第二变量均为误报。

**经验：** Vue 模板未定义变量在构建期不报错、运行期才崩——新增/重构页面后**务必打开每个页面实测**，或跑模板变量静态检查。

---

## 38. bug 文档系统性审计 —— 发现 2 处同类问题并修复

**背景：** 对 §1-37 逐条提取根因模式，在代码中搜索同类问题。

**审计范围与结论（大部分模式已正确处理）：**

| 模式 | 结论 |
|---|---|
| §29 缺 `import sys` | ✅ 无遗漏（全量搜索 `sys.stderr/stdout` 使用处均已 import） |
| §31 `sys.modules` 模块级置 None | ⚠️ **发现 2 处同类** → 修复 |
| §34 硬编码版本断言 | ✅ 均为测试内部假数据，非项目版本断言 |
| §24 线程内事件循环自锁 | ✅ frontend_channel/api_stream 已处理（注释明确避免自锁） |
| §30 后台线程遗留 | ✅ 已全面 weakref 注册表 + conftest 清理 |
| §28 无鉴权 WS | ✅ chat_gateway 显式 `_ws_auth_ok` + 4401 拒绝，test_ws_auth 覆盖 |
| §21 主动搭话绕过开关 | ✅ trigger gate 52 处 enabled/allowed 测试充分 |
| §25 工具调用被套人设 | ✅ model_runner 经 PromptComposer 统一构建；工具型调用用 `_NEUTRAL_SYSTEM_PROMPT` |
| §37 `__del__` 陷阱 | ⚠️ **发现 1 处同类** → 修复 |

**同类 Bug 1（§31 型）：** `test_mcp_screen_diff.py` / `test_mcp_screen_monitor.py` 模块级 `sys.modules["rapidocr_onnxruntime"] = None` 永久污染——conftest 的 `block_real_native_libs` 已全局置 None，此处冗余且保留"模块级污染"反模式。
**修复：** 移除两个文件的模块级置 None，统一由 conftest 管理。验证 93 passed。

**同类 Bug 2（§37 型）：** `causal_graph.CausalGraph.__del__` 直接 `self.close()`，无 `sys.is_finalizing()` 防护、无 try/except——GC/解释器关闭期若 builtins/模块已清理，`__del__` 抛异常可能触发 GC 死循环。
**修复：** 对齐 `event_store.__del__` 防护模式：`is_finalizing()` 提前返回 + try/except 吞异常。验证 171 passed。

**经验：** 把已知 bug 的根因做成"可搜索模式"清单（`sys.modules` 污染 / `__del__` 无防护 / 缺 import / 版本硬编码），每次审计按清单批量 grep，能高效发现同类问题。

---

## 116. 子进程 stderr 管道无人读 → 写满后"存活但无响应"（后端 / 可观测性）

**现象：** `mcp_screen_source` 周期性报 `[check_screen_changes] 无响应 (超时 20s)`，
日志明确写"进程仍存活，暂不重启"，连续多次后兜底强杀。而且为定位此问题加的子进程
耗时埋点日志（`_log_warn`）**一条都看不到**。

**根因：** 两个 source 都用 `subprocess.Popen(..., stderr=subprocess.PIPE)` 启动
screen_diff_server / screen_monitor_server，但**只有 stdout 读取线程，没有任何线程读 stderr**。
子进程 `_log_warn` 持续往 stderr 写；管道缓冲区（macOS 64KB）写满后，子进程阻塞在
`sys.stderr.write()`，无法再处理 MCP 请求 —— 表现为"进程 poll() 仍存活但持续无响应"，
父进程只能干等超时。`lsof` 证实：子进程 fd 2 是 64KB PIPE、后端持有读端却无人 read。

**修复：**
1. 新增 `modules/perception/difference/sources/_stderr_drain.py::StderrDrain` —— 守护线程
   持续 `stderr.readline()` 排空管道，每行按 WARNING 落日志（内容去重 + 5s 限频防刷屏）。
   两个 source 在 `_ensure_process` 启动、`_close_process` 停止（用 `getattr` 兼容 `__new__` 构造的测试桩）。
2. 修正判活策略回归：此前为避免"慢被误杀"把连续无响应阈值提到 4 次 × 20s = 64~80s 才重启，
   恢复过慢。既然 stderr 排空已消除"管道写满假死"，改回连续 2 次无响应即重启，
   `poll()` 存活状态仅写入日志作诊断，不再延迟重启。

**验证：** `tests/unit/test_stderr_drain.py`（排空读数 + 日志可见 + 去重）；
source 相关 187 例全过；回退修复后 stderr 会再次写满并复现无响应。

**教训：** ① 凡 `stderr=PIPE` / `stdout=PIPE` 启动的子进程，必须配套排空线程，否则
"管道写满 → 子进程阻塞"是定时炸弹（高日志量下尤为致命）；② 加埋点日志后若完全看不到，
优先怀疑日志通道本身（管道没人读 / 级别不对），而不是埋点没触发；③ "进程存活"与
"进程健康"是两回事，poll() 不能替代真实健康探测，但也不能因怕误杀把恢复拖到分钟级 ——
排空根因 + 短阈值重启才是正解。

---

## 125. `cortex --qt` 启动速度优化：并行启动前端 + OCR 后台化（1.22s vs ~9s）

**背景：** 用户要求优化 `cortex --qt` 从命令到前端页面打开的耗时，先测量再优化。

**测量（新增 `utils/startup_timer.py` 阶段埋点）：**
- 后端 lifespan（独立测试端口）：基础初始化 0.87s + 模型/感知 2.75s + MCP 屏幕源 0.08s = 3.69s；`/health` 实际就绪 ~6.97s。
- OCR 子进程（cv2 + RapidOCR）单独测：约 1.96s（有缓存）。
- Qt import（PyQt6 + WebEngine）：约 0.37s。
- **优化前 `cortex --qt`**：`cortex/main.py` 阻塞等 `/health`（≤120s，本机约 7s）+ 固定 `sleep(1)` + Qt spawn ≈ **9 秒**。

**根因：** ① 外层 120s health 门闩——Qt 页面其实不需要后端完全就绪（Chat 页无 health 守卫，依赖页自带 2s×60s 轮询，`frontend/main.py` 自己有 `_ensure_backend`+`bind_backend`）；② `screen_monitor_source.start()` 同步 `_ensure_process()`（内部 `_read_response(timeout=180)`）阻塞 lifespan；③ 固定 sleep(1)/sleep(1.5)。

**优化：**
1. **--qt 快速路径**：`cortex/main.py` 抽 `_launch_qt()`，--qt 模式启动后端后**不等 /health**，直接并行拉起代理+Qt，由前端既有兜底机制等后端；非 --qt（TUI/--no-tui）保持原 health 等待。
2. **固定等待改轮询**：`_wait_port(8765, timeout=5)` 替代 `sleep(1)`，端口就绪即返回。
3. **OCR 后台化**：`screen_monitor_source.start()` 不再同步 `_ensure_process()`，改由 `_run_loop` 首次懒建立进程（与 mcp_screen_source 一致）——lifespan 的"MCP 屏幕源"阶段从阻塞 ~2s 降到 0.08s。

**实测结果：** `cortex --qt` 从命令到 Qt 窗口 spawn **1.22 秒**（提速约 7 倍）；后端在窗口打开后并行初始化，不再挡窗口。

**验证：** 223 相关用例通过；新旧两条路径（--qt 并行 / 非 --qt 等 health）均保留。

**埋点留用：** `utils/startup_timer.py` 的 mark/report 保留在 cortex CLI、backend lifespan、Qt 进程三处，启动时会打印阶段耗时表到 stderr，便于后续回归测量。

---

## 130. 委托链路"没反应"的制作经验与修复经验（方法论沉淀）

> 配套 §128（根因与修复）。本节把这次调查 + 修复过程里**可复用的方法论**单独沉淀，
> 供同类"异步/多会话/事件驱动"系统开发时参考。分「修复经验」（怎么定位）和
> 「制作经验」（怎么设计实现）两部分。

### 一、修复经验（怎么把这个问题查出来）

**1. 复现优先于猜测——用"真实链路"而非测试替身。**
这个问题在单测全绿的情况下长期存在。真正定位靠的是**用 SSE 真发一个委托请求**，
再对着全链路日志逐帧看。教训：涉及事件驱动/并发/时序的 bug，mock 掉的 MessageBus
和假 runner 永远测不出来，必须真跑一条端到端链路，看"每一环实际发生了什么"。

**2. 时间线对齐 + 成功/失败案例对比，是异步 bug 的显微镜。**
本次决定性证据来自把失败案例（总指挥委托后空转）与一个历史上成功的案例（主管委托）
按时间戳并排：
- 成功：`[思考结果回传]` → `[委托响应处理] 本地记录已更新: ... → completed` → 父级重启新一轮
- 失败：`[思考结果回传]` →（缺上述日志）→ 父级再无日志 → 300s 超时

"成功案例有的日志、失败案例没有"直接把故障点锁定在"子结果回传 → 父级接收"之间。
教训：排查异步链路，先找一条能跑通的历史日志做基线，再 diff 失败案例的事件序列。

**3. 用"日志有/无"定位静默失败，而不是只看"日志报了什么错"。**
最诡异的 bug 往往不报错——`_process_delegation_response` 的 delegation_id 失配后
**直接 return，一行日志都没有**。修复第一件事就是补 `logger.warning`，让静默失败可见。
教训：**"本该出现的日志没出现"本身就是最强证据**；排查时先列出"正常流程应该打印哪些日志"，
再看实际缺了哪一条，比满屏 ERROR 更有指向性。

**4. 怀疑"状态被谁消费/覆盖"——破坏性消费是多实例的隐形杀手。**
根因是 `bus.receive()` 破坏性弹队列，而 3 个同名 runner 实例订阅同一键，旧实例构建
prompt 时把本会话结果"偷走"。教训：看到"消息明明发了却没人收到"，要问三个问题：
① 队列键是否唯一（跨会话/跨实例会不会撞）？② 消费是不是破坏性的（pop）？
③ 有没有多个消费者抢同一个键？

**5. 版本对比法：问"为什么老版本能跑通"。**
用户提示"去看 0.1.0 为什么能跑通"极有价值。对比发现派发/等待逻辑几乎逐字相同，
差异在于老版本的**容错兜底更全**（超时会写 result_summary、编排器无条件采纳）。
教训：回归类问题的根因常不在"新增了什么"，而在"重构时悄悄删掉了什么容错"。
git tag + `git show <tag>:<file>` 对比是最快的历史考古工具。

**6. 区分"表象"和"根因"，不要停在第一个解释。**
第一层解释是"模型调工具后不总结"（表象），再挖是"前端断开跳过 LLM"（中间层），
最终根因是"消息总线按裸 model_id 路由跨会话串台"（底层）。教训：一个 bug 常有 3–4 层因果，
修到"能解释现象"还不够，要追到"改了它这一现象彻底消失"的那一层。

### 二、制作经验（怎么设计实现）

**1. 路由键必须带隔离维度，且不能用相似前缀的截断。**
给消息总线加 session 隔离时，最初用 `session_id[:8]`——但 `deltest_1795...` 这类
相似前缀截出来全是 `deltest_`，仍会碰撞。**必须用完整 session_id** 作隔离键。
教训：任何"取前缀/截断做 key"的设计都要问：不同实体的截断会不会撞？命名有没有共同前缀？

**2. 收发两端必须成对改造，逐个 send 点排查。**
地址改造涉及 subscribe/unsubscribe/receive 三处接收 + 所有回传 send 点。漏掉任何一个
（用户插话 `api_stream`、接力流水线 `workflow_orchestration`、超时/失败通知）都会形成
新的"发到裸名、隔离后收不到"的断点。教训：改路由协议时用 `grep "recipient="` 全仓扫一遍，
按"接收端"和"发送端"两列清点，逐项对齐，别只改抛异常的那一条。

**3. 后台任务不应以前端连接状态为执行门槛。**
旧逻辑在前端断开时直接跳过 LLM 生成，导致委托汇总轮被吞。教训：长耗时后台任务的结果
应照常生成、回传、落库；前端只是"展示层"，断线重连后按 seq 回放即可恢复视图。
把"前端是否连着"混进"后端是否干活"的判断，是耦合设计。

**4. 异步链路每一层都要有"最坏情况兜底输出"。**
0.1.0 有 result_summary 超时兜底，重构时丢了，结果一卡就是永久空转。本次在 workflow
超时/异常路径补回 `record_control_decision`，并给编排器加 120s 宽限期。教训：
异步/分布式链路的默认假设应是"下游可能永远不回"——每层都要有超时后的确定输出，
宁可返回"超时/部分结果"，也不要什么都不返回让上层无限等。

**5. 静默失败要配"兜底匹配 + 显式告警"，而不是直接丢弃。**
delegation_id 失配时：唯一 pending 就兜底匹配它并 WARN，多候选则不猜、丢弃并告警。
教训：容错要"有限度地智能"——能无歧义恢复就恢复，不能就显式失败，但**无论哪种都要留痕**。

**6. 改测试替身时用 `getattr` 兜底，别让构造方式绑死实现。**
runner 有 `__init__` 正常构造和测试 `__new__` 构造两种，新加的 `_bus_addr` 属性在后者里
不存在。用 `_get_bus_addr()` 方法 `getattr` 兜底即时计算，两种构造都能工作。教训：
新增实例属性时，如果测试可能绕过 `__init__`，读取处用 `getattr(..., default)` 防御。

### 三、验证闭环

方法论是否有效，靠真实数据说话：修复前同样请求空转 300s+ 只出兜底文案；修复后重启后端真发委托，
**24 秒完成完整闭环**（expert 回传 → pending 标记 completed → 父级唤醒重启思考 → 汇总
`assistant_message` → `done`）。628 个相关用例通过。
**"改完必须真跑一条端到端链路"**是这次最重要的收尾纪律——单测全绿曾让这个 bug 藏了很久。

## 133. 按失败经验的两轮审计与假绿测试治理

> 本节由原 §133 与 §134 合并（题材相同），全部案例与真实验证数据保留。

**背景：** §131 修完后，用那几类失败模式（全局单值覆盖、注册/发射断链、无超时等待 +
全局挂起、响应不校验归属、共享单例缺会话 key、静默丢弃）对全仓和测试用例做第二轮扫描。
结果又发现 4 个真实代码问题和一批"假绿"测试。

**代码问题（均已修）：**

1. **会话接管的反向清理**：`ConnectionManager.connect()` 显式支持"新连接顶掉旧连接"，
   但旧连接退出时 `disconnect(session_id)` 无条件删当前登记的连接，并触发
   `_cleanup_session_on_disconnect()` 拒绝新会话的审批/提问、清空卡片。修复：
   `disconnect(session_id, websocket)` 只在 `current is websocket` 时删除；只有"当前出口真的
   断了且无其它出口（WS 或 SSE）"才清理。
2. **模式切换审批漏网**：`_handle_mode_change_request` 同样用 `_pending_reviews` + `Suspension`，
   却还是 `timeout=None`。修复：共享 `ToolSecurityGate.REVIEW_TIMEOUT`（=120s），超时自动拒绝。
3. **提问用户无兜底**：`_wait_for_user_response` 默认不限时，卡片登记/推送静默失败且连接仍在时
   Future 永久 pending + 挂起引用计数不归零。修复：新增可配置上限
   `CORTEX_USER_INTERACTION_TIMEOUT`（默认 1800s，0/负数=不限时），超时返回 `{"timeout": True}`。
4. **AI 自限范围跨会话 fail-open**：`_AI_NARROWED[model_id]` 模型级单值镜像被同 model_id 的
   并行会话互相覆盖，任一会话 clear 还会弹掉别人的自限 → 执行门控失效。修复：改为会话级 key，
   `check_execution_permission` 接收并传递 `session_id`，彻底删除模型级镜像写入。
   复核时又发现自限 key 和 `model_runner_manager_{session[:8]}` 通道名用了截断，违反本节
   §130 制作经验 1（"相似前缀截断仍会碰撞"），已一并改为**完整 session_id**并补同前缀会话用例；
   编排器 `orchestrator_{session[:12]}` 是历史兼容约束、收发两端一致，保留并在 addressing 注明。

**测试问题（均已修）：** 7 处 api_stream 用例的 monkeypatch 仍打在
`tool_security_gate.set_security_event_callback`，而生产已改走 `infra.security_gate` 门面 →
mock 打空、测试空转；`test_suspension.py` 没有任何真正验证引用计数的用例（回滚成布尔位仍绿），
另有 2 个用例残留挂起态；`test_ws_flow_interactive_response` 只放一个 manager，抓不住"遍历全部
manager"的跨会话作答漏洞；`_DeniedGate.resolve_review` 缺少 `session_id` 参数会在 fail-closed
路径抛 `TypeError`，却被 MagicMock 测试掩盖。已逐项修正并补双会话接管、模式审批超时、
自限隔离等回归用例。

**验证：** 后端相关 866 用例通过，前端 680 用例通过。按 §130「改完必须真跑一条端到端链路」的
纪律，重启后端后又真跑了两项：双会话并行 WS（A/B 各收到自己的提问、无串台、均作答闭环 → PASS），
真实前端 + 真实后端 + 真实模型的浏览器可视化（提问框渲染 325x73、选项可点、无 JS 错误 → PASS）。

**教训：** ① "会话接管/多通道并存"是隐藏的归属边界——任何按 session_id 的清理都要先校验
**具体出口实例**并确认没有其它出口；② 同构 bug 修一处不算完，凡复用同一套 pending/Future/
Suspension 的入口（工具审批、模式审批、提问用户）都要逐个核对超时兜底；③ fail-closed 替身的
签名必须跟生产调用点一致，否则错误被 `except` 吞掉后"看起来没事"；④ 门面重构后要回头扫测试
的 monkeypatch 目标——打空的 mock 比没有测试更危险；⑤ 测试要问"把修复回滚，它会失败吗"，
只断言 `assert_called_once` 或把结论层整个 mock 掉的用例不算覆盖。

### 133.2 全量审核：把"假绿测试"换成真链路，并用变异推理验收

> 以下案例原为 §133，正文完整保留。

**背景：** 旧 `docs/MOCK_AUDIT.md` 曾断言"7412 处 mock 全部保留、未发现需删除"，
但随后实际发现 7 处 monkeypatch 目标打空、多个只断言调用次数的用例。本轮按
`docs/plan/full-audit-2026-11-23.md` 的严格标准重扫全仓测试与生产代码。

**判定标准（取代旧报告）：** ① mock 掉结论层（事件是否真送达、Future 是否真 resolve、
卡片是否真登记、状态是否真变化）→ 必须替换；② monkeypatch 目标与生产实际取值路径
不一致 → 打空，必须修；③ 只断言 `assert_called_once` → 假绿，必须补状态断言；
④ **黄金问题：把修复回滚，这条测试会不会失败？不会 → 继续加强。**

**典型假绿与修法：**
- `test_spatial.py` 在测试内自定义 `_run_push()` 重造推送逻辑，删掉生产实现仍绿 →
  抽生产入口 `_push_mental_activity`，测试调用真实入口 + 真实 `push_content`，只替换落库/传输。
- 委托测试用假 bus 只断言 `send.called` → 真 `ModelMessageBus` + 同前缀两会话，断言 recipient
  与队列隔离，能抓住 `session_id[:8]` 截断串台。
- WS 审批/提问测试只断言 `resolve_review` / `resolve_user_response` 被调用 →
  真 `ToolSecurityGate` / 真 `ModelRunner` Future + 真 `pending_requests`，断言 Future 兑现、
  卡片清空、B 会话同名 request_id 不受影响。
- 审批超时用例 patch `asyncio.wait_for` 抛异常 → 缩 `REVIEW_TIMEOUT=0.05` 让真超时触发。
- 前端 11 处直接调 `w.vm._onXxx()` 绕过 `wsClient.on` 注册 → 改走 `wsClient._emit`，
  删掉注册行会让测试变红。
- 前端 `done` 跨会话用例断言的 `processing` 在事件前就已为 false → 暴露 `isProcessingSession(sid)`
  只读查询，断言具体会话的处理态。

**死代码/规范：** 删无效表达式、不可达 except、零引用 ProcessPanel 组件/spec/i18n、ChatMessage
死 CSS；修门面 setter 失效（`set_security_port` 被 capability 盖过）、截断回退键、
编排器通道与审批超时的常量漂移；关键静默失败（事件注册、卡片登记、落库、权限回退）改 warning。

**验证：** 后端 911 用例、前端 675 vitest + 4 Playwright 通过；重启后端真跑双会话 WS
与真实浏览器可视化，均 PASS。

**教训：** ① 测试替身的目标必须与实际生产路径一字不差，门面重构后要回头全量 grep 测试
monkeypatch；② "调用次数"不是结论，结论是状态/Future/事件/落库的变化；③ 测试里出现与生产
同名的局部实现（如 `_run_push`）就是空测试信号；④ 变异推理要成为合并前固定动作；
⑤ 删死代码时同步删它的 spec/i18n，否则"测试还在保护一个不存在的组件"。
