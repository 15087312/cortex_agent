"""子进程 stderr 排空线程 — 防止管道写满导致子进程死锁。

背景：MCP 子进程以 stderr=subprocess.PIPE 启动，但过去从没有人读它的 stderr。
子进程的 `_log_warn` 持续往 stderr 写；管道缓冲区（macOS 64KB）一旦写满，
子进程就阻塞在 `sys.stderr.write()`，无法再处理 MCP 请求 —— 表现为"进程仍存活
但持续无响应"，只能等父进程兜底强杀。这也曾让耗时埋点日志永远看不到。

本模块提供一个守护线程持续排空 stderr 并落日志（带去重限频，避免刷屏）。
"""
import threading
import time
from typing import Optional


class StderrDrain:
    """排空一个子进程的 stderr，把每行按 WARNING 落日志（内容去重 + 限频）。"""

# @link:block FnModulesPerceptionDifferenceSourcesStderrDrainInit_06a964 = Structure
    def __init__(self, logger, label: str):
        self._logger = logger
        self._label = label
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_log_ts = 0.0
        self._last_msg = ""
        self._interval = 5.0  # 同一类消息最小重报间隔（秒）

# @link:block FnModulesPerceptionDifferenceSourcesStderrDrainStart_4e667d = Structure
    def start(self, proc):
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, args=(proc,), daemon=True,
            name=f"{self._label}-stderr-drain",
        )
        self._thread.start()

# @link:block FnModulesPerceptionDifferenceSourcesStderrDrainStop_1254c8 = Structure
    def stop(self, join_timeout: float = 3.0):
        self._running = False
        if self._thread:
            self._thread.join(timeout=join_timeout)
            self._thread = None

# @link:block FnModulesPerceptionDifferenceSourcesStderrDrainLoop_d8786a = Structure
    def _loop(self, proc):
        stderr = getattr(proc, "stderr", None)
        if not stderr:
            return
        while self._running:
            try:
                line = stderr.readline()
            except Exception:
                break
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            msg = line.rstrip("\n")
            if not msg:
                continue
            self._log(msg)

    # 无害的库级告警：只排空、不落日志（Pillow 解码截图时的 iCCP 警告等）。
    _IGNORE_SUBSTRINGS = (
        "libpng warning",
        "iCCP:",
        "known incorrect sRGB profile",
    )

# @link:block FnModulesPerceptionDifferenceSourcesStderrDrainLog_ef05d9 = Structure
    def _log(self, msg: str):
        # 排空是主要目的；日志做去重 + 限频，避免高频 warn 刷屏。
        if any(s in msg for s in self._IGNORE_SUBSTRINGS):
            return
        now = time.time()
        if msg == self._last_msg and now - self._last_log_ts < self._interval:
            return
        self._last_msg = msg
        self._last_log_ts = now
        try:
            self._logger.warning(f"[{self._label}/stderr] {msg}")
        except Exception:
            pass
