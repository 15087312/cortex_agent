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

**2026-11-30 补充：** 后端 lifespan 的“模型/感知初始化”阶段一度回到 13s。逐段对照日志发现，
11s 卡在 `HotkeyVoiceDetector._check_availability()`：它为了判断依赖是否安装，直接
`import whisper`，连带导入 torch。依赖探测改为 `importlib.util.find_spec`（只查安装、
不执行 import；`sys.modules` 中显式置 `None` 仍视为缺失），真正录音/转写时再按需导入。
实测该阶段 13.04s → 1.21s，`/health` 就绪 13s → 6.37s。教训：启动路径上的
“可用性检查”不能用真实 import，尤其是 whisper/torch/pyaudio 这类重依赖。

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

**背景：** 早期审计报告曾断言"7412 处 mock 全部保留、未发现需删除"（该历史报告与
过程清单已删除，结论并入本章），但随后实际发现 7 处 monkeypatch 目标打空、多个只断言
调用次数的用例。本轮按下列严格标准重扫全仓测试与生产代码。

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

---

## 142. 全项目死代码审计：AST 扫描 + 逐函数正反论证 + 分批执行（流程/方法论）

**背景：** 一次全仓审计需要回答"哪些函数/常量/import 是死代码、该删还是该接线"。
单纯 AST 零引用扫描会产生大量假阳性（FastAPI 中间件、Textual `on_*`/`BINDINGS`、
Pydantic validator、SQLAlchemy `listens_for`、`HTMLParser` 回调、同文件内调用），
而"测试仍在引用"的 API 又可能是有意兼容面 —— 直接按扫描结果删会误伤。

**做法（可复用）：**

1. **扫描**：AST 收集函数定义 + `Name`/`Attribute` 加载 + 字符串字面量（覆盖
   `getattr`/工具名/配置字符串）+ 装饰器名，分别统计生产引用与测试引用。
   初筛 311 个候选（扫描脚本与原始清单为过程产物，已删除，方法保留如上）。
2. **过滤框架钩子**：按命名/装饰器识别并按注册点或实例化点确认 CONNECTED，
   约 70 个零引用候选属假阳性。扫描脚本本身曾误把嵌套 `infra/tool_manager/tools`
   当顶层 `tools` 排除，修正后重跑 —— **扫描器的排除规则必须按相对路径判断**。
3. **逐函数正反论证**：对每个候选写"正方（保留/接线证据）/反方（删除证据）/
   建议（KEEP/WIRE/DELETE/CONFIRM）"，每条带 `文件:行号`（逐函数清单为过程产物，已删除）。
4. **分批执行**：先登记 CONFIRM（pending.md §136–§141），再 WIRE（7 项），
   再 DELETE 三批（A=常量/import、B=被取代的 helper、C=零调用定义，共 39 项）。
   每批独立跑测试、可回滚。
5. **结论层验证**：WIRE 项补真链路测试（如因果指标与真实表计数一致、MCP 优雅关闭
   日志顺序、分叉真复制消息）；禁止只断言 mock 被调用。

**验证：** 相关单测 376 / 1529 / 50 / 387 / 258 / 1344 项通过；TUI（真 Textual）5 项、
logiclink 156 项通过；真 HTTP 验证因果节点详情 `linked_events` 31 个节点命中、
MCP 关闭链顺序正确；`py_compile` 全通过。

**教训：**
① AST 零引用 ≠ 死代码，框架命名约定与同文件调用是最大假阳性源，必须人工复核；
② WIRE 往往牵出口径差异（缓存 key 需含新参数、`invalidate_cache` 要按前缀失效、
日志级别从 debug 升 warning），不检查这些会引入新 bug；
③ 删实现必须同步删保护它的测试与文档引用（§133 ⑤），否则测试保护不存在的组件；
④ 公共 API/设计取舍先登记 `pending.md` 再动，不按"看起来没用"直接删；
⑤ 大批量删除后要重跑以前的全量基线（P7 的 911+675+4E2E）才闭环。

---

## 143. 如何检测「静默 except」与「永远为 True」的代码（方法论）

**背景：** 两轮审计反复踩到同一类问题：异常被 `except` 吞掉后"看起来没事"，以及函数返回值/命名
承诺了它做不到的保证（典型：`send_json_from_thread` 在事件循环线程 `create_task` 后无条件
`return True`，调用方把它当"已送达"）。本条沉淀可复用的检测手法与落地案例。

### 一、检测空 except / 静默失败

1. **AST 扫描分类**：遍历所有 `ExceptHandler`，按 body 内容分类——
   有 `warning/error/raise`/错误结构返回 = 合格；只有 `debug/info`、`pass`、`continue/return`、
   无日志 = 静默候选。全仓曾扫出 1805 个 except、1403 个 catch-all、其中 964 处无 error 级上报。
2. **按路径定性，不机械升级**：只有落在**状态变更 / 落库 / 事件投递 / 注册 / 异步任务**
   路径上的静默才算失败。判断标准是"结果对调用方可观测吗"——返回值、状态、错误结构任一可见即可。
   纯 pathology 的兜底（如解析可选配置失败用默认）不强制改。
3. **重点抓这几种高危形态**：
   - `except BaseException`：会连 `CancelledError`/`SystemExit` 一起吞（api_stream.py:204-208）；
   - 吞异常 + `return True`/`return 成功`（fire-and-forget 分支）；
   - `except` 里清理资源却**没有身份校验**，可能删掉后来者（连接接管场景）；
   - 异常吞掉后**整块清理代码从未执行**——`api_stream.close_session` / `chat_gateway.close_session`
     曾 import 不存在的模块，异常被 debug 吞掉，所有会话缓存从未清理（本会话已修）。
4. **反向验证**：看生产日志里"本该出现的告警没出现"，或用测试强制注入异常，
   断言调用方拿到的是错误/失败，而不是 `True`（`test_api_stream_ext3.py:104-116` 反而把
   "True + 连接保留"写成了期望——这就是契约被测试固化，改之前必须先识别）。
5. **审计工具本身也会漏**：首轮清单列出 964 处，但没登记
   `api_stream.py:204-208` 与 `:184-189`——说明"扫描 → 复核"闭环必须有人交叉检查，
   不能信单份扫描清单。

### 二、检测「永远为 True」/ 语义撒谎的代码

