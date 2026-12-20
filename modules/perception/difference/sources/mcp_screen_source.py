"""
MCP 屏幕差异源 — 通过 MCP stdio 协议连接 screen_diff_server

架构:
  ScreenDiffSource (daemon thread)
      │ 通过 stdin/stdout 发送 MCP JSON-RPC 请求
      ▼
  screen_diff_server (独立子进程)
      │ 截图 → 帧差 → 返回变化数据
      ▼
  DifferenceDetector.ingest("screen", "changed", ...)

工作方式:
  1. 启动时 spawn screen_diff_server 作为持久子进程
  2. daemon 线程以固定间隔向子进程发送 check_screen_changes 请求
  3. 将变化结果通过 DifferenceDetector.ingest() 注入差异检测系统
  4. 子进程退出时自动重启
"""
import json
import os
import subprocess
import sys
import threading
import time
from queue import Empty, Queue
from typing import Optional

from modules.perception.events.bus import PerceptionEventBus, get_event_bus
from modules.perception.events.types import PerceptionEvent, PerceptionEventType
from modules.perception.difference.sources.base import DifferenceSource
from config.settings import settings
from utils.logger import setup_logger
from modules.perception.difference.sources._stderr_drain import StderrDrain

logger = setup_logger("mcp_screen_source")

# 屏幕差异检测的默认配置
_DEFAULT_INTERVAL = 1.0          # 检测间隔（秒），和 ExistentialHeartbeat 一致
_HIGH_CHANGE_THRESHOLD = 0.15    # 高变化阈值 (15%) 触发高强度差异
_PERCEPTION_EVENT_IDLE_INTERVAL = 2.0  # 事件发布最小间隔（秒），避免刷屏
# MCP 工具调用超时。原 10s 小于最坏截图链路耗时（取帧+ping），会把"慢"误判成"无响应"。
_RESPONSE_TIMEOUT = 20.0
# 连续 N 次无响应即重启。stderr 排空已消除"管道写满假死"，存活进程连续 2 次
# 无响应基本可判定为真卡死；阈值取 2 以保证恢复及时（原来取 4 曾拖到 64s）。
_FORCE_RESTART_TIMEOUTS = 2


