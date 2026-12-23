# 错误原因与修复记录 · 桌宠

[← 返回总索引](./README.md) | [English](./07-desktop-pet.en.md)

> 由 `docs/ERRORS_AND_FIXES.md` 按模块拆分；章节编号沿用原文（§104–§107 为原文重复编号的修订，见总索引）。本文件共 2 节：§103、§109。

---
## 103. 桌宠「前端收不到消息」：代理泄漏 SSE 上游 + 原生 tool_calls 缺 assistant 回填（前端代理 + 桌宠循环）

**现象：** 桌面端（前端跑在 8765，经代理访问后端）打开桌宠页面聊天，回复气泡一直空白；
刷新或重新打开页面后再发消息，也收不到任何 token。后台日志里桌宠仍在每 ~30s 产出一轮
「自言自语」并写入历史。直连 8080 的 Qt 桌宠小窗不受影响。

**根因（两处叠加）：**

1. **代理在浏览器断开后不关闭上游 SSE。** `frontend/server.py::_proxy_sse` 用
   `requests.iter_content` 阻塞读上游，只有「写客户端失败」时才会发现浏览器已经走了；
   桌宠两轮思考之间可以静默 20–30s，期间根本没有写操作。于是代理一直挂着上游连接，
   uvicorn 感知不到断连，`PetEngine.stream_chat` 的 `finally`（取消队列任务）永远不执行：
   `max_loop_rounds=0` 的持续思考继续空转，并占住 `PetTaskQueue` 的串行队列，新打开的
   页面提交的请求排在后面拿不到 token。
2. **原生 tool_calls 轮次没有把 assistant 消息回填进历史。** `_think` 收到
   `response.message.tool_calls` 时只返回 `{tool, params, tool_call_id}`，而
   `_react_cycle` 紧接着 append `role="tool"` 的观察消息。下一轮请求里 `tool` 消息
   没有前置的 `assistant(tool_calls)`，OpenAI 兼容接口直接 400：
   `Messages with role 'tool' must be a response to a preceding message with 'tool_calls'`，
   SSE 只剩 `event: error` + `done`，前端自然看不到正文。

**修复：**

1. `_proxy_sse` 改为 `http.client` + 独立读线程 + 0.5s 轮询：用
   `select` + `recv(MSG_PEEK)` 读到 EOF 判断浏览器已断开，立刻退出循环；`finally`
   同时 `resp.close()` 与 `conn.close()` 断开上游（`Connection: close` 这类 EOF 分隔响应下
   `conn.sock` 会被置空，真正的 fd 挂在 `resp.fp` 上）。连接建立后把读超时放宽到
   `SSE_IDLE_TIMEOUT`，避免 5s 连接超时误杀正常的思考间隔。
2. `_think` 返回原生工具调用前，把
   `ChatMessage(role="assistant", content=raw or None, tool_calls=[tc])` 回填进真实
   `messages`（`msgs` 只是本轮请求副本），保证 `role="tool"` 永远紧跟对应的
   `assistant(tool_calls)`。

**测试：**
- `tests/unit/test_frontend_server.py::test_proxy_sse_closes_upstream_when_client_disconnects`：
  裸 socket 模拟浏览器断开，断言上游在 5s 内感知断连（修复前永不感知）。
- `tests/unit/test_pet_react_custom_loop.py::test_native_tool_call_roundtrip` 新增断言：
  `role="tool"` 的前一条必须是带同 `tool_call_id` 的 `assistant(tool_calls)`。
- 实机验证：经 8765 代理发起桌宠请求、20s 客户端中断，80s 内无新增历史行
  （修复前会继续空转 3 分钟以上）；工具调用轮次可正常产出正文。

### 103.1 断连关闭上游时与读线程抢锁（补）

**现象：** 103 的修复上线后，「刷新即停止」在多数情况生效，但当上游**暂时没有任何字节**
（两轮思考之间的静默期，正是桌宠最常见的状态）时，代理线程会卡在
`resp.close()` 上直到上游下一帧或 300s 空闲超时——期间上游连接与代理线程都还在，
每刷新一次泄漏一条连接 + 一个线程，与 103 要解决的问题同源。

**根因：** 上游在独立读线程里阻塞于 `resp.read1()`，持着 `HTTPResponse.fp`
（`BufferedReader`）的内部锁；主线程 `resp.close()` 需要同一把锁，于是互等。
`conn.close()` 排在 `resp.close()` 之后，也执行不到。