1. **追踪返回值的消费者**：全仓 grep 函数名，逐个看调用方是否 `if` 分支、赋值、或直接忽略。
   本次 `send_json_from_thread` 有 12 个调用点，**11 个忽略返回值**，唯一检查的那个
   （`frontend_channel.py:124`）决定了要不要跑 LLM——风险就集中在这一个点上，不必盲改全部。
2. **对比"承诺"与"保证"**：把函数命名、docstring、实际返回语义三列并排。
   `send_*` + "返回 True 表示发送成功" + 实际上 `create_task` 后无条件 True = 语义撒谎。
3. **双分支函数必须分别验证**：跨线程函数常有"调用方在事件循环线程"和"不在"两条路径，
   返回值含义可能不同。本次就是：循环线程 = 已调度，其它线程 = 发送尝试结果。
4. **警惕 presence 冒充 delivery**：`has_stream()` / `active_connections` 存在性检查、
   `put_nowait` 入队成功，都不等于帧到达客户端。命名成 `has_*` 的只能答"有没有"，
   不能拿来当"成功了吗"。
5. **看测试是否固化了错误契约**：`assert ok is True` 出现在发送抛 `CancelledError` 的用例里
   （`test_api_stream_ext3.py:113-116`），说明团队已经默许"True = 已调度"——
   这正是需要登记为设计项、由人拍板的信号，而不是悄悄改掉。
6. **查外部契约漂移**：文档/技能文档里的实现拷贝和诊断语句往往停在旧版本
   （`.qwen/skills/proactive-module-outreach/SKILL.md:286-306/:364` 曾写着"True = 有活跃 WebSocket"），
   改语义时必须同步，否则下一个 Agent 会按旧契约调用。

### 三、通用流程（与 §142 一致）

1. AST 扫描产生候选（空 except、零引用函数、无条件 return）；
2. 多组并行 explorer 按维度读源码，verifier 独立审计（本次 verifier 纠正了"3 个消费者都跳过 LLM"的错误说法）；
3. 每个结论给出 `文件:行号` + 真跑过的命令/测试；
4. 设计选择按 §3 纪律先登记 pending，不擅自改语义；
5. 结论层验证：测试要问"把修复回滚，它会失败吗"；改完必须真跑一条端到端链路。

**教训一句话：** 静默 except 和永远为 True 都不是"代码风格问题"，而是**调用方拿不到真实结果**；
检测的核心动作是"追消费者 + 比承诺与保证"，修复的核心动作是"让命名、返回值、日志、文档说同一句话"。

### 四、2026-11-23/24 落地结果（过程清单已删，只留结论）

1. **假绿测试换成真链路**：结论层替身改为真 `ModelMessageBus`、`PerceptionEventBus`、
   `ConnectionManager`+SSE 队列、SQLite tmp_path、真 `Future`、真 `ToolRegistry`；
   monkeypatch 必须打在生产真实取值路径（`get_embedding_engine` 而非 `EmbeddingEngine.get_instance`）。
   替身签名必须与生产调用点一致——FakeBlackboard/FakeTurnContext 缺构造参数曾被"非致命"分支吞掉，
   造成 29 个既有失败；假 bus 的 `receive()` 返回单条而非列表，掩盖了生产把列表当单条读的 bug。
2. **假 bus 掩盖的 3 个生产真 bug**：`get_message_bus` 条件导入却在无条件路径使用；
   `receive()` 列表被当单条读导致完成信号丢失；`unsubscribe` 用 `is` 比较 bound method 导致订阅退不掉。
3. **静默异常**：AST 扫描 1805 个 except / 1403 个 catch-all / 964 处无 error 上报，逐条复核后
   高危项全部修复：安全路径 fail-closed（WS 鉴权、SSRF 两处）、FAISS 读取失败不再误删索引、
   审批/提问 Future 清理与事件投递失败至少 warning、写接口失败返回 `data.persisted=false`、
   安全扫描漏读文件返回 `skipped`。复扫降至 754，剩余均为有可观测信号/纯清理/有替代降级。
4. **验收**：每批修复后跑相关用例，最终全量 **7947 passed / 0 failed**（733 external/slow/leak 默认不选）。
   改 fail-closed 与返回结构时必须同步更新固化旧契约的测试；DB 迁移告警要区分"表不存在/列已存在"良性分支，避免告警噪音。

## 144. 删除物的功能性复核：只问"有没有丢独有功能"（2026-11-24）

> 背景：§136–§139 关闭后，对本次及前几批删除物做一次纯功能设计视角的复核。
> 口径：只看功能是否被现有链路覆盖，不看成本、不静态排除仓库外消费者。证据来自 `git show HEAD:` 与当前代码逐项对照。

**结论先行：所有删除项均无需加回。** 唯一真实的信息缺口是 screen.diff 自动告警，但功能设计上也不建议恢复（理由见下）。

### 一、§136 五个公共 API：全部被现有链路覆盖

| 已删 API | 旧行为（HEAD） | 当前替代 | 判定 |
|---|---|---|---|
| `Settings.set_persona` | `_modify_personas_yaml` 内 strip 后写/删 `personas[role]` | `set_persona_and_override`（`config/settings.py:517-538`），`system_override=None` 时人设分支与旧实现逐字相同；调用方 `api/main.py:1443`、`model_runner.py:2415` | 完全覆盖 |
| `Settings.set_system_override` | 同上，写 `system_overrides[role]` | 同一原子方法（`:527-533`）；仅调用形状变化：只改覆盖时需回传原人设，否则会清空 | 完全覆盖 |
| `Settings.get_persona_preset` | 按 id 返回单个预设字典 | `get_persona_presets`（`:726-733`）列表已含全部字段；`apply_persona_preset`（`:763`）内部仍按 id 查找 | 完全覆盖 |
| `ProviderRegistry.resolve_spec` | 一行转调 `get_spec` | `get_spec` 被 `config/providers/registry.py:70,89` 直接调用，选择链 `:100` 不变 | 完全覆盖（原本零调用） |
| `ToolRegistry.unregister_by_plugin` | 按 `plugin_name` 盲删工具，不恢复被遮蔽实现 | 真实卸载链：`Ctx.provide_tool`（`plugin_api.py:209-226`）→ `provide()` 的 `undo`（`tool_registry.py:419-491`，身份守卫 `if _tools[name] is not info: return`）→ `Ctx.aclose` LIFO（`plugin_api.py:167-199`）→ `unmount`（`:304`）→ `Mount.undo`（`plugin_authoring.py:101-108`）→ `drop`（`:378-385`）；三个入口 `plugin_authoring_api.py:122`、`plugin_authoring_tools.py:158,220` 全部经过 `drop` | 完全覆盖且更安全：盲删会错误恢复/不恢复遮蔽实现；旧 API 从未接进卸载链 |

