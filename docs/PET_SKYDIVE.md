# 桌宠桌面协同与指引（Skydive）

在桌宠悬浮窗（`frontend/pet/index.html`）或 V2 HTTP API 中启动 Skydive 会话后，桌宠可结合主屏视觉理解与全屏透明覆盖层，直接接管键鼠执行桌面任务（默认 `drive` 模式），或切换为仅标注不操作的虚拟指针指引（`guide` 模式）与干跑演练（`dry_run` 模式）。

## 当前行为

- **默认 `drive` 接管模式**：V2 `/session/start` 默认 `mode: "drive"`，支持真实鼠标移动/点击/拖拽/滚轮与键盘输入（点击前带 60ms 虚拟光标滑行与异步光圈反馈）。同时支持 `guide`（仅虚拟指针与圈注，不触发物理键鼠）、`dry_run`（只规划不执行）与 `background`；传入非法模式返回 `422`。
- **默认全部非隐私应用可用**：`allowed_apps` 默认为空数组，表示允许所有非隐私保护应用；`allowed_region` 与 `allowed_region_ratio` 默认为 `null`（覆盖整个主屏）。内置隐私黑名单（密码管理器、支付、系统设置等）、前台窗口强校验（fail-closed）与高风险审批仍强制生效。
- **Esc 紧急暂停**：执行过程中按 `Esc` 键可立即暂停会话并取消在途动作；常规鼠标移动或普通按键不再触发自动暂停，避免误打断连续操作。
- **全双工加速与预测复用**：默认开启异步首轮慢规划（`async_initial_plan=True`，只读 KV 快照不阻塞首动作）、Partial 热帧缓存与只读推测预规划（`enable_speculative_partial=True`，5 道门禁校验后复用并统一经安全网关派发）、以及执行期异步慢脑护航（`enable_async_critic=True`）。
- **实时性说明**：会话期间后端在本机持续采集主屏帧并做变化检测（活跃约 120–220ms、普通约 600ms），但**不是连续视频流**，也不会把实时画面传给前端页面。处理指令时取最新高清单帧（或复用有效热帧）交给配置的视觉模型分析；覆盖层通过 SSE 实时接收虚拟指针与圈注指令，桌宠状态与审批请求通过 WebSocket 推送。
- **可操作范围**：当前仅支持主屏和当前前台窗口；后台窗口及其他显示器不会被采集或直接操作。

## 使用前

- 已安装项目的环境可用 `python -m pip install -e '.[skydive]'` 补齐桌面依赖。使用编译版前端时在 `frontend` 目录运行 `npm run build`，然后重启本机服务。桌面会话由单个后端进程持有，使用单 worker。
- 开启桌宠和工具调用。自定义工具列表需要保留 `understand_screen`。普通聊天和常开麦克风不会触发本模块。
- 在系统设置中配置支持图片输入的视觉模型。沿用项目的 `VISION_API_URL`、`VISION_API_KEY`、`VISION_API_MODEL` 和默认回退设置。口述使用桌宠原有的录音转写、声纹校验和语音识别配置。
- macOS 需要**屏幕录制**权限（用于采集主屏）与**辅助功能**权限（`drive` 模式执行真实键鼠及监听 `Esc` 紧急暂停）；Windows 需要能检测前台窗口。无法确认前台应用时会按 fail-closed 原则拒绝采集或跳过执行。

## 安全边界

主屏截图和任务会交给配置的视觉服务，请先隐藏敏感信息。隐私保护应用即使位于前台也不会进入帧缓冲或模型。所有物理执行动作（含推测预规划命中后的步骤）均强制经过统一安全网关：隐私黑名单、前台窗口身份核验、区域边界校验、Esc 世代校验，以及高风险操作二次确认（通过 `/v2/session/approve` 审批后才执行）。

## 接入与兼容

沿用桌宠路由、语音、气泡、截图守护进程、ImageAnalyzer、WindowDetector 与覆盖层。操作会话独立于聊天工具白名单，不会向普通聊天添加键鼠能力。主应用的 API 日志会隐藏本组请求和响应正文。

前端代理路径加 `/api` 前缀。旧版 V1 `/stream/pet/skydive/start|step|stop` 接口保留兼容，新功能统一使用 V2 接口：

- `GET /stream/pet/skydive/v2/session/status` — 查询实时会话快照、任务拆解进度（`task_plan`）、全链路延迟统计（`timing_stats`）、KV/持久记忆状态与审计日志。
- `POST /stream/pet/skydive/v2/session/start` — 启动会话；默认 `mode: "drive"`（可选 `guide` / `dry_run` / `background`），默认 `allowed_apps: []`、`allowed_region: null`、`allowed_region_ratio: null`，支持 `auto_execute`、`auto_run_goal`。
- `POST /stream/pet/skydive/v2/session/instruction` — 下发桌面操作或指引指令（支持本地零模型控制词、热帧/推测预规划命中与流式视觉规划）。
- `POST /stream/pet/skydive/v2/session/mode|pause|resume|approve|stop|reset-context` — 切换控制模式、暂停/恢复、审批高风险动作、统一停机与重置上下文。
- `GET /stream/pet/skydive/v2/memory/recall` — 查询当前目标相关的持久技能/记忆召回结果。
- `POST /stream/pet/skydive/v2/exclude-regions`、`POST /stream/pet/skydive/v2/overlay` 与 `GET /stream/pet/skydive/overlay/stream`（SSE）— 仅限本机回环访问，供桌宠窗口上报排除区域与覆盖层接收虚拟指针/标注指令。
- `WS /stream/pet/skydive/ws` — 强制本机回环 + 本地会话 API Key 鉴权，推送会话状态、审批与 `watch_alert` 事件。
- `/stream/pet/skydive/v2/session/scope` 仍保留在服务端以兼容内部调用和测试，但悬浮窗与主页面不再展示授权应用/限制区域控件。

调研了 [Open Skydive](https://github.com/Anil-matcha/open-skydive)（MIT）和 [MiniSkydive](https://github.com/MiG-NJU/MiniSkydive)（Apache-2.0）。取用单步观察、执行后复查和中途打断的设计，未移植这两个项目的源码。与 [OpenAI Skydive](https://openai.com/zh-Hans-CN/index/meet-skydive/) 的连续实时视频不同，当前为按指令截屏分析与覆盖层实时标注。

- **已知边界**：macOS `ScreenCaptureKit` 高频采集、SenseVoice 流式 ASR 真机延迟与 Retina 多屏实机指向精度仍在真机基准阶段；当前定位与操作仅覆盖主屏。
