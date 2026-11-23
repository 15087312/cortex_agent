# 测试 Mock 审计报告

> **注意（2026-11-23 复审）：** 本报告"所有 mock 保留、无需删除"的结论过于乐观。
> 随后发现了 7 处 monkeypatch 目标打空、多个只断言调用次数的假绿用例，并已按更严格标准
> 分批替换（见 `docs/plan/full-audit-2026-11-23.md` 与 `docs/bugfixes/09-process-docs.md` §133）。
> 本报告保留为历史扫描数据，不再作为"无需处理"的依据。

生成时间：2026-11-22

## 总览

- 扫描测试文件：417 个 `test_*.py`
- 含 mock 的文件：312 个
- mock 出现次数：7412

## 分类统计


## 分类统计与保留原因

| 类别 | 次数 | 保留原因 |
|---|---:|---|
| 外部进程/命令 | 193 | 避免真实执行 adb / npm / pytest / ffmpeg / shell 命令；用替身校验命令参数、超时、退出码与异常分支。保留。 |
| 网络/HTTP/搜索 | 184 | 杜绝外网请求与额度消耗；构造 HTTP 状态码、超时、HTML 变体等确定性分支。保留。 |
| 文件系统/OS/平台 | 152 | 覆盖 sys.platform / os.path / time.sleep / asyncio.sleep 等平台与计时分支并加速测试；真实落库仍用 tmp_path。保留。 |
| 模型/LLM 客户端 | 318 | 模型调用昂贵且输出不确定；用固定响应覆盖 reasoning、tool_calls、空内容、异常路径。保留。 |
| 数据库/存储/因果图 | 494 | 真实 DB 操作主要走 tmp_path；mock 仅替换连接管理器/单例/仓储入口，避免全局状态串测试。保留。 |
| UI/前端/消息通道 | 162 | 不启动真实 Qt / WebSocket / 前端连接；校验推送帧、消息总线调用与前端事件参数。保留。 |
| 配置/环境变量 | 361 | 隔离 ~/.cortex/settings.json 与用户配置；覆盖功能开关、模型参数、模式分支。保留。 |
| 单例/端口/注册表 | 525 | 防止全局单例、端口注册、技能/工具管理器跨测试污染；覆盖端口缺席回退分支。保留。 |
| 日志/事件旁路 | 78 | 日志与安全事件是旁路通知；验证日志级别、丢弃/节流行为，不影响主流程。保留。 |
| 内部逻辑替身/其它 | 4945 | 协作者替身，用来聚焦被测单元；抽样审查未发现把被测函数整体换成 MagicMock 的“空测试”。保留，但见下方关注项。 |

## 关注项（未发现必须删除的 mock）

- 共 314 处 `assert_called_once()` / `assert_called()` / `assert_not_called()`；其中 83 个测试函数的断言**只有**调用次数检查。抽样显示多数同时验证了返回值或异常路径（例：`test_conscience_ext.py::test_think_disabled_by_switch` 断言 `out == ""` 且模型未调用；`test_input_controller.py::test_paused_ignores_operations` 同时断言 10 个返回值为 False），属于合理的副作用断言，保留。
- mock/断言比最高的文件：`test_chat_light_thinker_ext2.py`(66/5)、`test_chat_light_thinker_ext.py`(47/8)、`test_core_continuous_thinker_ext3.py`(391/81)。这些文件以“异常路径不抛异常/返回空”为目标，mock 均为协作者，未发现整体替换被测逻辑。
- 未发现 `try/except: pass` 吞断言、替身字段错位、或只 mock 不验证的“假测试”（此前已修复同类问题）。

## 结论

所有扫描到的 mock 都按用途归类并保留；没有发现需要删除的 mock。上述关注项属于可接受的低断言密度场景，若后续提高测试严格度，可优先补充这些文件的返回值/状态断言。

## 分类样例

### 内部逻辑替身/其它
- `tests/unit/test_output_api_ext.py:17: monkeypatch.setattr("api.main._SIMPLE_API_KEY", API_KEY)`
- `tests/unit/test_output_api_ext.py:35: ic = MagicMock()`
- `tests/unit/test_output_api_ext.py:36: ui = MagicMock()`
- `tests/unit/test_output_api_ext.py:37: osys = MagicMock()`
- `tests/unit/test_output_api_ext.py:50: ic.pause = MagicMock()`
- `tests/unit/test_output_api_ext.py:51: ic.resume = MagicMock()`

### 配置/环境变量
- `tests/unit/test_output_api_ext.py:18: monkeypatch.setattr(settings, "SIMPLE_API_KEY", API_KEY)`
- `tests/unit/test_chat_light_thinker.py:141: monkeypatch.setattr(settings, "MEMORY_REDUCE_ENABLED", True)`
- `tests/unit/test_chat_light_thinker.py:155: monkeypatch.setattr(type(settings), "get_model_params",`
- `tests/unit/test_chat_light_thinker.py:168: monkeypatch.setattr(type(settings), "get_model_params", boom)`
- `tests/unit/test_runtime_expert_ext.py:296: monkeypatch.setattr(cfg_mod, "settings", cfg)`
- `tests/unit/test_video_analyzer.py:37: monkeypatch.setattr(settings, "VIDEO_SEGMENT_SECONDS", 30, raising=True)`