### 二、§137 两模块与前批死代码：无独有功能丢失

- `context_budget.py`（每轮 8K 子预算分配）→ 现为 128K/1M 窗口 + `dialog_memory.budget_trim`（`modules/thinking/context/dialog_memory.py:191-270`）+ `ContextController.count_tokens`（`controller.py:81-126`）+ 工具 core/非核心分层（`tool_registry.py:672-718`）；
- `tool_discovery.py`（关键词/标签相关性打分）→ 现为 `tools_search`（`infra/tool_manager/tools/tools_search.py:13-71`）+ `query_tool_details`（`model_runner.py:3739-3772`）+ `narrow_my_tools`（`:2679-2717`）+ `mcp_discover`；相关性排序这一项原本就没有出口；
- `ChangeEvent.to_prompt` 与 `_format_description` **内容并不等价**（旧：`📄 Created: readme.md`；新：`文件新建: …`），但 `git grep HEAD` 显示旧方法只有测试调用、生产零调用，因此格式化差异不构成功能回归；其余 DELETE 批次均为零调用或未用 import/常量。

### 三、唯一真实缺口：screen.diff 自动告警（判定：不加回）

- 删除前：`integration.py:HEAD:47` 订阅 `SCREEN_DIFF`，`HEAD:78-84` 注入"屏幕中等变化 (35% 面积)"，`pool.py:HEAD:85-89` 输出 `【屏幕变化】`（intensity ≥ 0.3）；
- 删除后：`integration.py:54-61` 显式排除 `SCREEN_DIFF`，`pool.py:79-81` 丢弃含 `screen.diff` 的事件，没有别的 AI 可见来源提供"变化比例"信号；
- 现存替代：`SCREEN_WINDOW`（窗口切换）仍订阅并注入，`file.change` → `【文件变化】`（`file_source.py:99-117`、`pool.py:106-107`）已接入，`understand_screen` 可按需取当前屏幕；`check_screen_changes` 虽在 `screen_diff_server.py:218-225` 定义，但未由 `MCP_SERVERS` 自动暴露给模型；
- **判定**：不加回。"屏幕变化 X%"是低信息量告警——只说画面动了、不说动了什么；最可执行的"窗口切换"信号仍在，文件内容变化已补齐，具体画面可按需取。另有一个既有 bug 会让它即使恢复也无效：OCR 事件用 `new_texts/removed_texts`（`ocr_detector.py:173-182`），接入层读 `new_lines/top_elements`（`integration.py:101-110`），键不匹配导致描述为空——应单独修，不该靠恢复 screen.diff 绕过。
- `[UNVERIFIED]` 部署自定义 `MCP_SERVERS` 可能额外暴露 screen_diff 工具。

### 四、复核方法

`git show HEAD:<file>` 恢复删除前实现 → 在当前树定位替代路径 → 对每个替代路径确认"真有生产调用方且语义等价" → 唯一语义不等价的 `to_prompt` 用零生产调用排除 → 行为型变更（screen.diff）单独列出并给出保留/恢复判断。关键案例：插件卸载必须走 undo 链而非批量删；70/20/10 配比曾因阈值吞掉 10% 档（§139 已修）；OCR 键不匹配是独立缺陷。

---

## 145. 上下文容量功能：mock 全绿 → 真机翻车，真实 E2E 与反假绿验收经验（流程/方法论）

> 背景：为 agent 模式新增「上下文容量检查 + 下一轮上下文预览」（见 `modules/thinking/context/preview.py`）。
> 单测（前端 687 + 后端相关 631）与 `vite build` 全绿，但这些用例几乎全是 mock / jsdom / monkeypatch。
> 按用户要求补了真实浏览器 + 真后端 + 真库 + 真模型调用后，立刻暴露 3 个 mock 测不到的生产问题。
> 本节只记方法论；代码修复落在 `projections.py` / `api_stream.py` / `Chat.vue` / `model_runner.py`。

### 一、真机抓到的问题（mock 全绿时不可见）

| 现象 | 真机证据 | 根因 | 修复 |
|------|----------|------|------|
| 容量条空闲时永远 0% | 真库活跃会话 `session_projections.contextPressure.tokens` 全为 0 | 回合末 runner 已销毁，`build_runners()` 读到 0 并覆盖投影——把「读不到」当成「占用清零」 | `emit_runner_state()` 优先用本轮心跳记录的非零 token，其次沿用上一帧 |
| WS 抖动后容量条再也不更新 | 真机 WS 帧日志：回合末投影帧丢失，前端只收到部分 `workflow` 投影 | 投影只经 WS 推送，没有补读通道 | `Chat.vue` 的 `_onDone` 增加 REST 重读投影兜底 |
| 占用被严重低估 | 1M 窗口下容量条只显示 1%，而真实请求体已达 78KB | `_maybe_summarize_context` 每条只取前 500 字符估算；`_generate_with_tools` 只统计 system+user+工具，漏掉结构化历史与摘要 | 两处都改为完整内容统计 |

### 二、mock 测试的三个盲区（与 §110 / §115 / §133 同源）

1. **替身替到结论层**：`routeFetch` 直接喂 `previewData`，接口真值与 DB 真值都不参与，组件永远看到「理想响应」。
2. **只断言存在、不断言值**：`expect(panel).toBeVisible()` / `toHaveCount` 只能证明渲染了，不能证明内容正确。
3. **断言早于效果**：WS 帧到达前容量条是 0%，chip 一出现就断言数字 → 真机里要么误绿、要么误红。
   **反面教材**：本次一度写了 `assert data["histodem"] if False else True` 占位断言——正是要防的「永远为 true」。

### 三、防假绿的验收四件套