class ScreenDiffSource(DifferenceSource):
    """MCP 屏幕差异源

    后台线程持续检测屏幕像素变化，将结果注入 DifferenceDetector。

    活跃实例追踪：测试/退出时统一 stop，避免后台线程/子进程遗留。
    """

    # 必须用强引用：WeakSet 会在 source 对象被 GC 后丢失追踪，conftest 的
    # autouse 清理就找不到它、无法 stop()，但它 spawn 的子进程仍存活 → 遗留幽灵进程。
    # stop() 里会显式 discard，不会无限增长。
    _all_instances: "set[ScreenDiffSource]" = set()

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceSourceType_d77f55 = Structure
    @property
    def source_type(self) -> str:
        return "screen"

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceDetect_06ac01 = Structure
    def detect(self):
        """返回最新屏幕差异缓存（但数据流由独立线程通过 ingest() 注入，此方法返回空列表避免双重入库）"""
        return []

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceInit_653aea = Structure
    def __init__(self, server_script: str = "", interval: float = _DEFAULT_INTERVAL):
        super().__init__()
        self._interval = interval
        self._change_threshold = settings.SCREEN_DIFF_CHANGE_THRESHOLD
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()  # 可重入：_ensure_process 持锁 → _close_process 需要再次 acquire
        self._rpc_lock = threading.Lock()  # 串行化 _call_mcp_tool 的请求/响应，避免并发交错
        self._event_bus: Optional[PerceptionEventBus] = None  # 延迟获取，避免循环导入
        self._resp_queue: Queue = Queue()  # 跨平台：工作线程读 stdout 放入队列
        self._reader_thread: Optional[threading.Thread] = None
        self._reader_running = False
        # stderr 排空：子进程 stderr=PIPE 若不读会写满 64KB → 阻塞 → "存活但无响应"
        self._stderr_drain = StderrDrain(logger, "screen_diff_server")

        # 状态跟踪
        self._last_change_ratio = 0.0
        self._consecutive_no_change = 0
        self._total_changes = 0
        self._scan_count = 0
        self._last_activity_time = 0.0
        self._proc_restarts = 0
        self._last_event_publish_time = 0.0
        self._consecutive_timeouts = 0  # 连续超时计数：>=2 才强制重启，避免误杀健康进程

        # 定位 server 脚本
        self._server_script = server_script or self._find_server_script()

        ScreenDiffSource._all_instances.add(self)

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceFindServerScript_5fad = Structure
    @staticmethod
    def _find_server_script() -> str:
        """自动定位 screen_diff_server.py 的路径"""
        project_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        )
        candidate = os.path.join(
            project_root, "infra", "mcp", "servers", "screen_diff_server.py"
        )
        if os.path.exists(candidate):
            return candidate
        # 兜底
        return "infra/mcp/servers/screen_diff_server.py"

    # ── 生命周期 ──

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceStart_7335fe = Structure
    def start(self) -> None:
        # @link:block ScreenDiff_Guard = Guard
        """启动后台检测线程"""
        if self._running:
            return
        self._running = True
        self._last_activity_time = time.time()

        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="mcp-screen-diff",
        )
        self._thread.start()
        logger.info(f"屏幕差异源已启动 (interval={self._interval}s, server={self._server_script})")

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceStop_28db90 = Structure
    def stop(self) -> None:
        """停止检测线程并关闭子进程"""
        self._running = False
        if self._thread:
            self._thread.join(timeout=3.0)
            self._thread = None
        self._close_process()
        ScreenDiffSource._all_instances.discard(self)
        logger.info(f"屏幕差异源已停止 (已检测 {self._total_changes} 次变化)")

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceIsRunning_bb6234 = Structure
    @property
    def is_running(self) -> bool:
        return self._running

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceInterval_2afc13 = Structure
    @property
    def interval(self) -> float:
        """检测间隔（秒）"""
        return self._interval

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceInterval_7c7449 = Structure
    @interval.setter
    def interval(self, value: float) -> None:
        """设置检测间隔（秒），有效范围 0.1~30"""
        self._interval = max(0.1, min(30.0, value))

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceChangeThreshold_31346 = Structure
    @property
    def change_threshold(self) -> float:
        return self._change_threshold

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceChangeThreshold_6c753 = Structure
    @change_threshold.setter
    def change_threshold(self, value: float) -> None:
        self._change_threshold = max(0.0, min(1.0, value))

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceGetStats_752203 = Structure
    def get_stats(self) -> dict:
        return {
            "running": self._running,
            "scan_count": self._scan_count,
            "total_changes": self._total_changes,
            "last_change_ratio": round(self._last_change_ratio, 4),
            "consecutive_no_change": self._consecutive_no_change,
            "proc_restarts": self._proc_restarts,
        }

    # ── 子进程管理 ──

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceEnsureProcess_2fc784 = Structure
    def _ensure_process(self) -> bool:
        """确保子进程在运行"""
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return True

            # 关闭旧进程
            self._close_process()

            # 启动新进程
            try:
                script = self._server_script
                if not os.path.isabs(script):
                    # 从项目根目录查找
                    project_root = os.path.dirname(
                        os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
                    )
                    script = os.path.join(project_root, script)

                if not os.path.exists(script):
                    logger.warning(f"screen_diff_server.py 未找到: {script}")
                    return False

                self._proc = subprocess.Popen(
                    [sys.executable, script],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                # 启动 stdout 读取线程（跨平台，避免 select.select 在 Windows 管道上失败）
                self._reader_running = True
                self._reader_thread = threading.Thread(
                    target=self._read_stdout_loop, daemon=True,
                    name="mcp-screen-reader",
                )
                self._reader_thread.start()
                # 排空 stderr，防管道写满死锁；同时让子进程埋点日志可见
                drain = getattr(self, "_stderr_drain", None)
                if drain:
                    drain.start(self._proc)

                # 发送 initialize 请求
                init_req = {
                    "jsonrpc": "2.0",
                    "id": "init_1",
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "cortex-screen-diff", "version": "1.0"},
                    },
                }
                self._send_request(init_req)
                # 等待 initialize 响应
                resp = self._read_response(timeout=10.0, expected_id="init_1")
                if resp and "result" in resp:
                    # 发送 initialized 通知
                    self._send_request({
                        "jsonrpc": "2.0",
                        "method": "notifications/initialized",
                    })
                    self._proc_restarts += 1
                    logger.info(f"screen_diff_server 已启动 (重启 #{self._proc_restarts})")
                    return True
                else:
                    logger.warning(f"screen_diff_server 初始化失败: {resp}")
                    self._close_process()
                    return False

            except Exception as e:
                logger.error(f"启动 screen_diff_server 失败: {e}")
                self._close_process()
                return False

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceCloseProcess_c254a1 = Structure
    def _close_process(self):
        """关闭子进程"""
        self._reader_running = False
        with self._lock:
            if self._proc:
                proc = self._proc
                self._proc = None
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except Exception as _swallowed_err:
                        logger.debug(f"[_close_process] ignored Exception: {_swallowed_err}")
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe:
                        try:
                            pipe.close()
                        except Exception:
                            pass
        # 等待旧 reader 线程退出，避免重启后新旧线程竞争读新进程 stdout
        if self._reader_thread:
            self._reader_thread.join(timeout=3)
            self._reader_thread = None
        drain = getattr(self, "_stderr_drain", None)
        if drain:
            drain.stop()
        # 清空响应队列
        while not self._resp_queue.empty():
            try:
                self._resp_queue.get_nowait()
            except Empty:
                break

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceSendRequest_1a53f0 = Structure
    def _send_request(self, req: dict):
        """发送 JSON-RPC 请求到子进程 stdin"""
        with self._lock:
            if self._proc and self._proc.stdin:
                line = json.dumps(req, ensure_ascii=False)
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()

    _req_counter: int = 0

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceCallMcpTool_17d12c = Structure
    def _call_mcp_tool(self, tool_name: str, arguments: dict = None) -> Optional[dict]:
        """调用 MCP 工具的简化封装"""
        rpc_lock = getattr(self, "_rpc_lock", None)
        if rpc_lock is None:
            rpc_lock = threading.Lock()
            self._rpc_lock = rpc_lock
        with rpc_lock:
            ScreenDiffSource._req_counter += 1
            req_id = f"tool_{ScreenDiffSource._req_counter}"
            req = {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": arguments or {},
                },
            }
            t0 = time.time()
            self._send_request(req)
            resp = self._read_response(timeout=_RESPONSE_TIMEOUT, expected_id=req_id)
            elapsed = time.time() - t0
            if elapsed > 5:
                logger.debug(f"[{tool_name}] {elapsed:.1f}s (慢)")
            if resp is None:
                # 单次超时只记 warn（可能是偶发慢）；连续 2 次无响应即重启，保证恢复及时。
                # stderr 已由 StderrDrain 持续排空，不会再出现"管道写满假死"。
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= _FORCE_RESTART_TIMEOUTS:
                    alive = self._proc is not None and self._proc.poll() is None
                    logger.error(
                        f"[{tool_name}] 连续 {self._consecutive_timeouts} 次无响应 "
                        f"(超时 {_RESPONSE_TIMEOUT:.0f}s, 等待 {elapsed:.1f}s, 进程{'存活' if alive else '已退出'})，"
                        "强制重启子进程"
                    )
                    self._close_process()
                else:
                    logger.warning(
                        f"[{tool_name}] 无响应 (超时 {_RESPONSE_TIMEOUT:.0f}s, 等待 {elapsed:.1f}s)，"
                        "下轮重试"
                    )
                return None
            if resp and "result" in resp:
                content = resp["result"].get("content", [])
                for item in content:
                    if item.get("type") == "text":
                        text = item.get("text", "")
                        try:
                            return json.loads(text)
                        except json.JSONDecodeError:
                            return {"text": text}
            return None

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceCapture_b094c8 = Structure
    def capture(self) -> Optional[dict]:
        """
        公共 API：手动执行一次屏幕帧差检测。

        返回变化数据 dict（changed, change_ratio, regions, width, height 等），
        或 None 表示子进程不可用。
        """
        if not self._ensure_process():
            return None
        return self._call_mcp_tool("check_screen_changes")

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceCaptureScreenshot_470 = Structure
    def capture_screenshot(self) -> Optional[dict]:
        """
        公共 API：手动截取当前屏幕并返回 base64 编码的图像。
        """
        if not self._ensure_process():
            return None
        return self._call_mcp_tool("capture_screenshot")

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceReadStdoutLoop_5b751a = Structure
    def _read_stdout_loop(self):
        """后台线程：持续读取子进程 stdout 行，放入队列"""
        while self._reader_running:
            try:
                if self._proc and self._proc.stdout:
                    line = self._proc.stdout.readline()
                    if line:
                        self._resp_queue.put(line.strip())
                    else:
                        break
                else:
                    break
            except Exception:
                break

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceReadResponse_96d122 = Structure
    def _read_response(self, timeout: float = 5.0, expected_id: Optional[str] = None) -> Optional[dict]:
        """从队列获取匹配 id 的 JSON 响应（跨平台，无 select）。

        超时后迟到的旧响应会留在队列里；若直接取下一行，会把上一次的结果当成
        本次结果（id 错位）。这里按 JSON-RPC id 过滤，丢弃过期响应。
        """
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            try:
                line = self._resp_queue.get(timeout=remaining)
            except Empty as _swallowed_err:
                logger.debug(f"[_read_response] ignored Empty: {_swallowed_err}")
                return None
            if not line:
                continue
            try:
                resp = json.loads(line)
            except Exception as _swallowed_err:
                logger.debug(f"[_read_response] ignored Exception: {_swallowed_err}")
                continue
            if not isinstance(resp, dict):
                continue
            if expected_id is None or resp.get("id") == expected_id:
                return resp
            logger.debug(f"[_read_response] 丢弃过期响应 id={resp.get('id')} (期望 {expected_id})")

    # ── 检测主循环 ──

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceRunLoop_bf9a42 = Structure
    def _run_loop(self):
        """后台检测主循环"""
        # 先启动子进程
        if not self._ensure_process():
            logger.error("无法启动 screen_diff_server，屏幕差异源不可用")
            self._running = False
            return

        while self._running:
            try:
                self._check_once()
            except Exception as e:
                logger.debug(f"屏幕检测异常 (非致命): {e}")
                # 子进程可能挂了，尝试重启
                if not self._ensure_process():
                    time.sleep(self._interval * 3)

            # 等待下一个检测间隔（支持中途停止）
            for _ in range(int(self._interval * 10)):
                if not self._running:
                    return
                time.sleep(0.1)

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceCheckOnce_d86f81 = Structure
    def _check_once(self):
        """执行一次检测"""
        if not self.enabled:
            return
        if not self._ensure_process():
            return

        data = self._call_mcp_tool("check_screen_changes")
        if not data:
            return

        self._consecutive_timeouts = 0  # 正常响应后重置连续超时计数
        self._scan_count += 1
        changed = data.get("changed", False)
        change_ratio = data.get("change_ratio", 0.0)
        regions = data.get("regions", [])

        if changed:
            # 计算 urgency: 归一化到 0-1
            urgency = min(change_ratio / 0.5, 1.0)

            # 注入 DifferenceDetector
            try:
                from modules.perception.difference import get_detector
                detector = get_detector()
                detector.ingest(
                    target_type="screen",
                    change_type="changed",
                    target="display",
                    details={
                        "change_ratio": change_ratio,
                        "regions": regions,
                        "width": data.get("width", 0),
                        "height": data.get("height", 0),
                    },
                    urgency=urgency,
                )
            except Exception as e:
                logger.debug(f"注入差异失败 (非致命): {e}")

            self._last_change_ratio = change_ratio
            self._consecutive_no_change = 0
            self._total_changes += 1
            self._last_activity_time = time.time()
            # 发布事件到 PerceptionEventBus（限频 2s）
            self._publish_screen_diff_event(change_ratio, regions, data)

            if change_ratio >= _HIGH_CHANGE_THRESHOLD:
                logger.debug(f"屏幕大幅变化: {change_ratio:.1%} ({len(regions)} 区域)")
        else:
            self._consecutive_no_change += 1
            self._last_change_ratio = 0.0

# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourcePublishScreenDiffEven = Structure
    def _publish_screen_diff_event(self, change_ratio: float,
                                    regions: list, data: dict) -> None:
        # @link:block ScreenDiff_Emit = Guard · Emit
        """发布屏幕差异事件到事件总线（带限频，避免刷屏）"""
        now = time.time()
        if now - self._last_event_publish_time < _PERCEPTION_EVENT_IDLE_INTERVAL:
            return
        try:
            if self._event_bus is None:
                self._event_bus = get_event_bus()
            event = PerceptionEvent(
                event_type=PerceptionEventType.SCREEN_DIFF,
                source="screen_diff_mcp",
                importance=min(change_ratio * 2, 1.0),
                payload={
                    "change_ratio": round(change_ratio, 4),
                    "intensity": round(change_ratio, 4),
                    "changed_regions": regions,
                    "width": data.get("width", 0),
                    "height": data.get("height", 0),
                },
            )
            self._event_bus.publish(event)
            self._last_event_publish_time = now
        except Exception as e:
            logger.debug(f"发布屏幕差异事件失败 (非致命): {e}")


# 全局实例
_instance: Optional[ScreenDiffSource] = None
_instance_lock = threading.Lock()


# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceGetScreenDiffSource_0 = Structure
def get_screen_diff_source() -> ScreenDiffSource:
    """端口优先取屏幕差异源：接管 ``screen_diff_source`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_screen_diff_source`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("screen_diff_source")
    if factory is None:
        return _default_screen_diff_source()
    return factory()


# @link:block FnModulesPerceptionDifferenceSourcesMcpScreenSourceDefaultScreenDiffSour = Structure
def _default_screen_diff_source() -> ScreenDiffSource:
    """获取全局 ScreenDiffSource 单例（线程安全）"""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = ScreenDiffSource()
                # 注册到 detector registry，使 enable/disable/API 管理统一
                try:
                    from modules.perception.difference.detector import get_detector
                    get_detector().registry.register(_instance)
                    if hasattr(logger, 'debug'):
                        logger.debug("ScreenDiffSource 已注册到 detector registry")
                except Exception as _reg_err:
                    logger.debug(f"注册 ScreenDiffSource 到 registry 失败 (非致命): {_reg_err}")
    return _instance
