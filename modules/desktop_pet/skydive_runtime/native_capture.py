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
    meta = json.loads(meta_raw.decode("utf-8"))
    img = Image.open(io.BytesIO(jpeg_raw)).convert("RGB")
    rect = meta.get("changedRect") or [0, 0, img.width, img.height]
    rect_tuple = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])) if len(rect) == 4 else (0, 0, img.width, img.height)
    return NativeFramePacket(
        image=img,
        jpeg_bytes=jpeg_raw,
        sequence=int(meta.get("sequence") or 0),
        width=int(meta.get("width") or img.width),
        height=int(meta.get("height") or img.height),
        changed_rect=rect_tuple,
        change_ratio=float(meta.get("changeRatio") or 0.0),
        timestamp=float(meta.get("timestamp") or time.time()),
        display_id=int(meta.get("displayId") or 0),
    )


def ensure_sck_helper_binary(*, allow_compile: bool = True) -> Optional[Path]:
    """确保 macOS ScreenCaptureKit 辅助二进制已就绪（若源码更新则按需自动 swiftc 编译）。"""
    if sys.platform != "darwin":
        return None
    if _HELPER_BIN.is_file() and os.access(_HELPER_BIN, os.X_OK):
        if not _SWIFT_SRC.is_file() or _HELPER_BIN.stat().st_mtime >= _SWIFT_SRC.stat().st_mtime:
            return _HELPER_BIN
    if not allow_compile or not _SWIFT_SRC.is_file():
        return _HELPER_BIN if (_HELPER_BIN.is_file() and os.access(_HELPER_BIN, os.X_OK)) else None
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    tmp_bin = _NATIVE_DIR / f".skydive_sck_helper.tmp.{os.getpid()}"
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
    except Exception as exc:
        logger.warning(f"[SCK] 编译异常: {exc}")
        tmp_bin.unlink(missing_ok=True)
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
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
            except Exception as exc:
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
            self._reader.start()
            return True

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
                if self._on_frame is not None:
                    try:
                        self._on_frame(pkt)
                    except Exception as _exc:
                        logger.warning("[_read_loop] 帧回调 _on_frame 异常: %s", _exc)
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            if proc.poll() is not None and proc.stderr is not None:
                try:
                    err_txt = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                    if err_txt:
                        self.last_error = err_txt[:300]
                except OSError as _exc:
                    logger.debug("[_read_loop] 读取子进程 stderr 失败: %s", _exc)
            with self._lock:
                if self._proc is proc:
                    self._running = False

    def get_latest_frame(self, *, max_age_s: float = 1.5) -> Optional[NativeFramePacket]:
        with self._lock:
            pkt = self._latest
        if pkt is None:
            return None
        if max_age_s > 0 and (time.time() - pkt.timestamp) > max_age_s:
            return None
        return pkt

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
                return None
            return parse_framed_packet(io.BytesIO(res.stdout))
        except Exception as exc:
            self.last_error = str(exc)
            return None

    def stop(self) -> None:
        with self._lock:
            self._running = False
            proc, self._proc = self._proc, None
            reader, self._reader = self._reader, None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except OSError as _exc:
                    logger.debug("[stop] 强杀采集子进程失败: %s", _exc)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError as _exc:
                        logger.debug("[stop] 关闭采集子进程管道失败: %s", _exc)
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)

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