1. **真环境**：真后端 `:8080` + 真 SQLite `data/memory.db` + 真 Vite/Chromium + 真模型调用（OpenRouter/deepseek-flash），不用替身。
2. **真值交叉校验**：断言直接读 DB（临时库用真仓储写入）；预览的历史条数必须等于 DB 真实对话行数，展开消息**逐字比对**原文——不是 `exists()`。
3. **反向验证**：往真库再写一条消息 → 预览 `history_total` 从 2 变 3、token 增加，证明接口读的是真数据而非写死常量。
4. **等效果而非等标志**：`expect.poll()` 轮询容量百分比 > 0、历史条数 ≥ 2；保留真机截图作视觉证据（`frontend/e2e-real/*.png`）。

### 四、落地产物与验收

- `frontend/e2e-real/context-preview.spec.js` + `playwright.real.config.js` + `README.md`：2 条真机用例（已有会话逐字比对 / 真发一轮后快照生效）。
- `tests/integration/test_context_preview_real.py`：零 mock 真 SQLite 集成测试（含反向验证与容量不归零）。
- 结果：真机 2/2；前端单测 687；后端相关 631；`vite build` 通过。

### 五、教训

- 单测全绿只说明「按 mock 的假设运行正确」，不说明「接上真实系统后正确」。跨层字段/容量/token 这类**由真实世界产生数值**的功能，必须有一条真链路用例。
- 写测试时先问：**「如果后端把字段写错或写成 0，这条用例会失败吗？」** 不会失败的就是假绿。
- 截图不是装饰：真机截图能直接看到 15/15 条、8,855 tokens、1% 容量这些数值，是「效果如何」的证据；一个 `success: true` 没有信息量。

---

## 146. 清理"活着的死代码"：单份 L3 + 删除演示节点，及三层循环设计复盘（流程/方法论）

> 承接 §145。§145 解决了"怎么发现假绿"，本节解决"发现了之后怎么安全地删"，并沉淀对
> `continuous_think` 价值、等待超时、子 agent 派送的调研结论。

### 一、本次删除范围与安全性论证

| 删除对象 | 证据 | 处理 |
|---|---|---|
| `workflow_streaming.py` 的 `ContextPrepNode` / `StreamingModelNode` / `StreamingToolNode` | 生产零引用；只有 `scripts/verify_workflow_live.py` 与 `tests/unit/test_workflow_streaming.py` 使用，且都是 `asyncio.sleep(0.01)` + 假数据的演示实现 | 删类；脚本删掉对应演示段并重编号；测试改用文件内本地桩节点（引擎能力覆盖不变） |
| `model_runner.py::_generate_with_tools` 内联 `for turn`（266 行） | 与 `ReActSubflow` 语义重复；两套 L3 并存已导致 `narrow_my_tools/reset_my_tools` 分类漂移（见前次评估） | 删内联循环，`_generate_with_tools` 唯一出口为 `ReActSubflow`；`THINKING_ENGINE_MODE` 降级为兼容开关（注释已标明），后续可彻底移除 |

**验证**：`tests/unit` 中 335 条相关用例 + 全量 5085 条通过；唯一失败
`test_kokoro_stable_defaults` 是环境缺 `soundfile`（与本次改动无关，保持原样记录）。
重启后端后真机 E2E 才暴露一个回归：`contextPressure.tokens=771 / window=1048576`
被 `Math.round` 成 `0%`，明明有用量却显示 0%，导致"容量 > 0"的断言超时。
修复：`Chat.vue` 与 `ContextPanel.vue` 在 tokens>0 且占比不足 0.5% 时显示 `<1%`，
进度条给 1% 最小可见宽度。修完真机 2/2 通过——再次印证 §145：**单测全绿不代表真机效果正确**。

### 二、误删事故的教训（重要）

删除大段代码时用 `str.index("        last_error = None")` 这种**非唯一标记**做切片，
结果从 `_do_generate` 的非原生分支一路删到 `_execute_react_turn_tools` 之前，
连带 `_build_system_prompt_for_mode` 和用户在此区间的改动一起消失（1561 行）。
恢复方式：`git show HEAD:<file>` 取回精确行区间，重新套用被删区域内的用户改动
（`get_session_guidance` API 等），再逐块做目标删除。

**操作规程（以后照做）**：
1. 删除范围必须用**唯一标记**（如 `# @link:block <唯一ID>`）界定，且脚本里 `assert 标记出现次数 == 1`；
2. 删除前后校验行数与语法：`py_compile` 必须通过再跑测试；
3. 对有未提交改动的文件，先把 `git diff` 存一份备份再动刀；
4. 一次只删一个逻辑块，删完立即跑测试，不要攒着一起删。

### 三、调研：`continuous_think` 相比纯工具循环的价值

`continuous_think`（L2 认知轮）与 L3 工具循环是**不同粒度、不同生命周期**的两层：

| | L2 思考轮 | L3 工具轮 |
|---|---|---|
| 上下文 | 每轮**完整重建**（黑板/记忆/记事本/委托/感知，10 类来源，`workflow_thinker.py:471-659`） | 每 turn 只**增量追加** assistant/tool 消息 |
| 频率 | 低（large 10 / supervisor 3 / expert 1 轮） | 高（最多 300 turns） |
| 职责 | 认知状态、终止语义、委托挂起/唤醒、跨轮反思 | 工具执行、安全门、流式推流 |

**不可替代的三点**：① 轮边界重新检索记忆/黑板——模型否则看不到别的模型的发现
（`docs/THINKING_ARCHITECTURE.md:5-17,54-60`）；② 委托→挂起→唤醒→`thinking_result` 回传的跨
runner 生命周期（`workflow_thinker.py:839-849`、`model_runner.py:604-679,1128-1187`）；
③ 终止/重复/结果收口的元控制（`_node_control_evaluation:812-909`：控制工具、文本兜底、
jaccard 重复熔断、委托挂起四类 `break_reason`）。

**但要客观**：L2 也有名义能力未接线——`min_rounds` 只写不读、最终合成
`_run_final_synthesis` 生产无调用者、`gcm_pool` 回写为 None、`_request_resume` 无生产调用者。
这再次说明「代码存在」不等于「能力生效」（同 §143）。

### 四、调研：等待超时 300s 是不是太短

**结论：它本身是"软等待窗口"不是硬截止，超时后模型可 `continue_thinking(wait_seconds=N)` 续等；
真正的问题不是 300 这个数，而是几个时钟互相不匹配。**

