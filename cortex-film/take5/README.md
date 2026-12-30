# Cortex《一句话之后》制作工程

[横版封面](../assets/iris-cover.jpg) · 94 秒。片中「白鹿清单」是用来验证跨会话记忆和桌面操作的交接单名称。

从 cortex-film 目录运行。当前剪辑依赖本机 work/final、work/recall、work/iris 中的原始录制和声音。原始素材以及导出文件未加入版本库。交付文件清单、测试边界及素材说明见 export/iris/README.md。

## 重建成片

使用本机 ai_backend Python、FFmpeg、Xcode 命令行工具和 Metal。保留已有原始素材时，无需重开 Cortex、控制桌面或请求外部模型。

    python take5/track.py
    bash take5/video.sh
    ffmpeg -y -i work/iris/picture.mp4 -vf scale=1920:1080:flags=lanczos -c:v libx264 -preset veryfast -crf 15 -pix_fmt yuv420p -color_primaries bt709 -color_trc bt709 -colorspace bt709 -movflags +faststart work/iris/picture-hd.mp4
    python take5/mix.py
    bash take5/mux.sh
    bash take5/qc.sh

通过 bash take5/preview.sh 7.9 33.4 49.2 57.1 74.8 80.1 83.8 检查指定时间点。build.py 从项目通用渲染器和材质函数生成本片的编译单元，scene.h 管理镜头，optics.in 和 kernel.in 控制光效。

## 拍摄脚本

runtime.py、mem_runtime.py 和浏览器脚本是录制专用工具。它们使用单独的用户目录，部分步骤会真实请求模型或修改测试实例的角色设定。drive.py 会在 Finder 中实际移动鼠标和发送按键，并校验窗口和屏幕大小。一般调色、剪辑和混音不涉及这些步骤。语音备选和原始音频留在工作目录，混音使用的镜次见 mix.py。
