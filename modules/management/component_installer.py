# -*- coding: utf-8 -*-
"""可观测进度的系统前置组件安装与下载管理器。

职责：
- 统一管理所有可选/必需依赖组件的真实下载与安装：
  * pip 包（pyaudio / pynput / pyautogui / pyserial / whisper / resemblyzer / vision_local_deps）
  * 系统工具（ffmpeg / flac）
  * 本地模型权重（whisper_weights / embedding_models）
- 提供真实进度回调：
  * HTTP 分块流式下载（ffmpeg 静态包、Whisper .pt 权重）：精确字节数 / 总字节 / 百分比 / 速率
  * pip 子进程流式输出解析：实时解析 Collecting / Downloading / Building / Installing 阶段与最新日志
  * HuggingFace snapshot_download 进度钩子（embedding_models）
- 支持后台异步任务、多选顺序安装、实时进度轮询 / SSE 订阅、任务中途取消。
"""
import contextlib
import hashlib
import importlib
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from infra.component_paths import ensure_components_on_path, tools_dir
from utils.logger import setup_logger

logger = setup_logger("component_installer")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_LOG_LINES = 30
MAX_STORED_TASKS = 20

# Whisper 官方 tiny 模型（与 openai-whisper 源码保持一致，用于流式带进度直下）
_WHISPER_TINY_URL = "https://openaipublic.azureedge.net/main/whisper/models/65147644a518d12f04e32d6f3b26facc3f8dd46e5390956a9424a650c0ce22b9/tiny.pt"
_WHISPER_TINY_SHA256 = "65147644a518d12f04e32d6f3b26facc3f8dd46e5390956a9424a650c0ce22b9"

# 单包 pip 组件映射
PIP_COMPONENTS: Dict[str, List[str]] = {
    "pyaudio": ["pyaudio"],
    "pynput": ["pynput"],
    "pyautogui": ["pyautogui"],
    "pyserial": ["pyserial"],
    "whisper": ["openai-whisper"],
    "resemblyzer": ["resemblyzer"],
}
PIP_IMPORTS: Dict[str, List[str]] = {
    "pyaudio": ["pyaudio"],
    "pynput": ["pynput"],
    "pyautogui": ["pyautogui"],
    "pyserial": ["serial"],
    "whisper": ["whisper"],
    "resemblyzer": ["resemblyzer"],
}

SPECIAL_COMPONENTS = {"flac", "ffmpeg", "whisper_weights", "embedding_models"}
ALL_INSTALLABLE = set(PIP_COMPONENTS.keys()) | SPECIAL_COMPONENTS


class DownloadCancelled(Exception):
    """用户主动取消下载/安装任务。"""


@dataclass
class ComponentItemProgress:
    """单个组件的实时下载/安装状态快照。"""

    component: str
    status: str = "pending"          # pending / running / installed / already_installed / failed / cancelled
    percent: float = 0.0             # 0.0 ~ 100.0
    stage: str = "等待开始"
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    detail: str = ""
    logs: List[str] = field(default_factory=list)
    started_at: float = 0.0
    finished_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "component": self.component,
            "status": self.status,
            "percent": round(max(0.0, min(100.0, float(self.percent))), 1),
            "stage": self.stage,
            "downloaded_bytes": int(self.downloaded_bytes),
            "total_bytes": int(self.total_bytes),
            "speed_bps": round(float(self.speed_bps), 1),
            "detail": self.detail,
            "logs": list(self.logs[-MAX_LOG_LINES:]),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


@dataclass
class InstallTaskState:
    """一次（单选或多选）组件安装任务的完整状态。"""

    task_id: str
    components: List[str]
    status: str = "pending"          # pending / running / done / partial / failed / cancelled
    current_component: str = ""
    items: Dict[str, ComponentItemProgress] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    version: int = 0

    @property
    def overall_percent(self) -> float:
        if not self.components:
            return 100.0
        total = sum(self.items[c].percent for c in self.components if c in self.items)
        return round(max(0.0, min(100.0, total / len(self.components))), 1)

    def to_dict(self) -> Dict[str, Any]:
        ordered_items = [self.items[c].to_dict() for c in self.components if c in self.items]
        done_count = sum(1 for it in ordered_items if it["status"] in ("installed", "already_installed"))
        failed_count = sum(1 for it in ordered_items if it["status"] == "failed")
        return {
            "task_id": self.task_id,
            "status": self.status,
            "components": list(self.components),
            "current_component": self.current_component,
            "overall_percent": self.overall_percent,
            "done_count": done_count,
            "failed_count": failed_count,
            "total_count": len(self.components),
            "items": ordered_items,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "version": self.version,
        }