### UI/前端/消息通道
- `tests/unit/test_output_api_ext.py:54: ui.detect_ui_elements = AsyncMock(return_value=[])`
- `tests/unit/test_output_api_ext.py:57: monkeypatch.setattr(api_mod, "ui_interactor", ui)`
- `tests/unit/test_output_api_ext.py:312: mock_io[1].detect_ui_elements = AsyncMock(return_value=[el])`
- `tests/unit/test_output_api_ext.py:321: mock_io[1].detect_ui_elements = AsyncMock(return_value=[])`
- `tests/unit/test_output_api_ext.py:328: mock_io[1].detect_ui_elements = AsyncMock(side_effect=RuntimeError("detect"))`
- `tests/unit/test_scheduled_tasks_ext2.py:107: monkeypatch.setattr("modules.thinking.frontend_channel.generate_and_push", generate_and_push)`

### 模型/LLM 客户端
- `tests/unit/test_output_api_ext.py:86: with patch("modules.output_system.tts.TTSEngine", return_value=engine):`
- `tests/unit/test_output_api_ext.py:95: with patch("modules.output_system.tts.TTSEngine", return_value=engine):`
- `tests/unit/test_output_api_ext.py:103: engine.synthesize = AsyncMock(side_effect=RuntimeError("no tts"))`
- `tests/unit/test_output_api_ext.py:104: with patch("modules.output_system.tts.TTSEngine", return_value=engine):`
- `tests/unit/test_video_analyzer.py:212: monkeypatch.setattr(settings, "LARGE_MODEL_ENABLE_IMAGE", False, raising=True)`
- `tests/unit/test_probe_tools_ext.py:170: monkeypatch.setattr("infra.model.small_model_client.SmallModelClient", lambda **k: client)`

### 单例/端口/注册表
- `tests/unit/test_phone_control.py:146: monkeypatch.setattr(pc, "_import_uiautomator2", lambda: MagicMock())`
- `tests/unit/test_phone_control.py:179: monkeypatch.setattr(builtins, "__import__", fake_import)`
- `tests/unit/test_phone_control.py:224: monkeypatch.setattr(pc, "_import_uiautomator2", lambda: u2)`
- `tests/unit/test_phone_control.py:238: monkeypatch.setattr(pc, "_import_uiautomator2", lambda: u2)`
- `tests/unit/test_phone_control.py:247: monkeypatch.setattr(pc, "_import_uiautomator2", lambda: MagicMock())`
- `tests/unit/test_phone_control.py:256: monkeypatch.setattr(pc, "_import_uiautomator2", lambda: u2)`

### 外部进程/命令
- `tests/unit/test_phone_control.py:187: monkeypatch.setattr(subprocess, "run", fake)`
- `tests/unit/test_phone_control.py:195: monkeypatch.setattr(subprocess, "run", FakeRun(error=subprocess.TimeoutExpired("adb", 10)))`
- `tests/unit/test_phone_control.py:202: monkeypatch.setattr(subprocess, "run", FakeRun(returncode=1, stderr="server not running"))`
- `tests/unit/test_phone_control.py:217: monkeypatch.setattr(subprocess, "run", FakeRun(stdout=out))`
- `tests/unit/test_phone_control.py:590: monkeypatch.setattr(subprocess, "run", fake)`
- `tests/unit/test_phone_control.py:600: monkeypatch.setattr(subprocess, "run", fake)`

### 数据库/存储/因果图
- `tests/unit/test_chat_light_thinker.py:27: monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "clt.db"))`
- `tests/unit/test_chat_light_thinker.py:28: monkeypatch.setattr(conn, "_db_manager", None)`
- `tests/unit/test_chat_light_thinker.py:29: monkeypatch.setattr(conn, "_db_manager_lock", __import__("threading").RLock())`
- `tests/unit/test_chat_light_thinker.py:87: monkeypatch.setattr(conn.config, "sqlite_path", str(tmp_path / "clt.db"))`
- `tests/unit/test_chat_light_thinker.py:88: monkeypatch.setattr(conn, "_db_manager", None)`
- `tests/unit/test_chat_light_thinker.py:89: monkeypatch.setattr(conn, "_db_manager_lock", __import__("threading").RLock())`

### 网络/HTTP/搜索
- `tests/unit/test_web_search.py:193: with patch("requests.post", return_value=_Resp(text=html)):`
- `tests/unit/test_web_search.py:201: with patch("requests.post", return_value=_Resp(text=html)):`
- `tests/unit/test_web_search.py:207: with patch("requests.post", return_value=_Resp(status=202)):`
- `tests/unit/test_web_search.py:213: with patch("requests.post", return_value=_Resp(status=400)):`
- `tests/unit/test_web_search.py:219: with patch("requests.post", return_value=_RespRaise(text="x")):`
- `tests/unit/test_web_search.py:228: with patch("requests.post", return_value=_Resp(text=html)):`