- `PROGRESS_INTERVAL=300` 与 `wait_timeout=300` 相等（`model_runner.py:86,628`）→ 默认配置下
  父级在超时前**一次心跳都收不到**，"继续等待"选项形同虚设。建议心跳降到 60–90s。
- 流水线外层 deadline 只有 `wait_seconds + 30`（默认 150s，`workflow_orchestration.py:557`），
  而子 runner 的 `THINK_TIMEOUT` 至少 300s、墙钟上限 3600s → **父级必然先超时**，
  迟到结果被丢弃。建议改为 `wait_seconds + TOOL_CALL_TIMEOUT + 60`。
- 超时消息被写成 `status="replied"`（`model_runner.py:1086-1110`），把告警当成功回包；
  且超时只标 failed、**不取消子 runner**。
- 编排器 `PENDING_PLACEHOLDER_GRACE=120s`（`multi_model_orchestrator.py:766`）远小于子任务预算，
  会把仍在运行的中间思考当最终回复发给用户。
- 模型客户端默认 HTTP 超时 120s（`model_factory.py:152`）与配置 `MODEL_TIMEOUT=600` 不一致。

建议策略：**父等待窗口 ≥ 子任务预算 ≥ 单次模型/工具预算；心跳 < 父等待窗口；宽限 ≥ 子预算**，
并全部改为配置而非硬编码。

### 五、调研：正常 agent 怎么派送子 agent

业界两条路线：

- **同步调用型**：OpenAI Agents SDK `agent.as_tool()`、LangChain subagents-as-tool、Google ADK
  `AgentTool`——子 agent 本质是工具，结果是 tool result，父 agent 阻塞等待；用 `max_turns`、
  `input_filter`、共享 session 控制。
- **异步作业型**：Claude Code 后台 subagent（`status:"async_launched"`，完成通知在后续 turn 到达，
  默认等待上限 10 分钟）、LangGraph 三件套 `start_job → check_status → get_result`——返回 job_id，
  父 agent 继续工作。两者都用取消信号（ADK `AbortSignal`、AutoGen `CancellationToken`、
  OpenAI `cancel(mode="after_turn")`）与深度/并发/预算上限（Claude：深度 3、并发 20、
  `max_budget_usd`）。

本项目是第三种：**进程级独立 runner + probe_start 激活 + MessageBus `thinking_result` 回包 +
父级二次思考唤醒**（`model_runner.py:556-679,1229-1338`）。独特之处是让父模型自己决定
"继续等待/重新委托/输出部分结果"，而不是直接消费子结果；差距是缺少显式 job 状态机、
心跳解耦、取消传播、并发/深度/预算上限，以及结构化结果（现在只有纯文本 + 黑板 metadata）。

可落地改进：`DelegationJob` 状态机（job_id/status/deadline/heartbeat/result_ref/cancel_token）、
`delegate_task → query_delegation → get_delegation_result` 三件套、超时消息不写 `replied`、
超时发取消给子 runner、并发/深度/预算上限。

官方来源：OpenAI Agents SDK（handoffs / running_agents）、LangChain subagents / LangGraph
interrupts、AutoGen GroupChat / Swarm、Anthropic subagents / headless / Agent SDK、Google ADK
workflows / runtime cancel（链接见调研交付记录）。

### 六、沉淀的经验条款

1. 删代码先问"它是否还活着"：**被引用 ≠ 被使用**；演示节点、被 MagicMock 喂饱的空壳、双份实现都属于"活着的死代码"。
2. 删除范围要用唯一标记 + 次数断言 + 行数/语法校验，别用模糊字符串做切片。
3. 双层循环不是重复：轮边界重建上下文与 turn 内增量工具调用解决的是不同问题；能删的是**同一层的第二份实现**，不是不同层。
4. 超时/预算类配置要看**整条时钟链**是否自洽，单个数字改大改小都不解决问题。
5. 派送子 agent 先选同步还是异步语义，再补状态机、取消、心跳和上限——只做"发消息等回包"会在长任务上暴露状态语义错误。

**完整调研与待确认清单**：[`docs/THINKING_LOOP_DESIGN.md`](../THINKING_LOOP_DESIGN.md)（L2 价值）、
[`docs/SUBAGENT_DISPATCH_AND_TIMEOUT.md`](../SUBAGENT_DISPATCH_AND_TIMEOUT.md)（超时与派送）、
[`docs/DEAD_CODE_AND_ARCHITECTURE_AUDIT.md`](../DEAD_CODE_AND_ARCHITECTURE_AUDIT.md)（全仓死代码与功能性架构评估；已取代原 `DEAD_CODE_AND_RESUME_AUDIT.md`）。

---

## 147. 把"有用的死代码"接线：防编造规则 + 强制收口兜底合成（流程/方法论）

> 2026-11-25：按 §146 的评估，唯一值得接线的是 `_run_final_synthesis` 系列里的
> **evidence_rule 防编造** 与 **无 result_summary 时的强制收口兜底**。本节记录接线方式、
> 真机验收抓到的两个真 bug，以及反假绿的方法。

### 一、接线方式（最小改动）

1. **防编造前移**：把 `_build_final_synthesis_prompt` 里的 evidence_rule 提取为模块常量
   `EVIDENCE_RULE_HINT`（`workflow_thinker.py`），追加到 `_build_task_contract_section` 的返回文本。
   **每轮 prompt 都带，零额外模型调用**；并打日志 `[TaskContract] evidence_rule 已注入`（可观测）。
2. **兜底合成收窄**：`_finalize_thinking_results` 只在
   "无 pending 委托 + 无 result_summary + 有 results + 无 error + `break_reason != delegation`"
   时调用 `_run_final_synthesis`；有 result_summary 或有 pending 时保持原行为（不二次调用）。
   `continuous_think` 在 finalize 前把 `state.break_reason` 写入 `self._last_break_reason`。

### 二、真机验收抓到的两个真 bug（单测全绿也没发现）

1. **清洗函数用错**：`_run_final_synthesis` 用 `_strip_control_markers` 只压换行，
   不清 `probe_start(...)` / `continue_thinking(...)`；改成带正则的 `_sanitize_final_context_text`。
2. **正则贪婪吞掉有效内容**：`r'probe_start\([^\n]*'` 会吃到行尾，把控制调用后面的正常结论
   一起删成空串 → 合成结果为空 → 回退原始 thought。改为 `r'probe_start\([^)]*\)'` 只删调用本身。