def _fmt_bytes(n: int) -> str:
    if n <= 0:
        return "0 B"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _ffmpeg_install_dir() -> Path:
    """ffmpeg 安装目录：打包态写用户目录（应用包内只读），开发态写 vendor/ffmpeg。"""
    if getattr(sys, "frozen", False):
        return tools_dir() / "ffmpeg"
    return PROJECT_ROOT / "vendor" / "ffmpeg"


def _check_imports_available(import_names: Sequence[str]) -> bool:
    importlib.invalidate_caches()
    for mod in import_names:
        try:
            __import__(mod)
        except Exception:
            return False
    return True


_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024


def _download_file_with_progress(
    url: str,
    dest_path: Path,
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
    label: str = "文件",
    pct_start: float = 5.0,
    pct_end: float = 90.0,
    expected_sha256: str = "",
    max_bytes: int = _MAX_DOWNLOAD_BYTES,
) -> Path:
    """真实 HTTP 流式分块下载，实时回报已下载字节、总字节、百分比与速度，支持体积上限与中途取消。"""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "CortexAgent/0.2"})
    hasher = hashlib.sha256() if expected_sha256 else None
    t0 = time.monotonic()
    last_emit = 0.0
    downloaded = 0

    progress_cb(percent=pct_start, stage=f"正在连接下载源: {label}", downloaded_bytes=0, total_bytes=0)

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw_len = resp.headers.get("Content-Length")
            total = int(raw_len) if raw_len and raw_len.isdigit() else 0
            if max_bytes > 0 and total > max_bytes:
                raise RuntimeError(f"{label} 声明体积 ({_fmt_bytes(total)}) 超过下载上限 ({_fmt_bytes(max_bytes)})，已中止")
            progress_cb(
                percent=pct_start,
                stage=f"正在下载 {label} ({_fmt_bytes(0)} / {_fmt_bytes(total)})" if total else f"正在下载 {label}…",
                downloaded_bytes=0,
                total_bytes=total,
            )
            with open(tmp_path, "wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelled("用户取消下载")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if max_bytes > 0 and downloaded > max_bytes:
                        raise RuntimeError(f"{label} 下载体积超过上限 ({_fmt_bytes(max_bytes)})，已中止")
                    out.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    now = time.monotonic()
                    if now - last_emit >= 0.12 or (total > 0 and downloaded >= total):
                        elapsed = max(now - t0, 1e-3)
                        speed = downloaded / elapsed
                        if total > 0:
                            ratio = min(1.0, downloaded / total)
                            pct = pct_start + (pct_end - pct_start) * ratio
                            stage = f"正在下载 {label}: {_fmt_bytes(downloaded)} / {_fmt_bytes(total)} ({_fmt_bytes(int(speed))}/s)"
                        else:
                            # 服务端未返回 Content-Length 时按对数平滑推进到 pct_end-5
                            pct = min(pct_end - 5.0, pct_start + (downloaded / (1024 * 1024)) * 2.0)
                            stage = f"正在下载 {label}: {_fmt_bytes(downloaded)} ({_fmt_bytes(int(speed))}/s)"
                        progress_cb(
                            percent=pct,
                            stage=stage,
                            downloaded_bytes=downloaded,
                            total_bytes=total,
                            speed_bps=speed,
                        )
                        last_emit = now

        if expected_sha256 and hasher is not None:
            progress_cb(percent=pct_end, stage=f"正在校验 {label} SHA256…", downloaded_bytes=downloaded, total_bytes=downloaded)
            actual = hasher.hexdigest()
            if actual != expected_sha256:
                raise RuntimeError(f"{label} 校验失败 (SHA256 不匹配)")

        os.replace(tmp_path, dest_path)
        return dest_path
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as _exc:
            logger.debug("[_download_file_with_progress] 忽略 OSError: %s", _exc)
        raise


_MAX_ZIP_SINGLE_FILE_BYTES = 300 * 1024 * 1024
_MAX_ZIP_EXTRACT_BYTES = 512 * 1024 * 1024
_ZIP_COPY_CHUNK_BYTES = 65536


def _extract_member_limited(
    src: Any,
    dest_path: Path,
    *,
    max_file_bytes: int,
    remaining_total_bytes: int,
    cancel_event: Optional[threading.Event] = None,
    label: str = "组件包",
) -> int:
    """分块解压单个 zip 成员到临时文件后原子替换，严格限制单文件与总解压字节数（防 Zip Bomb）。"""
    fd, tmp_str = tempfile.mkstemp(prefix=".tmp_bin_", dir=str(dest_path.parent))
    tmp_path = Path(tmp_str)
    written = 0
    try:
        with os.fdopen(fd, "wb") as dst:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("用户取消解压")
                chunk = src.read(_ZIP_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_file_bytes:
                    raise RuntimeError(f"{label} 单文件解压体积超过上限 ({_fmt_bytes(max_file_bytes)})，已中止")
                if written > remaining_total_bytes:
                    raise RuntimeError(f"{label} 总解压体积超过上限 ({_fmt_bytes(_MAX_ZIP_EXTRACT_BYTES)})，已中止")
                dst.write(chunk)
        os.replace(tmp_path, dest_path)
        return written
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError as _exc:
            logger.debug("[_extract_member_limited] 清理临时文件失败: %s", _exc)
        raise


def _download_zip_binaries_with_progress(
    url: str,
    names: Sequence[str],
    dest: Path,
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
    label: str = "组件包",
    pct_start: float = 5.0,
    pct_end: float = 90.0,
    expected_sha256: str = "",
    require_sha256: bool = True,
    max_download_bytes: int = _MAX_DOWNLOAD_BYTES,
) -> None:
    """带实时字节进度下载 zip，防 Zip Bomb 限额解压指定可执行文件名到 dest，默认强制 SHA256 校验（fail-closed）。"""
    if require_sha256 and not expected_sha256:
        raise RuntimeError(f"{label} 缺少校验摘要 (SHA256)，拒绝安装未校验的可执行文件")
    if not expected_sha256:
        logger.warning(
            "[_download_zip_binaries_with_progress] %s 未配置 expected_sha256（已显式跳过哈希校验）",
            label,
        )
    dest.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(suffix=".zip")
    os.close(fd)
    tmp_zip = Path(tmp_str)
    dl_end = pct_start + (pct_end - pct_start) * 0.85
    try:
        _download_file_with_progress(
            url, tmp_zip, progress_cb, cancel_event=cancel_event,
            label=label, pct_start=pct_start, pct_end=dl_end,
            expected_sha256=expected_sha256,
            max_bytes=max_download_bytes,
        )
        progress_cb(percent=dl_end + 2.0, stage=f"正在解压 {label}…")
        target_set = set(names)
        total_extracted = 0
        with zipfile.ZipFile(tmp_zip) as zf:
            for member in zf.namelist():
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("用户取消解压")
                base = os.path.basename(member)
                if base in target_set:
                    remaining = _MAX_ZIP_EXTRACT_BYTES - total_extracted
                    if remaining <= 0:
                        raise RuntimeError(f"{label} 总解压体积超过上限 ({_fmt_bytes(_MAX_ZIP_EXTRACT_BYTES)})，已中止")
                    target_path = dest / base
                    with zf.open(member) as src:
                        extracted = _extract_member_limited(
                            src,
                            target_path,
                            max_file_bytes=_MAX_ZIP_SINGLE_FILE_BYTES,
                            remaining_total_bytes=remaining,
                            cancel_event=cancel_event,
                            label=label,
                        )
                    total_extracted += extracted
                    os.chmod(target_path, 0o755)
        progress_cb(percent=pct_end, stage=f"{label} 解压完成")
    finally:
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
        except OSError as _exc:
            logger.debug("[_download_zip_binaries_with_progress] 忽略 OSError: %s", _exc)


_PIP_SIZE_RE = re.compile(r"\(([\d.]+)\s*(kB|KB|MB|GB|bytes)\)", re.IGNORECASE)


def _parse_size_to_bytes(val: str, unit: str) -> int:
    try:
        num = float(val)
    except ValueError:
        return 0
    u = unit.lower()
    if u == "kb":
        return int(num * 1024)
    if u == "mb":
        return int(num * 1024 * 1024)
    if u == "gb":
        return int(num * 1024 * 1024 * 1024)
    return int(num)


def _pip_install_with_progress(
    packages: Sequence[str],
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, str]:
    """流式执行 pip install，逐行解析真实阶段进度与日志。"""
    pkg_list = list(packages)
    pkg_label = ", ".join(pkg_list)
    progress_cb(percent=5.0, stage=f"正在启动 pip 安装: {pkg_label}", log=f"$ pip install {pkg_label}")

    if getattr(sys, "frozen", False):
        target = ensure_components_on_path()
        try:
            from pip._internal.cli.main import main as _pip_main
        except ImportError:
            return False, "打包版未内置 pip，无法自动安装；请使用源码版或手动安装"
        buf = io.StringIO()
        progress_cb(percent=25.0, stage=f"正在下载并安装 {pkg_label} 到 ~/.cortex/components…")
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                _pip_main([
                    "install", "--target", target, "--upgrade", "--no-input",
                    "--disable-pip-version-check", *pkg_list,
                ])
            return True, ""
        except SystemExit as e:
            code = e.code or 0
            return code == 0, (buf.getvalue() or f"pip 退出码 {code}")[-300:]
        except Exception as e:
            return False, str(e)

    cmd = [
        sys.executable, "-m", "pip", "install",
        "--no-input", "--disable-pip-version-check", "--progress-bar", "off",
        *pkg_list,
    ]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    pct = 8.0
    tail_lines: List[str] = []
    downloaded_acc = 0

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise DownloadCancelled("用户取消安装")
            line = raw_line.strip()
            if not line:
                continue
            tail_lines.append(line)
            if len(tail_lines) > 40:
                tail_lines = tail_lines[-40:]

            low = line.lower()
            stage = ""
            if low.startswith("collecting "):
                pct = min(35.0, max(pct + 4.0, 12.0))
                stage = f"正在解析依赖: {line[11:70]}"
            elif low.startswith("downloading ") or low.startswith("using cached "):
                pct = min(72.0, max(pct + 6.0, 38.0))
                m = _PIP_SIZE_RE.search(line)
                if m:
                    downloaded_acc += _parse_size_to_bytes(m.group(1), m.group(2))
                if low.startswith("using cached "):
                    pkg_token = line[13:].strip().split()[0][:60]
                    stage = f"正在使用缓存: {pkg_token}"
                else:
                    pkg_token = line[12:].strip().split()[0][:60]
                    stage = f"正在下载: {pkg_token}"
            elif "preparing metadata" in low or "building wheel" in low:
                pct = min(82.0, max(pct + 4.0, 74.0))
                stage = "正在构建依赖轮子…"
            elif low.startswith("installing collected packages"):
                pct = max(pct, 86.0)
                stage = "正在写入安装文件…"
            elif low.startswith("successfully installed"):
                pct = 95.0
                stage = "安装完成，正在验证导入…"

            progress_cb(
                percent=pct,
                stage=stage or None,
                downloaded_bytes=downloaded_acc if downloaded_acc > 0 else None,
                log=line[:200],
            )
        rc = proc.wait(timeout=30)
        if rc == 0:
            return True, ""
        return False, ("\n".join(tail_lines[-6:]))[-300:]
    except DownloadCancelled:
        raise
    except Exception as e:
        try:
            proc.kill()
        except OSError as _exc:
            logger.debug("[_pip_install_with_progress] 强杀 pip 子进程失败: %s", _exc)
        return False, str(e)


def _install_pip_component(
    component: str,
    packages: Sequence[str],
    import_names: Sequence[str],
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    pkg_label = ", ".join(packages)
    if _check_imports_available(import_names):
        progress_cb(percent=100.0, stage=f"{pkg_label} 已安装")
        return {"ok": True, "status": "already_installed", "detail": f"{pkg_label} 已安装"}
    ok, detail = _pip_install_with_progress(packages, progress_cb, cancel_event=cancel_event)
    if not ok:
        return {"ok": False, "status": "install_failed", "detail": detail or f"{pkg_label} 安装失败"}
    progress_cb(percent=97.0, stage="正在验证模块导入…")
    if _check_imports_available(import_names):
        progress_cb(percent=100.0, stage=f"{pkg_label} 安装完成")
        return {"ok": True, "status": "installed", "detail": f"{pkg_label} 安装成功"}
    return {"ok": False, "status": "install_failed", "detail": f"{pkg_label} 安装后 import 失败"}


def _run_cmd_with_progress(
    cmd: List[str],
    label: str,
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, str]:
    progress_cb(percent=10.0, stage=f"正在执行: {' '.join(cmd)}", log=f"$ {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    pct = 15.0
    tail: List[str] = []
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise DownloadCancelled("用户取消安装")
            line = raw.strip()
            if not line:
                continue
            tail.append(line)
            if len(tail) > 30:
                tail = tail[-30:]
            pct = min(90.0, pct + 3.0)
            progress_cb(percent=pct, stage=f"{label}: {line[:70]}", log=line[:200])
        rc = proc.wait(timeout=30)
        return rc == 0, "\n".join(tail[-6:])[-300:]
    except DownloadCancelled:
        raise
    except Exception as e:
        try:
            proc.kill()
        except OSError as _exc:
            logger.debug("[_run_cmd_with_progress] 强杀子进程失败: %s", _exc)
        return False, str(e)


def _install_flac_with_progress(
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    if shutil.which("flac"):
        progress_cb(percent=100.0, stage="flac 已安装")
        return {"ok": True, "status": "already_installed", "detail": "flac 已安装"}
    system = platform.system()
    if system == "Darwin":
        cmd = ["brew", "install", "flac"]
    elif system == "Windows":
        cmd = ["winget", "install", "Xiph.FLAC", "--accept-package-agreements", "--accept-source-agreements"]
    else:
        cmd = ["sudo", "apt-get", "install", "-y", "flac"]
    ok, detail = _run_cmd_with_progress(cmd, "安装 flac", progress_cb, cancel_event=cancel_event)
    if ok and shutil.which("flac"):
        progress_cb(percent=100.0, stage="flac 安装完成")
        return {"ok": True, "status": "installed", "detail": "flac 安装成功"}
    return {"ok": False, "status": "install_failed", "detail": detail or "flac 安装失败"}


def _install_ffmpeg_with_progress(
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    from api.doctor import _check_ffmpeg

    if _check_ffmpeg()["ok"]:
        progress_cb(percent=100.0, stage="ffmpeg 已可用")
        return {"ok": True, "status": "already_installed", "detail": "ffmpeg 已可用"}
    system = platform.system()
    dest = _ffmpeg_install_dir()
    allow_unverified = os.environ.get("CORTEX_ALLOW_UNVERIFIED_FFMPEG", "0") == "1"
    ffmpeg_sha = os.environ.get("CORTEX_FFMPEG_ZIP_SHA256", "").strip().lower()
    ffprobe_sha = os.environ.get("CORTEX_FFPROBE_ZIP_SHA256", "").strip().lower()
    if system == "Darwin":
        if shutil.which("brew"):
            ok, _ = _run_cmd_with_progress(["brew", "install", "ffmpeg"], "安装 ffmpeg", progress_cb, cancel_event=cancel_event)
            if ok and _check_ffmpeg()["ok"]:
                progress_cb(percent=100.0, stage="ffmpeg 安装完成")
                return {"ok": True, "status": "installed", "detail": "ffmpeg 安装成功"}
        _download_zip_binaries_with_progress(
            "https://evermeet.cx/ffmpeg/getrelease/zip", ["ffmpeg"], dest,
            progress_cb, cancel_event=cancel_event, label="ffmpeg", pct_start=5.0, pct_end=50.0,
            expected_sha256=ffmpeg_sha, require_sha256=not allow_unverified,
        )
        _download_zip_binaries_with_progress(
            "https://evermeet.cx/ffmpeg/getrelease/ffprobe/zip", ["ffprobe"], dest,
            progress_cb, cancel_event=cancel_event, label="ffprobe", pct_start=52.0, pct_end=95.0,
            expected_sha256=ffprobe_sha, require_sha256=not allow_unverified,
        )
        if _check_ffmpeg()["ok"]:
            progress_cb(percent=100.0, stage=f"ffmpeg 下载到 {dest}")
            return {"ok": True, "status": "installed", "detail": f"ffmpeg 下载到 {dest}"}
        return {"ok": False, "status": "install_failed", "detail": "下载完成但 ffmpeg 未被识别"}
    if system == "Windows":
        if shutil.which("winget"):
            ok, _ = _run_cmd_with_progress(
                ["winget", "install", "Gyan.FFmpeg", "--accept-package-agreements", "--accept-source-agreements"],
                "安装 ffmpeg",
                progress_cb,
                cancel_event=cancel_event,
            )
            if ok and _check_ffmpeg()["ok"]:
                progress_cb(percent=100.0, stage="ffmpeg 安装完成")
                return {"ok": True, "status": "installed", "detail": "ffmpeg 安装成功"}
        url = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        _download_zip_binaries_with_progress(
            url, ["ffmpeg.exe", "ffprobe.exe"], dest,
            progress_cb, cancel_event=cancel_event, label="ffmpeg", pct_start=5.0, pct_end=95.0,
            expected_sha256=ffmpeg_sha, require_sha256=not allow_unverified,
        )
        if _check_ffmpeg()["ok"]:
            progress_cb(percent=100.0, stage=f"ffmpeg 下载到 {dest}")
            return {"ok": True, "status": "installed", "detail": f"ffmpeg 下载到 {dest}"}
        return {"ok": False, "status": "install_failed", "detail": "下载完成但 ffmpeg 未被识别"}
    ok, detail = _run_cmd_with_progress(
        ["sudo", "apt-get", "install", "-y", "ffmpeg"], "安装 ffmpeg", progress_cb, cancel_event=cancel_event,
    )
    if ok and _check_ffmpeg()["ok"]:
        progress_cb(percent=100.0, stage="ffmpeg 安装完成")
        return {"ok": True, "status": "installed", "detail": "ffmpeg 安装成功"}
    return {"ok": False, "status": "install_failed", "detail": detail or "ffmpeg 安装失败"}


def _install_whisper_weights_with_progress(
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    cache_dir = Path.home() / ".cache" / "whisper"
    if cache_dir.is_dir() and any(cache_dir.glob("*.pt")):
        progress_cb(percent=100.0, stage="Whisper 权重已缓存")
        return {"ok": True, "status": "already_installed", "detail": f"Whisper 权重已缓存: {cache_dir}"}
    target = cache_dir / "tiny.pt"
    _download_file_with_progress(
        _WHISPER_TINY_URL,
        target,
        progress_cb,
        cancel_event=cancel_event,
        label="Whisper tiny.pt",
        pct_start=2.0,
        pct_end=96.0,
        expected_sha256=_WHISPER_TINY_SHA256,
    )
    progress_cb(percent=100.0, stage="Whisper tiny 权重下载完成")
    return {"ok": True, "status": "installed", "detail": f"Whisper tiny 权重已下载至 {target}"}


def _install_embedding_models_with_progress(
    progress_cb: Callable[..., None],
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    from config.settings import settings

    cache_root = Path(settings.EMBEDDING_CACHE_FOLDER)
    if not cache_root.is_absolute():
        cache_root = PROJECT_ROOT / cache_root
    if cache_root.is_dir() and any(cache_root.iterdir()):
        progress_cb(percent=100.0, stage="Embedding 模型已存在")
        return {"ok": True, "status": "already_installed", "detail": f"Embedding 模型已就绪: {cache_root}"}

    model_id = settings.EMBEDDING_MODEL
    repo_id = model_id if "/" in model_id else f"sentence-transformers/{model_id}"
    progress_cb(percent=5.0, stage=f"准备下载 Embedding 模型: {repo_id}", log=f"repo={repo_id} -> {cache_root}")

    try:
        from huggingface_hub import snapshot_download
        from tqdm.auto import tqdm as _BaseTqdm

        cache_root.mkdir(parents=True, exist_ok=True)
        total_acc = {"total": 0, "done": 0}

        class _ProgressTqdm(_BaseTqdm):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                if kwargs.get("unit") in ("B", "iB", "bytes") and self.total:
                    total_acc["total"] += int(self.total)

            def update(self, n=1):
                if cancel_event is not None and cancel_event.is_set():
                    raise DownloadCancelled("用户取消 Embedding 模型下载")
                super().update(n)
                if getattr(self, "unit", "") in ("B", "iB", "bytes"):
                    total_acc["done"] += int(n)
                    tot = max(total_acc["total"], total_acc["done"], 1)
                    pct = 10.0 + 85.0 * min(1.0, total_acc["done"] / tot)
                    progress_cb(
                        percent=pct,
                        stage=f"正在下载 Embedding: {_fmt_bytes(total_acc['done'])} / {_fmt_bytes(tot)}",
                        downloaded_bytes=total_acc["done"],
                        total_bytes=tot,
                    )

        endpoint = (getattr(settings, "HF_MIRROR", "") or "").strip() or None
        snapshot_download(
            repo_id=repo_id,
            cache_dir=str(cache_root),
            endpoint=endpoint,
            tqdm_class=_ProgressTqdm,
        )
        progress_cb(percent=100.0, stage="Embedding 模型下载完成")
        return {"ok": True, "status": "installed", "detail": f"Embedding 模型已下载至 {cache_root}"}
    except DownloadCancelled:
        raise
    except Exception as e:
        return {"ok": False, "status": "install_failed", "detail": f"Embedding 下载失败: {e}"}


def run_component_installer(
    component: str,
    progress_cb: Optional[Callable[..., None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """同步执行单个组件安装，同时通过 progress_cb 推送实时进度。"""
    cb = progress_cb or (lambda **_: None)
    if component in PIP_COMPONENTS:
        return _install_pip_component(
            component, PIP_COMPONENTS[component], PIP_IMPORTS[component],
            cb, cancel_event=cancel_event,
        )
    if component == "flac":
        return _install_flac_with_progress(cb, cancel_event=cancel_event)
    if component == "ffmpeg":
        return _install_ffmpeg_with_progress(cb, cancel_event=cancel_event)
    if component == "whisper_weights":
        return _install_whisper_weights_with_progress(cb, cancel_event=cancel_event)
    if component == "embedding_models":
        return _install_embedding_models_with_progress(cb, cancel_event=cancel_event)
    raise ValueError(f"不支持的组件: {component}")


class ComponentInstallManager:
    """线程安全的组件下载/安装任务管理器，支持轮询与实时事件订阅（SSE）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tasks: Dict[str, InstallTaskState] = {}
        self._order: List[str] = []
        self._cond = threading.Condition(self._lock)

    def start_task(
        self,
        components: Sequence[str],
        installer_fn: Callable[..., Dict[str, Any]] = run_component_installer,
    ) -> Dict[str, Any]:
        """创建并异步启动安装任务，支持多选组件顺序下载。"""
        cleaned: List[str] = []
        seen = set()
        for raw in components:
            name = str(raw or "").strip()
            if not name or name in seen:
                continue
            if name not in ALL_INSTALLABLE:
                raise ValueError(f"不支持的组件: {name}")
            seen.add(name)
            cleaned.append(name)
        if not cleaned:
            raise ValueError("请至少选择一个要下载的组件")

        task_id = f"inst_{uuid.uuid4().hex[:10]}"
        items = {c: ComponentItemProgress(component=c) for c in cleaned}
        task = InstallTaskState(task_id=task_id, components=cleaned, status="running", items=items)

        with self._cond:
            self._tasks[task_id] = task
            self._order.append(task_id)
            while len(self._order) > MAX_STORED_TASKS:
                old_id = self._order.pop(0)
                if old_id != task_id:
                    self._tasks.pop(old_id, None)
            snapshot = task.to_dict()
            self._cond.notify_all()

        t = threading.Thread(
            target=self._run_worker,
            args=(task, installer_fn),
            name=f"component-install-{task_id}",
            daemon=True,
        )
        t.start()
        return snapshot

    def _update_item(self, task: InstallTaskState, comp: str, **kwargs: Any) -> None:
        with self._cond:
            it = task.items[comp]
            if kwargs.get("percent") is not None:
                it.percent = max(0.0, min(100.0, float(kwargs["percent"])))
            if kwargs.get("stage"):
                it.stage = str(kwargs["stage"])
            if kwargs.get("downloaded_bytes") is not None:
                it.downloaded_bytes = int(kwargs["downloaded_bytes"])
            if kwargs.get("total_bytes") is not None:
                it.total_bytes = int(kwargs["total_bytes"])
            if kwargs.get("speed_bps") is not None:
                it.speed_bps = float(kwargs["speed_bps"])
            if kwargs.get("status"):
                it.status = str(kwargs["status"])
            if kwargs.get("detail") is not None:
                it.detail = str(kwargs["detail"])
            log_line = kwargs.get("log")
            if log_line:
                it.logs.append(str(log_line))
                if len(it.logs) > MAX_LOG_LINES:
                    it.logs = it.logs[-MAX_LOG_LINES:]
            task.version += 1
            self._cond.notify_all()

    def _run_worker(
        self,
        task: InstallTaskState,
        installer_fn: Callable[..., Dict[str, Any]],
    ) -> None:
        ok_count = 0
        fail_count = 0
        cancelled = False

        for comp in task.components:
            if task.cancel_event.is_set():
                cancelled = True
                self._update_item(task, comp, status="cancelled", stage="已取消", detail="任务已取消")
                continue

            with self._cond:
                task.current_component = comp
                task.items[comp].status = "running"
                task.items[comp].started_at = time.time()
                task.items[comp].stage = f"准备安装 {comp}…"
                task.version += 1
                self._cond.notify_all()

            def _cb(_comp: str = comp, **kw: Any) -> None:
                self._update_item(task, _comp, **kw)

            try:
                res = installer_fn(comp, progress_cb=_cb, cancel_event=task.cancel_event)
                ok = bool(res.get("ok"))
                st = str(res.get("status") or ("installed" if ok else "failed"))
                if ok:
                    ok_count += 1
                    final_st = "already_installed" if st == "already_installed" else "installed"
                    self._update_item(
                        task, comp,
                        status=final_st,
                        percent=100.0,
                        stage=res.get("detail") or "已完成",
                        detail=res.get("detail") or "",
                    )
                else:
                    fail_count += 1
                    self._update_item(
                        task, comp,
                        status="failed",
                        stage="安装失败",
                        detail=res.get("detail") or "安装失败",
                    )
            except DownloadCancelled as exc:
                cancelled = True
                self._update_item(task, comp, status="cancelled", stage="已取消", detail=str(exc))
            except Exception as exc:
                fail_count += 1
                logger.warning("[ComponentInstaller] %s 安装异常: %s", comp, exc)
                self._update_item(task, comp, status="failed", stage="安装异常", detail=str(exc))
            finally:
                with self._cond:
                    task.items[comp].finished_at = time.time()
                    task.version += 1
                    self._cond.notify_all()

        with self._cond:
            task.current_component = ""
            task.finished_at = time.time()
            if cancelled:
                task.status = "cancelled"
            elif fail_count == 0:
                task.status = "done"
            elif ok_count > 0:
                task.status = "partial"
            else:
                task.status = "failed"
            task.version += 1
            self._cond.notify_all()

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._cond:
            t = self._tasks.get(task_id)
            return t.to_dict() if t is not None else None

    def list_tasks(self) -> List[Dict[str, Any]]:
        with self._cond:
            return [self._tasks[tid].to_dict() for tid in reversed(self._order) if tid in self._tasks]

    def cancel_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self._cond:
            t = self._tasks.get(task_id)
            if t is None:
                return None
            t.cancel_event.set()
            t.version += 1
            self._cond.notify_all()
            return t.to_dict()

    def wait_for_update(self, task_id: str, last_version: int, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
        """阻塞等待任务版本推进或超时（供 SSE 流使用）。"""
        with self._cond:
            t = self._tasks.get(task_id)
            if t is None:
                return None
            if t.version == last_version and t.status in ("pending", "running"):
                self._cond.wait(timeout=timeout)
            t = self._tasks.get(task_id)
            return t.to_dict() if t is not None else None
