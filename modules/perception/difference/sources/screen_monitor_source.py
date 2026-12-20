"""
屏幕内容源 — 持久子进程调用 screen_monitor_server 提取 OCR + 视觉分析

使用 MCP JSON-RPC 持久子进程模式（与 ScreenDiffSource 一致）。
首次初始化时加载 RapidOCR 模型 (~10s)，后续调用 <1s。
发布 SCREEN_OCR / SCREEN_UI 事件到事件总线。
"""
import json
import os
import subprocess
import sys
import threading
import time
from queue import Queue, Empty
from typing import Optional

from utils.logger import setup_logger
from modules.perception.difference.sources._stderr_drain import StderrDrain

logger = setup_logger("screen_monitor_source")

DEFAULT_INTERVAL = 3.0
_RESPONSE_TIMEOUT = 30.0
# 连续 N 次无响应即重启。stderr 排空已消除"管道写满假死"，存活进程连续 2 次
# 无响应基本可判定为真卡死；阈值取 2 以保证恢复及时。
_FORCE_RESTART_TIMEOUTS = 2


class ScreenMonitorSource:
    """屏幕内容源 — 持久 MCP 子进程 + 后台线程"""

    source_type = "screen_monitor"

    # 活跃实例追踪（强引用）：WeakSet 会在对象被 GC 后丢失追踪，conftest 清理
    # 找不到它就无法 stop()，但它 spawn 的子进程仍存活 → 遗留幽灵进程。
    # stop() 里会显式 discard，不会无限增长。
    _all_instances: "set[ScreenMonitorSource]" = set()

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceInit_56f2a0 = Structure
    def __init__(self, server_script: str = None, interval: float = None):
        self._interval = interval or DEFAULT_INTERVAL
        ScreenMonitorSource._all_instances.add(self)
        self._server_script = server_script or self._find_server_script()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_text_lines: list = []
        # 持久子进程状态
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.RLock()
        self._rpc_lock = threading.Lock()  # 串行化 _call_mcp_tool 的请求/响应
        self._reader_running = False
        self._reader_thread: Optional[threading.Thread] = None
        self._resp_queue: Queue = Queue()
        # stderr 排空：子进程 stderr=PIPE 若不读会写满 → 阻塞 → "存活但无响应"
        self._stderr_drain = StderrDrain(logger, "screen_monitor_server")
        self._proc_restarts = 0
        self._consecutive_timeouts = 0  # 连续超时计数：>=2 才强制重启，避免误杀健康进程

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceFindServerScript_ = Structure
    @staticmethod
    def _find_server_script() -> str:
        project_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        )
        return os.path.join(project_root, "infra", "mcp", "servers", "screen_monitor_server.py")

    # ── 生命周期 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceStart_50ffe5 = Structure
    def start(self) -> None:
        # @link:block ScreenMonitor_Guard = Guard
        if self._running:
            return
        self._running = True
        # 子进程初始化（cv2 + RapidOCR 模型加载，本机约 2s、慢机可能数十秒）放到后台线程，
        # 不再同步阻塞 lifespan —— 否则 /health 要等它完成，进而挡住 cortex --qt 的窗口。
        # 与 mcp_screen_source 一致：_run_loop 首次 _check/ensure_process 时懒建立进程。
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="screen-monitor")
        self._thread.start()
        logger.info("屏幕内容源已启动（子进程后台预热中）")

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceStop_c7739e = Structure
    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=3)
            self._thread = None
        self._close_process()
        ScreenMonitorSource._all_instances.discard(self)
        logger.info("屏幕内容源已停止")

    # ── 持久子进程管理 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceEnsureProcess_f91 = Structure
    def _ensure_process(self) -> bool:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return True
            self._close_process()
            try:
                script = self._server_script
                if not os.path.exists(script):
                    logger.warning(f"screen_monitor_server.py 未找到: {script}")
                    return False
                self._proc = subprocess.Popen(
                    [sys.executable, script],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, bufsize=1,
                )
                self._reader_running = True
                self._reader_thread = threading.Thread(
                    target=self._read_stdout_loop, daemon=True, name="screen-monitor-reader"
                )
                self._reader_thread.start()
                drain = getattr(self, "_stderr_drain", None)
                if drain:
                    drain.start(self._proc)

                init_req = {"jsonrpc": "2.0", "id": "init_1", "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                                       "clientInfo": {"name": "cortex-screen-monitor", "version": "1.0"}}}
                self._send_request(init_req)
                resp = self._read_response(timeout=180.0, expected_id="init_1")
                if resp and "result" in resp:
                    self._send_request({"jsonrpc": "2.0", "method": "notifications/initialized"})
                    self._proc_restarts += 1
                    logger.info(f"screen_monitor_server 已启动 (重启 #{self._proc_restarts})")
                    return True
                else:
                    logger.warning(f"screen_monitor_server 初始化失败: {resp}")
                    self._close_process()
                    return False
            except Exception as e:
                logger.error(f"screen_monitor_server 启动失败: {e}")
                self._close_process()
                return False

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceCloseProcess_a538 = Structure
    def _close_process(self):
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
        while not self._resp_queue.empty():
            try:
                self._resp_queue.get_nowait()
            except Empty:
                break

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceSendRequest_60c93 = Structure
    def _send_request(self, req: dict):
        with self._lock:
            if self._proc and self._proc.stdin:
                self._proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()

    _req_counter: int = 0

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceCallMcpTool_4b7a6 = Structure
    def _call_mcp_tool(self, tool_name: str, arguments: dict = None) -> Optional[dict]:
        rpc_lock = getattr(self, "_rpc_lock", None)
        if rpc_lock is None:
            rpc_lock = threading.Lock()
            self._rpc_lock = rpc_lock
        with rpc_lock:
            ScreenMonitorSource._req_counter += 1
            req_id = f"tool_{ScreenMonitorSource._req_counter}"
            req = {"jsonrpc": "2.0", "id": req_id,
                   "method": "tools/call", "params": {"name": tool_name, "arguments": arguments or {}}}
            t0 = time.time()
            self._send_request(req)
            resp = self._read_response(timeout=_RESPONSE_TIMEOUT, expected_id=req_id)
            elapsed = time.time() - t0
            if elapsed > 15:
                logger.debug(f"[{tool_name}] 响应 {elapsed:.1f}s (慢)")
            if resp and "result" in resp:
                for item in resp["result"].get("content", []):
                    if item.get("type") == "text":
                        text = item.get("text", "")
                        if tool_name == "analyze_ui_elements":
                            return self._parse_ui_elements(text)
                        return {"text": text}
            else:
                # 单次超时只记日志；连续 2 次无响应即重启（stderr 已持续排空，不会假死）。
                self._consecutive_timeouts += 1
                if self._consecutive_timeouts >= _FORCE_RESTART_TIMEOUTS:
                    alive = self._proc is not None and self._proc.poll() is None
                    logger.error(
                        f"[{tool_name}] 连续 {self._consecutive_timeouts} 次无响应 "
                        f"(超时 {_RESPONSE_TIMEOUT}s, 等待 {elapsed:.1f}s, 进程{'存活' if alive else '已退出'})，"
                        "强制重启子进程"
                    )
                    self._close_process()
                else:
                    logger.error(
                        f"[{tool_name}] 无响应 (超时 {_RESPONSE_TIMEOUT}s, 实际等待 {elapsed:.1f}s)，"
                        "下轮重试"
                    )
            return None

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceReadResponse_de8f = Structure
    def _read_response(self, timeout: float = 5.0, expected_id: Optional[str] = None) -> Optional[dict]:
        """按 JSON-RPC id 取响应；丢弃超时后迟到的旧响应，避免结果错位。"""
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            try:
                line = self._resp_queue.get(timeout=remaining)
            except Empty:
                return None
            try:
                resp = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(resp, dict):
                continue
            if expected_id is None or resp.get("id") == expected_id:
                return resp
            logger.debug(f"[_read_response] 丢弃过期响应 id={resp.get('id')} (期望 {expected_id})")

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceReadStdoutLoop_7d = Structure
    def _read_stdout_loop(self):
        while self._reader_running:
            try:
                if self._proc and self._proc.stdout:
                    line = self._proc.stdout.readline()
                    if line:
                        self._resp_queue.put(line.strip())
                    else:
                        break
                else:
                    time.sleep(0.05)
            except Exception:
                time.sleep(0.1)

    # ── 后台循环 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceRunLoop_6705a2 = Structure
    def _run_loop(self):
        while self._running:
            try:
                if not self._ensure_process():
                    time.sleep(self._interval)
                    continue
                result = self._call_mcp_tool("analyze_ui_elements")
                if result and result.get("elements"):
                    self._consecutive_timeouts = 0  # 正常响应后重置连续超时计数
                    self._publish_to_event_bus(result["elements"])
                else:
                    # 有响应但结果为空（如截图失败）也视为正常——只有真正无响应才算超时
                    if result is not None:
                        self._consecutive_timeouts = 0
            except Exception as e:
                logger.debug(f"屏幕内容分析失败: {e}")
            time.sleep(self._interval)

    # ── UI 元素解析 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceParseUiElements_1 = Structure
    @staticmethod
    def _parse_ui_elements(raw_text: str) -> dict:
        """解析 analyze_ui_elements 的结构化输出"""
        import re
        elements = []
        for line in raw_text.split("\n"):
            m = re.search(r'\[(\w+)\]\s*"([^"]+)"\s*位置=\(([\d,]+)\)-\(([\d,]+)\)\s*置信度=([\d.]+)', line)
            if m:
                etype, text, pos1, pos2, conf = m.groups()
                x1, y1 = pos1.split(",")
                x2, y2 = pos2.split(",")
                elements.append({
                    "type": etype,
                    "text": text.strip(),
                    "x": int(x1), "y": int(y1),
                    "w": int(x2) - int(x1), "h": int(y2) - int(y1),
                    "confidence": float(conf),
                })
        return {"elements": elements}

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceFilterAndDiff_ed9 = Structure
    def _filter_and_diff(self, elements: list) -> tuple[list, list]:
        """过滤高置信度元素，对比上次找出新变化"""
        high_conf = [e for e in elements if e["confidence"] >= 0.7 and len(e["text"]) > 1]
        high_conf.sort(key=lambda e: e["confidence"], reverse=True)

        current_texts = {e["text"] for e in high_conf}
        prev_texts = set(self._last_text_lines) if isinstance(self._last_text_lines, list) else set()

        new_elements = [e for e in high_conf if e["text"] not in prev_texts]
        changed_elements = [e for e in high_conf if e["text"] in current_texts]

        self._last_text_lines = list(current_texts)[-100:]
        return new_elements, changed_elements

    # ── 公共方法 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceAnalyzeUiElements = Structure
    def analyze_ui_elements(self, confidence_threshold: float = 0.3) -> dict:
        """公共 API: 同步分析屏幕 UI 元素（供 LLM 工具调用，非后台过滤）"""
        if not self._ensure_process():
            return {"elements": []}
        result = self._call_mcp_tool("analyze_ui_elements", {"confidence_threshold": confidence_threshold})
        return result if result else {"elements": []}

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceCallCaptureAndAna = Structure
    def _call_capture_and_analyze(self) -> str:
        """公共 API: 同步获取屏幕分析文本（用于预热/测试）"""
        if not self._ensure_process():
            return ""
        result = self._call_mcp_tool("capture_and_analyze", {"extract_text": True})
        return result.get("text", "") if result else ""

    # ── 事件发布 ──

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourcePublishToEventBus = Structure
    def _publish_to_event_bus(self, elements: list):
        # @link:block ScreenMonitor_Emit = Guard · Emit
        if not elements:
            return
        new_elems, _ = self._filter_and_diff(elements)
        if not new_elems:
            return

        # 新变化的文本行（按置信度降序已排序）
        text_lines = [e["text"] for e in new_elems[:15]]
        top_conf = new_elems[:5]
        summary_lines = [f'  {e["text"]} ({e["confidence"]:.0%})' for e in top_conf]

        try:
            from modules.perception.events.bus import get_event_bus
            from modules.perception.events.types import PerceptionEvent, PerceptionEventType

            event_bus = get_event_bus()

            event_bus.publish(PerceptionEvent(
                event_type=PerceptionEventType.SCREEN_OCR,
                source="screen_monitor",
                importance=0.5,
                payload={
                    "source_type": "screen_monitor",
                    "text": "\n".join(text_lines),
                    "new_lines": text_lines,
                    "changed_count": len(new_elems),
                    "top_elements": summary_lines,
                    "intensity": min(0.9, len(new_elems) * 0.1),
                },
            ))

            event_bus.publish(PerceptionEvent(
                event_type=PerceptionEventType.SCREEN_UI,
                source="screen_monitor",
                importance=0.3,
                payload={
                    "source_type": "screen_monitor",
                    "element_count": len(elements),
                    "high_conf_count": len([e for e in elements if e["confidence"] >= 0.7]),
                    "new_count": len(new_elems),
                    "description": f"屏幕元素: {len(elements)} 个, 高置信度新增 {len(new_elems)} 个",
                    "intensity": 0.3,
                },
            ))
        except Exception as e:
            logger.debug(f"发布屏幕内容事件失败: {e}")

# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceParseTextLines_04 = Structure
    @staticmethod
    def _parse_text_lines(text: str) -> list:
        lines = []
        in_text_section = False
        for line in text.split("\n"):
            stripped = line.strip()
            if "检测到的文字:" in stripped:
                in_text_section = True
                continue
            if in_text_section:
                if stripped.startswith('"') and stripped.endswith('"'):
                    lines.append(stripped[1:-1].strip())
                elif stripped and not stripped.startswith("-") and not stripped.startswith("屏幕"):
                    lines.append(stripped)
            if stripped.startswith("按钮") and "区域:" in stripped:
                in_text_section = False
        return [l for l in lines if l and len(l) > 1]


# @link:block FnModulesPerceptionDifferenceSourcesScreenMonitorSourceGetScreenMonitorS = Structure
def get_screen_monitor_source() -> ScreenMonitorSource:
    return ScreenMonitorSource()