**修复：** `_proxy_sse` 在 `conn.connect()` 后保留 `up_sock = conn.sock`
（`Connection: close` 响应会把 `conn.sock` 置空），`finally` 中先
`up_sock.shutdown(SHUT_RDWR)` 让阻塞读立即返回 EOF（唤醒读线程、释放缓冲锁），
再依次 `resp.close()` / `conn.close()`。

**测试：**
- `tests/unit/test_frontend_server.py::test_proxy_sse_client_disconnect_stops_immediately`
  断言断连路径确实先 `shutdown(SHUT_RDWR)` 再关闭，且上游响应/连接都被关闭。
- `tests/leak/test_leak_frontend_proxy.py`：60 次转发后线程数不增长；
  静默上游 + 客户端断开 5 次，上游连接必须 5/5 在 10s 内关闭（修复前 0/5）。
- `tests/integration/test_frontend_proxy_stream.py`：真实 uvicorn 后端断言
  客户端断开后 SSE 生成器收到 `CancelledError`（桌宠队列任务随之取消）。
- `tests/integration/test_frontend_proxy_stream.py::test_browser_disconnect_stops_pet_engine`：
  真实 uvicorn + 真实桌宠路由 + 真实 `PetEngine`/`PetTaskQueue`/`CustomLoop`/SSE，只有外部
  模型被换成本地假 client。先读到两轮 `round_complete` 证明持续思考在跑，再让模型进入
  **静默期**（旧代理唯一发现不了断开的场景）后关闭浏览器连接，断言思考任务被 `CancelledError`
  取消。负向验证：把断连检测改成 `if False` 后该用例必失败。

---
## 109. 桌宠语音「全都跑不通，测试却全绿」：假音频 + 假路由 + 错误 VAD 假设（桌宠 + 前端）

**现象（用户侧四件事都不工作）：**

1. 设置页打开「实时监听」没反应，桌宠页的麦克风状态永远显示「空闲」，实际没在听；
2. 桌宠从不说话（TTS 无声音），但状态里 TTS 后端显示可用；
3. 桌宠总开关刷新后与上次保存的不一致（有时自动拉起窗口）；
4. 人设页无法改名、新建会继承当前人设内容、删除作用于「当前选中」、切换会静默丢编辑。

**根因（五处独立缺陷叠加）：**

1. **前端调了不存在的路由。** 设置页用 `GET /config/{key}` 读总开关，后端只有
   `GET /config`（整份）与 `PUT /config/{key}`。404 被 `catch { /* 静默 */ }` 吞掉，
   开关永远停在默认值。
2. **麦克风归属错了。** 实时语音由桌宠窗（QWebEngine）/浏览器 `getUserMedia` 采集，
   QtWebEngine 对本地页面直接拒权限，且只在页面打开时才有流；后端进程（真正要打断
   TTS、合并转写的那一端）拿不到音频。
3. **VAD 阈值假设错了。** 固定能量阈值 300，而本机实测环境噪声 RMS 中位数 ≈ 375
   → 每一帧都「有声」，监听状态长期 listening、不断误触发。
4. **TTS 只剩一条已死的链路。** `output_system.tts` 走 edge-tts，微软服务端稳定
   返回 `403 Invalid response status`；`TTSEngine.available` 只探测「包能不能
   import」→ 状态永远为可用，合成返回 `None`，桌宠静默。
5. （实测顺带发现）**麦克风停止顺序会崩进程。** `stop()` 先 `stop_stream()`/`terminate()`
   时，采集线程还阻塞在 `read()`，踩到已释放的 PortAudio 对象 → `Bus error` 直接带走
   整个后端进程。

**修复：**

- **后端常驻监听** `modules/desktop_pet/voice/mic_listener.py`：pyaudio 16kHz 采集 →
  能量 VAD 断句 → 单线程 ASR；采集线程永不阻塞。VAD 自适应：启动先采 700ms 环境音
  取中位数作噪声底，阈值 `max(配置值, 噪声底×2.2)`（上限 8000），再加 90ms 起音去抖、
  240ms 最短语音长度；噪声底 EMA 下限 1.0 防次正规数衰减。人声一起立刻回调打断 TTS。
  `stop()` 顺序改为：置 `_running=False` → join 采集线程（等它自然退出）→ 关流 → terminate。