两个 bug 的回归测试都做了**反向验证**：临时把代码改回旧版，测试立刻失败
（`test_sanitize_keeps_conclusion_after_control_call` 失败），证明用例真能抓住问题。

### 三、验收证据（按"实际效果"而非"成功"）

- 单测：`tests/unit/test_final_synthesis_wiring.py` 7 条，断言"实际收到的 prompt 含规则"
  与"实际返回的是合成结果而非原始 thought"，并验证有 result_summary 时**零二次调用**。
- 反向验证：回退接线 → 3 条测试失败；回退清洗正则 → 1 条失败；恢复后全绿。
- 真机脚本 `scripts/verify_final_synthesis_live.py`：默认用确定性响应走真实代码路径，
  7 项效果断言全过（含"输出净化掉标记**且保留结论**"）；`--live` 切真实模型，
  外部 API 故障时**明确打印失败，不伪装成功**。
- 真机 UI E2E：`frontend/e2e-real/evidence-rule.spec.js` 读真实后端日志，确认本轮
  `[TaskContract] evidence_rule 已注入` 且契约长度 > 400（回退后长度会降低并失败）。
- **外部依赖故障如实记录**：本次验收期间 OpenRouter 对所有模型返回
  `400 Request path cannot be relayed`，依赖真实模型回复的旧用例
  `context-preview.spec.js::真实发送一轮` 失败——这是外部 API 问题，不是接线回归；
  已由不依赖该 API 的日志/契约断言覆盖核心效果。

**根因已定位（2026-11-25）**：用真实生效 key 直接 curl 最小 payload 可稳定复现 400；
`GET /api/v1/models` 却返回 200；响应头 `x-openrouter-error-origin: client` +
`server: cloudflare` 说明是 OpenRouter 网关自身拒绝；换模型 / 换 HTTP 版本 / 加
`HTTP-Referer` 均无效。社区报告（Reddit r/openrouter、linux.do 2026-11-24~25）显示
这是 OpenRouter 对部分地区 IP 的突发封禁/中继故障，"挂 VPN 到美国即恢复"。
**结论：不是代码、key、模型名或 payload 的问题，是网络出口地域被 OpenRouter 拒绝。**
修复方向：配置出口代理/VPN，或临时切换到其它 provider（设置页改 `LARGE_MODEL_API_URL/KEY/NAME`）。

### 四、又一条假绿反面教材

更新老测试时我一度写了 `assert ... if False else True` 占位断言，当场删除。
**教训**：改老测试以适配新行为时，必须断言新行为的具体产出（如
`any(r.get("is_final_synthesis") for r in results)`），绝不能为了让测试变绿而短路断言。

### 五、方法论沉淀

1. 接线前先问"这个能力为什么被下线"——本例历史提交曾无条件二次合成后主动移除，
   所以接线必须收窄到"无 result_summary 的强制收口"窄场景，不能恢复无条件调用。
2. 死代码复活时，其依赖的 helper（`_sanitize_final_context_text`）也要按"第一次真正运行"的标准审查——
   两个 bug 都是死代码从没跑过导致的。
3. 验收脚本要区分"外部依赖失败"与"接线失败"，前者如实标记，后者立刻失败。
4. 可视化验收看实际截图与数值，不看 `success: true`。

## 148. todo 清单清理与上下文预览滚动修复（2026-11-26）

### 一、todo 清单会累积：加删除路径

**问题证据**：`infra/tool_manager/tools/todo.py` 的 JSON 真源是 `~/.cortex/todos/{session_id}.json`，只有 `create` 处有 `MAX_TODOS=50` 截断；completed 条目从不自动移除，文件从不删除。本机实测 28 个文件 / 128 KB（8 月 18 日 → 11 月 23 日）。工具只有 `list/create/update/delete`，`delete` 必须逐条给 id；模型提示词只教 `create → update → completed`，没有清理指引；UI 只有勾选与折叠，`Chat.vue:670` 的垃圾桶是"清空消息"，不清 todo。更糟的是 `chat_gateway._clear_session_projections` 只清 DB 投影，不清 JSON 真源 → 清空消息/删除会话后刷新页面旧任务复活。

**修复（四小批）**：

1. `infra/tool_manager/tools/todo.py`：新增 `clear_todos(session_id)`（删文件、失败降级写空列表，返回删除条数）与 `action='clear'`；描述/params 同步；
2. `modules/thinking/chat_gateway.py::_clear_session_projections`：调用 `clear_todos`，覆盖 `close_session` / `batch_delete_sessions` / `clear_session_messages` 三条路径，解决复活和孤儿文件；
3. `modules/management/api.py`：`DELETE /management/todos?session_id=`；`frontend/src/api.js` 加 `endpoints.clearTodos`；`Chat.vue` todo 面板标题栏加垃圾桶按钮（`confirm` 二次确认）→ `chat.clearTodos()`；双语 i18n；
4. `config/prompts/base.yaml` 三层提示词：新任务开始前先 `action='clear'` 再 `create`。50 条上限保留作防御性兜底。

**验证**：相关后端 99 项通过（含 `test_clear_action_removes_file`、`test_session_clear_removes_todo_source`、`test_clear_todos_api_real`、`test_todo_file_deleted_on_clear`），前端全量 689 项通过（含 Chat 面板清空按钮测试），`logiclink . --strict` 退出码 0。

**边界**：其它已打开标签页的投影不会实时收到清空帧，下一次 todo 推送或刷新会收敛；`MCP`/桌宠会话按其 session_id 独立隔离。

### 二、上下文预览栏不能上下滑动

**根因**：`frontend/css/components.css` 的 `.ctx-body` 虽有 `overflow-y:auto`，但它是 `display:flex; flex-direction:column` 容器，直接子块默认 `flex-shrink:1`——内容多时子块被压缩而不是溢出，滚动条永远不出现；`.ctx-messages { overflow:hidden }` 又裁掉展开的消息体。

**修复**：`.ctx-body > * { flex-shrink: 0 }` 让子块保持自然高度，`.ctx-messages` 改 `overflow: visible` 并给 `.ctx-msg` 加 `flex: 0 0 auto`。`ContextPanel` 6 项测试通过，前端全量 689 项通过。

## 149. 启动异常退出：陈旧 PID 锚点误杀 + 双后端抢端口竞态修复经验（2026-12-05）

