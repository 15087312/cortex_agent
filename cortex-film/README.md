# Cortex Agent《最后一步》

回归测试跑到最后，连接突然中断。镜头倒回用户发出指令的瞬间，跟随一次登录超时修复，看到三个层级的智能体如何协作，最后从第 87 条事件接回测试结果。

## 成片

[4K 横版](export/Cortex-Agent-4K.mp4) 和 [1080p 横版](export/Cortex-Agent-1080p.mp4) 均为 48 秒。[竖版](export/Cortex-Agent-Vertical.mp4) 为 28 秒，独立构图，适合手机观看。[横版封面](export/Cortex-Agent-Cover.jpg) 与 [竖版封面](export/Cortex-Agent-Vertical-Cover.jpg) 均取自白鹿登场的三维镜头。

三版均为 30 fps、H.264、BT.709、AAC 48 kHz 双声道。全片用中文动效文字叙事，无旁白。原创配乐和音效由 Sound 生成。剪辑时按画面重新安排了断线、输入、点击和重连音效。

## 镜头和依据

| 横版时间 | 画面 | 依据 |
| --- | --- | --- |
| 0–12 秒 | 测试、断线、白鹿亮相 | [项目图标](../frontend/public/icon.png) |
| 12–16 秒 | 输入任务 | [前端测试夹具](../frontend/e2e/spa-fixtures.js) |
| 16–22.5 秒 | 总指挥、代码主管、实现与审查及测试专家 | [角色配置](../config/prompts/roles.yaml) |
| 22.5–26 秒 | 145 个工具中默认加载 22 个核心工具 | [离线报告 v2 第 1 项](../evals/reports/latest.md) |
| 26–30 秒 | 大输出归档后，进入上下文的字符数从 82,013 降至 7,274，减少 91.13% | [同一报告第 3 项](../evals/reports/latest.md) |
| 30–34 秒 | 人工审批动画 | [前端审批组件](../frontend/src/components/ChatMessage.vue) |
| 34–40 秒 | 重连后从 Last-Event-ID 补发遗漏的持久化事件 | [SSE 实现](../modules/thinking/api_stream.py) |
| 40–48 秒 | 回归测试结果、仓库地址 | [演示脚本](src/capture.mjs) 和 [项目说明](../README.md) |

取景使用项目编译后的 Web 前端，包含虚构的登录超时示例、事件编号和 12 项测试结果。角色分工、审批和重连以动画演绎。片中百分比只描述指定离线样本中工具输出的上下文占用变化。

## 修改和重新导出

在当前 Mac 上进入本目录，执行 `bash rebuild.sh` 会重新生成并覆盖本目录下的导出文件。依赖 macOS、Metal、Xcode 命令行工具、Node.js、GSAP 3.13、带 NumPy 和 SciPy 的 Python、FFmpeg 和 FFprobe。重新渲染直接读取 assets 里的界面素材及本地 audio 目录里的原始音频，无需连接后端。

- 在 [横版文案](src/type.h) 和 [竖版文案](src/portrait.h) 修改字幕与版式。
- 在 [动画时间轴](src/motion.cjs) 调整动效。光纤、玻璃白鹿、三层结构和工具阵列使用 [Metal 着色器](src/stage.metal) 绘制。
- 在 [混音脚本](src/mix.py) 修改音效入点。竖版在第 16 秒切入横版的第 36 秒乐段。
- 要重新取景，在项目已有前端构建产物、Playwright 及 Chrome 的环境中执行 `node src/capture.mjs`。脚本使用本地路由和演示数据。
- `bash src/check.sh` 可检查所有导出视频的解码、时长、帧数和响度。