- **本地 TTS 链** `voice/tts.py`：Piper（`data/models/piper/*.onnx`，进程内缓存）→
  macOS `say`（中文音色）→ edge-tts 兜底；新增 `wav_is_audible()` 校验产物
  （时长 ≥0.15s + 16bit 峰值 ≥8），静音/空壳一律判失败并落到下一个后端；
  `_EDGE_HINT` 记住真实请求失败，状态里不再声称 edge 可用。
- **发声语义** `modules/desktop_pet/speech.py`：模型用 `<say>…</say>` 标记「说出口」，
  其余是内心独白（入库/显示/参与思考，不朗读）；无标签时「用户刚说话 → 整段朗读，
  自己思考 → 不朗读」。
- **转写注入 + 冷却唤醒**：`submit_utterance()` 先进缓冲，每来一句重新计时，静默满
  `min_think_interval` 合并成一条用户消息唤醒一轮；新增只读的
  `GET /stream/pet/voice/status`（不因轮询创建引擎单例）。
- **前端**：总开关改读整份 `GET /config`；监听状态由后端提供（桌宠窗只显示，不再抢麦）；
  未运行时标签为「未监听」而不是「空闲」；人设页重做为「左列表（使用中标记）/右独立
  编辑器（改名 + 保存/取消/启用/删除二次确认，新建空表单并创建即启用）」。
- **空拍退避 → 用户连续无回复退避**：`CustomLoop._no_reply_streak` 只在「用户说了话、
  整轮却没产出回复」时 +1，回复即复位；倍率 2^n 封顶 `idle_backoff_max`，模型自己
  空拍不再影响倍率。
- **收尾又修掉三处产物/生命周期缺陷**：8bit 静音 WAV 被判「有声」、TTS 输出目录按 cwd
  解析（`/audio` 挂载可能指向别处 → 合成成功却 404）、`PetTaskQueue` worker 不随
  `stop()` 收尾（循环关闭后 pending task 报错）。三处均补了回归用例，细节见 §110
  「顺带修掉的真实缺陷」。

**为什么这么多缺陷能同时通过 647 个前端 + 166 个后端测试：** 见 §110（假音频替身、
前端假路由、合成数据与实现共享假设、真机 ASR 被 conftest 禁用）。

**验证（本机实测，不是 mock）：**

- `say` 合成 3.92s / 22050Hz / RMS 4006 的真实 WAV；重采样到 16k 后 Whisper 转回
  `你好,我是你的捉蟲,今天也要开心哦`；
- 真实麦克风打开成功：`能量阈值 766.7 / 噪声底 348.5 / 状态 idle`（安静时不再假触发）；
- `pytest tests/unit/test_pet_voice.py tests/unit/test_pet_voice_tts_chain.py
  tests/unit/test_frontend_api_contract.py tests/unit/test_pet_store_personas.py`
  46 项通过；真机 `-m external` 3 项通过；`vitest src/pages/Pet.spec.js` 38 项通过。

**教训：** 语音这类「必须看见/听见才算成功」的功能，验证对象必须是**产物**（WAV 的
时长与波形、真实麦克风的噪声底），不是函数返回值和日志；跨端调用必须有路由契约测试，
否则前端 mock 会把 404 变成 `{}`。

---

## 118. 桌宠记忆提炼改为按对话轮次阈值 + 过期注释清理

**背景：** §117 把主对话记忆提炼改为"按 owner 消息数阈值触发"，桌宠仍是"每次用户主动对话的首个最终答案就提炼一次"（`pet_engine.py` 的 `memory_scheduled` 去抖），过于频繁。现统一为**每 30 轮用户对话提炼一次**（复用 `MEMORY_EXTRACT_THRESHOLD` 配置，默认 30）。

**实现：**
- `PetStore.pet_memory_extract` 新表（persona_id 主键、pending_count、last_history_id 水位线、last_extract_time），旧库由 `_init_schema` 自动建表。
- `PetStore.add_history` 改为返回新记录 id（供计数去重，向后兼容原调用方忽略返回值）。
- `bump_memory_extract_count(pid, history_id)`（同 history_id 不重复计数）、`reset_memory_extract_count`、`get_history_after_id`（按水位线取未提炼对话）。
- `PetMemoryBank.should_extract(pid)`（达阈值）、`schedule_batch_extract` / `_batch_extract`（取水位线后全部未提炼对话一次 reduce，成功后推进水位线、清零计数；复用 `_pending` 互斥）。
- `pet_engine.on_message`：用户对话落库时累加轮次；assistant 产出时若 `should_extract` 则调度批量提炼（工具观察/主动思考不触发，一次 send 内只调度一次）。
- 旧的 `schedule_extract` 保留为兼容方法（测试仍用），生产不再调用。

