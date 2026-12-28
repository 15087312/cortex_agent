"""Skydive 实时桌面助手 API。沿用 /stream/pet 的鉴权、限流与桌宠开关。

接口：/v2/session/*、/v2/memory/recall、/v2/exclude-regions、/overlay/stream (SSE)、/ws (WebSocket)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import TYPE_CHECKING, Any, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, field_validator

from modules.desktop_pet.pet_engine import PetEngine
from modules.desktop_pet.skydive_runtime.access import DiveError, check_access
from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    OverlayCommand,
    get_session_manager,
)

if TYPE_CHECKING:
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator

_LOOPBACK_CLIENT_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def _local_page(request: Request, response: Response):
    from infra.local_session import local_origin

    origin = (request.headers.get("origin") or "").strip()
    fetch_site = (request.headers.get("sec-fetch-site") or "same-origin").strip().lower()
    if (origin and not local_origin(origin)) or fetch_site != "same-origin":
        raise HTTPException(403, "请通过本机桌宠页面操作")
    response.headers["Cache-Control"] = "no-store"


def _ws_local_origin_ok(websocket: WebSocket) -> bool:
    """B4：同时校验客户端回环地址（含 X-Forwarded-For 链路）、Sec-Fetch-Site 与 Origin，防止远程/跨站直连 WS。"""
    from infra.local_session import local_origin

    xff = (websocket.headers.get("x-forwarded-for") or "").strip()
    if xff:
        hops = [h.strip() for h in xff.split(",") if h.strip()]
        if any(h not in _LOOPBACK_CLIENT_HOSTS for h in hops):
            return False
    client = getattr(websocket, "client", None)
    host = (getattr(client, "host", "") or "").strip()
    if host not in _LOOPBACK_CLIENT_HOSTS:
        return False
    if (websocket.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
        return False
    origin = (websocket.headers.get("origin") or "").strip()
    if origin and not local_origin(origin):
        return False
    return True


def _check_v2_access(*, require_vision_key: bool = True) -> None:
    """统一校验桌宠开关、工具白名单、屏幕理解工具与视觉 API 密钥。"""
    from config.settings import settings

    try:
        check_access(PetEngine.get_instance())
    except DiveError as exc:
        raise HTTPException(409, str(exc)) from None
    if require_vision_key and not settings.effective_vision_api_key:
        raise HTTPException(409, "请先配置支持图片输入的视觉 API")


# P0-07：每个 HTTP 端点单独挂载 _local_page 依赖，避免 WebSocket 路由因缺少 Request/Response 抛出 TypeError，
# 同时保持单层扁平 APIRouter（兼容 FastAPI 0.141+ 路由树遍历）
router = APIRouter(prefix="/skydive")
_LOCAL_HTTP_DEPS = [Depends(_local_page)]


_MAX_REGION_ABS_COORD = 100000
_MAX_ALLOWED_APPS = 64
_MAX_APP_NAME_LEN = 256
_MAX_WS_MSG_CHARS = 65536
_MAX_WS_CONCURRENT_TASKS = 8


def _validate_allowed_apps(apps: Any) -> List[str]:
    if not isinstance(apps, list):
        raise ValueError("allowed_apps 必须为字符串列表")
    if len(apps) > _MAX_ALLOWED_APPS:
        raise ValueError(f"allowed_apps 数量不能超过 {_MAX_ALLOWED_APPS}")
    out: List[str] = []
    for item in apps:
        s = str(item or "").strip()
        if not s:
            continue
        if len(s) > _MAX_APP_NAME_LEN:
            raise ValueError(f"应用名称长度不能超过 {_MAX_APP_NAME_LEN} 字符")
        out.append(s)
    return out


def _validate_region_box(value: Any, *, allow_negative: bool = False) -> Optional[Tuple[int, int, int, int]]:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("region 必须为 4 个整数 [x1, y1, x2, y2]")
    coords = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("region 坐标必须为整数")
        if abs(item) > _MAX_REGION_ABS_COORD:
            raise ValueError(f"region 坐标超出合理范围 (±{_MAX_REGION_ABS_COORD})")
        coords.append(item)
    x1, y1, x2, y2 = coords
    if (not allow_negative and (x1 < 0 or y1 < 0)) or x2 <= x1 or y2 <= y1:
        raise ValueError("region 必须满足 x1 < x2 且 y1 < y2")
    return (x1, y1, x2, y2)


def _validate_region_ratio(value: Any) -> Optional[Tuple[float, float, float, float]]:
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("allowed_region_ratio 必须为 4 个 0~1 之间的数字 [rx1, ry1, rx2, ry2]")
    vals = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("allowed_region_ratio 元素必须为数字")
        f = float(item)
        if not (0.0 <= f <= 1.0):
            raise ValueError("allowed_region_ratio 必须在 [0, 1] 范围内")
        vals.append(f)
    rx1, ry1, rx2, ry2 = vals
    if rx2 <= rx1 or ry2 <= ry1:
        raise ValueError("allowed_region_ratio 必须满足 rx1 < rx2 且 ry1 < ry2")
    return (rx1, ry1, rx2, ry2)


def _estimate_capture_size(orch: Optional[SkydiveOrchestrator]) -> List[int]:
    """返回当前视觉采集基准尺寸（活跃会话取真实帧宽高，空闲时按主屏比例缩放至 max_width=1280）。"""
    if orch is not None:
        sz = getattr(orch.vision, "last_raw_image_size", None)
        if sz and len(sz) == 2 and sz[0] > 0 and sz[1] > 0:
            return [int(sz[0]), int(sz[1])]
    try:
        from modules.desktop_pet.skydive_runtime.coords import detect_primary_desktop_rect

        rect = detect_primary_desktop_rect()
        sw, sh = max(1, int(rect.width)), max(1, int(rect.height))
        if sw > 1280:
            return [1280, max(1, int(round(sh * 1280.0 / sw)))]
        return [sw, sh]
    except Exception:
        return [1280, 720]


class V2StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    goal: str = Field(default="", max_length=2000)
    mode: str = Field(default="drive")  # 统一真实鼠标模式（支持 drive / guide / dry_run）
    max_steps: int = Field(default=36, ge=1, le=100)
    allowed_apps: List[str] = Field(default_factory=list)
    # P1-02：JSON 数组反序列化为 list，不再因 strict Tuple 报 HTTP 422
    allowed_region: Optional[List[int]] = None
    # P1：支持按比例授权区域 [rx1, ry1, rx2, ry2]，按真实画面分辨率动态裁剪
    allowed_region_ratio: Optional[List[float | int]] = None
    auto_execute: bool = Field(default=True)
    auto_run_goal: bool = Field(default=True)

    @field_validator("allowed_apps")
    @classmethod
    def _check_apps(cls, v: List[str]) -> List[str]:
        return _validate_allowed_apps(v)

    @field_validator("allowed_region")
    @classmethod
    def _check_region(cls, v: Optional[List[int]]) -> Optional[List[int]]:
        if v is None:
            return None
        _validate_region_box(v)
        return v

    @field_validator("allowed_region_ratio")
    @classmethod
    def _check_region_ratio(cls, v: Optional[List[float | int]]) -> Optional[List[float | int]]:
        if v is None:
            return None
        _validate_region_ratio(v)
        return v


class V2ScopeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    allowed_apps: List[str] = Field(default_factory=list)
    allowed_region: Optional[List[int]] = None
    allowed_region_ratio: Optional[List[float | int]] = None

    @field_validator("allowed_apps")
    @classmethod
    def _check_apps(cls, v: List[str]) -> List[str]:
        return _validate_allowed_apps(v)

    @field_validator("allowed_region")
    @classmethod
    def _check_region(cls, v: Optional[List[int]]) -> Optional[List[int]]:
        if v is None:
            return None
        _validate_region_box(v)
        return v

    @field_validator("allowed_region_ratio")
    @classmethod
    def _check_region_ratio(cls, v: Optional[List[float | int]]) -> Optional[List[float | int]]:
        if v is None:
            return None
        _validate_region_ratio(v)
        return v


class V2InstructionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    text: str = Field(min_length=1, max_length=2000)
    is_partial: bool = False
    auto_execute: bool = True
    continuous: bool = False


class V2ModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: str


class V2ReasonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reason: str = Field(default="user_request", max_length=200)


class V2ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    token: str = Field(min_length=8, max_length=64)
    continue_loop: bool = False


_ALLOWED_OVERLAY_KINDS = frozenset({
    "cursor_move", "cursor_click", "circle", "rect", "arrow", "label",
    "stroke", "ink", "curve", "polyline", "erase", "eraser", "undo",
    "clear", "hide", "clear_annotations", "subtitle", "pointer_mode",
})
_MAX_OVERLAY_PAYLOAD_BYTES = 65536


class V2OverlayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: str = Field(min_length=1, max_length=32)
    payload: dict = Field(default_factory=dict)
    ttl_ms: int = Field(default=3500, ge=0, le=30000)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, v: str) -> str:
        norm = v.strip().lower()
        if norm not in _ALLOWED_OVERLAY_KINDS:
            raise ValueError(f"不支持的覆盖层指令类型: {v}")
        return norm

    @field_validator("payload")
    @classmethod
    def _check_payload_size(cls, v: dict) -> dict:
        try:
            encoded = json.dumps(v, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"覆盖层载荷包含非法 JSON 值: {exc}") from None
        if len(encoded) > _MAX_OVERLAY_PAYLOAD_BYTES:
            raise ValueError(f"覆盖层载荷超过上限 ({_MAX_OVERLAY_PAYLOAD_BYTES} bytes)")
        return v


class V2ExcludeRegionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(default="pet_widget", min_length=1, max_length=64)
    regions: List[List[int]] = Field(default_factory=list)


def _get_orchestrator(request: Request) -> Optional[SkydiveOrchestrator]:
    orch = getattr(request.app.state, "skydive_v2", None)
    if orch is not None and not orch.session.is_stopped:
        return orch
    # 兼容通过全局管理器（如语音或 WS）启动的会话
    mgr_orch = get_session_manager().active_orchestrator
    if mgr_orch is not None and not mgr_orch.session.is_stopped:
        return mgr_orch
    return None


@router.get("/v2/session/status", dependencies=_LOCAL_HTTP_DEPS)
async def v2_status(request: Request):
    orch = _get_orchestrator(request)
    capture_size = _estimate_capture_size(orch)
    if orch is None:
        return {"success": True, "data": {"active": False, "loop_running": False, "session": None, "capture_size": capture_size}}
    loop_task = getattr(orch, "_goal_loop_task", None)
    loop_running = bool(loop_task is not None and not loop_task.done())
    return {
        "success": True,
        "data": {
            "active": True,
            "loop_running": loop_running,
            "session": orch.session.snapshot(),
            "capture_size": capture_size,
            "vision": orch.vision.selector.stats,
            "memory": orch.frame_buffer.summary_context(),
            "kv_memory": orch.kv_memory.stats(),
            "persistent_memory": orch.history_store.stats(),
            "timing_stats": orch.get_timing_summary(),
            "task_plan": (lambda _tc: _tc.to_dict() if _tc is not None else None)(getattr(orch, "task_checklist", None)),
            "last_message": getattr(orch, "_last_assistant_message", None),
            "last_reflection": orch._last_reflection.to_dict() if orch._last_reflection else None,
            "audit": orch.session.audit_entries(limit=30),
        },
    }


@router.get("/v2/memory/recall", dependencies=_LOCAL_HTTP_DEPS)
async def v2_memory_recall(
    request: Request,
    q: str = "",
    last_seconds: Optional[float] = None,
    max_lines: int = 60,
):
    """查询 Skydive 持久化桌面记忆库（history.txt + frames/），支持关键词、时间段或 recall_history 语法。"""
    import math
    from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore, parse_recall_directive

    if len(q) > 2000:
        raise HTTPException(422, "查询语句长度不能超过 2000 字符")
    if last_seconds is not None and (not math.isfinite(last_seconds) or last_seconds < 0):
        raise HTTPException(422, "last_seconds 必须为非负有限数值")

    orch = _get_orchestrator(request)
    _check_v2_access(require_vision_key=False)
    store = orch.history_store if orch is not None else SkydiveHistoryStore(session_id="desktop_main", include_legacy_sessions=True, read_only=True)
    directive = parse_recall_directive(q if q.lower().startswith(("recall_history", "search_history")) else f"recall_history {q}")
    if directive and last_seconds is None:
        res = store.recall_window(
            start=directive.get("start"),
            end=directive.get("end"),
            last_seconds=directive.get("last_seconds"),
            keyword=directive.get("keyword") or "",
            range_kind=directive.get("range_kind"),
            range_start=directive.get("range_start"),
            range_end=directive.get("range_end"),
            max_lines=max(1, min(200, int(max_lines))),
        )
    else:
        res = store.recall_window(
            last_seconds=last_seconds,
            keyword=q,
            max_lines=max(1, min(200, int(max_lines))),
        )
    return {
        "success": True,
        "data": {
            "range": res.range_desc or f"{res.start_ts_str}..{res.end_ts_str}",
            "keyword": res.keyword,
            "matched_lines": res.total_matched_lines,
            "matched_frames": res.total_matched_frames,
            "lines": res.lines,
            "text": res.format_text(),
        },
    }


@router.post("/v2/session/start", dependencies=_LOCAL_HTTP_DEPS)
async def v2_start(body: V2StartRequest, request: Request):
    try:
        mode = ControlMode(body.mode)
    except ValueError:
        raise HTTPException(422, f"不支持的模式: {body.mode}") from None

    # 统一权限检查（桌宠开关 / tools_enabled / understand_screen / 视觉 API Key）
    _check_v2_access(require_vision_key=True)

    # 仅在获准开启会话时加载视觉和执行依赖，且在替换旧会话前完成导入。
    from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator

    prev = _get_orchestrator(request)
    if prev is not None:
        prev.stop("replaced_by_new_session")

    ratio_tuple = _validate_region_ratio(body.allowed_region_ratio)
    region_tuple = None if ratio_tuple is not None else _validate_region_box(body.allowed_region)
    mgr = get_session_manager()
    sess = mgr.start_session(
        goal=body.goal,
        mode=mode,
        max_steps=body.max_steps,
        allowed_apps=body.allowed_apps,
        allowed_region=region_tuple,
        allowed_region_ratio=ratio_tuple,
    )
    from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
    from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector

    permission_warning = None
    try:
        dual_llm = DualModeVisionLLM(session_id=sess.id)
        reflector = PostActionReflector(dual_llm=dual_llm)
        orch = SkydiveOrchestrator(
            sess,
            dual_llm=dual_llm,
            reflector=reflector,
            auto_execute_default=body.auto_execute,
            enable_initial_plan=True,
            async_initial_plan=True,
            enable_speculative_partial=True,
            enable_async_critic=True,
            enable_cycle_detection=True,
            cursor_click_anim_s=0.06,
        )
        if (
            mode in (ControlMode.DRIVE, ControlMode.BACKGROUND)
            and sys.platform == "darwin"
            and not os.environ.get("PYTEST_CURRENT_TEST")
        ):
            try:
                from Quartz import CGPreflightPostEventAccess
                if not CGPreflightPostEventAccess():
                    from modules.management.system_permissions import guide_accessibility_permission

                    permission_warning = await asyncio.to_thread(
                        guide_accessibility_permission,
                        open_settings=True,
                        prompt_system=True,
                    )
                    sess.emit_event("permission_required", {"permission": "accessibility", **permission_warning})
            except Exception as _perm_exc:
                import logging as _logging
                _logging.getLogger(__name__).warning("[v2_start] 辅助功能权限检查/引导失败: %s", _perm_exc)
        orch.start(auto_run_goal=body.auto_run_goal, auto_execute=body.auto_execute)
        request.app.state.skydive_v2 = orch
    except Exception:
        sess.stop("init_failed")
        request.app.state.skydive_v2 = None
        raise
    snap = sess.snapshot()
    if permission_warning and not permission_warning.get("granted"):
        snap["permission_warning"] = permission_warning
    return {"success": True, "data": snap}


@router.post("/v2/session/scope", dependencies=_LOCAL_HTTP_DEPS)
async def v2_scope(body: V2ScopeRequest, request: Request):
    """P1：运行中热更新活跃会话的授权应用与授权区域，立即生效并废弃旧范围下待确认动作。"""
    orch = _get_orchestrator(request)
    if orch is None:
        raise HTTPException(409, "当前没有活跃的 Skydive 2.0 会话")
    _check_v2_access(require_vision_key=False)
    ratio_tuple = _validate_region_ratio(body.allowed_region_ratio)
    region_tuple = None if ratio_tuple is not None else _validate_region_box(body.allowed_region)
    snap = orch.update_scope(
        allowed_apps=body.allowed_apps,
        allowed_region=region_tuple,
        allowed_region_ratio=ratio_tuple,
    )
    return {"success": True, "data": snap}


@router.post("/v2/session/instruction", dependencies=_LOCAL_HTTP_DEPS)
async def v2_instruction(body: V2InstructionRequest, request: Request):
    orch = _get_orchestrator(request)
    if orch is None:
        raise HTTPException(409, "当前没有活跃的 Skydive 2.0 会话")
    _check_v2_access(require_vision_key=False)
    if body.is_partial:
        res = await orch.handle_partial_voice(body.text)
    else:
        res = await orch.handle_instruction(
            body.text,
            owner_verified=True,
            auto_execute=body.auto_execute,
            continuous=body.continuous,
        )
    return {"success": True, "data": res}


@router.post("/v2/session/mode", dependencies=_LOCAL_HTTP_DEPS)
async def v2_mode(body: V2ModeRequest, request: Request):
    orch = _get_orchestrator(request)
    if orch is None:
        raise HTTPException(409, "当前没有活跃的 Skydive 2.0 会话")
    try:
        mode = ControlMode(body.mode)
    except ValueError:
        raise HTTPException(422, f"不支持的模式: {body.mode}") from None
    _check_v2_access(require_vision_key=(mode in (ControlMode.DRIVE, ControlMode.BACKGROUND)))
    gen = orch.session.set_mode(mode)
    if mode in (ControlMode.DRIVE, ControlMode.BACKGROUND) and (not orch.session.is_paused):
        orch.takeover.start()
    else:
        orch.takeover.stop()
    return {"success": True, "data": {"mode": mode.value, "generation": gen}}


@router.post("/v2/session/pause", dependencies=_LOCAL_HTTP_DEPS)
async def v2_pause(body: V2ReasonRequest, request: Request):
    orch = _get_orchestrator(request)
    if orch is None:
        return {"success": True, "data": {"active": False}}
    gen = orch.pause_session(body.reason)
    return {"success": True, "data": {"paused": True, "generation": gen}}


@router.post("/v2/session/resume", dependencies=_LOCAL_HTTP_DEPS)
async def v2_resume(request: Request):
    orch = _get_orchestrator(request)
    if orch is None:
        raise HTTPException(409, "当前没有活跃的 Skydive 2.0 会话")
    _check_v2_access(require_vision_key=False)
    gen = orch.resume_session()
    return {"success": True, "data": {"paused": False, "generation": gen}}


@router.post("/v2/session/approve", dependencies=_LOCAL_HTTP_DEPS)
async def v2_approve(body: V2ApproveRequest, request: Request):
    orch = _get_orchestrator(request)
    if orch is None:
        raise HTTPException(409, "当前没有活跃的 Skydive 2.0 会话")
    _check_v2_access(require_vision_key=False)
    res = await orch.approve_pending(body.token, continue_loop=body.continue_loop)
    return {"success": True, "data": res}


@router.post("/v2/session/stop", dependencies=_LOCAL_HTTP_DEPS)
async def v2_stop(body: V2ReasonRequest, request: Request):
    orch = _get_orchestrator(request)
    if orch is not None:
        orch.stop(body.reason)
    else:
        get_session_manager().stop_current(body.reason)
    request.app.state.skydive_v2 = None
    return {"success": True}


@router.post("/v2/session/reset-context", dependencies=_LOCAL_HTTP_DEPS)
async def v2_reset_context(request: Request):
    """重置 Skydive 桌面操作模型上下文（清空内存 kv_memory/frame_buffer 与桌面会话目录，不删 persona_* 桌宠记忆）。"""
    import shutil
    from modules.desktop_pet.skydive_runtime.history_store import default_skydive_memory_dir

    _check_v2_access(require_vision_key=False)
    orch = _get_orchestrator(request)
    cleared_memory = False
    cleared_dirs = []
    if orch is not None:
        try:
            if not orch.session.is_stopped:
                orch.stop("reset_context")
                request.app.state.skydive_v2 = None
            orch.kv_memory.clear()
            orch.frame_buffer.clear()
            orch.rolling_context.clear()
            orch._pending_thinking_frames.clear()
            orch._action_cycle_history.clear()
            orch.task_checklist = None
            orch._checklist_goal = ""
            orch._plan_revisions = 0
            orch._last_verification = None
            orch._last_action_frame = None
            orch.verifier.reset()
            cleared_memory = True
        except Exception as _exc:
            import logging as _logging
            _logging.getLogger(__name__).warning("[v2_reset_context] 清空内存上下文失败: %s", _exc)

    root = default_skydive_memory_dir()
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir() or child.name.startswith("persona_"):
                continue
            try:
                shutil.rmtree(child)
                cleared_dirs.append(child.name)
            except OSError as _exc:
                import logging as _logging
                _logging.getLogger(__name__).warning("[v2_reset_context] 删除目录 %s 失败: %s", child, _exc)

    return {
        "success": True,
        "data": {
            "cleared_memory": cleared_memory,
            "cleared_dirs": cleared_dirs,
        },
    }


_ALLOWED_EXCLUDE_SOURCES = frozenset({"pet_widget", "skydive_overlay", "skydive_dialog", "pet_dialog", "pet_bubble", "skydive_bubble"})
_MAX_EXCLUDE_REGIONS = 8
_MAX_EXCLUDE_ABS_COORD = 32768


@router.post("/v2/exclude-regions", dependencies=_LOCAL_HTTP_DEPS)
async def v2_exclude_regions(body: V2ExcludeRegionsRequest):
    """P1-03：桌宠窗口 / 覆盖层上报自身屏幕矩形（支持多屏负坐标），自动排除出实时视觉变化检测。"""
    if body.source not in _ALLOWED_EXCLUDE_SOURCES:
        raise HTTPException(422, f"不支持的排除区来源: {body.source}")
    if len(body.regions) > _MAX_EXCLUDE_REGIONS:
        raise HTTPException(422, f"单来源排除矩形数量超过上限 ({_MAX_EXCLUDE_REGIONS})")
    parsed: List[Tuple[int, int, int, int]] = []
    try:
        for r in body.regions:
            box = _validate_region_box(r, allow_negative=True)
            if box is not None:
                if any(abs(v) > _MAX_EXCLUDE_ABS_COORD for v in box):
                    raise ValueError(f"排除区坐标超出合理范围 (±{_MAX_EXCLUDE_ABS_COORD})")
                parsed.append(box)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    get_session_manager().set_exclude_regions(body.source, parsed)
    return {"success": True, "data": {"source": body.source, "count": len(parsed)}}


@router.post("/v2/overlay", dependencies=_LOCAL_HTTP_DEPS)
async def v2_overlay_push(body: V2OverlayRequest, request: Request):
    """直接向全屏桌面覆盖层下发虚拟鼠标/标注指令（便于引导与调试）。"""
    _check_v2_access(require_vision_key=False)
    cmd = OverlayCommand(kind=body.kind, payload=body.payload, ttl_ms=body.ttl_ms)
    orch = _get_orchestrator(request)
    if orch is not None:
        orch.session.emit_overlay(cmd)
    else:
        get_session_manager().broadcast_overlay(cmd.to_dict())
    return {"success": True, "data": cmd.to_dict()}


@router.get("/overlay/stream", dependencies=_LOCAL_HTTP_DEPS)
async def overlay_stream():
    """SSE 长连接：向 PyQt6 全屏透明覆盖层推送虚拟鼠标与桌面标注指令。"""
    from sse_starlette.sse import EventSourceResponse

    mgr = get_session_manager()
    q = mgr.subscribe_global_overlay()

    async def gen():
        try:
            while True:
                item = await q.get()
                yield {"event": "overlay", "data": json.dumps(item, ensure_ascii=False)}
        except asyncio.CancelledError as _exc:
            import logging as _logging; _logging.getLogger(__name__).debug("[gen] 忽略 asyncio.CancelledError: %s", _exc)
        finally:
            mgr.unsubscribe_global_overlay(q)

    return EventSourceResponse(gen(), ping=15)


@router.websocket("/ws")
async def skydive_events_ws(websocket: WebSocket):
    """Skydive 2.1 实时事件与控制 WebSocket 通道（支持独立鉴权、全局事件自动订阅与统一停机）。"""
    from modules.thinking.api_stream import _ws_auth_ok

    if not _ws_local_origin_ok(websocket) or not _ws_auth_ok(websocket):
        await websocket.close(code=1008, reason="Unauthorized")
        return

    await websocket.accept()
    mgr = get_session_manager()
    q = mgr.subscribe_global_events()
    send_lock = asyncio.Lock()

    async def _safe_send(payload: dict) -> bool:
        try:
            async with send_lock:
                await websocket.send_json(payload)
            return True
        except (WebSocketDisconnect, RuntimeError, OSError):
            return False

    # 建连后立刻推送当前会话快照，便于前端刷新/重连恢复状态
    cur_orch = mgr.active_orchestrator
    await _safe_send(
        {
            "event": "connected",
            "active": cur_orch is not None,
            "session": cur_orch.session.snapshot() if cur_orch is not None else None,
        }
    )

    async def _sender():
        while True:
            ev = await q.get()
            if not await _safe_send(ev):
                break

    sender_task = asyncio.create_task(_sender())
    ws_tasks: set[asyncio.Task] = set()

    def _spawn_ws_task(coro) -> bool:
        if len(ws_tasks) >= _MAX_WS_CONCURRENT_TASKS:
            coro.close()
            return False
        t = asyncio.create_task(coro)
        ws_tasks.add(t)
        t.add_done_callback(ws_tasks.discard)
        return True

    try:
        while True:
            raw_text = await websocket.receive_text()
            if len(raw_text) > _MAX_WS_MSG_CHARS:
                await _safe_send({"event": "error", "code": 413, "detail": "WS 消息超过大小上限"})
                continue
            try:
                msg = json.loads(raw_text)
            except ValueError:
                await _safe_send({"event": "error", "code": 400, "detail": "无效的 JSON 消息"})
                continue
            if not isinstance(msg, dict):
                await _safe_send({"event": "error", "code": 400, "detail": "消息必须为 JSON 对象"})
                continue
            cmd = str(msg.get("cmd") or "").strip().lower()
            orch = mgr.active_orchestrator
            cur = mgr.current

            if cmd == "stop":
                # P0-08：统一走总控停止（彻底关闭视觉采集、接管监听与帧缓冲），不被在途规划阻塞
                if orch is not None:
                    orch.stop("ws_stop")
                elif cur is not None:
                    cur.stop("ws_stop")
                try:
                    websocket.app.state.skydive_v2 = None
                except AttributeError:
                    pass
                await _safe_send({"event": "stopped", "ok": True})
            elif cmd == "pause" and cur is not None:
                if orch is not None:
                    orch.pause_session("ws_pause")
                else:
                    cur.pause("ws_pause")
                await _safe_send({"event": "paused", "ok": True})
            elif cmd == "resume" and cur is not None:
                try:
                    _check_v2_access(require_vision_key=False)
                except HTTPException as exc:
                    await _safe_send({"event": "error", "code": exc.status_code, "detail": exc.detail})
                    continue
                if orch is not None:
                    orch.resume_session()
                else:
                    cur.resume()
                await _safe_send({"event": "resumed", "ok": True})
            elif cmd == "instruction" and orch is not None:
                # B4：补齐权限检查 + 异步派发，防止视觉规划期间阻塞同一 WS 的 stop/pause 指令
                try:
                    _check_v2_access(require_vision_key=False)
                except HTTPException as exc:
                    await _safe_send({"event": "error", "code": exc.status_code, "detail": exc.detail})
                    continue
                text = str(msg.get("text") or "").strip()
                if len(text) > 2000:
                    await _safe_send({"event": "error", "code": 422, "detail": "指令文本长度不能超过 2000 字符"})
                    continue
                auto_exec = bool(msg.get("auto_execute", True))
                if text:
                    async def _run_instr(target_orch=orch, txt=text, auto=auto_exec):
                        try:
                            res = await target_orch.handle_instruction(txt, owner_verified=True, auto_execute=auto)
                            await _safe_send({"event": "instruction_result", "data": res})
                        except Exception as _exc:
                            import logging as _logging; _logging.getLogger(__name__).warning("[_run_instr] 执行 Skydive 指令失败: %s", _exc, exc_info=True)
                            await _safe_send({"event": "error", "code": 500, "detail": "执行指令失败"})

                    if not _spawn_ws_task(_run_instr()):
                        await _safe_send({"event": "error", "code": 429, "detail": "并发指令过多，请稍后再试"})
            elif cmd == "approve" and orch is not None:
                try:
                    _check_v2_access(require_vision_key=False)
                except HTTPException as exc:
                    await _safe_send({"event": "error", "code": exc.status_code, "detail": exc.detail})
                    continue
                token = str(msg.get("token") or "").strip()
                if token and not (8 <= len(token) <= 64):
                    await _safe_send({"event": "error", "code": 422, "detail": "审批 token 长度无效"})
                    continue
                cont = bool(msg.get("continue_loop", False))
                if token:
                    async def _run_approve(target_orch=orch, tok=token, c=cont):
                        try:
                            res = await target_orch.approve_pending(tok, continue_loop=c)
                            await _safe_send({"event": "approve_result", "data": res})
                        except Exception as _exc:
                            import logging as _logging; _logging.getLogger(__name__).warning("[_run_approve] 执行 Skydive 审批失败: %s", _exc, exc_info=True)
                            await _safe_send({"event": "error", "code": 500, "detail": "执行审批失败"})

                    if not _spawn_ws_task(_run_approve()):
                        await _safe_send({"event": "error", "code": 429, "detail": "并发指令过多，请稍后再试"})
            elif cmd == "scope" and orch is not None:
                try:
                    _check_v2_access(require_vision_key=False)
                    raw_apps = msg.get("allowed_apps")
                    apps = _validate_allowed_apps(raw_apps) if raw_apps is not None else []
                    ratio_tuple = _validate_region_ratio(msg.get("allowed_region_ratio"))
                    region_tuple = None if ratio_tuple is not None else _validate_region_box(msg.get("allowed_region"))
                except (HTTPException, ValueError) as exc:
                    detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                    await _safe_send({"event": "error", "code": 422, "detail": detail})
                    continue
                snap = orch.update_scope(
                    allowed_apps=apps,
                    allowed_region=region_tuple,
                    allowed_region_ratio=ratio_tuple,
                )
                await _safe_send({"event": "scope_updated", "session": snap})
            elif cmd == "status":
                await _safe_send(
                    {
                        "event": "status",
                        "active": orch is not None,
                        "session": orch.session.snapshot() if orch is not None else None,
                    }
                )
            elif cmd == "ping":
                await _safe_send({"event": "pong"})
    except WebSocketDisconnect as _exc:
        import logging as _logging; _logging.getLogger(__name__).debug("[skydive_events_ws] 忽略 WebSocketDisconnect: %s", _exc)
    finally:
        mgr.unsubscribe_global_events(q)
        pending = [sender_task, *list(ws_tasks)]
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=0.5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
