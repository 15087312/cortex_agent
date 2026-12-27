# Cortex Agent《从一句话开始》

成片为 88 秒，1080p，30 fps，带中文旁白、桌宠语音、配乐和音效。评审上线方案贯穿四段产品体验。

| 时间 | 内容 |
| --- | --- |
| 00:04 | Agent 模式。用户给一句目标，总指挥、主管和专家分别拆解、核对、验收并交付建议。 |
| 00:16 | 角色提示词。用三段示例表现各角色不同的职责和决策方式。 |
| 00:23 | 长期记忆。新会话读取历史事件、当前有效的约定和未完成交接。 |
| 00:30 | Risk 模式。DeepSeek、Qwen 和 Gemini 公开讨论，通过双人私聊进一步核对证据，最后提交正式答复。模型分配及消息内容为演示。 |
| 00:47 | Live2D 桌宠。演绎已开启的主动探索，查看视频演示画面与本地笔记，再展示弹窗、模型触发的动作、会话表情包和语音。 |
| 01:06 | 桌面操作。演绎口述指令、鼠标打开文件与 Esc 暂停。 |

Agent 会话镜头使用仓库前端与本地演示数据。桌宠动作画面来自仓库自带的 Live2D 角色，录制脚本按时间触发动作与表情。其余标注为“情境演示”的内容经过动画重现。旁白和桌宠语音由本机中文语音合成，配乐与音效从此工程已有的原创 Sound 素材重新剪辑。演示未运行真实多模型任务，未执行真实桌面操作。

主要素材和可编辑文件

- [影片文案和镜头布局](src/product.h)
- [三维背景和光效](src/stage.metal)
- [中文语音和混音](src/product_audio.py)
- [产品界面与角色捕获脚本](src/capture_product.mjs)
- [视频导出脚本](src/render_product.sh)

在本目录运行 `bash src/render_product.sh`。所需环境包括 macOS、Metal、Xcode 命令行工具、FFmpeg，以及带 NumPy 和 SciPy 的 Python。已有取景素材随制作工程保存。需要重新录制时，可在有前端编译产物和 Chrome 的机器上运行 `node src/capture_product.mjs`。

功能出处可查阅 [Risk 模式架构](../docs/RISK_MODE_ARCHITECTURE.md)、[三层记忆设计](../docs/THREE_LAYER_MEMORY_DESIGN.md)、[角色提示词配置](../config/prompts/roles.yaml)、[桌宠互动工具](../infra/tool_manager/tools/pet_interaction_tools.py)和[桌面操作说明](../docs/PET_SKYDIVE.md)。