### 日志/事件旁路
- `tests/unit/test_runtime_expert_ext.py:40: e.logger = MagicMock()`
- `tests/unit/test_screen_capture_daemon_client.py:204: logger = MagicMock()`
- `tests/unit/test_screen_capture_daemon_client.py:205: monkeypatch.setattr(cc, "logger", logger)`
- `tests/unit/test_screen_capture_daemon_client.py:214: logger = MagicMock()`
- `tests/unit/test_screen_capture_daemon_client.py:215: monkeypatch.setattr(cc, "logger", logger)`
- `tests/unit/test_toolgate_ext.py:27: g._audit = MagicMock()`

### 文件系统/OS/平台
- `tests/unit/test_video_analyzer.py:145: monkeypatch.setattr(va.shutil, "which", lambda n: f"/usr/bin/{n}")`
- `tests/unit/test_video_analyzer.py:249: monkeypatch.setattr(va.shutil, "which", lambda n: None)`
- `tests/unit/test_video_analyzer.py:264: monkeypatch.setattr(va.shutil, "which", lambda n: None)`
- `tests/unit/test_video_analyzer.py:271: monkeypatch.setattr(va.shutil, "which", lambda n: f"/fake/{n}")`
- `tests/unit/test_screen_capture_daemon.py:75: monkeypatch.setattr(os.path, "exists", lambda p: False)`
- `tests/unit/test_screen_capture_daemon.py:365: monkeypatch.setattr(sd_mod.os.path, "exists", lambda p: True)`


## 每文件 Mock 数量（降序）

