"""
MCP Screen Diff Server — 像素级帧差检测

作为 MCP stdio server 运行，通过 MCP_SERVERS 配置启动。
独立子进程，维护帧缓冲，持续检测屏幕像素变化。

暴露工具:
- check_screen_changes: 截图 + 帧差分析，返回变化面积和区域
- capture_screenshot: 截取当前屏幕并返回 base64

依赖:
- screencapture (macOS 内置)
- opencv-python (可选，降级到 numpy)
"""
import base64
import io
import json
import sys
import os
import traceback
import time

import numpy as np

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from utils.logger import setup_logger


logger = setup_logger(__name__)
_available = True
_cv2 = None

# 分析图像最大宽度（daemon 已按此缩放；保留供兼容参考）
_MAX_ANALYZE_WIDTH = 1280
# 截图链路单段耗时超过此值打 warn，用于定位周期性取帧慢（如 ~36min 一次）卡在哪一段
_SLOW_STAGE_THRESHOLD = 2.0


# @link:block FnInfraMcpServersScreenDiffServerLogWarn_8493e0 = Structure
def _log_warn(msg: str):
    sys.stderr.write(f"[screen_diff_server] {msg}\n")
    sys.stderr.flush()

try:
    import cv2
    _cv2 = cv2
except ImportError:
    _available = False


