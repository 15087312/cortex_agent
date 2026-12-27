# Cortex Agent《海边放映夜》

成片在 `../export/live/`。分享版是 `Cortex-Agent-1080p.mp4`，高码率母版是 `Cortex-Agent-Live.mp4`。两份文件均为 96 秒，1920×1080，30 fps，内嵌画面字幕。独立的 `Cortex.zh.srt` 供编辑用。另存的 `Cortex-Client.mp4` 是主对话页面的连续静音录屏，包含等待、请求和侧窗切换。它只记录该标签页，不含独立页面和浮窗。海报的 HTML 文件内置了插图，双击小时数字可改时间。

## 拍摄内容

| 时间 | 画面 | 数据和操作 |
| --- | --- | --- |
| 00:00–00:19 | 海报、输入、Agent 分工 | 在真实聊天页提交任务，切到原版会话图谱。|
| 00:19–00:32 | 旧会话、记忆时间线、预算表 | 用同一条社团设备记录演示跨会话使用。|
| 00:32–00:59 | Risk 模式 | 真实下拉选择框切换模式。公开黑板和只读私聊侧窗分别请求独立的数据，两个模型核对了音响租金。|
| 00:59–01:06 | 角色提示词编排 | 打开编排页面，查看场地策划和预算审核两条人设。|
| 01:06–01:23 | 桌宠、文件、提醒、表情包和语音 | 本地模拟服务读入样例回信。项目的文件阅读卡片、浮窗、消息和播放器渲染内容。|
| 01:23–01:36 | 桌面操作和结果 | Skydive 的 Drive 控件提交目标。浏览器按模拟决策双击、输入和确认，把本片制作的海报从 19:00 改为 20:00。执行后将步骤送回模拟接口，原版页面读取并呈现记录。|

## 拍摄方法

在单独的输出目录构建仓库当前的 Vue 前端，由本机 HTTP 和 WebSocket 模拟接口提供样例会话、模型名、讨论、编排、记忆、操作决策和结果。没有连接生产模型、读取用户聊天记录、改动客户端源码或在用户桌面操作鼠标。画面由浏览器实际渲染的交互节点、流式回复和连续录制的桌宠窗口剪成，后期加了运镜、局部放大、光标指示、字幕和海面背景。原生 UI 的操作时长经过剪辑。影片展示的是剧本，不能用作真实模型成功率或性能的证明。

桌宠使用 `frontend/pet/index.html` 的 Hiyori。拍摄脚本把模拟接口返回的动作通过和 Qt 壳一致的 `__runPetAction` 入口传给生产页面。气泡经 last-reply 轮询出现。网页时钟按 30 fps 前进，整段浮窗保留了原始动作速度。片中浮窗和海报分开采集、后期合成。弹窗旁白与聊天语音分开处理，项目没有给这条语音提供逐音素口型。语音合成用项目的 Qwen3-TTS MLX，本片音乐是专门生成的 Sound 原创器乐。

## 本机复现

下面命令从仓库根目录执行。构建依赖当前 Mac 上的 Xcode、Metal、Chrome、前端依赖、FFmpeg、Anaconda 及项目已有的本地 TTS 环境。保留现成的 work/live、audio 文件即可只做后期。

```bash
cd cortex-film
bash take2/render.sh
bash take2/package.sh
work/live/film 99
sips -s format jpeg -s formatOptions 95 work/live/check-99.png --out export/live/Cortex-Cover.jpg
```

要重拍，在运行上面的命令前先在项目根目录执行下面的命令。重新采集会改变客户端时间戳和桌宠随机待机动作，建议先备份 work/live。服务器只绑定本机 18937 端口。

```bash
set -e
(cd frontend && npm run build -- --outDir ../cortex-film/work/live/client)
.venv311/bin/python cortex-film/take2/voice.py
cd cortex-film
mkdir -p work/live export/live
python take2/art.py
python -u take2/mock.py > work/live/mock.log 2>&1 &
film_server=$!
trap 'kill "$film_server" 2>/dev/null || true' EXIT
sleep 1
node take2/shoot.mjs
node take2/pet.mjs 0
python take2/mix.py
bash take2/review.sh
```

`mock.py` 保存示例数据，`shoot.mjs` 控制客户端操作顺序，`pet.mjs` 独立拍摄浮窗，`mix.py` 控制旁白和字幕时间，`film.mm` 控制剪辑。修改剧本后需检查裁切位置与音频起止点。语音脚本会复用已存在的同名 WAV。
