"""StderrDrain 单元测试 — 防子进程 stderr 管道写满死锁 + 埋点日志可见。"""
import io
import threading
import time
from unittest.mock import MagicMock

from modules.perception.difference.sources._stderr_drain import StderrDrain


class _FakeProc:
    def __init__(self, stream):
        self.stderr = stream
        self._exited = False

    def poll(self):
        return 0 if self._exited else None


def test_drain_reads_stderr_and_logs():
    """排空线程持续读 stderr 并落 WARNING 日志（埋点可见）。"""
    stream = io.StringIO("daemon 取帧慢: 3.2s\n")
    log = MagicMock()
    proc = _FakeProc(stream)

    drain = StderrDrain(log, "screen_diff")
    drain.start(proc)
    try:
        # 等线程读到并写出日志
        deadline = time.time() + 2
        while time.time() < deadline and not log.warning.call_count:
            time.sleep(0.02)
        assert log.warning.call_count >= 1
        msg = log.warning.call_args[0][0]
        assert "screen_diff/stderr" in msg
        assert "daemon 取帧慢" in msg
    finally:
        drain.stop()


def test_drain_dedups_same_message():
    """同一条消息在间隔内只报一次，避免高频 warn 刷屏。"""
    stream = io.StringIO("daemon ping 慢: 2.1s\ndaemon ping 慢: 2.1s\n")
    log = MagicMock()
    proc = _FakeProc(stream)

    drain = StderrDrain(log, "screen_diff")
    drain._interval = 999  # 拉长去重窗口，确保两条相同消息只报一次
    drain.start(proc)
    try:
        deadline = time.time() + 2
        while time.time() < deadline and log.warning.call_count < 1:
            time.sleep(0.02)
        time.sleep(0.1)
        assert log.warning.call_count == 1
    finally:
        drain.stop()


def test_drain_no_stderr_noop():
    """stderr 为空时 start/stop 不抛异常。"""
    drain = StderrDrain(MagicMock(), "x")
    proc = MagicMock()
    proc.stderr = None
    drain.start(proc)
    time.sleep(0.05)
    drain.stop()