**过期注释清理：** `config/settings.py`（`MEMORY_SUMMARY_ENABLED` 两处）、`chat_light/continuous_thinker.py`（顶部流程 + `_extract_memory` docstring）、`memory/event_reducer.py`、`memory/__init__.py`、`README.md`、`docs/ARCHITECTURE.md`、`docs/MEMORY_INJECTION.md`、`docs/KNOWLEDGE_BASE_DESIGN.md` 中"会话结束后提炼/每轮提炼"改为"阈值触发"。

**概念澄清（本次问答）：**
- **良知反馈**（`Conscience.analyze_feedback`，agent 每轮）：LLM 判定回复确认/否定了哪些本轮用过的因果概念，confirmed 节点 +0.05、邻边 +0.02，contradicted 节点 -0.1，形成"经验校准闭环"。
- **良知因果树**（`Conscience._get_causal_knowledge`）：`EventRetrieval` 事件→节点→`CausalTree.expand_node`（证据+原因链+后果链）→填进独白 prompt；与深度回忆的 `trace_up/down` 不同（后者带置信度/时间窗过滤且会增量更新图）。
- **死代码处理**：`set_node_confidence`/`set_edge_confidence`（早期"AI 显式校准"设计）、`merge_similar_nodes`（图粒度归一化维护，无调度器接入，且 `_转移事件关联` 写死全局 EventStore、对桌宠分库会串库）——全仓无生产调用方，**本次删除**（连同两个私有 helper 与相关测试）。替代方案：`CausalGraph.boost_confidence(node_id, delta, daily_cap=0.2)`——带每日累计上限的增量调整。

**验证：** 桌宠/记忆相关 136 例通过；新表在旧库迁移实测通过；全部改动文件 py_compile 通过。

---

## 120. 桌宠工具白名单可配置 + 工具调用卡片显示（复用 ToolCard）

**需求：** 桌宠工具白名单从硬编码改为用户可勾选；并把聊天页的工具调用卡片显示抄到桌宠页。

**核实：** 用户记忆"read_text_file 升级成 read 能读图片"与代码不符——全仓 139 个工具无精确 `read`；`read_text_file`（纯文本，明确拒绝图片）、`read_image_file`（图片→视觉模型）、`read_multiple_files`、`directory_tree` 仍并存独立。tool_view 的 `READ_TOOLS` 原只含 `read`/`read_file`，本次补上真实工具名使卡片正确渲染。

**后端：**
- `pet_config` 新列 `tools_whitelist TEXT`（JSON 数组，''=用默认白名单），`_init_schema`/`_migrate`/`_DEFAULT_ROW`/`_CONFIG_KEYS`/`get_config`/`update_config` 全链路支持（旧库自动补列）。默认值 = 现有 `CustomLoop.PET_TOOL_WHITELIST`（17 个）。
- `PetConfigRequest` 加 `tools_whitelist: Optional[List[str]]`。
- `CustomLoop._allowed_tools(cfg)`：配置有值用配置（+内置 sleep），空用默认白名单；`_native_tools`/`_tool_listing` 通过类属性 `_run_allowed_tools` 读允许的集合；`_react_cycle` 用该集合做白名单校验。`tools_enabled` 总开关仍生效。
- **SSE 工具事件**：`_react_cycle` 新增 `on_tool(kind, info)` 回调，在工具执行前后发 `tool_call`/`tool_result`（带 call_id/name/args/status，经 `present_call`/`present_result` 生成 view）；`pet_engine.stream_chat` 把它编码成 `\x00TOOL\x00`+JSON 哨兵塞进现有 token 队列；`api.py` 识别哨兵→推 `event: tool` SSE 帧；前端按 call_id 建/更新卡片。
- `tool_view.READ_TOOLS` 补 `read_text_file`/`read_image_file`/`read_multiple_files`。