### 一、现象与关键证据

用户反馈“启动会异常退出”。直接跑 `uvicorn api.main:app` 正常，无 macOS 原生崩溃报告（`DiagnosticReports` 无记录），说明不是段错误或依赖缺失，而是**进程生命周期 / 看门狗误杀**。排查 `~/.cortex/backend_qt.log` 与 `data/logs/api_main.log` 抓到全部现场：

1. **双后端同秒抢跑**：`api_main.log` 显示同一秒内先后进入两次 `Starting Humanoid AGI...`，0.8s 后第二个后端在 `backend_qt.log` 报 `ERROR: [Errno 48] error while attempting to bind on address ('127.0.0.1', 8080): address already in use`，随即 shutdown 并删除 `~/.cortex/backend_pid.json`。
2. **并发写坏锚点 JSON**：`backend_qt.log` 出现 `[watchdog] PID 文件读取失败，按未绑定处理: Extra data: line 1 column 40 (char 39)`。
3. **2.6 秒极速自杀复现**：在 `~/.cortex/backend_pid.json` 残留上次异常退出的死 PID 时并行启动，Qt 前端在 **2.64s** 时静默 `os._exit(0)` 退出——甚至早于新后端完成模块导入。

### 二、四层叠加根因

1. **陈旧 PID 锚点未验活（最直接元凶）**：`infra/watchdog.py::_resolve_backend_pid()` 读取 `~/.cortex/backend_pid.json` 时只校验 `pid > 1`，**不检查 `_parent_alive(pid)`**。只要上次后端经 `kill -9` 或 `orphan-watchdog`（`os._exit(0)`）退出留下陈旧死 PID，下次启动 `bind_backend(fail_after=30)` 会直接绑到死 PID；2 秒后 `_bind_watch` 巡检发现该 PID 已死（新后端还在 2~4s import 期未覆写文件），直接 `os._exit(0)` 杀掉前端与代理。
2. **启动器未透传 `CORTEX_BACKEND_PID` → 双后端抢 8080**：§125 将 `cortex --qt` 改为前端与后端并行启动后，`cortex/main.py::_launch_qt()` 和 `scripts/autostart_launcher.py` 都没把刚拉起后端的 `pid` 放进 `CORTEX_BACKEND_PID` 传给子进程。`frontend/main.py::_ensure_backend()` 在后端 #1 还在 import/lifespan 阶段（uvicorn 先跑完 lifespan 才 `bind` 8080）探测 `/health` 失败且 8080 空闲，于是拉起后端 #2；同时 `frontend/server.py` 因没有 `CORTEX_BACKEND_PID` 被 `bind_backend()` 阻塞约 2.2s。此外 `_launch_qt()` 在窗口正常关闭后未执行 `qt_cleanup()`，导致后端靠 `orphan-watchdog` 硬退，进一步制造陈旧 `backend_pid.json` 形成恶性循环。
3. **非原子写入发现文件**：`write_backend_pid_file()` 与 `save_backend_port()` 直接 `open(..., "w")` 写入，并发读写会读到半截或拼接损坏的 JSON。
4. **单实例锁滞后 + 模块级 `atexit` + 测试误覆盖锚点**：`frontend/main.py` 在 `QLockFile` 校验前就拉起后端并已在模块导入期 `atexit.register(_stop_pet)`，重复启动会拉多余后端并在退出时误杀首个实例的桌宠；`api/main.py` 在 `lifespan` 无条件覆写 `backend_pid.json`，连 `pytest` 跑 `TestClient` 或重复实例都会覆盖/删除运行中桌面应用的锚点。

### 三、修复措施

1. **`infra/watchdog.py` & `utils/port_discovery.py`**：`_resolve_backend_pid()` 从文件读出 PID 时校验 `_parent_alive(pid)`，死 PID 视为未就绪并继续等待新后端；`write_backend_pid_file()` 和 `save_backend_port()` 改为同目录临时文件 + `os.replace()` 原子落盘。
2. **`cortex/main.py`**：`_launch_qt()` 向 `server.py` 与 `frontend/main.py` 透传 `CORTEX_BACKEND_PID` 与 `SERVER_PORT`，并在 `finally` 保证窗口退出后统一优雅停止代理与后端；端口释放改为 `lsof -ti tcp:<port> -sTCP:LISTEN` + 轮询等待端口释放（上限 6s，覆盖 lifespan 3~4s 关停耗时）。
3. **`scripts/autostart_launcher.py`**：`_start_backend()` 返回 `(proc, port)` 并原子落盘端口、用 `with` 关闭日志句柄；`_start_frontend()` 透传 `CORTEX_BACKEND_PID` 与 `SERVER_PORT`。
4. **`frontend/main.py`**：单实例 `QLockFile` 校验提前到 `main()` 最开头，通过锁后才注册 `atexit._stop_pet` / `_stop_backend`；`_ensure_backend()` 先尊重 `SERVER_PORT`，检测存活的 `CORTEX_BACKEND_PID` 或 `backend_pid.json`（校验命令行归属）即跳过重复启动，自行拉起后端后立刻写入 `CORTEX_BACKEND_PID` 供 `bind_backend` 精确锚定。
5. **`api/main.py`**：`PYTEST_CURRENT_TEST` 下不写全局 `backend_pid.json`；同端口已有健康存活后端时不覆写其 PID 锚点。

### 四、验证

- **真实负向复现验证**：向 `~/.cortex/backend_pid.json` 故意写入死 PID（`999999` / `999998`）后分别真实启动 `cortex --qt` 与独立 `frontend/main.py`：
  - 修复前：2.64s 异常退出 + 双后端 `Errno 48`；
  - 修复后：`cortex --qt` 稳定运行，`fe_ok_at = 0.63s`（较此前 2.61s 提速 4 倍），`health_ok_at = 2.80s`，`backend_qt.log` 增量为 `0`（零重复后端），SIGTERM 后全部子进程干净退出；独立 `frontend/main.py` 同样稳定运行、2.78s 后端就绪。
- **单测回归**：`test_watchdog.py`、`test_cortex_main.py`、`test_system_settings.py` 新增陈旧死 PID 忽略、PID 透传与退出清理测试，共 53 项全部通过。

### 五、沉淀的工程与排障经验