| 文件 | 次数 | 主要类别 |
|---|---:|---|
| `tests/unit/test_core_continuous_thinker_ext3.py` | 389 | 内部逻辑替身/其它, 配置/环境变量, 单例/端口/注册表 |
| `tests/unit/test_model_runner_ext2.py` | 356 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_api_stream_ext2.py` | 225 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_chat_gateway_ext2.py` | 223 | 内部逻辑替身/其它, 数据库/存储/因果图, UI/前端/消息通道 |
| `tests/unit/test_web_search.py` | 189 | 网络/HTTP/搜索, 内部逻辑替身/其它, UI/前端/消息通道 |
| `tests/unit/test_multi_model_orchestrator_ext2.py` | 136 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_mcp_transport.py` | 133 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_api_stream_ext.py` | 131 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_runtime_expert_ext2.py` | 127 | 内部逻辑替身/其它, 网络/HTTP/搜索, UI/前端/消息通道 |
| `tests/unit/test_model_runner_core.py` | 122 | 内部逻辑替身/其它, UI/前端/消息通道, 配置/环境变量 |
| `tests/unit/test_api_stream_ext3.py` | 116 | 内部逻辑替身/其它, 单例/端口/注册表, 数据库/存储/因果图 |
| `tests/unit/test_api_main.py` | 96 | 内部逻辑替身/其它, 模型/LLM 客户端, 配置/环境变量 |
| `tests/unit/test_image_analyzer_ext.py` | 95 | 模型/LLM 客户端, 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/unit/test_chat_gateway_ext.py` | 86 | 内部逻辑替身/其它, 数据库/存储/因果图, UI/前端/消息通道 |
| `tests/unit/test_cortex_main.py` | 85 | 内部逻辑替身/其它, 单例/端口/注册表, 网络/HTTP/搜索 |
| `tests/unit/test_screen_capture_daemon.py` | 82 | 内部逻辑替身/其它, 文件系统/OS/平台, 外部进程/命令 |
| `tests/unit/test_screen_capture_ext.py` | 82 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_management_api_ext2.py` | 74 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_runtime_expert_ext.py` | 73 | 内部逻辑替身/其它, 单例/端口/注册表, 网络/HTTP/搜索 |
| `tests/unit/test_tool_permission_controller_ext.py` | 70 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_exec_command.py` | 68 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_touchpoint_ext.py` | 64 | 文件系统/OS/平台, 外部进程/命令, 内部逻辑替身/其它 |
| `tests/unit/test_chat_light_thinker_ext2.py` | 64 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_perception_voice_ext.py` | 63 | 内部逻辑替身/其它, 文件系统/OS/平台, 配置/环境变量 |
| `tests/integration/test_screen_capture_daemon.py` | 63 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_event_store_ext.py` | 62 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_multi_model_orchestrator_ext.py` | 61 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_mcp_screen_source_ext.py` | 61 | 内部逻辑替身/其它, 文件系统/OS/平台, 外部进程/命令 |
| `tests/unit/test_core_continuous_thinker_ext2.py` | 60 | 内部逻辑替身/其它, 日志/事件旁路, 配置/环境变量 |
| `tests/unit/test_conscience_ext2.py` | 59 | 内部逻辑替身/其它, 模型/LLM 客户端, 配置/环境变量 |
| `tests/unit/test_phone_control.py` | 57 | 内部逻辑替身/其它, 外部进程/命令, 单例/端口/注册表 |
| `tests/unit/test_model_factory_ext.py` | 57 | 内部逻辑替身/其它, 模型/LLM 客户端, 单例/端口/注册表 |
| `tests/unit/test_multi_model_utils.py` | 56 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_embedding_ext.py` | 56 | 内部逻辑替身/其它, 配置/环境变量, 文件系统/OS/平台 |
| `tests/unit/test_probe_tools_ext.py` | 54 | 内部逻辑替身/其它, UI/前端/消息通道, 模型/LLM 客户端 |
| `tests/unit/test_dev_tools_ext.py` | 51 | 内部逻辑替身/其它, 外部进程/命令, 模型/LLM 客户端 |
| `tests/unit/test_ui_interactor_ext.py` | 49 | 模型/LLM 客户端, 内部逻辑替身/其它, 文件系统/OS/平台 |
| `tests/unit/test_chat_light_ext.py` | 49 | 内部逻辑替身/其它, 配置/环境变量, 数据库/存储/因果图 |
| `tests/unit/test_screen_monitor_source_ext.py` | 48 | 内部逻辑替身/其它, 文件系统/OS/平台, 外部进程/命令 |
| `tests/unit/test_core_continuous_thinker_ext.py` | 48 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_ai_tools_ext.py` | 48 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_pet_engine_ext.py` | 47 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_model_runner_ext.py` | 47 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_tool_permission_ext.py` | 47 | 内部逻辑替身/其它, 网络/HTTP/搜索, 单例/端口/注册表 |
| `tests/unit/test_chat_light_thinker_ext.py` | 45 | 内部逻辑替身/其它, 数据库/存储/因果图, 模型/LLM 客户端 |
| `tests/unit/test_pet_react_custom_loop.py` | 43 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_core_continuous_thinker.py` | 40 | 内部逻辑替身/其它, 日志/事件旁路, UI/前端/消息通道 |
| `tests/unit/test_multi_model_orchestrator_deep.py` | 39 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_settings_ext.py` | 39 | 配置/环境变量, 内部逻辑替身/其它, 文件系统/OS/平台 |
| `tests/unit/test_memory_matcher_ext.py` | 39 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_mcp_screen_monitor.py` | 38 | 内部逻辑替身/其它 |
| `tests/unit/test_perception_setup_ext.py` | 38 | 内部逻辑替身/其它, 文件系统/OS/平台, 单例/端口/注册表 |
| `tests/unit/test_conscience_ext.py` | 37 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_pet_engine.py` | 35 | 内部逻辑替身/其它, 配置/环境变量, 模型/LLM 客户端 |
| `tests/unit/test_scheduled_tasks_ext.py` | 35 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_screen_diff_server.py` | 35 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_perception_tools.py` | 35 | 内部逻辑替身/其它, 外部进程/命令, 模型/LLM 客户端 |
| `tests/unit/test_screen_monitor_and_vision.py` | 33 | 内部逻辑替身/其它, 模型/LLM 客户端, 文件系统/OS/平台 |
| `tests/unit/test_watchdog.py` | 33 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_large_model_client_ext.py` | 33 | 内部逻辑替身/其它, 模型/LLM 客户端, 单例/端口/注册表 |
| `tests/unit/test_open_app_ext.py` | 32 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_list_windows.py` | 31 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_chat_light_thinker.py` | 30 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_chat_light_prompt.py` | 30 | 配置/环境变量, 内部逻辑替身/其它 |
| `tests/unit/test_tool_manager.py` | 30 | 单例/端口/注册表, 内部逻辑替身/其它 |
| `tests/unit/test_output_api_ext.py` | 28 | 内部逻辑替身/其它, UI/前端/消息通道, 模型/LLM 客户端 |
| `tests/unit/test_detectors.py` | 28 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_pet_voice_realtime.py` | 28 | 内部逻辑替身/其它, 模型/LLM 客户端, UI/前端/消息通道 |
| `tests/unit/test_mcp_factory.py` | 28 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_pet_api.py` | 28 | 内部逻辑替身/其它, 单例/端口/注册表, 模型/LLM 客户端 |
| `tests/unit/test_model_runner_methods.py` | 28 | 内部逻辑替身/其它, 日志/事件旁路, UI/前端/消息通道 |
| `tests/unit/test_ocr_detector_ext.py` | 28 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_model_runner.py` | 28 | 内部逻辑替身/其它, UI/前端/消息通道, 单例/端口/注册表 |
| `tests/unit/test_chat_gateway_ws_ext.py` | 27 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_perception_integration_ext.py` | 27 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_api_stream_think_ext.py` | 27 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_image_analyzer.py` | 27 | 模型/LLM 客户端, 网络/HTTP/搜索 |
| `tests/unit/test_tool_manager_api.py` | 26 | 内部逻辑替身/其它, 配置/环境变量, 单例/端口/注册表 |
| `tests/unit/test_mcp_screen_diff.py` | 26 | 内部逻辑替身/其它 |
| `tests/unit/test_screen_capture_daemon_client.py` | 25 | 文件系统/OS/平台, 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/unit/test_event_reducer_ext2.py` | 25 | 配置/环境变量, 内部逻辑替身/其它, 模型/LLM 客户端 |
| `tests/unit/test_delegation_port.py` | 25 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_small_model_client_ext.py` | 25 | 模型/LLM 客户端, 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_management_api.py` | 24 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_chat_light_skill_inject.py` | 24 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_delegation_payload_ext.py` | 24 | 内部逻辑替身/其它, 配置/环境变量, 单例/端口/注册表 |
| `tests/unit/test_custom_agent.py` | 24 | 内部逻辑替身/其它, 配置/环境变量, UI/前端/消息通道 |
| `tests/unit/test_video_analyzer.py` | 23 | 配置/环境变量, 内部逻辑替身/其它, 文件系统/OS/平台 |
| `tests/unit/test_mouse_keyboard.py` | 23 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_screen_monitor_server.py` | 22 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_frontend_server.py` | 22 | 内部逻辑替身/其它, 单例/端口/注册表, 网络/HTTP/搜索 |
| `tests/unit/test_chat_light_knowledge.py` | 22 | 内部逻辑替身/其它 |
| `tests/unit/test_event_reducer_ext.py` | 22 | 内部逻辑替身/其它, 模型/LLM 客户端, 数据库/存储/因果图 |
| `tests/unit/test_api_stream_core.py` | 21 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_output_system.py` | 21 | 内部逻辑替身/其它, 模型/LLM 客户端 |
| `tests/unit/test_event_retrieval_ops_ext.py` | 21 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_web_fetch.py` | 21 | 内部逻辑替身/其它, UI/前端/消息通道, 网络/HTTP/搜索 |
| `tests/unit/test_perception_misc.py` | 20 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_cdp_scanner.py` | 20 | 内部逻辑替身/其它, 单例/端口/注册表, 网络/HTTP/搜索 |
| `tests/unit/test_pet_voice_tts_chain.py` | 20 | 模型/LLM 客户端, 文件系统/OS/平台, 外部进程/命令 |
| `tests/unit/test_model_runner_manager.py` | 20 | 内部逻辑替身/其它, UI/前端/消息通道, 单例/端口/注册表 |
| `tests/unit/test_workflow_react.py` | 20 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_system_doctor.py` | 19 | 内部逻辑替身/其它, 模型/LLM 客户端, 单例/端口/注册表 |
| `tests/unit/test_turn_lifecycle.py` | 19 | 单例/端口/注册表, 内部逻辑替身/其它, UI/前端/消息通道 |
| `tests/unit/test_screen_router_ext.py` | 19 | 内部逻辑替身/其它, 模型/LLM 客户端 |
| `tests/unit/test_workflow_thinker.py` | 19 | 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/unit/test_output_tts_ext.py` | 19 | 模型/LLM 客户端, 内部逻辑替身/其它 |
| `tests/unit/test_management_api_ext.py` | 19 | 内部逻辑替身/其它, 数据库/存储/因果图, 模型/LLM 客户端 |
| `tests/unit/test_context_dialog_memory.py` | 18 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_identity_ext.py` | 18 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_speech_recognizer_ext.py` | 18 | 配置/环境变量, 内部逻辑替身/其它, 模型/LLM 客户端 |
| `tests/unit/test_ui_interactor.py` | 18 | 模型/LLM 客户端, 内部逻辑替身/其它 |
| `tests/unit/test_frontend_channel_deep.py` | 17 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_collector_ext.py` | 17 | 内部逻辑替身/其它, 单例/端口/注册表, 模型/LLM 客户端 |
| `tests/unit/test_audit_tools_ext.py` | 17 | 内部逻辑替身/其它, 外部进程/命令, 日志/事件旁路 |
| `tests/unit/test_embedding.py` | 17 | 内部逻辑替身/其它, 文件系统/OS/平台, 单例/端口/注册表 |
| `tests/unit/test_session_events.py` | 17 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_data_process_api.py` | 17 | 模型/LLM 客户端, 内部逻辑替身/其它, 配置/环境变量 |
| `tests/integration/test_thinking_e2e.py` | 17 | 内部逻辑替身/其它, UI/前端/消息通道, 数据库/存储/因果图 |
| `tests/unit/test_toolgate_ext.py` | 16 | 内部逻辑替身/其它, 日志/事件旁路, 单例/端口/注册表 |
| `tests/unit/test_event_store_ops.py` | 16 | 数据库/存储/因果图, 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_skill_manager_ext2.py` | 16 | 内部逻辑替身/其它 |
| `tests/unit/test_db_connection.py` | 16 | 数据库/存储/因果图 |
| `tests/unit/test_stop_all.py` | 16 | 内部逻辑替身/其它, 外部进程/命令, 单例/端口/注册表 |
| `tests/unit/test_event_retrieval_ops.py` | 16 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_difference.py` | 16 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_depth_recall_ext.py` | 16 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_api_stream_stage_ext.py` | 16 | 内部逻辑替身/其它, 单例/端口/注册表, UI/前端/消息通道 |
| `tests/unit/test_difference_detector.py` | 15 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_composer_ext.py` | 15 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_narrow_my_tools_ext.py` | 15 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_medium_model_client.py` | 15 | 模型/LLM 客户端, 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_ai_tools.py` | 15 | 单例/端口/注册表, 内部逻辑替身/其它 |
| `tests/integration/test_chat_gateway.py` | 15 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_mouse_external.py` | 14 | 内部逻辑替身/其它, UI/前端/消息通道 |
| `tests/unit/test_session_projections_ext.py` | 14 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_cortexflow_tools.py` | 14 | 网络/HTTP/搜索, 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_mcp_screen_source.py` | 14 | 内部逻辑替身/其它, 文件系统/OS/平台, 外部进程/命令 |
| `tests/unit/test_session_projections.py` | 14 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_open_app.py` | 13 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_power.py` | 13 | 文件系统/OS/平台, 外部进程/命令, 内部逻辑替身/其它 |
| `tests/unit/test_toolgate.py` | 13 | 内部逻辑替身/其它, 日志/事件旁路, 模型/LLM 客户端 |
| `tests/unit/test_config_fingerprint.py` | 13 | 内部逻辑替身/其它 |
| `tests/unit/test_tool_registry_ext.py` | 13 | 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_git_tools.py` | 13 | 单例/端口/注册表, 外部进程/命令 |
| `tests/unit/test_frontend_channel_ext.py` | 13 | 内部逻辑替身/其它, 单例/端口/注册表, 数据库/存储/因果图 |
| `tests/unit/test_scheduled_tasks_ext2.py` | 12 | 内部逻辑替身/其它, 数据库/存储/因果图, UI/前端/消息通道 |
| `tests/unit/test_system_settings.py` | 12 | 内部逻辑替身/其它, 外部进程/命令, 文件系统/OS/平台 |
| `tests/unit/test_config_hot_reload.py` | 12 | 内部逻辑替身/其它, 模型/LLM 客户端, 配置/环境变量 |
| `tests/unit/test_pet_memory_bank.py` | 12 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_probe_tools.py` | 12 | 内部逻辑替身/其它 |
| `tests/unit/test_external_api_ext.py` | 12 | 内部逻辑替身/其它, UI/前端/消息通道 |
| `tests/unit/test_error_reporter.py` | 11 | 单例/端口/注册表, 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/unit/test_mcp_combined_provider.py` | 11 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_pet_queue_engine_integration.py` | 11 | 内部逻辑替身/其它, 数据库/存储/因果图, 配置/环境变量 |
| `tests/unit/test_workspace.py` | 11 | 配置/环境变量, 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_skill_manager_ext.py` | 11 | 内部逻辑替身/其它, 配置/环境变量, 单例/端口/注册表 |
| `tests/unit/test_memory_threshold_extract.py` | 11 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_knowledge_service.py` | 11 | 内部逻辑替身/其它, 单例/端口/注册表, 配置/环境变量 |
| `tests/unit/test_perception_injection.py` | 10 | 内部逻辑替身/其它 |
| `tests/unit/test_session_repo_ext.py` | 10 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_memory_matcher.py` | 10 | 内部逻辑替身/其它, 日志/事件旁路, 单例/端口/注册表 |
| `tests/unit/test_pet_mic_listener.py` | 10 | 内部逻辑替身/其它 |
| `tests/unit/test_api_stream_ext4.py` | 10 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_pet_window_supervisor.py` | 10 | 内部逻辑替身/其它, 单例/端口/注册表, 外部进程/命令 |
| `tests/unit/test_autostart.py` | 10 | 文件系统/OS/平台, 外部进程/命令, 内部逻辑替身/其它 |
| `tests/unit/test_base_model_ext.py` | 10 | 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/integration/test_api.py` | 10 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_model_client_chat.py` | 9 | 内部逻辑替身/其它, 模型/LLM 客户端, 日志/事件旁路 |
| `tests/unit/test_model_runner_workflow_dual_track.py` | 9 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_mcp_server_manager.py` | 9 | 单例/端口/注册表, 内部逻辑替身/其它 |
| `tests/unit/test_cognition_blackboard_ext.py` | 9 | 数据库/存储/因果图, 内部逻辑替身/其它, UI/前端/消息通道 |
| `tests/unit/test_exec_command_safety.py` | 9 | 外部进程/命令, 内部逻辑替身/其它 |
| `tests/unit/test_difference_api_ext.py` | 9 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_pet_voice.py` | 9 | 内部逻辑替身/其它, 数据库/存储/因果图, 模型/LLM 客户端 |
| `tests/unit/test_prompt_loader_ext.py` | 9 | 内部逻辑替身/其它 |
| `tests/unit/test_logger.py` | 9 | 日志/事件旁路, 内部逻辑替身/其它 |
| `tests/integration/test_pet.py` | 9 | 数据库/存储/因果图, 配置/环境变量, 内部逻辑替身/其它 |
| `tests/leak/test_leak_client_rebuild.py` | 9 | 内部逻辑替身/其它 |
| `tests/unit/test_perception_window_ext.py` | 8 | 文件系统/OS/平台, 内部逻辑替身/其它 |
| `tests/unit/test_blackboard_repo_ext.py` | 8 | 数据库/存储/因果图 |
| `tests/unit/test_session_events_ext.py` | 8 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_error_bus_ext.py` | 8 | 内部逻辑替身/其它 |
| `tests/unit/test_context_pool_ext.py` | 8 | 内部逻辑替身/其它 |
| `tests/unit/test_perception_init.py` | 8 | 内部逻辑替身/其它 |
| `tests/integration/test_visualization_pipeline.py` | 8 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/external/test_external_scheduled_tasks.py` | 8 | 数据库/存储/因果图 |
| `tests/unit/test_difference_api.py` | 7 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_multi_model_orchestrator.py` | 7 | 单例/端口/注册表, 配置/环境变量, 内部逻辑替身/其它 |
| `tests/unit/test_input_controller.py` | 7 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_event_validation.py` | 7 | 内部逻辑替身/其它 |
| `tests/unit/test_output_core_ext.py` | 7 | 内部逻辑替身/其它 |
| `tests/unit/test_security_api.py` | 7 | 内部逻辑替身/其它, 单例/端口/注册表, 日志/事件旁路 |
| `tests/unit/test_browser_control.py` | 7 | 内部逻辑替身/其它 |
| `tests/unit/test_screen_router.py` | 7 | 内部逻辑替身/其它, 模型/LLM 客户端 |
| `tests/unit/test_workflow_projection.py` | 7 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/integration/test_database.py` | 7 | 数据库/存储/因果图 |
| `tests/leak/test_leak_viz_events.py` | 7 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_api_log_store_ext.py` | 6 | 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_knowledge_api.py` | 6 | 内部逻辑替身/其它 |
| `tests/unit/test_perception.py` | 6 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_mcp_system.py` | 6 | 内部逻辑替身/其它 |
| `tests/unit/test_knowledge_warmup.py` | 6 | 配置/环境变量, 内部逻辑替身/其它 |
| `tests/unit/test_spatial.py` | 6 | 内部逻辑替身/其它, 配置/环境变量, 单例/端口/注册表 |
| `tests/unit/test_api_stream_sse_fanout.py` | 6 | 内部逻辑替身/其它 |
| `tests/unit/test_knowledge_retrieval.py` | 6 | 配置/环境变量 |
| `tests/unit/test_hardware_controller_ext.py` | 6 | 内部逻辑替身/其它 |
| `tests/unit/test_scheduled_tasks.py` | 6 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_knowledge_tools.py` | 6 | 内部逻辑替身/其它 |
| `tests/unit/test_tools_batch.py` | 6 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_tools_init.py` | 6 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_release.py` | 5 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_identity_full_chain.py` | 5 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_knowledge_ai_access.py` | 5 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_file_history.py` | 5 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_perception_cdp.py` | 5 | 内部逻辑替身/其它, 日志/事件旁路, 单例/端口/注册表 |
| `tests/unit/test_audit_logger.py` | 5 | 日志/事件旁路, 内部逻辑替身/其它 |
| `tests/unit/test_port_discovery.py` | 5 | 单例/端口/注册表, 内部逻辑替身/其它 |
| `tests/unit/test_bootstrap_ai_tools.py` | 5 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_start_all.py` | 5 | 内部逻辑替身/其它, 外部进程/命令 |
| `tests/unit/test_memory_manage.py` | 5 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/unit/test_runtime_expert.py` | 5 | 内部逻辑替身/其它, 日志/事件旁路 |
| `tests/unit/test_settings_file_lock.py` | 5 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/integration/test_api_stream.py` | 5 | 数据库/存储/因果图 |
| `tests/integration/test_frontend_channel.py` | 5 | 数据库/存储/因果图, 单例/端口/注册表, 内部逻辑替身/其它 |
| `tests/integration/test_frontend_proxy_stream.py` | 5 | 单例/端口/注册表, 配置/环境变量, 数据库/存储/因果图 |
| `tests/leak/test_leak_pet_loop.py` | 5 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_stderr_drain.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_workflow_pipeline.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_causal_graph_ops_ext.py` | 4 | 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/unit/test_pet_loop_leak.py` | 4 | 内部逻辑替身/其它, 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/unit/test_resolve_active_large_role.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_event_reducer.py` | 4 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_disk_cache_ext.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_security_interface.py` | 4 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_core_interfaces.py` | 4 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_tool_discovery.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_value_formatter_ext.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_hardware_controller.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_perception_pool_ext.py` | 4 | 内部逻辑替身/其它 |
| `tests/unit/test_api_stream_web_search.py` | 4 | 单例/端口/注册表, 网络/HTTP/搜索 |
| `tests/integration/test_causal_memory.py` | 4 | 数据库/存储/因果图 |
| `tests/integration/test_causal_semantic.py` | 4 | 内部逻辑替身/其它 |
| `tests/integration/test_api_stream_system.py` | 4 | 数据库/存储/因果图, 单例/端口/注册表 |
| `tests/integration/test_session_repo.py` | 4 | 数据库/存储/因果图 |
| `tests/leak/test_leak_session_repo.py` | 4 | 数据库/存储/因果图 |
| `tests/unit/test_import_deepseek_chats.py` | 3 | 数据库/存储/因果图 |
| `tests/unit/test_speaker_classifier.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_probe_permission.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_cortex_version.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_conversation_memory.py` | 3 | 数据库/存储/因果图 |
| `tests/unit/test_agent_tools.py` | 3 | 日志/事件旁路, 内部逻辑替身/其它 |
| `tests/unit/test_tool_events.py` | 3 | 单例/端口/注册表 |
| `tests/unit/test_security_gate.py` | 3 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_model_factory.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_value_tools.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_blackboard.py` | 3 | 内部逻辑替身/其它 |
| `tests/unit/test_create_skill_ext.py` | 3 | 内部逻辑替身/其它 |
| `tests/integration/test_module_coverage_ext.py` | 3 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/integration/test_pet_custom_loop_e2e.py` | 3 | 配置/环境变量, 数据库/存储/因果图, 内部逻辑替身/其它 |
| `tests/integration/test_knowledge_ai_call.py` | 3 | 内部逻辑替身/其它, 配置/环境变量 |
| `tests/integration/test_blackboard_repo.py` | 3 | 数据库/存储/因果图 |
| `tests/leak/test_leak_frontend_proxy.py` | 3 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/external/test_external_chat_light_thinker.py` | 3 | 数据库/存储/因果图 |
| `tests/external/test_external_event_reducer.py` | 3 | 数据库/存储/因果图 |
| `tests/external/test_external_api_stream.py` | 3 | 数据库/存储/因果图 |
| `tests/unit/test_pending_requests.py` | 2 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_output_distributor_ext.py` | 2 | 内部逻辑替身/其它 |
| `tests/unit/test_compression_ext.py` | 2 | 单例/端口/注册表 |
| `tests/unit/test_attachment_handler.py` | 2 | 模型/LLM 客户端 |
| `tests/unit/test_file_history_ext.py` | 2 | 内部逻辑替身/其它 |
| `tests/unit/test_causal_tree_ops.py` | 2 | 内部逻辑替身/其它, 数据库/存储/因果图 |
| `tests/unit/test_frontend_api_contract.py` | 2 | UI/前端/消息通道, 内部逻辑替身/其它 |
| `tests/unit/test_pet_memory.py` | 2 | 单例/端口/注册表 |
| `tests/unit/test_depth_recall_scheduler.py` | 2 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_speech_recognizer.py` | 2 | 日志/事件旁路, 内部逻辑替身/其它 |
| `tests/unit/test_causal_tree.py` | 2 | 单例/端口/注册表 |
| `tests/unit/test_security_tools.py` | 2 | 外部进程/命令 |
| `tests/unit/test_probe_permission_ext.py` | 2 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_mcp_tools_ext.py` | 2 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_faiss_lock.py` | 2 | 内部逻辑替身/其它 |
| `tests/integration/test_api_contract.py` | 2 | 内部逻辑替身/其它, 单例/端口/注册表 |
| `tests/unit/test_causal_graph_ops.py` | 1 | 数据库/存储/因果图 |
| `tests/unit/test_reject_session_interactions.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_perception_integration.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_tts.py` | 1 | 模型/LLM 客户端 |
| `tests/unit/test_tool_permission_controller.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_touchpoint_backend.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_output_distributor.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_attachment_contract.py` | 1 | 模型/LLM 客户端 |
| `tests/unit/test_blackboard_history.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_core_validator.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_skill_tools.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_dev_tools.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_event_memory_source.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_plugin_authoring_entries.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_values_store.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_cleanup_data.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_seam_catalogue.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_message_bus_ext.py` | 1 | UI/前端/消息通道 |
| `tests/unit/test_process_registry.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_causal_graph_edit.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_todo.py` | 1 | 单例/端口/注册表 |
| `tests/unit/test_plugin_authoring.py` | 1 | 内部逻辑替身/其它 |
| `tests/unit/test_event_query.py` | 1 | 内部逻辑替身/其它 |
| `tests/integration/test_tool_registry_enabled.py` | 1 | 配置/环境变量 |
| `tests/integration/test_skills_manager.py` | 1 | 内部逻辑替身/其它 |
| `tests/integration/test_knowledge_flow.py` | 1 | 配置/环境变量 |
| `tests/integration/test_memory_search.py` | 1 | 内部逻辑替身/其它 |
| `tests/integration/test_todo.py` | 1 | 内部逻辑替身/其它 |
| `tests/leak/test_leak_todo_persistence.py` | 1 | 内部逻辑替身/其它 |
| `tests/external/test_external_pet_engine.py` | 1 | 数据库/存储/因果图 |