# @link:block FnInfraMcpServersScreenDiffServerSend_a766fc = Structure
def _send(msg: dict):
    line = json.dumps(msg, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


# ── 帧缓冲 ──

_prev_frame: np.ndarray | None = None
_frame_count: int = 0


# @link:block FnInfraMcpServersScreenDiffServerCaptureScreen_afbc96 = Structure
def _capture_screen() -> np.ndarray | None:
    """截图并返回 numpy array (BGR)

    只从常驻截图 daemon 取帧，**不再本地 screencapture**：
    - daemon 是唯一持有屏幕录制授权的进程，本地回退会重新触发权限弹窗；
    - diff / monitor 两个子进程同时回退会争抢截图资源，形成"越慢越回退"的正反馈；
    - 取帧失败直接返回 None，由父进程下一轮轮询重试即可（daemon 恢复后自然拿到新帧）。

    耗时埋点：对 daemon 取帧 / ping 分段计时，超过 _SLOW_STAGE_THRESHOLD 打 warn，
    用于定位周期性（~36min）超时到底卡在哪一段。
    """
    from utils.screen_capture import SCREENSHOT_ENABLED
    if not SCREENSHOT_ENABLED:
        return None

    try:
        from utils.screen_capture_daemon_client import get_frame_bytes, ping as daemon_ping
        t_frame = time.time()
        daemon_png = get_frame_bytes(max_width=1280)
        elapsed_frame = time.time() - t_frame
        if elapsed_frame >= _SLOW_STAGE_THRESHOLD:
            _log_warn(f"daemon 取帧慢: {elapsed_frame:.1f}s")
        if daemon_png:
            img_data = np.frombuffer(daemon_png, dtype=np.uint8)
            if _cv2:
                return _cv2.imdecode(img_data, _cv2.IMREAD_COLOR)
            from PIL import Image
            pil_img = Image.open(io.BytesIO(daemon_png))
            return np.array(pil_img)[:, :, ::-1]

        # 取帧失败：ping 探活，区分 daemon 不在线 / 在线但慢
        t_ping = time.time()
        try:
            online = bool(daemon_ping(timeout=1.0))
        except Exception:
            online = False
        elapsed_ping = time.time() - t_ping
        if elapsed_ping >= _SLOW_STAGE_THRESHOLD:
            _log_warn(f"daemon ping 慢: {elapsed_ping:.1f}s")
        if online:
            _log_warn("daemon 在线但取帧失败，本轮跳过截图（下一轮重试）")
        else:
            _log_warn("daemon 不在线，本轮跳过截图（等待自动拉起）")
    except Exception as e:
        _log_warn(f"daemon 取帧异常: {e}，本轮跳过截图")
    return None


# @link:block FnInfraMcpServersScreenDiffServerComputeFrameDiff_ec1a44 = Structure
def _compute_frame_diff(current: np.ndarray, prev: np.ndarray) -> dict:
    """计算两帧之间的像素差异

    Returns:
        {has_changed, change_ratio, changed_regions, width, height}
    """
    if current.shape != prev.shape:
        return {
            "has_changed": True,
            "change_ratio": 1.0,
            "changed_regions": [],
            "width": current.shape[1],
            "height": current.shape[0],
        }

    # 转灰度
    if len(current.shape) == 3:
        if _cv2:
            gray_curr = _cv2.cvtColor(current, _cv2.COLOR_BGR2GRAY)
            gray_prev = _cv2.cvtColor(prev, _cv2.COLOR_BGR2GRAY)
        else:
            gray_curr = current[:, :, 1].astype(np.int16)
            gray_prev = prev[:, :, 1].astype(np.int16)
    else:
        gray_curr = current.astype(np.int16) if _cv2 is None else current
        gray_prev = prev.astype(np.int16) if _cv2 is None else prev

    total_pixels = current.shape[0] * current.shape[1]

    if _cv2:
        # 高斯模糊去噪
        blurred_curr = _cv2.GaussianBlur(gray_curr, (5, 5), 0)
        blurred_prev = _cv2.GaussianBlur(gray_prev, (5, 5), 0)
        diff = _cv2.absdiff(blurred_curr, blurred_prev)
        _, thresh = _cv2.threshold(diff, 25, 255, _cv2.THRESH_BINARY)

        # 形态学去噪
        kernel = _cv2.getStructuringElement(_cv2.MORPH_RECT, (3, 3))
        thresh = _cv2.morphologyEx(thresh, _cv2.MORPH_CLOSE, kernel)
        thresh = _cv2.morphologyEx(thresh, _cv2.MORPH_OPEN, kernel)

        changed_pixels = _cv2.countNonZero(thresh)
        change_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0

        # 提取变化区域
        regions = []
        contours, _ = _cv2.findContours(thresh, _cv2.RETR_EXTERNAL, _cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            area = _cv2.contourArea(contour)
            if area >= 200:
                x, y, w, h = _cv2.boundingRect(contour)
                regions.append({"x": int(x), "y": int(y), "w": int(w), "h": int(h)})

        return {
            "has_changed": change_ratio >= 0.01,
            "change_ratio": round(change_ratio, 4),
            "changed_regions": regions[:20],
            "width": current.shape[1],
            "height": current.shape[0],
        }
    else:
        # numpy 降级
        diff = np.abs(gray_curr - gray_prev)
        thresh = (diff > 25).astype(np.uint8)
        changed_pixels = np.count_nonzero(thresh)
        change_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0

        regions = []
        if change_ratio >= 0.01:
            ys, xs = np.where(thresh > 0)
            if len(ys) > 0:
                regions.append({
                    "x": int(xs.min()), "y": int(ys.min()),
                    "w": int(xs.max() - xs.min()),
                    "h": int(ys.max() - ys.min()),
                })

        return {
            "has_changed": change_ratio >= 0.01,
            "change_ratio": round(change_ratio, 4),
            "changed_regions": regions,
            "width": current.shape[1],
            "height": current.shape[0],
        }


# ── MCP handler ──


# @link:block FnInfraMcpServersScreenDiffServerHandleInitialize_4f76c2 = Structure
def _handle_initialize(req: dict):
    _send({
        "jsonrpc": "2.0",
        "id": req.get("id"),
        "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "screen_diff", "version": "0.1.0"},
        },
    })


# @link:block FnInfraMcpServersScreenDiffServerHandleListTools_69c791 = Structure
def _handle_list_tools(req: dict):
    tools = [
        {
            "name": "check_screen_changes",
            "description": "截取当前屏幕并与上一帧比较，检测像素级变化，返回变化比例和区域",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "capture_screenshot",
            "description": "截取当前屏幕并返回 base64 编码的 PNG 图像",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "get_stats",
            "description": "获取帧差检测统计信息（总帧数、变化检测次数等）",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
    ]

    _send({
        "jsonrpc": "2.0",
        "id": req.get("id"),
        "result": {"tools": tools},
    })


# @link:block _handle_check_screen_changes_Emit = Emit
def _handle_check_screen_changes(_params: dict) -> dict:
    global _prev_frame, _frame_count

    frame = _capture_screen()
    if frame is None:
        return {"content": [{"type": "text", "text": json.dumps({"error": "截图失败"})}]}

    _frame_count += 1

    if _prev_frame is None:
        # 首帧，无上一帧（返回变化比例 100%）
        _prev_frame = frame
        result_data = {
            "changed": True,
            "change_ratio": 1.0,
            "regions": [],
            "width": frame.shape[1],
            "height": frame.shape[0],
            "frame_count": _frame_count,
        }
        return {"content": [{"type": "text", "text": json.dumps(result_data)}]}

    diff_result = _compute_frame_diff(frame, _prev_frame)
    _prev_frame = frame

    result_data = {
        "changed": diff_result["has_changed"],
        "change_ratio": diff_result["change_ratio"],
        "regions": diff_result["changed_regions"],
        "width": diff_result["width"],
        "height": diff_result["height"],
        "frame_count": _frame_count,
    }
    return {"content": [{"type": "text", "text": json.dumps(result_data)}]}





# @link:block FnInfraMcpServersScreenDiffServerHandleCaptureScreenshot_be4943 = Structure
def _handle_capture_screenshot(_params: dict) -> dict:
    frame = _capture_screen()
    if frame is None:
        return {"content": [{"type": "text", "text": "截图失败"}]}

    if _cv2:
        _, buffer = _cv2.imencode(".png", frame)
        b64 = base64.b64encode(buffer.tobytes()).decode("utf-8")
    else:
        # numpy 降级: PIL 编码
        from PIL import Image
        rgb = frame[:, :, ::-1]  # BGR → RGB
        pil_img = Image.fromarray(rgb)
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("utf-8")

    return {
        "content": [{
            "type": "text",
            "text": json.dumps({
                "mime_type": "image/png",
                "data": b64,
                "width": frame.shape[1],
                "height": frame.shape[0],
            }),
        }]
    }


# @link:block FnInfraMcpServersScreenDiffServerHandleGetStats_9467e3 = Structure
def _handle_get_stats(_params: dict) -> dict:
    global _frame_count, _prev_frame
    return {
        "content": [{
            "type": "text",
            "text": json.dumps({
                "frame_count": _frame_count,
                "has_previous_frame": _prev_frame is not None,
            }),
        }]
    }


_TOOL_HANDLERS = {
    "check_screen_changes": _handle_check_screen_changes,
    "capture_screenshot": _handle_capture_screenshot,
    "get_stats": _handle_get_stats,
}


# @link:block FnInfraMcpServersScreenDiffServerHandleCallTool_912751 = Structure
def _handle_call_tool(req: dict):
    params = req.get("params", {})
    name = params.get("name", "")
    arguments = params.get("arguments", {})

    handler = _TOOL_HANDLERS.get(name)
    if not handler:
        result = {
            "content": [{"type": "text", "text": f"未知工具: {name}"}],
            "isError": True,
        }
    else:
        try:
            result = handler(arguments)
        except Exception as e:
            result = {
                "content": [{"type": "text", "text": f"执行失败: {e}\n{traceback.format_exc()}"}],
                "isError": True,
            }

    _send({
        "jsonrpc": "2.0",
        "id": req.get("id"),
        "result": result,
    })


# @link:block FnInfraMcpServersScreenDiffServerMain_9721c6 = Structure
def main():
    # 防残留: 绑定后端进程（env > ~/.cortex/backend_pid.json），后端退出则自动退出。
    # 正常路径靠 stdin EOF 退出，此处兜底 stdin 被重定向/未关闭的场景。
    try:
        _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        if _root not in sys.path:
            sys.path.insert(0, _root)
        from infra.watchdog import bind_backend
        bind_backend(fail_after=0)
    except (ImportError, RuntimeError, AttributeError, TypeError, ValueError) as _swallowed_err:
        logger.debug(f"[main] ignored Exception: {_swallowed_err}")
    if not _available:
        error_msg = json.dumps({
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32000, "message": "opencv-python 未安装 (pip install opencv-python)"},
        })
        sys.stderr.write(error_msg + "\n")
        sys.stderr.flush()
        return

    # 心跳日志（2分钟一次）
    _log_heartbeat_interval = 120.0
    _last_heartbeat_log = time.time()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = req.get("method", "")
        if method == "initialize":
            _handle_initialize(req)
        elif method == "notifications/initialized":
            pass
        elif method == "tools/list":
            _handle_list_tools(req)
        elif method == "tools/call":
            _handle_call_tool(req)
        elif "id" in req:
            _send({"jsonrpc": "2.0", "id": req.get("id"), "error": {"code": -32601, "message": f"Method not found: {method}"}})

        # 心跳日志（不依赖 stderr 事件）
        now = time.time()
        if now - _last_heartbeat_log >= _log_heartbeat_interval:
            _last_heartbeat_log = now
            pass  # 日志由主进程通过 MCP get_stats 查看


if __name__ == "__main__":
    main()