1. **PID / 端口发现文件三原则：写时原子、读时验活、删时验主**。磁盘上的 PID 文件天生可能在异常退出后过期，任何基于文件做存活看护的 watchdog，绑定前必须先验证该 PID 当前存活，否则就会出现“上次异常退出 → 下次永远 2 秒闪退”的毒化循环；写入必须 `mkstemp + os.replace` 防并发撕裂。
2. **并行启动不能用端口/健康探测判断“兄弟进程是否已在路上”**。uvicorn/FastAPI 在 `import + lifespan` 完成前不会 `bind` 端口，此时 `/health` 与端口探测均为“空闲”。只要启动器把后端和前端并行拉起，就必须通过环境变量（`CORTEX_BACKEND_PID`）把“后端已由父进程启动”的事实显式传给前端，而不是让前端靠端口猜测。
3. **单实例锁必须排在一切副作用之前，禁止模块导入期注册破坏性 `atexit`**。`atexit`、起子进程、启本地服务都只能放在单实例锁获取成功之后，否则第二次误触启动会直接破坏运行中实例的状态（如误杀桌宠）。
4. **优雅关停必须覆盖所有退出路径**。只在 `except KeyboardInterrupt` 里做清理、漏掉正常退出的 `finally`，会让子进程依赖看门狗 `os._exit(0)` 硬退，进而跳过清理钩子留下陈旧锚点文件。
5. **排障必须做“脏状态”真实复现，别被偶发赢了竞态的暖启动骗过**。单跑 `uvicorn` 正常、甚至暖启动 `cortex --qt` 偶尔也能卡着 0.2s 窗口躲过竞态；必须用真实日志里的最坏条件（残留死 PID + 并行抢跑 + 逐条查 `cortex --qt` / `autostart_launcher.py` / `frontend/main.py` 全部入口）复现出失败，再验证修复后稳定通过。

---

## 151. 近 11 天修复历史复盘：巨型提交、短命模块返工与假绿测试治理（2026-12-12 → 2026-12-23，流程 / 复盘）

### 一、Git 量化快照（`3a41eb44..b2dca79d`，共 8 个提交）

| 提交 | 日期 | 文件数 | 增 / 删行数 | 性质 |
|---|---|---:|---:|---|
| `3a41eb44` | 12-12 | 473 | +28,846 / -18,001 | 死代码清理 + L0–L4 审计合包 |
| `871cb594` | 12-12 | 25 | +460 / -294 | L6–L7 审计修复 |
| `5dffe2d9` | 12-12 | 10 | +190 / -91 | 思考模型 token / ReAct 收尾 |
| `65aa7c6b` | 12-13 | 4 | +327 / -2 | 新增 `send_owner_email` |
| `fc6b4521` | 12-15 | 5 | +98 / -15 | 端口占用探测修复 |
| `eba58680` | 12-20 | 97 | +1,329 / -1,007 | 泛化提交（"更新后端、前端和文档"） |
| `4ce7f438` | 12-22 | 308 | +36,901 / -26,391 | 清旧感知层 + Skydive 2.0 + 安全卫生合包 |
| `b2dca79d` | 12-23 | 217 | +17,532 / -5,785 | 删 AX/CDP + Skydive 加固 + 核心模块更新 |

- **总 churn**：约 **137,269 行**（+85,683 / -51,586），其中 3 个巨型提交（`3a41eb44`、`4ce7f438`、`b2dca79d`）占比 **97.2%**。
- **同一窗口“先新增后删除”文件（9 个）**：`executors/accessibility.py`（1,325 行，churn 2,650 行）、`executors/browser.py`（300 行）、`scripts/audit_skydive.py`（638 行）、`voice/voice_policy.py`、`file_source.py`、`bench_http_qps.py`、`bench_sqlite_concurrency.py`、`test_file_change_source.py`、`test_perception_snapshot_fixes.py`。
- **高频修改热点（按提交次数）**：`react_loop.py`（6）、`pet_engine.py`（5）、`config/settings.py`（5），以及 `model_runner.py` / `Pet.vue` / `Settings.vue` / `image_analyzer.py` / `speaker_classifier.py` 等 27 个文件（各 4）。
- **代码膨胀现状（截至 `b2dca79d`）**：`skydive_runtime/` 达 **31 个 `.py` / 14,407 行**、**19 个 ≥100 行函数**，Top 热点为 `fast_executor.py::_run_streaming_fast_step`（703 行，内嵌 `_executor_worker` 393 行）、`orchestrator.py::run_step`（363 行）与 `run_goal_loop`（333 行）、`planner.py::parse_v2_decision`（217 行）；外围 `Settings.vue` 2,034 行、`model_runner.py` 1,810 行、`Pet.vue` 1,749 行、`frontend/pet/index.html` 1,353 行。

### 二、五类系统性根因

1. **巨型提交破坏可追溯与回滚性**：多子系统与重构/修 bug 混装导致 `git bisect` / `git revert` 失效，`eba58680` 等泛化标题难以追溯意图。
2. **Mock 假绿与契约漂移反复复发**：`test_skydive_v2_runtime.py` 单文件 churn 3,771 行仍漏掉真实元组顺序、真实线程锁死锁与真实事件字段名差异。
3. **安全守卫散落各入口，反复漏网**：HTTP/WS/`fast_path`/4 处 `pause`/`live_window is None`/无 `allowed_region` 坐标校验均出现过同构旁路（详见 §150）。
4. **过早铺开多执行器造成整块返工**：在单路径尚未稳定闭环前同时实现 AX + CDP + 真实键鼠，24 小时内修复多轮后全部删除 AX/CDP。
5. **双环境与二进制入库卫生隐患**：`skydive_sck_helper` 编译产物（175KB）直接入库；`.venv311`（Python 3.11）与 conda `ai_backend`（Python 3.13）并存造成验证偏差及旧 `.pyc` 残留。

### 三、固化措施

已将可执行的约束沉淀至项目规范文档 [`docs/CONVENTIONS.md`](../CONVENTIONS.md)（英文版 [`CONVENTIONS.en.md`](../CONVENTIONS.en.md)），重点锁定：① 单一子系统/意图提交粒度；② 单入口 fail-closed 网关；③ 真实边界反假绿集成测试；④ 跨线程桥接/世代复核/后台任务回收/禁静默 `except`；⑤ 超长函数优先拆分清单与先闭环后扩展原则。
