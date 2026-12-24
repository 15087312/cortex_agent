"""macOS 原生 ScreenCaptureKit 高频屏幕采集桥接模块。

移植自 MiG-NJU/MiniSkydive (`ScreenCaptureEngine.swift`, Apache-2.0)，适配 Cortex Skydive Runtime：
- 通过独立编译的 Swift ScreenCaptureKit 辅助进程 (`skydive_sck_helper`) 持续采集 4~8 FPS 硬件加速屏幕流；
- 在 Swift 端完成 64×36 网格灰度变化检测与系统合成器级窗口排除 (`--exclude-pids`)；
- 通过二进制长度前缀协议 `[4B meta_len][JSON][4B jpeg_len][JPEG]` 零临时文件直传 Python 内存缓冲；
- 在非 macOS、权限未授予或未编译场景下自动优雅回落至现有 `screencapture` / `mss` 采集通路。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from PIL import Image

from utils.logger import setup_logger

logger = setup_logger("skydive_native_capture")

_NATIVE_DIR = Path(__file__).resolve().parent / "native"
_SWIFT_SRC = _NATIVE_DIR / "skydive_sck_helper.swift"
_HELPER_BIN = _NATIVE_DIR / "skydive_sck_helper"
_MAX_PACKET_BYTES = 16 * 1024 * 1024  # 16 MB 单帧安全上限


@dataclass(frozen=True)
class NativeFramePacket:
    image: Image.Image
    jpeg_bytes: bytes
    sequence: int
    width: int
    height: int
    changed_rect: Tuple[int, int, int, int]
    change_ratio: float
    timestamp: float
    display_id: int = 0


def _read_exact(stream: io.BufferedIOBase, n: int) -> Optional[bytes]:
    """从可能短读的管道/非缓冲流中循环读取精确 n 字节；遇 EOF 返回 None。"""
    if n <= 0:
        return b""
    chunks: List[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks) if len(chunks) > 1 else chunks[0]


def parse_framed_packet(stream: io.BufferedIOBase) -> Optional[NativeFramePacket]:
    """从二进制流读取一帧 `[4B meta_len][meta JSON][4B jpeg_len][JPEG]` 数据包。"""
    hdr = _read_exact(stream, 4)
    if hdr is None:
        return None
    (meta_len,) = struct.unpack(">I", hdr)
    if meta_len <= 0 or meta_len > 65536:
        return None
    meta_raw = _read_exact(stream, meta_len)
    if meta_raw is None:
        return None
    j_hdr = _read_exact(stream, 4)
    if j_hdr is None:
        return None
    (jpeg_len,) = struct.unpack(">I", j_hdr)
    if jpeg_len <= 0 or jpeg_len > _MAX_PACKET_BYTES:
        return None
    jpeg_raw = _read_exact(stream, jpeg_len)
    if jpeg_raw is None:
        return None
    try:
        meta = json.loads(meta_raw.decode("utf-8"))
        if not isinstance(meta, dict):
            return None
        with Image.open(io.BytesIO(jpeg_raw)) as raw_img:
            img = raw_img.convert("RGB").copy()
    except (UnicodeDecodeError, json.JSONDecodeError, OSError, ValueError):
        return None
    import math as _math
    rect = meta.get("changedRect")
    if isinstance(rect, list) and len(rect) == 4:
        try:
            rect_tuple = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        except (TypeError, ValueError, OverflowError):
            rect_tuple = (0, 0, img.width, img.height)
    else:
        rect_tuple = (0, 0, img.width, img.height)
    try:
        cr = float(meta.get("changeRatio") or 0.0)
        change_ratio = cr if _math.isfinite(cr) else 0.0
    except (TypeError, ValueError, OverflowError):
        change_ratio = 0.0
    try:
        ts_raw = float(meta.get("timestamp") or 0.0)
        ts_val = ts_raw if (_math.isfinite(ts_raw) and ts_raw > 0) else time.time()
    except (TypeError, ValueError, OverflowError):
        ts_val = time.time()
    try:
        seq = int(meta.get("sequence") or 0)
        width = int(meta.get("width") or img.width)
        height = int(meta.get("height") or img.height)
        display_id = int(meta.get("displayId") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return NativeFramePacket(
        image=img,
        jpeg_bytes=jpeg_raw,
        sequence=seq,
        width=width,
        height=height,
        changed_rect=rect_tuple,
        change_ratio=change_ratio,
        timestamp=ts_val,
        display_id=display_id,
    )


_COMPILE_LOCK = threading.Lock()


def ensure_sck_helper_binary(*, allow_compile: bool = True) -> Optional[Path]:
    """确保 macOS ScreenCaptureKit 辅助二进制已就绪（若源码更新则按需自动 swiftc 编译）。"""
    if sys.platform != "darwin":
        return None
    if _HELPER_BIN.is_file() and os.access(_HELPER_BIN, os.X_OK):
        if not _SWIFT_SRC.is_file() or _HELPER_BIN.stat().st_mtime >= _SWIFT_SRC.stat().st_mtime:
            return _HELPER_BIN
    if not allow_compile or not _SWIFT_SRC.is_file():
        return _HELPER_BIN if (_HELPER_BIN.is_file() and os.access(_HELPER_BIN, os.X_OK)) else None
    with _COMPILE_LOCK:
        if _HELPER_BIN.is_file() and os.access(_HELPER_BIN, os.X_OK):
            if _HELPER_BIN.stat().st_mtime >= _SWIFT_SRC.stat().st_mtime:
                return _HELPER_BIN
        swiftc = shutil.which("swiftc")
        if not swiftc:
            return None
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix=".skydive_sck_helper.", suffix=".tmp", dir=str(_NATIVE_DIR))
        os.close(fd)
        tmp_bin = Path(tmp_name)
        cmd = [
            swiftc,
            "-O",
            "-parse-as-library",
            str(_SWIFT_SRC),
            "-o",
            str(tmp_bin),
            "-framework",
            "ScreenCaptureKit",
            "-framework",
            "CoreGraphics",
            "-framework",
            "CoreImage",
            "-framework",
            "CoreMedia",
            "-framework",
            "CoreVideo",
            "-framework",
            "AppKit",
            "-framework",
            "ImageIO",
            "-framework",
            "UniformTypeIdentifiers",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.returncode != 0:
                logger.warning(f"[SCK] swiftc 编译失败: {(res.stderr or '')[:300]}")
                tmp_bin.unlink(missing_ok=True)
                return None
            os.chmod(tmp_bin, 0o755)
            tmp_bin.replace(_HELPER_BIN)
            logger.info(f"[SCK] macOS ScreenCaptureKit 采集辅助器编译完成: {_HELPER_BIN}")
            return _HELPER_BIN
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            tmp_bin.unlink(missing_ok=True)
            logger.warning(f"[SCK] swiftc 编译异常: {exc}")
            return None


class ScreenCaptureKitStream:
    """macOS ScreenCaptureKit 常驻高频流采集器（~4-8 FPS，无临时文件，自动回落）。"""

    def __init__(
        self,
        *,
        max_edge: int = 1280,
        jpeg_quality: float = 0.68,
        fps: float = 5.0,
        exclude_pids: Optional[Iterable[int]] = None,
        helper_bin: Optional[Path] = None,
        on_frame: Optional[Callable[[NativeFramePacket], None]] = None,
    ):
        self.max_edge = max(320, int(max_edge))
        self.jpeg_quality = max(0.35, min(0.95, float(jpeg_quality)))
        self.fps = max(1.0, min(15.0, float(fps)))
        self.exclude_pids: List[int] = [int(p) for p in (exclude_pids or []) if int(p) > 0]
        self._helper_bin = helper_bin
        self._on_frame = on_frame

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stdin_lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._running = False
        self._latest: Optional[NativeFramePacket] = None
        self._frames_received: int = 0
        self.last_error: str = ""

    @property
    def running(self) -> bool:
        return self._running

    @property
    def frames_received(self) -> int:
        return self._frames_received

    def _resolve_bin(self) -> Optional[Path]:
        if self._helper_bin is not None:
            return self._helper_bin if self._helper_bin.is_file() else None
        return ensure_sck_helper_binary(allow_compile=True)

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return True
            bin_path = self._resolve_bin()
            if bin_path is None:
                self.last_error = "ScreenCaptureKit helper 不可用"
                return False
            cmd = [
                str(bin_path),
                "--stream",
                "--max-edge",
                str(self.max_edge),
                "--quality",
                f"{self.jpeg_quality:.2f}",
                "--fps",
                f"{self.fps:.1f}",
            ]
            if self.exclude_pids:
                cmd.extend(["--exclude-pids", ",".join(str(p) for p in self.exclude_pids)])
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
            except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
                self.last_error = f"启动 SCK 采集进程失败: {exc}"
                return False
            self._proc = proc
            self._running = True
            self.last_error = ""
            self._reader = threading.Thread(
                target=self._read_loop,
                args=(proc,),
                daemon=True,
                name="skydive-sck-reader",
            )
            self._stderr_reader = threading.Thread(
                target=self._drain_stderr,
                args=(proc,),
                daemon=True,
                name="skydive-sck-stderr",
            )
            self._reader.start()
            self._stderr_reader.start()
            return True

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        stderr = proc.stderr
        if stderr is None:
            return
        try:
            for raw_line in iter(stderr.readline, b""):
                txt = raw_line.decode("utf-8", errors="ignore").strip()
                if txt:
                    self.last_error = txt[:300]
                    logger.debug("[sck-stderr] %s", txt[:300])
        except (OSError, ValueError) as _exc:
            logger.debug("[_drain_stderr] 读取 SCK stderr 结束: %s", _exc)

    def _read_loop(self, proc: subprocess.Popen) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while self._running:
                pkt = parse_framed_packet(stdout)
                if pkt is None:
                    break
                with self._lock:
                    self._latest = pkt
                    self._frames_received += 1
                    self._cond.notify_all()
                if self._on_frame is not None:
                    try:
                        self._on_frame(pkt)
                    except Exception as _exc:
                        logger.warning("[_read_loop] 帧回调 _on_frame 异常: %s", _exc)
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError, ValueError):
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.SubprocessError, ValueError) as _exc:
                        logger.debug("[_read_loop] 强杀采集子进程失败: %s", _exc)
            with self._lock:
                if self._proc is proc:
                    self._running = False
                self._cond.notify_all()

    def get_latest_frame(self, *, max_age_s: float = 1.5) -> Optional[NativeFramePacket]:
        with self._lock:
            pkt = self._latest
        if pkt is None:
            return None
        if max_age_s > 0 and (time.time() - pkt.timestamp) > max_age_s:
            return None
        return pkt

    def request_fresh_frame(self, *, timeout_s: float = 1.5) -> Optional[NativeFramePacket]:
        """向常驻 SCK 采集流发送 `FRESH` 指令复用已有 filter 立即抓一帧（避免重启 Swift 子进程）。"""
        with self._lock:
            if not self._running or self._proc is None or self._proc.stdin is None:
                return None
            proc = self._proc
            prev_count = self._frames_received
        try:
            with self._stdin_lock:
                if proc.stdin is None or proc.poll() is not None:
                    return None
                proc.stdin.write(b"FRESH\n")
                proc.stdin.flush()
        except Exception as exc:
            self.last_error = str(exc)
            logger.debug("[capture_fresh_once] 单帧采集异常: %s", exc)
            return None
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        with self._cond:
            while self._frames_received <= prev_count and self._running and self._proc is proc:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            if self._frames_received > prev_count:
                return self._latest
        return None

    def capture_fresh_once(self, *, timeout_s: float = 3.0) -> Optional[NativeFramePacket]:
        """按需调用 `--once` 立即抓一帧最新画面（用于操作后精确验证）。"""
        bin_path = self._resolve_bin()
        if bin_path is None:
            return None
        cmd = [
            str(bin_path),
            "--once",
            "--max-edge",
            str(self.max_edge),
            "--quality",
            f"{self.jpeg_quality:.2f}",
        ]
        if self.exclude_pids:
            cmd.extend(["--exclude-pids", ",".join(str(p) for p in self.exclude_pids)])
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
            if res.returncode != 0 or not res.stdout:
                err_txt = (res.stderr or b"").decode("utf-8", errors="ignore").strip()
                if err_txt:
                    self.last_error = err_txt[:300]
                return None
            return parse_framed_packet(io.BytesIO(res.stdout))
        except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
            self.last_error = str(exc)
            logger.debug("[capture_fresh_once] 单帧采集异常: %s", exc)
            return None

    def stop(self) -> None:
        with self._lock:
            self._running = False
            proc, self._proc = self._proc, None
            reader, self._reader = self._reader, None
            err_reader = getattr(self, "_stderr_reader", None)
            self._stderr_reader = None
            self._cond.notify_all()
        if proc is not None:
            if proc.stdin is not None:
                try:
                    with self._stdin_lock:
                        proc.stdin.write(b"STOP\n")
                        proc.stdin.flush()
                except (OSError, UnicodeError, ValueError, TypeError) as _exc:
                    logger.debug("[stop] 发送 STOP 指令失败: %s", _exc)
                try:
                    proc.stdin.close()
                except OSError as _exc:
                    logger.debug("[stop] 关闭 SCK stdin 失败: %s", _exc)
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError, ValueError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError, ValueError) as _exc:
                    logger.debug("[stop] 强杀采集子进程失败: %s", _exc)
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)
        if err_reader is not None and err_reader.is_alive():
            err_reader.join(timeout=0.5)
        if proc is not None:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError as _exc:
                        logger.debug("[stop] 关闭采集子进程管道失败: %s", _exc)

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            pkt = self._latest
            return {
                "backend": "screencapturekit",
                "running": self._running,
                "frames_received": self._frames_received,
                "latest_seq": pkt.sequence if pkt else 0,
                "latest_size": [pkt.width, pkt.height] if pkt else None,
                "last_error": self.last_error,
            }


# ── 进程级共享 ScreenCaptureKit 单实例管理器（Skydive 与桌宠共用同一采集流，绝不开两个实例） ──

_SHARED_SCK_LOCK = threading.Lock()
_SHARED_SCK_STREAM: Optional[ScreenCaptureKitStream] = None
_SHARED_SCK_OWNERS: set[str] = set()


def acquire_shared_sck_stream(
    owner: str,
    *,
    max_edge: int = 1152,
    jpeg_quality: float = 0.72,
    fps: float = 5.0,
    exclude_pids: Optional[Iterable[int]] = None,
    helper_bin: Optional[Path] = None,
    stream_cls: Optional[type] = None,
) -> Optional[ScreenCaptureKitStream]:
    """获取或启动进程级唯一的 ScreenCaptureKitStream，按 owner 引用计数共享生命周期。"""
    global _SHARED_SCK_STREAM
    tag = str(owner or "default").strip() or "default"
    with _SHARED_SCK_LOCK:
        cur = _SHARED_SCK_STREAM
        if cur is not None and cur.running:
            _SHARED_SCK_OWNERS.add(tag)
            return cur
        if cur is not None:
            try:
                cur.stop()
            except (OSError, RuntimeError, AttributeError, ValueError) as exc:
                logger.debug("[shared-sck] 清理已停止的旧共享采集流异常: %s", exc)
            _SHARED_SCK_STREAM = None
            _SHARED_SCK_OWNERS.clear()
        cls = stream_cls or ScreenCaptureKitStream
        eff_edge = max(1152, int(max_edge))
        sck = cls(
            max_edge=eff_edge,
            jpeg_quality=jpeg_quality,
            fps=fps,
            exclude_pids=exclude_pids,
            helper_bin=helper_bin,
        )
        if sck.start():
            _SHARED_SCK_STREAM = sck
            _SHARED_SCK_OWNERS.add(tag)
            logger.info(
                "[shared-sck] 启动共享 ScreenCaptureKit 单实例 (owner=%s, max_edge=%s, fps=%.1f)",
                tag,
                eff_edge,
                float(fps),
            )
            return sck
        return None


def release_shared_sck_stream(owner: str) -> None:
    """释放某个 owner 对共享 ScreenCaptureKitStream 的引用；仅在最后一个 owner 退出时停止子进程。"""
    global _SHARED_SCK_STREAM
    tag = str(owner or "default").strip() or "default"
    to_stop: Optional[ScreenCaptureKitStream] = None
    with _SHARED_SCK_LOCK:
        _SHARED_SCK_OWNERS.discard(tag)
        if not _SHARED_SCK_OWNERS and _SHARED_SCK_STREAM is not None:
            to_stop = _SHARED_SCK_STREAM
            _SHARED_SCK_STREAM = None
    if to_stop is not None:
        try:
            to_stop.stop()
            logger.info("[shared-sck] 所有使用者已释放，停止共享 ScreenCaptureKit 单实例")
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
            logger.debug("[shared-sck] 停止共享采集流异常: %s", exc)


def get_shared_sck_stream() -> Optional[ScreenCaptureKitStream]:
    """只读获取当前正在运行的共享 ScreenCaptureKitStream（不主动创建新实例）。"""
    with _SHARED_SCK_LOCK:
        cur = _SHARED_SCK_STREAM
        return cur if (cur is not None and cur.running) else None


def shared_sck_status() -> Dict[str, Any]:
    """返回共享 ScreenCaptureKit 单实例当前状态与活跃使用者列表。"""
    with _SHARED_SCK_LOCK:
        cur = _SHARED_SCK_STREAM
        owners = sorted(_SHARED_SCK_OWNERS)
        return {
            "running": bool(cur is not None and cur.running),
            "owners": owners,
            "stats": cur.stats() if cur is not None else None,
        }