**前端（Pet.vue）：**
- 设置页加"允许的工具"勾选区：候选来自 `endpoints.tools()` 全量工具，带搜索框；勾选写入 `cfg.tools_whitelist`，保存走 `updatePetConfig`。空选=用默认白名单。
- 消息区工具气泡由简陋的 `m.tool.name` 文本改为 `<ToolCard :trace="m.tool" />`（与聊天页同组件）；`pumpSse` 处理 `evt.tool` 的 `tool_call`（建 trace）/ `tool_result`（按 call_id 原地更新 status/preview/view）。修复了原处理器引用未定义 `_uid` 的隐藏 bug。
- i18n zh/en 加 5 个 key；加工具勾选区样式。

**安全提示已写入 UI 文案**：开放 `exec_command` 等工具会赋予桌宠对应能力；桌宠工具调用绕过 ToolSecurityGate（只受全局 WORKSPACE_DIR 约束，默认空=不限制）。

**验证：** 后端 pet 相关 181 例 + 前端 673 例全过；新增 config roundtrip、_allowed_tools、SSE tool 帧、tool_view 映射测试；真实 SQLite 验证旧库迁移 + 默认白名单 17 项。

**教训：** ① 前端有 handler 不代表后端有事件源——本次发现 Pet.vue 早有 `evt.tool` 处理却是死代码（且引用未定义变量），补齐后端 SSE 后才真正生效；② 事件沿现有队列用哨兵透传，可避免改动多层函数签名（兼容测试桩）；③ 配置化白名单要保留"空=默认"语义，兼顾旧库与向后兼容。

---

## 150. Skydive 2.x 真实桌面链路多轮缺陷、并发死锁与安全旁路修复（2026-12-12 → 2026-12-23，桌宠 / Skydive）

**现象：** Skydive 2.0/2.1 在单元测试大量通过的情况下，真机联调与严格代码审查先后暴露出：语音指令被吞或首次中间转写卡死、白名单/无障碍/浏览器识别集体失效、`auto_execute=False` 仍执行按键、WS 绕过 HTTP 鉴权与 `pause` 队头阻塞、无授权区域时非法坐标打崩执行与验证层、部分流式超时被误当作正常收尾、暂停后高频 `mouseMoved` 缺节流、多处静默吞异常以及隐藏的 `NameError`。

**根因：**
1. **跨模块契约漂移（Mock 掩盖）**：`WindowDetector` 返回 `(title, app)`，而 `skydive_runtime` 多处按 `(app, title)` 解包，单测全部 mock 成 `("Google Chrome", "Docs")`，导致隐私白名单反向失效、macOS AX PID 全拒、CDP 浏览器识别漏判。
2. **跨线程与锁重入缺陷**：语音 `ws_handler` 在 `asyncio.to_thread` 工作线程回调 `_on_partial`/`_on_final`，直接调 `asyncio.get_running_loop()` 并吞掉 `RuntimeError` 导致指令静默丢失；2.1.1 在非重入 `threading.Lock` 持锁的 `feed_audio()` 中同步触发 `_on_partial()` 再次加锁导致确定性死锁；`set_goal()` 调用 `bump_generation()` 误杀当前语音任务。
3. **多入口安全守卫不统一（Fail-Open 旁路）**：`fast_path` 提前返回绕过审批/风险/白名单；HTTP 中间件不拦截 WebSocket 且 WS `instruction`/`approve` 漏调权限校验并阻塞接收循环；`pause` 分散在 HTTP / WS / 语音 / 接管 4 个入口各自漏停 `takeover`；`_dispatch_action` 在 `live_window is None` 时跳过二次隐私校验；`privacy.py` 在未配置 `allowed_region` 时提前返回导致非法坐标直穿 `int(...)`。
4. **异步边界、资源回收与阈值问题**：流式快路径在 `wait`/重采 `proposal_af` 后漏检 `is_generation_current(gen)`；半途 `TimeoutError` 未标记 `timed_out` 与审计；`command_stream` 仅裁剪终态且部分路径残留 `payload`/`delta_buffer`；后台 `create_task` 缺少异常回收回调；`verifier.py` 默认阈值过松，角落闪烁或 1.0–1.4 抗锯齿抖动易伪造 `verified=True`。
5. **代码卫生与隐藏 `NameError`**：`primitives.py` 缺失顶层 `import time`（`Type` 聚焦后 `time.sleep(0.08)` 必崩）；`native_capture.py::capture_fresh_once()` 异常分支残留 `if self._proc is proc:`；`primitives.py`/`takeover.py`/`native_capture.py` 存在多处无日志宽泛 `except Exception: pass/return`。
6. **过度设计返工**：`executors/accessibility.py`（1,325 行）与 `executors/browser.py`（300 行）反复暴露 PID fail-open、Windows COM 线程初始化、视口坐标偏移与标签页歧义后，按产品收敛决策整块移除，统一回到真实键鼠 + 虚拟光标。

