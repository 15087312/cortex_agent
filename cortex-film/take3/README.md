# Cortex Agent《漏掉的那一行》

[4K 成片](../export/code/Cortex-Coding-4K.mp4) · [1080p 成片](../export/code/Cortex-Coding-1080p.mp4) · [分享版](../export/code/Cortex-Coding-Share.mp4) · [封面](../export/code/Cortex-Cover.jpg) · [实测报告](../export/code/Cortex-Report.html)

48 秒，30 fps，沿用《最后一步》的白鹿、薄荷绿光纤、玻璃分层、红色故障转场和原有配乐。影片用真实编程任务串联镜头。主张是修复后主动验证回归用例能否捕捉旧错误。片中审批按钮取自会话截图，指针、标线、数字和三维部分由程序绘制。

## 画面依据

| 时间 | 画面 | 素材或核验记录 |
| --- | --- | --- |
| 00–08 秒 | 11 项通过，真实工具名却空白 | original.log、compare.json、frames/original.png |
| 08–16 秒 | 接到任务 | two.txt、frames/two-type*.png |
| 16–22.5 秒 | 核对测试数据和接口字段 | frames/two-s123.png、Tools.spec.js、tool_manager.py |
| 22.5–30 秒 | 补读 tool，秒转毫秒 | Cortex-fix.patch |
| 30–34 秒 | 审批与测试 | frames/two-review13.png、new.log |
| 34–40 秒 | 逐一撤回并复测 | regression.log、regression-time.log、counter.log |
| 40–48 秒 | 原后端上的修复验证，前端测试通过 | frames/fixed.png、compare.json、all-final.log |

[验收压缩包](../export/code/Cortex-Evidence.zip) 中包含两个分别基于原始工程的补丁。原始补丁由 Cortex 生成。审校版来自独立复核，缩小了时间转换范围，另附测试。二者均未应用到主项目。

## 重出影片

在当前 Mac 的 cortex-film 目录执行。原始画面保留在 work/code/frames 下，音乐为 work/full.wav。重出片无需重新发起模型调用。

```sh
./take3/make.sh still 3.2 10.2 18.6 31.7 38.6 42.8
./take3/make.sh 1920 3 fast
./take3/make.sh 3840 2 veryfast
./take3/cover.sh
./take3/verify.sh 1080p
./take3/verify.sh 4K
```

剪辑和调度在 coding.h，镜头取景在 lens.h，实测值在 facts.h。三维渲染复用 src/stage.metal 与 work/keys.bin。独立验收脚本 CortexCheck.spec.js 在副本的 frontend/src/pages 下运行，使用 TZ=Asia/Shanghai。compare.mjs 同时访问两个前端的工具页，校验两端获取相同的后端事件及最终的表格文本。
