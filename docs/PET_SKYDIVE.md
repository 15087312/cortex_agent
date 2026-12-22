# 桌宠虚拟指针指引（Skydive）

在桌宠悬浮窗（`frontend/pet/index.html`）选择「虚拟指针 Guide」，输入或口述“指出运行按钮的位置”，桌宠会通过全屏透明覆盖层画出虚拟指针、红圈/蓝圈和说明文字。该模式**只观察和标注，不会移动真实鼠标、点击或输入**。

主桌宠页面已移除「桌面操作」Tab；后台操作（`background`）、接管操作（`drive`）等模式不再对界面和 V2 HTTP API 开放。

## 当前行为

- **默认全部应用可用**：不再提供逐个应用授权界面；`allowed_apps` 默认为空数组，表示允许所有非隐私保护应用。内置隐私黑名单（密码管理器、支付、系统设置等）和风险确认仍会拦截敏感窗口。
- **屏幕区域限制已关闭**：不再提供授权区域/区域限制界面；`allowed_region` 与 `allowed_region_ratio` 默认为 `null`，观察和指引范围为整个主屏。
- **仅虚拟指针模式**：指令通道只保留「虚拟指针 Guide」与普通「对话 Chat」。V2 `/session/start`、`/session/mode` 传入 `guide` 以外的模式会返回 `422`。
- **实时性说明**：会话期间后端在本机持续采集主屏帧并做变化检测（活跃约 120–220ms、普通约 600ms），但**不是连续视频流**，也不会把实时画面传给前端页面。处理一条指令时才取最新高清单帧/近期变化拼图发送给配置的视觉模型分析；覆盖层通过 SSE 实时接收虚拟指针与圈注指令，桌宠状态通过 WebSocket 推送。
- **可操作范围**：虚拟指针模式不会真正操作任何应用或页面，只指出位置并说明。仅支持主屏和当前前台窗口；后台窗口、其他显示器不会被采集或指向。

## 使用前

- 已安装项目的环境可用 `python -m pip install -e '.[skydive]'` 补齐桌面依赖。使用编译版前端时在 `frontend` 目录运行 `npm run build`，然后重启本机服务。桌面会话由单个后端进程持有，使用单 worker。
- 开启桌宠和工具调用。自定义工具列表需要保留 `understand_screen`。普通聊天和常开麦克风不会触发本模块。
- 在系统设置中配置支持图片输入的视觉模型。沿用项目的 `VISION_API_URL`、`VISION_API_KEY`、`VISION_API_MODEL` 和默认回退设置。口述使用桌宠原有的手动录音转写、声纹校验和语音识别配置。
- macOS 需要屏幕录制权限（用于采集主屏）；Windows 需要能检测前台窗口。当前只对主屏定位，无法确认前台应用时会拒绝采集或跳过指引。

## 安全边界

主屏截图和任务会交给配置的视觉服务，请先隐藏敏感信息。隐私保护应用即使被前台窗口使用也不会进入帧缓冲或模型。高风险操作（若未来重新开放真实操作模式）仍需二次确认；当前 `guide` 模式不发起任何物理键鼠动作。

## 接入与兼容

沿用桌宠路由、语音、气泡、截图守护进程、ImageAnalyzer、WindowDetector 与覆盖层。操作会话独立于聊天工具白名单，不会向普通聊天添加键鼠能力。主应用的 API 日志会隐藏本组请求和响应正文。

前端代理路径加 `/api` 前缀。旧版 V1 `/stream/pet/skydive/start|step|stop` 接口保留兼容，但产品界面只使用 V2 虚拟指针引导。

- `GET /stream/pet/skydive/v2/session/status` — 查询实时会话快照、视觉统计与审计日志。
- `POST /stream/pet/skydive/v2/session/start` — 启动会话；仅接受 `mode: "guide"`，默认 `allowed_apps: []`、`allowed_region: null`、`allowed_region_ratio: null`，支持 `auto_execute`、`auto_run_goal`。
- `POST /stream/pet/skydive/v2/session/instruction` — 下发指引指令（支持本地零模型快速指令与视觉规划）。
- `POST /stream/pet/skydive/v2/session/mode|pause|resume|stop` — 模式仅允许 `guide`，并支持暂停、恢复与统一停机。
- `POST /stream/pet/skydive/v2/exclude-regions` 与 `GET /stream/pet/skydive/overlay/stream`（SSE）— 仅限本机回环访问，供桌宠窗口上报排除区域与覆盖层接收虚拟指针/标注指令。
- `WS /stream/pet/skydive/ws` — 强制本机回环 + 本地会话 API Key 鉴权，推送会话状态、审批与 `watch_alert` 事件。
- `/stream/pet/skydive/v2/session/scope` 仍保留在服务端以兼容内部调用和测试，但悬浮窗与主页面不再展示授权应用/限制区域控件。

调研了 [Open Skydive](https://github.com/Anil-matcha/open-skydive)（MIT）和 [MiniSkydive](https://github.com/MiG-NJU/MiniSkydive)（Apache-2.0）。取用单步观察、执行后复查和中途打断的设计，未移植这两个项目的源码。与 [OpenAI Skydive](https://openai.com/zh-Hans-CN/index/meet-skydive/) 的连续实时视频不同，当前为按指令截屏分析与覆盖层实时标注。

- **已知边界**：macOS `ScreenCaptureKit` 高频采集、SenseVoice 流式 ASR 真机延迟与 Retina 多屏实机指向精度仍在真机基准阶段；当前定位仅覆盖主屏。