**修复（提交 `4ce7f438` → `b2dca79d`）：**
- **清理已弃用执行器与脚本**：删除 `executors/accessibility.py`、`executors/browser.py` 与 `scripts/audit_skydive.py`，全仓扫描源码零残留引用。
- **单入口与 Fail-Closed 加固**：
  - `action_executor.py`：物理动作强制读取 `live_window`，启用隐私守卫且窗口未知时返回 `cancelled`（`[LIVE_WINDOW_UNVERIFIED]`）。
  - `privacy.py` / `fast_executor.py` / `verifier.py`：将坐标合法性校验（缺配对、`bool`、非有限数、非数值 → `INVALID_COORDS`）前移到 `allowed_region` 判断之前，并防护 `int(...)` 强转；收紧 `title_only_change` 至 `global_diff < 1.5 and local_diff < 1.5`，指定坐标点击要求 `local_diff >= 4.0 or global_diff >= 2.5`。
- **并发世代、超时、内存与节流**：
  - `fast_executor.py`：补齐 `call_tool` / `needs_confirm` 重采 `proposal_af` 后的 `is_generation_current(gen)` 复核；部分执行超时记录 `stream_timeout` 审计、推送 `command_cancelled` 并在返回值附带 `timed_out=True` / `timeout_reason`。
  - `command_stream.py`：新增 `_clear_terminal_payload_locked()` 在全部终态清空 `payload` 与 `delta_buffer`；`_prune_commands_locked()` 淘汰终态后继续按最旧非执行中记录裁至 256（硬上限 512）。
  - `orchestrator.py`：后台 `dual_llm.aclose` 与 `_probe_server_context_limit` 挂强引用及 `_log_bg_task_error` done-callback 回收异常。
  - `takeover.py`：EventTap 已由早期单消费线程 + 有界 `Queue(64)` 承接，本次补充 `pause_mode=True` 下 `kCGEventMouseMoved` 的 `0.10s` 节流（首帧 0ms 直通）。
- **日志卫生与 `NameError` 修复**：修复 `primitives.py` 顶层 `import time`（及 `typing.List`）与 `native_capture.py::capture_fresh_once()` 残留 `self._proc is proc`；为 `primitives.py` / `takeover.py` / `native_capture.py` 的无日志宽泛 `except` 补上 `logger.debug(...)`（AST 复检：`primitives.py`/`native_capture.py` 0 处静默，`takeover.py` 仅余 5 处刻意设计的边界分支）。
- **配套过期测试同步**：`test_pet_mic_listener.py` 断言与防截断默认 `0.8s` 对齐；`petDockHtml.spec.js` 显式设置 `localStorage.pet_display_mode = 'both'`。

**验证：**
- `py_compile`：9 个改动后的 `skydive_runtime` 模块全部通过。
- 前端 Vitest：`petDockHtml.spec.js` **1 passed**。
- 后端 Pytest（`HOME=/tmp/cortex_test_home /opt/anaconda3/envs/ai_backend/bin/pytest`）：
  - `takeover.py` 补日志后重跑：`test_skydive_brutal_regressions.py`（24，含新增 7 条回归）+ `test_command_stream.py`（3）+ `test_skydive_v2_runtime.py`（72）→ **99 passed**；
  - 同批首轮（`takeover.py` 补日志前）通过：`test_pet_mic_listener.py`（25）、`test_skydive_miniskydive_ports.py`（22）、`test_input_controller.py`（24）、`test_skydive_spec_replication.py`（5）→ **76 passed**。

**教训：** ① 所有动作（含 `fast_path` 与审批后路径）必须收口到单一安全网关，缺信息一律 fail-closed；② 至少保留真实 `WindowDetector` 格式、真实 `feed_audio()` 线程与真实 `WS + API Key` 三类非 Mock 边界集成测试；③ 每次 `await` 与帧重采后都要复核世代号，后台任务与静默 `except` 必须有可观测回收。详见 [`docs/CONVENTIONS.md`](../CONVENTIONS.md)。
