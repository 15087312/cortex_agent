"""Skydive 2.1 统一实时协调器（Orchestrator）。

将语音、双路视觉、统一坐标映射、快慢规划、执行调度、用户键鼠接管、隐私守卫、
执行结果验证、失败纠错循环与桌面覆盖层编排为并发协作闭环：
- 隐私边界前移到统一视觉采集入口，非授权窗口绝不进入帧缓冲或模型；
- 快速命令（scroll / press）统一走隐私、区域、高风险、auto_execute 与步数上限检查；
- 审批执行前强制重新采集最新画面并复核窗口与目标区域未变化（恢复并强化 V1 校验）；
- 统一停止清理钩子：任何停止入口（HTTP / WS / 语音 / Session.stop）均确保停止采集与释放资源；
- 带目标启动会话后自动进入持续任务规划循环，并在验证失败时自动纠错重规划。
"""
from __future__ import annotations

import asyncio
import math
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageStat

from modules.desktop_pet.skydive_runtime.action_sync import (
    ActionTimingRecorder,
    ActionTimingSample,
    is_state_changing_action,
)
from modules.desktop_pet.skydive_runtime.command_stream import (
    CommandStageTiming,
    CommandStreamStateMachine,
    CommandUpdate,
    DisplayFrameFence,
)
from modules.desktop_pet.skydive_runtime.coords import CoordinateMapper, DesktopRect, detect_primary_desktop_rect
from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
from modules.desktop_pet.skydive_runtime.executors import (
    PhysicalExecutor,
)
from modules.desktop_pet.skydive_runtime.fast_path import FastCommand, parse_fast_command
from modules.desktop_pet.skydive_runtime.frame_buffer import ActionSnapshot, SessionFrameBuffer
from modules.desktop_pet.skydive_runtime.history_store import SkydiveHistoryStore, parse_recall_directive
from modules.desktop_pet.skydive_runtime.kv_memory import (
    KVScreenFrame,
    PostActionReflector,
    ReflectionDecision,
    SharedKVCacheMemory,
    annotate_pointer_marker,
)
from modules.desktop_pet.skydive_runtime.planner import (
    HybridPlanner,
    PlanStep,
    RollingVisualContext,
    SHARED_SKYDIVE_SYSTEM_PROMPT,
    TaskChecklist,
)
from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
from modules.desktop_pet.skydive_runtime.scheduler import (
    ActionScheduler,
    ExecutionResult,
    ScheduledAction,
)
from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    OverlayCommand,
    SessionState,
    SkydiveSession,
    get_session_manager,
)
from modules.desktop_pet.skydive_runtime.state_manager import RealTimeStateManager
from modules.desktop_pet.skydive_runtime.takeover import (
    HeldInputLedger,
    UserTakeoverMonitor,
    release_specific_inputs,
)
from modules.desktop_pet.skydive_runtime.tool_bridge import SkydiveToolBridge
from modules.desktop_pet.skydive_runtime.verifier import ActionVerifier, VerificationReport
from modules.desktop_pet.skydive_runtime.vision_stream import (
    ActionFrame,
    DualPathVisionStream,
    WatchConfig,
)
from modules.desktop_pet.skydive_runtime.voice_bridge import SkydiveVoiceBridge
from modules.desktop_pet.skydive_runtime.action_executor import SkydiveActionExecutorMixin
from modules.desktop_pet.skydive_runtime.autothink_runner import SkydiveAutothinkMixin
from modules.desktop_pet.skydive_runtime.fast_executor import SkydiveFastExecutorMixin
from utils.logger import setup_logger

logger = setup_logger("skydive_orchestrator")


def _classify_runtime_error(exc: BaseException) -> Tuple[str, str]:
    """将常见视觉 API 异常映射为脱敏且可操作的中文提示（绝不回传 URL/Key/原始 SDK 栈）。"""
    from modules.desktop_pet.skydive_runtime.access import DiveError

    if isinstance(exc, DiveError):
        return ("SKYDIVE_PLAN_ERROR", str(exc) or "视觉模型动作解析失败，已安全停止")
    code = type(exc).__name__
    msg = str(exc or "").lower()
    if (
        "support image input" in msg
        or "filter by image support" in msg
        or ("image" in msg and any(k in msg for k in ("not support", "unsupported", "invalid_request", "404", "400")))
    ):
        return (
            "VISION_IMAGE_UNSUPPORTED",
            "当前配置的视觉模型不支持图片输入，请在设置中将视觉模型更换为支持看图的多模态模型（如 Qwen-VL / Gemini / GPT-4o / Claude）",
        )
    if any(k in msg for k in ("401", "unauthorized", "invalid api key", "authentication", "incorrect api key")):
        return ("VISION_AUTH_ERROR", "视觉 API 密钥无效或未授权，请在设置中检查视觉 API Key")
    if any(k in msg for k in ("402", "insufficient", "quota", "credit", "payment required")):
        return ("VISION_QUOTA_ERROR", "视觉 API 额度或余额不足，请检查账户配额或切换模型")
    if any(k in msg for k in ("429", "rate limit", "too many requests")):
        return ("VISION_RATE_LIMIT", "视觉 API 请求触发限流，请稍后重试或切换模型")
    if any(k in msg for k in ("connection error", "connecterror", "connecttimeout", "readtimeout", "timed out", "connection refused")):
        return ("VISION_CONNECTION_ERROR", "无法连接视觉模型服务或请求超时，请检查网络或本地视觉服务是否已启动")
    return (code, "执行循环发生内部异常，已安全停止")


def _frames_match_for_approval(
    proposal: ActionFrame,
    current: ActionFrame,
    action: str,
    params: Dict[str, Any],
) -> Tuple[bool, str]:
    """审批执行前强校验：窗口、分辨率、全局像素差与目标控件局部像素差均需匹配。"""
    if proposal.window != current.window:
        return False, f"前台窗口已从 {proposal.window} 切换为 {current.window}"
    if proposal.image.size != current.image.size:
        return False, "截图分辨率已变化"
    diff = ImageChops.difference(proposal.image.convert("RGB"), current.image.convert("RGB")).convert("L")
    if ImageStat.Stat(diff).mean[0] > 4.0:
        return False, "屏幕整体画面已明显变化"

    points: List[Tuple[int, int]] = []
    if "x" in params and "y" in params:
        points.append((int(params["x"]), int(params["y"])))
    if action == "drag" and "end_x" in params and "end_y" in params:
        points.append((int(params["end_x"]), int(params["end_y"])))

    for x, y in points:
        x1 = max(0, x - 22)
        y1 = max(0, y - 22)
        x2 = min(diff.width, x + 22)
        y2 = min(diff.height, y + 22)
        if x2 > x1 and y2 > y1:
            if ImageStat.Stat(diff.crop((x1, y1, x2, y2))).mean[0] > 10.0:
                return False, f"目标位置 ({x}, {y}) 局部画面已变化"
    return True, "ok"


def _frame_diff_mean(img_a: Image.Image, img_b: Image.Image) -> float:
    """计算两帧平均像素亮度差（分辨率变化直接返回 255.0）。"""
    if img_a.size != img_b.size:
        return 255.0
    diff = ImageChops.difference(img_a.convert("RGB"), img_b.convert("RGB")).convert("L")
    return float(ImageStat.Stat(diff).mean[0])


def action_signature(action: str, params: Optional[Dict[str, Any]] = None, *, grid_px: int = 24) -> str:
    """生成动作量化签名（坐标按 grid_px 对齐），用于多步死循环检测。"""
    act = str(action or "").strip().lower()
    p = params or {}
    g = max(1, int(grid_px))
    parts = [act]
    if "x" in p and "y" in p:
        try:
            fx, fy = float(p["x"]), float(p["y"])
            if math.isfinite(fx) and math.isfinite(fy):
                parts.append(f"{math.floor(fx / g + 0.5)},{math.floor(fy / g + 0.5)}")
        except (TypeError, ValueError, OverflowError) as _exc:
            logger.debug("[action_signature] 忽略坐标转换错误: %s", _exc)
    if act == "drag" and "end_x" in p and "end_y" in p:
        try:
            ex, ey = float(p["end_x"]), float(p["end_y"])
            if math.isfinite(ex) and math.isfinite(ey):
                parts.append(f"to:{math.floor(ex / g + 0.5)},{math.floor(ey / g + 0.5)}")
        except (TypeError, ValueError, OverflowError) as _exc:
            logger.debug("[action_signature] 忽略拖拽终点转换错误: %s", _exc)
    elif act == "scroll":
        try:
            raw_c = p.get("clicks", 0)
            clicks = 0 if isinstance(raw_c, bool) else int(round(float(raw_c or 0)))
        except (TypeError, ValueError, OverflowError):
            clicks = 0
        parts.append("up" if clicks > 0 else ("down" if clicks < 0 else "0"))
    elif act == "type":
        parts.append(str(p.get("text") or "")[:40])
    elif act == "press":
        k = str(p.get("key") or "").strip().lower()
        parts.append("enter" if k == "return" else ("esc" if k == "escape" else k))
    elif act == "hotkey":
        _norm_map = {"cmd": "command", "super": "command", "control": "ctrl", "option": "alt", "return": "enter", "escape": "esc"}
        norm_ks = [_norm_map.get(str(k).strip().lower(), str(k).strip().lower()) for k in (p.get("keys") or [])]
        parts.append("+".join(norm_ks))
    return ":".join(parts)


def detect_action_cycle(
    signatures: List[str],
    *,
    min_single_repeats: int = 3,
    max_period: int = 3,
) -> Optional[Dict[str, Any]]:
    """移植自 MiniSkydive：检测 1 步连续重复（A,A,A）或 2~3 步周期循环（A,B,A,B / A,B,C,A,B,C）。"""
    n = len(signatures)
    if n >= min_single_repeats:
        tail = signatures[-min_single_repeats:]
        if len(set(tail)) == 1:
            return {
                "period": 1,
                "repeats": min_single_repeats,
                "pattern": [tail[0]],
                "description": f"检测到连续 {min_single_repeats} 次重复动作 [{tail[0]}]",
            }
    for period in range(2, max(2, int(max_period)) + 1):
        if n >= 2 * period:
            seg1 = signatures[-2 * period : -period]
            seg2 = signatures[-period:]
            if seg1 == seg2 and len(set(seg2)) > 1:
                pat = " -> ".join(seg2)
                return {
                    "period": period,
                    "repeats": 2,
                    "pattern": list(seg2),
                    "description": f"检测到 {period} 步动作死循环 [{pat}] × 2",
                }
    return None


_ORCH_UNSET = object()


class SkydiveOrchestrator(SkydiveFastExecutorMixin, SkydiveActionExecutorMixin, SkydiveAutothinkMixin):
    """Skydive 2.2 单会话实时总控协调器（整合 Fast/Slow 双模、共享 KV 记忆与持久化桌面记忆库）。"""

    def __init__(
        self,
        session: SkydiveSession,
        *,
        vision_stream: Optional[DualPathVisionStream] = None,
        frame_buffer: Optional[SessionFrameBuffer] = None,
        planner: Optional[HybridPlanner] = None,
        verifier: Optional[ActionVerifier] = None,
        takeover_monitor: Optional[UserTakeoverMonitor] = None,
        voice_bridge: Optional[SkydiveVoiceBridge] = None,
        privacy_guard: Optional[PrivacyAndRiskGuard] = None,
        physical_executor: Optional[PhysicalExecutor] = None,
        desktop_rect_fn: Optional[Callable[[], DesktopRect]] = None,
        post_action_wait_s: float = 0.05,
        post_action_fresh_timeout_s: Optional[float] = None,
        post_action_poll_interval_s: float = 0.02,
        thinking_frame_interval_s: float = 0.40,
        max_thinking_frames: int = 1,
        streaming_dispatch: bool = True,
        enable_cycle_detection: bool = False,
        enable_initial_plan: bool = False,
        auto_execute_default: bool = True,
        auto_approve_risk: bool = False,
        pause_on_no_effect: bool = False,
        pause_on_max_waits: bool = False,
        max_plan_retries: int = 2,
        retry_backoff_s: float = 0.25,
        seamless_takeover: bool = False,
        cursor_click_anim_s: Optional[float] = None,
        dual_llm: Optional[DualModeVisionLLM] = None,
        history_store: Optional[SkydiveHistoryStore] = None,
        reflector: Any = _ORCH_UNSET,
        tool_bridge: Optional[SkydiveToolBridge] = None,
        max_frame_age_ms: float = 10000.0,
    ):
        self.session = session
        self.tool_bridge = tool_bridge or SkydiveToolBridge()
        self.frame_buffer = frame_buffer or SessionFrameBuffer(retention_seconds=90.0)
        self.privacy = privacy_guard or PrivacyAndRiskGuard(
            allowed_apps=session.allowed_apps,
            allowed_region=session.allowed_region,
            allowed_region_ratio=session.allowed_region_ratio,
        )
        self._desktop_rect_fn = desktop_rect_fn or detect_primary_desktop_rect
        self._last_full_image_size: Tuple[int, int] = (1280, 720)

        self.vision = vision_stream or DualPathVisionStream(
            self.frame_buffer,
            privacy_guard=self.privacy,
            exclude_regions_fn=self._get_image_exclude_regions,
            on_watch_trigger=self._on_watch_alert,
        )
        # 即使外部注入了 vision_stream，也强制挂接同一套隐私守卫与排除区域回调
        if getattr(self.vision, "_privacy_guard", None) is None:
            self.vision.set_privacy_guard(self.privacy)
        if session.allowed_region_ratio is not None:
            self.vision.set_allowed_region_ratio(session.allowed_region_ratio)
        elif session.allowed_region:
            self.vision.set_allowed_region(session.allowed_region)

        self.dual_llm = dual_llm or DualModeVisionLLM(session_id=session.id)
        self.planner = planner or HybridPlanner(dual_llm=self.dual_llm)
        if getattr(self.planner, "_dual_llm", None) is None and dual_llm is not None:
            self.planner._dual_llm = dual_llm
        self.verifier = verifier or ActionVerifier()
        self.state_manager = RealTimeStateManager(max_frame_age_ms=max_frame_age_ms)
        self.timing_recorder = ActionTimingRecorder()
        self.seamless_takeover = bool(seamless_takeover)
        self.held_inputs = HeldInputLedger()
        self.takeover = takeover_monitor or UserTakeoverMonitor(
            on_takeover=self._on_user_takeover,
            pause_on_trigger=not self.seamless_takeover,
        )
        self.physical = physical_executor or PhysicalExecutor(takeover_monitor=self.takeover)
        self.scheduler = ActionScheduler(session, self._dispatch_action)
        self.voice = voice_bridge or SkydiveVoiceBridge(
            on_partial=self._schedule_partial,
            on_final=self._schedule_final,
            on_interrupt=self._on_voice_interrupt,
            is_skydive_active=lambda: not self.session.is_stopped,
        )
        self.post_action_wait_s = max(0.0, float(post_action_wait_s))
        if post_action_fresh_timeout_s is None:
            self.post_action_fresh_timeout_s = max(0.20, self.post_action_wait_s) if self.post_action_wait_s > 0 else 0.0
        else:
            self.post_action_fresh_timeout_s = max(0.0, float(post_action_fresh_timeout_s))
        self.post_action_poll_interval_s = max(0.01, float(post_action_poll_interval_s))
        self.thinking_frame_interval_s = max(0.01, float(thinking_frame_interval_s))
        self.max_thinking_frames = max(0, int(max_thinking_frames))
        self.streaming_dispatch = bool(streaming_dispatch)
        self.enable_cycle_detection = bool(enable_cycle_detection)
        self.enable_initial_plan = bool(enable_initial_plan)
        self.task_checklist: Optional[TaskChecklist] = None
        self._checklist_goal: str = ""
        self._plan_revisions: int = 0
        self.max_plan_revisions: int = 3
        self.auto_execute_default = bool(auto_execute_default)
        self.auto_approve_risk = bool(auto_approve_risk)
        self.pause_on_no_effect = bool(pause_on_no_effect)
        self.pause_on_max_waits = bool(pause_on_max_waits)
        self.max_plan_retries = max(0, int(max_plan_retries))
        self.retry_backoff_s = max(0.0, float(retry_backoff_s))
        # 统一使用真实鼠标/键盘操作（可叠加虚拟光标滑行提示动画）
        # 模拟虚拟光标滑行到位后再按压点击的动画节拍（真实运行默认 0.18s；测试环境或 post_action_wait_s=0 时保持 0s）
        if cursor_click_anim_s is None:
            self.cursor_click_anim_s = 0.18 if (self.post_action_wait_s > 0 and not os.environ.get("PYTEST_CURRENT_TEST")) else 0.0
        else:
            self.cursor_click_anim_s = max(0.0, float(cursor_click_anim_s))
        self.rolling_context = RollingVisualContext(max_images=3)
        self.frame_fence = DisplayFrameFence()
        self.command_stream = CommandStreamStateMachine(fence=self.frame_fence)
        self._last_nack: Optional[Dict[str, Any]] = None
        self._cmd_batch_seq: int = 0
        self.kv_memory = SharedKVCacheMemory(SHARED_SKYDIVE_SYSTEM_PROMPT)
        # 持久化电脑桌面记忆系统（history.txt + events.jsonl + frames/）：重启自动加载摘要前缀
        if history_store is not None:
            self.history_store = history_store
        elif os.environ.get("PYTEST_CURRENT_TEST"):
            test_mem_root = Path(tempfile.gettempdir()) / "cortex_skydive_pytest_mem"
            self.history_store = SkydiveHistoryStore(
                runs_dir=test_mem_root,
                session_id=session.id,
                include_legacy_sessions=False,
            )
        else:
            self.history_store = SkydiveHistoryStore(
                session_id="desktop_main",
                include_legacy_sessions=True,
            )
        try:
            startup_digest = self.history_store.build_startup_digest()
            if startup_digest:
                self.kv_memory.append_user(startup_digest, frame=None, tag="prior_memory_digest", pinned=True)
                self.kv_memory.append_assistant(
                    "Understood — prior persistent desktop memory loaded.",
                    tag="prior_memory_ack",
                )
        except Exception as exc:
            logger.debug(f"[SkydiveOrchestrator] 加载持久化记忆摘要失败: {exc}")

        # 默认关闭 Slow 思考模式反思器以加快实时控制响应；仅在显式传入 reflector 时启用
        if reflector is _ORCH_UNSET:
            self.reflector: Optional[PostActionReflector] = None
        else:
            self.reflector = reflector
        self._record_current_turn: bool = True
        self._next_reflection_hint: str = ""
        self._last_reflection: Optional[ReflectionDecision] = None
        self.max_consecutive_waits: int = 12
        self._consecutive_waits: int = 0
        self._last_action_frame: Optional[ActionFrame] = None
        self._last_verification: Optional[VerificationReport] = None
        self._goal_loop_task: Optional[asyncio.Task] = None
        self._last_voice_task: Optional[asyncio.Task] = None
        self._last_voice_future: Any = None
        self._pending_thinking_frames: List[KVScreenFrame] = []
        self._action_cycle_history: List[str] = []
        self._prefill_task: Optional[asyncio.Task] = None
        self._probe_task: Optional[asyncio.Task] = None
        self._close_task: Optional[asyncio.Task] = None
        self._auto_think_task: Optional[asyncio.Task] = None
        self._auto_think_stop: Optional[asyncio.Event] = None
        self._auto_think_last_reply: str = ""
        self._auto_think_last_end: float = 0.0
        self._auto_think_empty_streak: int = 0
        self._last_prefilled_epoch: int = -1
        self._server_len_probed: bool = False
        self._cleaned_up: bool = False
        self.plan_timeout_s: float = 8.0
        self.capture_timeout_s: float = 5.0
        try:
            self._loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

        # 绑定统一资源清理钩子：哪怕有人直接调 session.stop() 也能立即停采集与接管监听
        self.session.register_stop_hook(self._cleanup_resources)

    def _get_image_exclude_regions(self) -> List[Tuple[int, int, int, int]]:
        """从全局会话管理器读取桌宠窗口/覆盖层桌面区域，并按实际采集分辨率映射到当前截图坐标系。"""
        raw_regions = get_session_manager().get_exclude_regions()
        if not raw_regions:
            return []
        full_size = getattr(self.vision, "last_raw_image_size", None) or self._last_full_image_size
        eff_region = self.vision.resolve_allowed_region_for_size(full_size)
        ox = max(0, int(eff_region[0])) if eff_region else 0
        oy = max(0, int(eff_region[1])) if eff_region else 0
        mapper = CoordinateMapper(
            full_image_size=full_size,
            region_offset=(ox, oy),
            desktop_rect_fn=self._desktop_rect_fn,
        )
        return [mapper.screen_region_to_image(r) for r in raw_regions]

    def update_scope(
        self,
        *,
        allowed_apps: Optional[List[str]] = None,
        allowed_region: Any = _ORCH_UNSET,
        allowed_region_ratio: Any = _ORCH_UNSET,
    ) -> Dict[str, Any]:
        """P1：运行中热更新会话授权应用与授权区域（未传的参数保持原值；显式传 None 则清除）。"""
        eff_ratio = self.session.allowed_region_ratio if allowed_region_ratio is _ORCH_UNSET else allowed_region_ratio
        eff_region = self.session.allowed_region if allowed_region is _ORCH_UNSET else allowed_region
        if allowed_region_ratio is not _ORCH_UNSET and allowed_region_ratio is not None:
            eff_region = None
        elif allowed_region is not _ORCH_UNSET and allowed_region is not None and allowed_region_ratio is _ORCH_UNSET:
            eff_ratio = None
        self.session.set_scope(
            allowed_apps=allowed_apps,
            allowed_region=eff_region,
            allowed_region_ratio=eff_ratio,
        )
        self.privacy.update_scope(
            allowed_apps=self.session.allowed_apps,
            allowed_region=eff_region,
            allowed_region_ratio=eff_ratio,
        )
        if eff_ratio is not None:
            self.vision.set_allowed_region_ratio(eff_ratio)
        else:
            self.vision.set_allowed_region_ratio(None)
            self.vision.set_allowed_region(eff_region)
        # 清空旧授权范围下缓存的截图与拼图，防止越权画面残留
        self.frame_buffer.clear()
        self.vision.clear_pending_storyboard()
        self.rolling_context.clear()
        self.kv_memory.clear()
        self._pending_thinking_frames.clear()
        self._action_cycle_history.clear()
        self._next_reflection_hint = ""
        self._last_action_frame = None
        return self.session.snapshot()

    def _make_coord_mapper(self, af: ActionFrame) -> CoordinateMapper:
        self._last_full_image_size = af.full_image_size
        return CoordinateMapper(
            full_image_size=af.full_image_size,
            region_offset=af.region_offset,
            desktop_rect_fn=self._desktop_rect_fn,
        )

    def _record_chat_summary(
        self,
        role: str,
        text: str,
        *,
        source: str = "skydive",
        update_last_reply: bool = False,
        force_record: Optional[bool] = None,
    ) -> None:
        """将控屏关键摘要（用户指令/最终结论/提问/报错）按 Skydive 模型判定写入统一 pet_history。"""
        clean = (text or "").strip()
        if not clean:
            return
        # 桌宠对话与桌面操作已分离：默认不再把 Skydive 控屏记录写入 pet_history。
        should_record = bool(force_record) if force_record is not None else False
        mid = 0
        if should_record:
            try:
                from modules.desktop_pet.store import PetStore

                mid = PetStore.get_instance().add_history(role, clean, source=source)
            except Exception as exc:
                logger.debug(f"[SkydiveOrchestrator] 写入统一历史摘要失败: {exc}")
        if not should_record:
            return
        try:
            from modules.desktop_pet.pet_engine import get_running_pet_engine

            eng = get_running_pet_engine()
            if eng is not None:
                now_ts = time.time()
                emit = getattr(eng, "_emit_pet_event", None)
                if callable(emit):
                    emit(
                        "message",
                        {
                            "id": int(mid or 0),
                            "role": role,
                            "content": clean,
                            "source": source,
                            "created_at": now_ts,
                        },
                    )
                if update_last_reply and role == "assistant":
                    eng.last_reply = {"time": now_ts, "text": clean}
                    if callable(emit):
                        emit("reply", {"time": now_ts, "text": clean})
        except (ImportError, AttributeError) as _exc:
            logger.debug("[_record_chat_summary] 同步桌宠 last_reply 跳过: %s", _exc)

    def get_timing_summary(self) -> Dict[str, Any]:
        """返回按动作类型汇总的单调时钟延迟统计（median / p95 / timeout_rate）。"""
        return self.timing_recorder.summarize()

    def _release_held_inputs_with_nack(self, reason: str = "interrupted") -> Optional[Dict[str, Any]]:
        """若存在按住的鼠标键或修饰键，立即统一释放并发出结构化 pointer_nack 事件。"""
        if not self.held_inputs.has_held_inputs():
            return None
        nack = self.held_inputs.build_pointer_nack(
            reason=reason,
            auto_release=True,
            release_fn=release_specific_inputs,
        )
        try:
            self.session.emit_event("pointer_nack", nack)
        except RuntimeError as _exc:
            logger.warning("[_release_held_inputs_with_nack] 发射 pointer_nack 事件失败: %s", _exc)
        return nack

    def _cleanup_resources(self, reason: str = "stopped") -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._release_held_inputs_with_nack(reason)
        self.vision.stop()
        self.takeover.stop()
        if self._goal_loop_task is not None and not self._goal_loop_task.done():
            self._goal_loop_task.cancel()
        self._goal_loop_task = None
        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()
        self._prefill_task = None
        if self._probe_task is not None and not self._probe_task.done():
            self._probe_task.cancel()
        self._probe_task = None
        self.stop_auto_think()
        self.scheduler.cancel_pending(reason)
        self.frame_buffer.clear()
        self.rolling_context.clear()
        self.kv_memory.clear()
        self._pending_thinking_frames.clear()
        self._action_cycle_history.clear()
        self._next_reflection_hint = ""
        self._last_action_frame = None
        self.verifier.reset()
        self._restore_voice_pipelines()
        try:
            loop = asyncio.get_running_loop()
            close_task = loop.create_task(self.dual_llm.aclose())
            close_task.add_done_callback(lambda t: self._log_bg_task_error(t, "dual_llm.aclose"))
            self._close_task = close_task
        except RuntimeError as _exc:
            logger.debug("[_cleanup_resources] 忽略 RuntimeError: %s", _exc)
        get_session_manager().unregister_orchestrator(self)

    @staticmethod
    def _log_bg_task_error(task: asyncio.Task[Any], label: str) -> None:
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except Exception as _exc:
            logger.debug("[_log_bg_task_error] 读取 %s 异常失败: %s", label, _exc)
            return
        if exc is not None:
            logger.warning("[SkydiveOrchestrator] 后台任务 %s 异常: %s", label, exc)

    def _record_action_signature(self, action: str, params: Optional[Dict[str, Any]] = None) -> None:
        sig = action_signature(action, params)
        self._action_cycle_history.append(sig)
        if len(self._action_cycle_history) > 20:
            self._action_cycle_history = self._action_cycle_history[-20:]

    async def _probe_server_context_limit(self) -> Optional[int]:
        if self._server_len_probed or not self.dual_llm.is_openai_compatible():
            return self.dual_llm.server_max_model_len
        self._server_len_probed = True
        limit = await self.dual_llm.probe_max_model_len()
        if limit:
            self.kv_memory.clamp_max_tokens(limit)
        return limit

    def schedule_background_prefill(self, *, reason: str = "idle_rollover") -> Optional[asyncio.Task]:
        """移植自 MiniSkydive：上下文超过 85% 且空闲时，主动滚动压缩并后台发 max_tokens=1 预热 GPU KV-Cache。"""
        if not self.dual_llm.is_openai_compatible():
            return None
        if not self.kv_memory.needs_idle_rollover():
            return None
        if not self.kv_memory.rollover_for_prefill():
            return None
        epoch = self.kv_memory.prefix_epoch
        if epoch == self._last_prefilled_epoch:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if self._prefill_task is not None and not self._prefill_task.done():
            self._prefill_task.cancel()

        async def _do_prefill() -> Dict[str, Any]:
            try:
                msgs = self.kv_memory.to_openai_messages()
                res = await self.dual_llm.prefill_kv_cache(msgs)
                if res.get("ok"):
                    self._last_prefilled_epoch = epoch
                    self.kv_memory.record_usage(res.get("usage"))
                    self.session.emit_event(
                        "kv_prefill_completed",
                        {
                            "reason": reason,
                            "prefix_epoch": epoch,
                            "elapsed_ms": res.get("elapsed_ms"),
                            "usage": res.get("usage") or {},
                            "kv_stats": self.kv_memory.stats(),
                        },
                    )
                return res
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[_do_prefill] 后台 KV 预热失败: %s", exc)
                return {"ok": False, "error": type(exc).__name__}

        task = loop.create_task(_do_prefill())
        self._prefill_task = task
        self.session.register_task(task)
        return task

    async def _record_frames_during_think(
        self,
        baseline_af: ActionFrame,
        *,
        gen: int,
        collected: List[KVScreenFrame],
    ) -> None:
        """移植自 MiniSkydive：模型思考期间按 interval 持续采样变化帧，供下一轮附上中间画面。"""
        if self.max_thinking_frames <= 0:
            return
        import io as _io

        prev_af = baseline_af
        try:
            while len(collected) < self.max_thinking_frames:
                await asyncio.sleep(self.thinking_frame_interval_s)
                if not self.session.is_generation_current(gen):
                    break
                cur = await self.vision.capture_action_frame()
                if cur is None:
                    continue
                if cur.window != prev_af.window or _frame_diff_mean(prev_af.image, cur.image) >= 4.0:
                    buf = _io.BytesIO()
                    cur.image.convert("RGB").save(buf, format="JPEG", quality=65)
                    kf = KVScreenFrame(
                        jpeg_bytes=buf.getvalue(),
                        width=cur.image.width,
                        height=cur.image.height,
                        seq=self.kv_memory.next_seq(),
                        ts=cur.timestamp,
                        app=str(cur.window[0] or ""),
                        title=str(cur.window[1] or ""),
                    )
                    collected.append(kf)
                    try:
                        self.history_store.save_frame(kf, label="think_delta")
                    except (OSError, ValueError, RuntimeError) as _exc:
                        logger.warning("[_record_frames_during_think] 保存思考过程帧失败: %s", _exc)
                    prev_af = cur
        except asyncio.CancelledError:
            return

    async def _capture_post_action_frame(
        self,
        before_af: ActionFrame,
        *,
        gen: int,
        action: str = "",
        params: Optional[Dict[str, Any]] = None,
        started_at: Optional[float] = None,
    ) -> Tuple[Optional[ActionFrame], Dict[str, Any]]:
        """执行后轮询等待真正变化的新画面，并记录单调时钟 ACK/首帧变化延迟。"""
        t0 = time.monotonic()
        t_start = t0 if started_at is None else started_at
        state_changing = is_state_changing_action(action, params) if action else False
        act_l = (action or "").strip().lower()
        txt_val = str((params or {}).get("text") or "")
        is_long_text = act_l in ("type", "type_text", "input") and (len(txt_val) >= 32 or "\n" in txt_val)
        is_launcher_hotkey = (
            act_l == "hotkey"
            and "space" in [str(k).strip().lower() for k in ((params or {}).get("keys") or [])]
            and any(str(k).strip().lower() in ("command", "cmd") for k in ((params or {}).get("keys") or []))
        )
        eff_timeout_s = self.post_action_fresh_timeout_s
        if eff_timeout_s > 0.0 and state_changing:
            if is_launcher_hotkey and self.post_action_fresh_timeout_s >= 0.20:
                eff_timeout_s = max(eff_timeout_s, 1.8)
            else:
                eff_timeout_s = max(eff_timeout_s, 0.85 if self.post_action_fresh_timeout_s >= 0.20 else 0.25)

        def _record(
            changed: bool,
            timed_out: bool,
            *,
            first_change_at: Optional[float] = None,
            settled_at: Optional[float] = None,
        ) -> None:
            if not action:
                return
            now = time.monotonic()
            fc = first_change_at if first_change_at is not None else (now if changed else None)
            self.timing_recorder.record(
                ActionTimingSample(
                    action_kind=action,
                    started_at=t_start,
                    ack_at=t0,
                    first_change_at=fc,
                    settled_at=settled_at,
                    timed_out=timed_out,
                )
            )

        async def _settle_long_text(
            initial_af: ActionFrame,
            first_change_at: Optional[float],
        ) -> Tuple[ActionFrame, bool, Optional[float]]:
            """长文本/多行输入后等待连续 2 帧画面稳定（对齐规格：避免未渲染完即提前提交）。"""
            settle_timeout_s = min(max(eff_timeout_s, 1.5), 4.0)
            settle_deadline = time.monotonic() + settle_timeout_s
            settle_interval_s = max(self.post_action_poll_interval_s, 0.08)
            prev_af = initial_af
            stable_count = 0
            while time.monotonic() < settle_deadline:
                if not self.session.is_generation_current(gen):
                    return prev_af, False, None
                await asyncio.sleep(settle_interval_s)
                if not self.session.is_generation_current(gen):
                    return prev_af, False, None
                cand = await self.vision.capture_action_frame()
                if cand is None:
                    continue
                if cand.window == prev_af.window and _frame_diff_mean(prev_af.image, cand.image) <= 0.4:
                    stable_count += 1
                    prev_af = cand
                    if stable_count >= 2:
                        return prev_af, True, time.monotonic()
                else:
                    stable_count = 0
                    prev_af = cand
            return prev_af, False, None

        if eff_timeout_s <= 0.0:
            af = await self.vision.capture_action_frame()
            changed = bool(
                af is not None
                and (af.window != before_af.window or _frame_diff_mean(before_af.image, af.image) >= 1.2)
            )
            _record(changed=changed, timed_out=not changed)
            return af, {
                "fresh": changed,
                "polls": 1,
                "waited_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "state_changing": state_changing,
                "timeout_s": round(eff_timeout_s, 3),
            }

        deadline = t0 + eff_timeout_s
        polls = 0
        last_af: Optional[ActionFrame] = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(self.post_action_poll_interval_s, remaining))
            if not self.session.is_generation_current(gen):
                break
            polls += 1
            cur = await self.vision.capture_action_frame()
            if cur is not None:
                last_af = cur
                if cur.window != before_af.window or _frame_diff_mean(before_af.image, cur.image) >= 1.2:
                    fc_at = time.monotonic()
                    settled_flag: Optional[bool] = None
                    settled_at: Optional[float] = None
                    if is_long_text or is_launcher_hotkey:
                        cur, settled_flag, settled_at = await _settle_long_text(cur, fc_at)
                    _record(changed=True, timed_out=False, first_change_at=fc_at, settled_at=settled_at)
                    meta: Dict[str, Any] = {
                        "fresh": True,
                        "polls": polls,
                        "waited_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "state_changing": state_changing,
                        "timeout_s": round(eff_timeout_s, 3),
                    }
                    if settled_flag is not None:
                        meta["settled"] = settled_flag
                        meta["settled_ms"] = (
                            round((settled_at - t_start) * 1000.0, 1) if settled_at is not None else None
                        )
                    return cur, meta
        if last_af is None:
            polls += 1
            last_af = await self.vision.capture_action_frame()
        _record(changed=False, timed_out=True)
        return last_af, {
            "fresh": False,
            "polls": polls,
            "waited_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "state_changing": state_changing,
            "timeout_s": round(eff_timeout_s, 3),
        }

    def _apply_voice_latency_to_pipelines(self) -> None:
        try:
            from modules.desktop_pet.voice.pipeline import apply_skydive_voice_profile

            apply_skydive_voice_profile(self.voice)
        except (ImportError, RuntimeError, AttributeError) as _exc:
            logger.debug("[_apply_voice_latency_to_pipelines] 应用低延迟语音配置跳过: %s", _exc)

    def _restore_voice_pipelines(self) -> None:
        try:
            from modules.desktop_pet.voice.pipeline import restore_skydive_voice_profile

            restore_skydive_voice_profile()
        except (ImportError, RuntimeError, AttributeError) as _exc:
            logger.debug("[_restore_voice_pipelines] 恢复默认语音配置跳过: %s", _exc)

    def start(
        self,
        *,
        auto_run_goal: bool = True,
        auto_execute: Optional[bool] = None,
        register_global: bool = True,
        record_history: bool = True,
    ) -> None:
        """启动实时视觉流、用户接管监听、语音低延迟配置，并在带目标时自动启动规划循环。"""
        if self.session.is_stopped:
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError as _exc:
            logger.debug("[start] 忽略 RuntimeError: %s", _exc)
        if register_global:
            get_session_manager().register_orchestrator(self)
        self.vision.start()
        if self.session.mode in (ControlMode.DRIVE, ControlMode.BACKGROUND):
            self.takeover.start()
        self._apply_voice_latency_to_pipelines()
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from modules.desktop_pet.voice import tts as pet_tts

                pet_tts.warmup_async()
            except Exception as _exc:
                logger.debug("[start] Kokoro 异步预热跳过: %s", _exc)
        self._record_current_turn = bool(record_history)
        if self.session.goal:
            self._record_chat_summary("user", self.session.goal, source="skydive")
        if auto_run_goal and self.session.goal:
            try:
                self.history_store.log_user_input(self.session.goal, source="session_start")
            except (OSError, ValueError, RuntimeError) as _exc:
                logger.warning("[start] 记录会话初始目标到 history_store 失败: %s", _exc)
            eff_auto = self.auto_execute_default if auto_execute is None else bool(auto_execute)
            self._launch_goal_loop(self.session.generation, auto_execute=eff_auto)

    def _launch_goal_loop(self, gen: int, *, auto_execute: bool) -> Optional[asyncio.Task]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if self._goal_loop_task is not None and not self._goal_loop_task.done():
            self._goal_loop_task.cancel()
        task = loop.create_task(self.run_goal_loop(generation=gen, auto_execute=auto_execute))
        self._goal_loop_task = task
        self.session.register_task(task)
        return task

    def _mark_checklist_done(self, done_ids: List[int]) -> None:
        if self.task_checklist is None:
            return
        if self.task_checklist.mark_done(done_ids):
            self.session.emit_event("task_plan_updated", self.task_checklist.to_dict())

    async def _ensure_or_revise_checklist(
        self,
        af: ActionFrame,
        *,
        reason: str = "",
        inline_steps: Optional[List[str]] = None,
        is_revision: bool = False,
    ) -> Optional[TaskChecklist]:
        """首轮生成待办清单，或在界面偏离预期时修订剩余待办（支持 inline_steps 直改或调用 INITIAL_PLAN）。"""
        gen = self.session.generation
        goal = self.session.goal
        if not goal:
            return None

        if inline_steps:
            cleaned = [str(s).strip() for s in inline_steps if str(s or "").strip()]
            if cleaned:
                if self.task_checklist is None or self._checklist_goal != goal:
                    self.task_checklist = TaskChecklist(goal)
                    self._checklist_goal = goal
                    self._plan_revisions = 0
                self.task_checklist.apply_plan(
                    steps=cleaned,
                    reason=reason or "fast_inline_revision",
                    keep_done=is_revision,
                )
                if is_revision:
                    self._plan_revisions += 1
                self.rolling_context.record_event("plan_todo", f"rev={self.task_checklist.revision}: {' -> '.join(cleaned[:4])}")
                self.session.emit_event("task_plan_updated", self.task_checklist.to_dict())
                return self.task_checklist

        dual = getattr(self.planner, "_dual_llm", None)
        if dual is None or not dual.is_openai_compatible():
            return self.task_checklist
        try:
            existing_cl = (
                self.task_checklist
                if (is_revision and self.task_checklist is not None and self._checklist_goal == goal and self.task_checklist.items)
                else None
            )
            plan_data = await asyncio.wait_for(
                self.planner.generate_initial_plan(
                    goal=goal,
                    action_image=af.image,
                    kv_memory=self.kv_memory,
                    window=af.window,
                    existing_checklist=existing_cl,
                    revision_reason=reason,
                ),
                timeout=max(self.plan_timeout_s, 10.0),
            )
            if not self.session.is_generation_current(gen):
                return self.task_checklist
            steps = list(plan_data.get("steps") or [])
            if steps:
                if self.task_checklist is None or self._checklist_goal != goal:
                    self.task_checklist = TaskChecklist(goal)
                    self._checklist_goal = goal
                    self._plan_revisions = 0
                self.task_checklist.apply_plan(
                    plan_summary=str(plan_data.get("plan_summary") or ""),
                    steps=steps,
                    first_action_hint=str(plan_data.get("first_action_hint") or ""),
                    reason=reason,
                    keep_done=is_revision,
                )
                if is_revision:
                    self._plan_revisions += 1
                self.rolling_context.record_event(
                    "plan_todo",
                    f"rev={self.task_checklist.revision}: {' -> '.join(steps[:4])}",
                )
                self.session.emit_event("task_plan_updated", self.task_checklist.to_dict())
        except Exception as exc:
            logger.warning("[SkydiveOrchestrator] INITIAL_PLAN 生成/修订失败，降级直跑快速模式: %s", exc)
        return self.task_checklist

    async def _run_slow_reflection(
        self,
        *,
        trigger: str,
        loop_note: str = "",
        generation: Optional[int] = None,
    ) -> Optional[ReflectionDecision]:
        """Slow 模式（低思考反思 + 自动执行 recall_history 回溯归档日志与历史截图）。"""
        if self.reflector is None or self._last_action_frame is None:
            return None
        gen = self.session.generation if generation is None else generation
        if not self.session.is_generation_current(gen):
            return None
        t0 = time.perf_counter()
        executed_lines = "\n".join(
            f"- {h.get('action')} ({h.get('reason', '')})" for h in list(self.session._history)[-8:]
        )
        session_idx = ""
        try:
            session_idx = self.history_store.session_index()
        except (OSError, ValueError, RuntimeError) as _exc:
            logger.warning("[_run_slow_reflection] 读取 history_store 索引失败: %s", _exc)
        reflect_timeout = max(self.plan_timeout_s, 15.0)
        decision = await asyncio.wait_for(
            self.reflector.evaluate(
                goal=self.session.goal,
                step_count=self.session.step_count,
                executed_summary=executed_lines,
                post_action_image=self._last_action_frame.image,
                memory=self.kv_memory,
                loop_note=loop_note or (f"Triggered by {trigger}" if trigger != "done_verify" else ""),
                session_index=session_idx,
            ),
            timeout=reflect_timeout,
        )
        if not self.session.is_generation_current(gen):
            return None
        # 若 Slow 反思器在 next_action_plan 中发出 `recall_history ...`，自动拉取归档文字与历史截图喂回 Slow 继续判断
        for recall_idx in range(1, 3):
            directive = parse_recall_directive(decision.next_action_plan)
            if directive is None:
                break
            recalled = self.history_store.recall_window(
                start=directive.get("start"),
                end=directive.get("end"),
                last_seconds=directive.get("last_seconds"),
                keyword=directive.get("keyword") or "",
                range_kind=directive.get("range_kind"),
                range_start=directive.get("range_start"),
                range_end=directive.get("range_end"),
                max_images=4,
            )
            try:
                self.history_store.log_recall(recalled)
            except (OSError, ValueError, RuntimeError) as _exc:
                logger.warning("[_run_slow_reflection] 记录 recall 到 history_store 失败: %s", _exc)
            self.session.emit_event(
                "history_recalled",
                {
                    "range": recalled.range_desc or f"{recalled.start_ts_str}..{recalled.end_ts_str}",
                    "matched_lines": recalled.total_matched_lines,
                    "attached_frames": len(recalled.frames),
                },
            )
            decision = await asyncio.wait_for(
                self.reflector.evaluate_with_recall(
                    goal=self.session.goal,
                    step_count=self.session.step_count,
                    recalled_text=recalled.format_text(),
                    recalled_frames=recalled.frames,
                    memory=self.kv_memory,
                    recall_index=recall_idx,
                ),
                timeout=reflect_timeout,
            )
            if not self.session.is_generation_current(gen):
                return None
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self._last_reflection = decision
        try:
            self.history_store.log_reflection(self.session.step_count, decision, elapsed_ms=elapsed_ms)
        except (OSError, ValueError, RuntimeError) as _exc:
            logger.warning("[_run_slow_reflection] 记录 reflection 到 history_store 失败: %s", _exc)
        return decision

    async def run_goal_loop(
        self,
        *,
        generation: Optional[int] = None,
        auto_execute: Optional[bool] = None,
        max_loop_steps: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """持续任务执行循环：观察 → 规划 → 执行 → 视觉验证 → 失败自动纠错重规划。"""
        gen = self.session.generation if generation is None else generation
        eff_auto = self.auto_execute_default if auto_execute is None else bool(auto_execute)
        limit = max_loop_steps if max_loop_steps is not None else self.session.max_steps
        results: List[Dict[str, Any]] = []
        cycle_escalations = 0
        max_cycle_escalations = 2
        consecutive_retries = 0
        consecutive_stale_cancels = 0
        max_stale_cancels = 3
        escalate_replans = 0
        max_escalate_replans = 2

        for _ in range(max(1, limit)):
            if not self.session.is_generation_current(gen):
                break
            prev_defer = bool(getattr(self, "_defer_done_notify", False))
            self._defer_done_notify = (self.reflector is not None)
            try:
                res = await self.run_step(generation=gen, auto_execute=eff_auto)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[SkydiveOrchestrator] 目标循环异常: {exc}")
                err_code, err_reason = _classify_runtime_error(exc)
                if (
                    err_code in ("VISION_CONNECTION_ERROR", "VISION_RATE_LIMIT", "TimeoutError")
                    and consecutive_retries < self.max_plan_retries
                ):
                    consecutive_retries += 1
                    self.session.record_audit(
                        action="step_retry",
                        executor="planner",
                        status="pending",
                        reason=f"{err_reason}（重试 {consecutive_retries}/{self.max_plan_retries}）",
                    )
                    self.session.emit_event(
                        "step_retry",
                        {"attempt": consecutive_retries, "max_retries": self.max_plan_retries, "code": err_code, "reason": err_reason},
                    )
                    if self.retry_backoff_s > 0:
                        await asyncio.sleep(self.retry_backoff_s)
                    continue
                err_res = {
                    "status": "failed",
                    "code": err_code,
                    "reason": err_reason,
                }
                self.session.set_state(SessionState.OBSERVING)
                self.session.record_audit(
                    action="error",
                    executor="orchestrator",
                    status="failed",
                    reason=err_reason,
                )
                self.session.emit_event("step_failed", err_res)
                self._record_chat_summary("assistant", err_reason, source="skydive_event", update_last_reply=True)
                self.voice.speak_feedback(err_reason)
                results.append(err_res)
                break
            finally:
                self._defer_done_notify = prev_defer

            results.append(res)
            status = res.get("status")
            if status != "failed":
                consecutive_retries = 0
            if status == "waiting":
                # 默认不因连续等待莫名其妙暂停；仅在显式开启 pause_on_max_waits 时停止
                if self.pause_on_max_waits and self._consecutive_waits >= self.max_consecutive_waits:
                    ask_msg = "持续观察期间画面未出现进一步进展，我先停下来等你指示。"
                    self.session.set_state(SessionState.OBSERVING)
                    self.session.emit_event("ask_user", {"reason": ask_msg})
                    break
                continue
            self._consecutive_waits = 0
            # 移植自 MiniSkydive：Fast 返回 escalate 或 done 时，触发 Slow 低思考反思（支持 recall_history 回溯）
            if status in ("done", "escalated") and self.reflector is not None and self._last_action_frame is not None:
                try:
                    ref_dec = await self._run_slow_reflection(
                        trigger="escalate" if status == "escalated" else "done_verify",
                        loop_note=str(res.get("reason") or "") if status == "escalated" else "",
                        generation=gen,
                    )
                    if ref_dec is not None:
                        res["reflection"] = ref_dec.to_dict()
                        if not ref_dec.task_completed and ref_dec.should_continue:
                            self._next_reflection_hint = ref_dec.next_action_plan or "反思器判断目标尚未完整完成，请检查画面继续执行。"
                            self.rolling_context.record_event("reflect", self._next_reflection_hint)
                            self.session.emit_event("reflection_continue", ref_dec.to_dict())
                            continue
                        if ref_dec.task_completed:
                            res["status"] = "done"
                            done_msg = str(res.get("reason") or "任务已完成")
                            self.session.set_state(SessionState.OBSERVING)
                            self._record_chat_summary("assistant", done_msg, source="skydive", update_last_reply=True)
                            self.voice.speak_feedback(done_msg)
                            self.session.emit_event("done", {"tier": res.get("tier"), "reason": done_msg, "model_meta": res.get("model_meta"), "reflection": ref_dec.to_dict()})
                            break
                        elif status == "done":
                            ask_msg = ref_dec.next_action_plan or str(res.get("reason") or "任务尚未确认完成，请你确认。")
                            res["status"] = "ask"
                            self.session.set_state(SessionState.OBSERVING)
                            self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                            self.voice.speak_feedback(ask_msg)
                            self.session.emit_event("ask_user", {"reason": ask_msg, "reflection": ref_dec.to_dict()})
                            break
                except Exception as exc:
                    logger.debug(f"[SkydiveOrchestrator] PostActionReflector 异常，保持原结果: {exc}")
                    if status == "done":
                        done_msg = str(res.get("reason") or "任务已完成")
                        self.session.set_state(SessionState.OBSERVING)
                        self._record_chat_summary("assistant", done_msg, source="skydive", update_last_reply=True)
                        self.voice.speak_feedback(done_msg)
                        self.session.emit_event("done", {"tier": res.get("tier"), "reason": done_msg, "model_meta": res.get("model_meta")})
            elif status == "done" and self.reflector is not None and self._last_action_frame is None:
                done_msg = str(res.get("reason") or "任务已完成")
                self.session.set_state(SessionState.OBSERVING)
                self._record_chat_summary("assistant", done_msg, source="skydive", update_last_reply=True)
                self.voice.speak_feedback(done_msg)
                self.session.emit_event("done", {"tier": res.get("tier"), "reason": done_msg, "model_meta": res.get("model_meta")})
            if status == "replan_todo":
                if self._plan_revisions < self.max_plan_revisions and self.session.is_generation_current(gen):
                    rev_reason = str(res.get("reason") or "界面偏离预期，重新修订待办")
                    inline_steps = res.get("steps") if isinstance(res.get("steps"), list) else None
                    if self._last_action_frame is not None:
                        await self._ensure_or_revise_checklist(
                            self._last_action_frame,
                            reason=rev_reason,
                            inline_steps=inline_steps,
                            is_revision=True,
                        )
                    self._last_verification = None
                    self._next_reflection_hint = f"已根据当前界面修订待办（{rev_reason}），请按新待办继续执行。"
                    continue
                break
            if status == "cancelled":
                executor_name = str(res.get("executor") or "")
                if (
                    executor_name in ("focus_guard", "inter_action_guard")
                    and self.session.is_generation_current(gen)
                    and consecutive_stale_cancels < max_stale_cancels
                ):
                    consecutive_stale_cancels += 1
                    cancel_note = str(res.get("reason") or "窗口或画面已变化，旧动作已取消")
                    self._last_verification = None
                    self._next_reflection_hint = (
                        f"上一步过期动作已被安全拦截（{cancel_note}）。请根据最新截图重新确认当前窗口与目标，绝不重复旧坐标。"
                    )
                    if self.enable_initial_plan and self._last_action_frame is not None and self._plan_revisions < self.max_plan_revisions:
                        await self._ensure_or_revise_checklist(self._last_action_frame, reason=cancel_note, is_revision=True)
                    self.session.record_audit(
                        action="focus_replan",
                        executor=executor_name,
                        status="pending",
                        reason=cancel_note,
                    )
                    self.session.emit_event(
                        "focus_replan",
                        {"executor": executor_name, "attempt": consecutive_stale_cancels, "reason": cancel_note},
                    )
                    await asyncio.sleep(0.15)
                    continue
                break
            consecutive_stale_cancels = 0
            if status == "escalated" and self.reflector is None:
                if escalate_replans < max_escalate_replans and self.session.is_generation_current(gen):
                    escalate_replans += 1
                    esc_reason = str(res.get("reason") or "当前路径受阻，请换一种操作策略继续")
                    self._last_verification = None
                    self._next_reflection_hint = (
                        f"上一步尝试受阻（{esc_reason}）。不要重复原步骤，请根据最新画面切换其他可用方式（如改用 Dock 图标或先关闭弹窗/引导页）继续完成目标。"
                    )
                    if self.enable_initial_plan and self._last_action_frame is not None and self._plan_revisions < self.max_plan_revisions:
                        await self._ensure_or_revise_checklist(self._last_action_frame, reason=esc_reason, is_revision=True)
                    self.session.record_audit(
                        action="escalate_replan",
                        executor="orchestrator",
                        status="pending",
                        reason=esc_reason,
                    )
                    self.session.emit_event(
                        "escalate_replan",
                        {"attempt": escalate_replans, "max_attempts": max_escalate_replans, "reason": esc_reason},
                    )
                    continue
                ask_msg = str(res.get("reason") or "多次尝试不同路径仍未成功，我先停下来请你接手或给出提示。")
                self.session.state = SessionState.OBSERVING
                self.session.emit_event("ask_user", {"reason": ask_msg})
                self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                self.voice.speak_feedback(ask_msg)
                break
            if status in ("done", "ask", "escalated", "waiting_approval", "blocked", "finished", "failed", "rejected"):
                break
            # Guide / Dry-Run 单步完成指引即可等待用户下一次口令，不反复画同一圈
            if self.session.mode in (ControlMode.DRY_RUN, ControlMode.GUIDE):
                break

            # 移植自 MiniSkydive：显式多步动作签名周期检测（1~3 步死循环立即升级 Slow 反思器换策略）
            if self.enable_cycle_detection and status == "executed":
                cycle = detect_action_cycle(self._action_cycle_history)
                if cycle is not None:
                    self._action_cycle_history.clear()
                    res["cycle_detected"] = cycle
                    self.session.emit_event("action_cycle_detected", cycle)
                    if (
                        self.reflector is not None
                        and self._last_action_frame is not None
                        and cycle_escalations < max_cycle_escalations
                    ):
                        cycle_escalations += 1
                        try:
                            ref_dec = await self._run_slow_reflection(
                                trigger="cycle_detected",
                                loop_note=cycle["description"],
                                generation=gen,
                            )
                            if ref_dec is not None:
                                res["reflection"] = ref_dec.to_dict()
                                if not ref_dec.task_completed and ref_dec.should_continue:
                                    self.verifier.reset()
                                    self._last_verification = None
                                    self._next_reflection_hint = (
                                        ref_dec.next_action_plan
                                        or f"检测到动作死循环（{cycle['description']}），请换一种策略操作。"
                                    )
                                    self.rolling_context.record_event("reflect", self._next_reflection_hint)
                                    self.session.emit_event("reflection_continue", ref_dec.to_dict())
                                    continue
                                if ref_dec.task_completed:
                                    res["status"] = "done"
                                    done_msg = ref_dec.next_action_plan or "任务已完成"
                                    self.session.set_state(SessionState.OBSERVING)
                                    self._record_chat_summary("assistant", done_msg, source="skydive", update_last_reply=True)
                                    self.voice.speak_feedback(done_msg)
                                    self.session.emit_event("done", {"reason": done_msg, "reflection": ref_dec.to_dict()})
                                else:
                                    ask_msg = ref_dec.next_action_plan or f"{cycle['description']}，我先停下来请你确认或接手。"
                                    self.session.set_state(SessionState.OBSERVING)
                                    self.session.emit_event("ask_user", {"reason": ask_msg, "cycle": cycle, "reflection": ref_dec.to_dict()})
                                    self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                                    self.voice.speak_feedback(ask_msg)
                                break
                        except Exception as exc:
                            logger.debug(f"[SkydiveOrchestrator] 死循环升级 Slow 反思器异常: {exc}")
                    ask_msg = f"{cycle['description']}，我先停下来请你确认或接手。"
                    self.session.state = SessionState.OBSERVING
                    self.session.emit_event("ask_user", {"reason": ask_msg, "cycle": cycle})
                    self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                    self.voice.speak_feedback(ask_msg)
                    break

            # P1-08：基于执行后视觉验证结果决定自动纠错策略
            ver = res.get("verification")
            if isinstance(ver, dict) and not ver.get("verified", True):
                strategy = ver.get("retry_strategy", "replan_deep")
                if strategy == "ask_user" or ver.get("loop_detected"):
                    # 挂载了 Slow 反思器且开启周期检测时：允许第 3 步凑齐周期签名或连续 3 次无变化再升级 Slow 换策略，不提前在第 2 步直接放弃
                    if (
                        self.reflector is not None
                        and self.enable_cycle_detection
                        and self._last_action_frame is not None
                        and cycle_escalations < max_cycle_escalations
                    ):
                        if self.verifier.no_effect_streak < 3:
                            continue
                        cycle_escalations += 1
                        try:
                            ref_dec = await self._run_slow_reflection(
                                trigger="no_effect_streak",
                                loop_note=str(ver.get("reason") or "连续多次操作未产生预期画面变化"),
                                generation=gen,
                            )
                            if ref_dec is not None:
                                res["reflection"] = ref_dec.to_dict()
                                if not ref_dec.task_completed and ref_dec.should_continue:
                                    self.verifier.reset()
                                    self._action_cycle_history.clear()
                                    self._last_verification = None
                                    self._next_reflection_hint = (
                                        ref_dec.next_action_plan
                                        or "连续操作画面未变化，请换一种操作策略。"
                                    )
                                    self.rolling_context.record_event("reflect", self._next_reflection_hint)
                                    self.session.emit_event("reflection_continue", ref_dec.to_dict())
                                    continue
                                if ref_dec.task_completed:
                                    res["status"] = "done"
                                    done_msg = ref_dec.next_action_plan or "任务已完成"
                                    self.session.set_state(SessionState.OBSERVING)
                                    self._record_chat_summary("assistant", done_msg, source="skydive", update_last_reply=True)
                                    self.voice.speak_feedback(done_msg)
                                    self.session.emit_event("done", {"reason": done_msg, "reflection": ref_dec.to_dict()})
                                else:
                                    ask_msg = ref_dec.next_action_plan or "多次尝试未产生预期画面变化，我先停下来请你确认或接手。"
                                    self.session.set_state(SessionState.OBSERVING)
                                    self.session.emit_event("ask_user", {"reason": ask_msg, "verification": ver, "reflection": ref_dec.to_dict()})
                                    self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                                    self.voice.speak_feedback(ask_msg)
                                break
                        except Exception as exc:
                            logger.debug(f"[SkydiveOrchestrator] 无变化升级 Slow 反思器异常: {exc}")
                    if not self.pause_on_no_effect:
                        self.verifier.reset()
                        self._last_verification = None
                        self.session.record_audit(
                            action="retry",
                            executor="verifier",
                            status="pending",
                            reason="操作未产生预期画面变化，继续重试",
                        )
                        self.session.emit_event("no_effect_retry", {"reason": "操作未产生预期画面变化，继续尝试", "verification": ver})
                        continue
                    ask_msg = "多次尝试未产生预期画面变化，我先停下来请你确认或接手。"
                    self.session.state = SessionState.OBSERVING
                    self.session.emit_event("ask_user", {"reason": ask_msg, "verification": ver})
                    self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                    self.voice.speak_feedback(ask_msg)
                    break
                # replan_deep 会带着 self._last_verification 进入下一轮循环自动升级深度规划

        if self.session.state == SessionState.PLANNING:
            self.session.state = SessionState.OBSERVING
        if not self.session.is_stopped:
            self.schedule_background_prefill(reason="goal_loop_idle")
        return results

    def stop(self, reason: str = "stopped") -> None:
        self._cleanup_resources(reason)
        self.session.stop(reason)

    def pause_session(self, reason: str = "user_pause") -> int:
        """统一暂停会话：释放按住键鼠（必要时发 pointer_nack）、停止接管监听并暂停会话。"""
        self._release_held_inputs_with_nack(reason)
        self.takeover.stop()
        return self.session.pause(reason)

    def _on_user_takeover(self, reason: str) -> None:
        """用户键鼠活动回调：无感切换模式下不暂停会话，仅释放 AI 按住的输入；兼容显式 pause 模式与双世代校验。"""
        takeover_gen = self.takeover.generation
        session_gen = self.session.generation

        def _apply() -> None:
            # 跨线程投递期间若监听已重启或会话已进入新世代/停止，直接丢弃旧接管事件
            if self.takeover.generation != takeover_gen:
                return
            if self.session.is_stopped or self.session.generation != session_gen:
                return
            self.state_manager.mark_user_activity(reason)
            # 无论是否 seamless_takeover，真人接管都必须立刻 nack 并推进世代/取消队列，真正挡住在途动作
            self._last_nack = self.command_stream.nack(f"user_takeover:{reason}")
            if self.seamless_takeover:
                self.session.bump_generation(f"user_yield:{reason}")
                self.scheduler.cancel_pending(f"user_yield:{reason}")
                self._release_held_inputs_with_nack(f"user_yield:{reason}")
                logger.debug(f"[SkydiveOrchestrator] 无感切换模式：用户正在操作 ({reason})，已 nack 并取消在途批次、保持会话运行")
                return
            self.pause_session(f"user_takeover:{reason}")
            self.voice.speak_feedback("检测到你在操作，我先暂停。")

        try:
            running = asyncio.get_running_loop()
            if self._loop is None or running is self._loop:
                _apply()
                return
        except RuntimeError as _exc:
            logger.debug("[_on_user_takeover] 忽略 RuntimeError: %s", _exc)

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(_apply)
            except RuntimeError as _exc:
                logger.debug("[_on_user_takeover] 事件循环已关闭，回退同步应用: %s", _exc)
        else:
            _apply()

    def resume_session(self) -> int:
        """统一恢复会话：DRIVE 模式下自动重新启用用户接管监听。"""
        gen = self.session.resume()
        if self.session.mode in (ControlMode.DRIVE, ControlMode.BACKGROUND) and not self.session.is_stopped:
            self.takeover.start()
        return gen

    def _on_voice_interrupt(self, reason: str) -> None:
        """B1：支持从工作线程（ws_handler asyncio.to_thread）安全投递打断到主事件循环。"""
        def _do_interrupt() -> None:
            self.session.bump_generation(reason)
            self.scheduler.cancel_pending(reason)

        try:
            running = asyncio.get_running_loop()
            if self._loop is None or running is self._loop:
                _do_interrupt()
                return
        except RuntimeError as _exc:
            logger.debug("[_on_voice_interrupt] 忽略 RuntimeError: %s", _exc)

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(_do_interrupt)
            except RuntimeError as _exc:
                logger.debug("[_on_voice_interrupt] 事件循环已关闭，跳过跨线程打断: %s", _exc)
        else:
            _do_interrupt()

    async def _on_watch_alert(self, watch: WatchConfig, bf: Any, score: float) -> None:
        msg = f"你让我盯着的画面有变化了（变化分 {score:.2f}）：{watch.goal}"
        self.session.emit_event("watch_alert", {"goal": watch.goal, "score": score, "window": list(bf.window)})
        self._record_chat_summary("assistant", msg, source="skydive_event", update_last_reply=True)
        self.voice.speak_feedback(msg)

    @staticmethod
    def _reset_voice_turn_if_idle() -> None:
        try:
            from modules.desktop_pet.voice.pipeline import notify_skydive_turn_idle

            notify_skydive_turn_idle()
        except (ImportError, RuntimeError, AttributeError) as _exc:
            logger.debug("[_reset_voice_turn_if_idle] 通知语音管线空闲跳过: %s", _exc)

    def _schedule_on_loop(self, coro_factory: Callable[[], Any], *, is_final: bool = False) -> None:
        """B1：无论在主事件循环还是 asyncio.to_thread 工作线程，都安全调度到主循环执行，并确保结束后释放 THINKING 状态。"""
        async def _run_and_finalize():
            try:
                return await coro_factory()
            finally:
                if is_final:
                    self._reset_voice_turn_if_idle()

        try:
            running = asyncio.get_running_loop()
            self._loop = running
            task = running.create_task(_run_and_finalize())
            if is_final:
                self._last_voice_task = task
            self.session.register_task(task)
            return
        except RuntimeError as _exc:
            logger.debug("[_schedule_on_loop] 忽略 RuntimeError: %s", _exc)

        loop = self._loop
        if loop is None or not loop.is_running():
            logger.debug("[SkydiveOrchestrator] 无可用运行事件循环，忽略跨线程语音任务")
            return

        async def _wrapped():
            cur = asyncio.current_task()
            if cur is not None:
                if is_final:
                    self._last_voice_task = cur
                self.session.register_task(cur)
            return await _run_and_finalize()

        fut = asyncio.run_coroutine_threadsafe(_wrapped(), loop)

        def _log_future_err(f: Any) -> None:
            try:
                if not f.cancelled():
                    exc = f.exception()
                    if exc is not None:
                        logger.warning(f"[SkydiveOrchestrator] 跨线程语音任务异常: {exc}")
            except (RuntimeError, ValueError) as _exc:
                logger.debug("[_log_future_err] 读取 future 异常状态失败: %s", _exc)

        fut.add_done_callback(_log_future_err)
        if is_final:
            self._last_voice_future = fut

    def _schedule_partial(self, text: str) -> None:
        self._schedule_on_loop(lambda: self.handle_partial_voice(text), is_final=False)

    def _schedule_final(self, text: str, owner_verified: bool) -> None:
        self._schedule_on_loop(
            lambda: self.handle_instruction(
                text,
                owner_verified=owner_verified,
                auto_execute=self.auto_execute_default,
            ),
            is_final=True,
        )

    async def handle_partial_voice(self, partial_text: str) -> Dict[str, Any]:
        """边说边提前准备：只允许本地即时控制或虚拟指针预指引，绝不执行物理点击，且受隐私守卫保护。"""
        if self.session.is_stopped or self.session.is_paused:
            return {"status": "skipped", "reason": "inactive"}
        self.frame_buffer.record_voice(partial_text, is_partial=True)
        fast = parse_fast_command(partial_text)
        if fast is not None and fast.kind in ("stop", "pause", "switch_guide", "clear_overlay"):
            return await self._apply_fast_command(fast, auto_execute=False)

        gen = self.session.generation
        self.vision.set_pace("active")
        af = await self.vision.capture_action_frame()
        if af is None:
            blocked = self.vision.last_blocked_verdict
            if blocked is not None and not blocked.allowed:
                return {"status": "blocked", "code": blocked.code, "reason": blocked.message}
            return {"status": "skipped", "reason": "no_frame"}
        if not self.session.is_generation_current(gen):
            return {"status": "skipped", "reason": "interrupted"}

        step = await self.planner.prepare_from_partial(partial_text, af.image)
        if step is None or not self.session.is_generation_current(gen):
            return {"status": "prepared", "preview": None}

        if step.action == "guide_point" and "x" in step.params and "y" in step.params:
            mapper = self._make_coord_mapper(af)
            sx, sy = mapper.model_to_screen(step.params["x"], step.params["y"])
            self.session.emit_overlay(
                OverlayCommand(
                    kind="cursor_move",
                    payload={"x": sx, "y": sy, "label": step.reason, "coord_space": "screen"},
                    ttl_ms=2500,
                    generation=gen,
                )
            )
        return {"status": "previewed", "tier": step.tier, "action": step.action, "params": step.params}

    async def handle_instruction(
        self,
        instruction: str,
        *,
        owner_verified: bool = True,
        auto_execute: bool = True,
        continuous: bool = False,
        record_history: bool = True,
    ) -> Dict[str, Any]:
        """处理一条完整语音或文本指令：本地直达 → 双路视觉 → 快慢规划 → 守卫校验 → 执行与结果验证。"""
        if not owner_verified:
            return {"status": "rejected", "reason": "not_owner"}

        clean = (instruction or "").strip()
        if not clean:
            return {"status": "ignored", "reason": "empty"}

        self._record_current_turn = bool(record_history)
        self.frame_buffer.record_voice(clean, is_partial=False)
        self._record_chat_summary("user", clean, source="skydive")
        try:
            self.history_store.log_user_input(clean, source="instruction")
        except (OSError, ValueError, RuntimeError) as _exc:
            logger.warning("[handle_instruction] 记录用户输入到 history_store 失败: %s", _exc)

        # Level 0: 本地即时规则优先（停/暂停/继续/切引导/清标注/简单滚动/回车）
        fast = parse_fast_command(clean)
        if fast is not None:
            return await self._apply_fast_command(fast, auto_execute=auto_execute)

        # 先推进世代号中止旧任务，再清空旧目标遗留状态，防止旧任务 finally 写回污染新目标
        gen = self.session.set_goal(clean)
        self._last_verification = None
        self._action_cycle_history.clear()
        self._pending_thinking_frames.clear()
        self.task_checklist = None
        self._checklist_goal = ""
        self._plan_revisions = 0
        self.verifier.reset()
        # set_goal() 会解除暂停态，真实键鼠模式（DRIVE/BACKGROUND）必须重启接管监听
        if self.session.mode in (ControlMode.DRIVE, ControlMode.BACKGROUND) and not self.session.is_stopped:
            self.takeover.start()
        if continuous:
            cur_task = asyncio.current_task()
            if cur_task is not None:
                self.session.register_task(cur_task)
            steps = await self.run_goal_loop(generation=gen, auto_execute=auto_execute)
            return steps[-1] if steps else {"status": "cancelled", "reason": "no_step_executed"}
        return await self.run_step(generation=gen, auto_execute=auto_execute)

    async def run_step(
        self,
        *,
        generation: Optional[int] = None,
        auto_execute: bool = True,
    ) -> Dict[str, Any]:
        """执行单步观察 → 规划 → 隐私与高风险校验 → 调度执行 → 执行后验证。"""
        _defer_done_notify = bool(getattr(self, "_defer_done_notify", False))
        gen = self.session.generation if generation is None else generation
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "stale_generation"}

        if self.session.step_count >= self.session.max_steps:
            self.session.stop("max_steps_reached")
            return {"status": "finished", "reason": "已达到最大任务步数上限"}

        self.session.state = SessionState.PLANNING
        self.vision.set_pace("thinking")

        # 精确操作通路：前置隐私校验 + 获取最新高清原始帧（带超时保护，避免截图挂死）
        af = None
        cap_timed_out = False
        for _cap_attempt in range(2):
            try:
                af = await asyncio.wait_for(
                    self.vision.capture_action_frame(),
                    timeout=self.capture_timeout_s,
                )
                cap_timed_out = False
                break
            except TimeoutError:
                cap_timed_out = True
                if _cap_attempt == 0 and self.session.is_generation_current(gen):
                    self.session.record_audit(
                        action="capture_retry",
                        executor="vision",
                        status="pending",
                        reason="屏幕截图超时，自动重试一次",
                    )
                    continue
                break
        if cap_timed_out:
            self.session.state = SessionState.OBSERVING
            self.session.record_audit(
                action="capture",
                executor="vision",
                status="failed",
                reason="屏幕截图超时（已重试），中止本步",
            )
            return {"status": "failed", "code": "CAPTURE_TIMEOUT", "reason": "屏幕截图超时，已中止本步"}
        if af is not None:
            self.frame_fence.stamp_frame(str((af.window[0] if af.window else "") or "primary"))
        if af is None:
            blocked = self.vision.last_blocked_verdict
            if blocked is not None and not blocked.allowed:
                self.session.record_audit(
                    action="observe",
                    executor="privacy_guard",
                    status="rejected",
                    reason=blocked.message,
                )
                return {"status": "blocked", "code": blocked.code, "reason": blocked.message}
            return {"status": "failed", "reason": "无法获取当前屏幕，请检查屏幕录制权限"}
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "interrupted_during_capture"}

        # 应用级隐私边界二次复核
        win_verdict = self.privacy.check_window(af.window)
        if not win_verdict.allowed:
            self.session.record_audit(
                action="observe",
                executor="privacy_guard",
                status="rejected",
                reason=win_verdict.message,
                window=str(af.window[0] or ""),
            )
            return {"status": "blocked", "code": win_verdict.code, "reason": win_verdict.message}

        self._last_action_frame = af
        self.state_manager.update_frame(af.window, af.image.size, af.timestamp)
        mapper = self._make_coord_mapper(af)
        storyboard = self.vision.build_recent_storyboard(seconds=30.0, max_frames=4)

        plan_goal = self.session.goal
        if self._next_reflection_hint:
            plan_goal = f"{plan_goal}\n[反思纠偏计划] {self._next_reflection_hint}"
            self._next_reflection_hint = ""

        thinking_frames = list(self._pending_thinking_frames)
        self._pending_thinking_frames.clear()

        if self.enable_initial_plan and self.session.goal and self._checklist_goal != self.session.goal:
            await self._ensure_or_revise_checklist(af, reason="", is_revision=False)
            if not self.session.is_generation_current(gen):
                return {"status": "cancelled", "reason": "interrupted_during_initial_plan"}
        checklist_block = self.task_checklist.to_prompt_block() if self.task_checklist is not None else ""

        if self.streaming_dispatch and self.planner.can_stream_fast_actions(
            goal=plan_goal,
            kv_memory=self.kv_memory,
            last_verification=self._last_verification,
            history_len=len(self.session._history),
        ):
            if not self._server_len_probed and (self._probe_task is None or self._probe_task.done()):
                pt = asyncio.create_task(self._probe_server_context_limit())
                pt.add_done_callback(lambda t: self._log_bg_task_error(t, "_probe_server_context_limit"))
                self._probe_task = pt
                self.session.register_task(pt)
            streamed = await self._run_streaming_fast_step(
                af=af,
                gen=gen,
                plan_goal=plan_goal,
                auto_execute=auto_execute,
                thinking_frames=thinking_frames,
                checklist_block=checklist_block,
                _defer_done_notify=_defer_done_notify,
            )
            if streamed is not None:
                return streamed
            if not self.session.is_generation_current(gen):
                return {"status": "cancelled", "reason": "interrupted_during_streaming_fast"}

        new_think_frames: List[KVScreenFrame] = []
        think_task = asyncio.create_task(
            self._record_frames_during_think(af, gen=gen, collected=new_think_frames)
        )
        try:
            step = None
            last_timeout = False
            max_attempts = 1 + self.max_plan_retries
            eff_mem_ctx = self.frame_buffer.summary_context()
            for attempt in range(1, max_attempts + 1):
                try:
                    step = await asyncio.wait_for(
                        self.planner.plan_next(
                            goal=plan_goal,
                            action_image=af.image,
                            history=list(self.session._history),
                            memory_context=eff_mem_ctx,
                            storyboard=storyboard,
                            last_verification=self._last_verification,
                            rolling_context=self.rolling_context,
                            kv_memory=self.kv_memory,
                            window=af.window,
                            thinking_frames=thinking_frames,
                            checklist_block=checklist_block,
                        ),
                        timeout=self.plan_timeout_s,
                    )
                    last_timeout = False
                    break
                except TimeoutError:
                    last_timeout = True
                    if attempt < max_attempts and self.session.is_generation_current(gen):
                        self.session.record_audit(
                            action="plan_retry",
                            executor="planner",
                            status="pending",
                            reason=f"视觉模型规划超时，自动重试 ({attempt}/{self.max_plan_retries})",
                            window=str(af.window[0] or ""),
                        )
                        self.session.emit_event(
                            "plan_retry",
                            {"attempt": attempt, "max_retries": self.max_plan_retries, "reason": "视觉模型规划超时，自动重试"},
                        )
                        if self.retry_backoff_s > 0:
                            await asyncio.sleep(self.retry_backoff_s)
                        continue
                    break
            if step is None or last_timeout:
                self.session.state = SessionState.OBSERVING
                self.session.record_audit(
                    action="plan",
                    executor="planner",
                    status="failed",
                    reason=f"视觉模型规划超时（已重试 {self.max_plan_retries} 次），已中止本步",
                    window=str(af.window[0] or ""),
                )
                return {"status": "failed", "code": "PLAN_TIMEOUT", "reason": "视觉模型响应超时，已中止"}
        finally:
            think_task.cancel()
            try:
                await think_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug("[run_step] 忽略 (asyncio.CancelledError, Exception): %s", _exc)
            if new_think_frames and self.session.is_generation_current(gen):
                self._pending_thinking_frames = new_think_frames[-self.max_thinking_frames :]
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "interrupted_during_planning"}

        # 将本帧连同时间戳与模型判断写入滚动多图上下文（超出滑动窗口的旧帧自动释放图像字节保留文字摘要）
        self.rolling_context.record_frame(
            af.image,
            window=af.window,
            timestamp=af.timestamp,
            summary=f"{step.action}: {step.reason}"[:100],
        )
        self.rolling_context.record_event("plan", f"{step.action} ({step.reason})"[:160])
        self._cmd_batch_seq += 1
        _non_stream_cmd_id = f"cmd_{self._cmd_batch_seq}"
        _anc = self.frame_fence.last_anchor
        self.command_stream.apply(
            CommandUpdate(
                batch_seq=self._cmd_batch_seq,
                command_id=_non_stream_cmd_id,
                op="begin",
                command={"action": step.action, "reason": step.reason},
                frame_seq=_anc.frame_seq if _anc else None,
                display_generation=_anc.display_generation if _anc else None,
                timing=CommandStageTiming(capture_ts_ms=_anc.capture_ts_ms if _anc else None),
            )
        )

        # Skydive 风格静默等待（空回复 / wait）：不打扰用户、不动键鼠，等待画面变化或超时后再接收下一帧
        if step.action == "wait":
            self.command_stream.finish_execution(_non_stream_cmd_id, ok=True, status="executed")
            self._consecutive_waits += 1
            max_wait_s = max(0.5, min(5.0, float(step.params.get("max_wait_s", 5.0) or 5.0)))
            until_change = bool(step.params.get("until_change", True))
            self.session.state = SessionState.OBSERVING
            self.vision.set_pace("active" if until_change else "idle")
            self.session.record_audit(
                action="wait",
                executor="vision",
                status="pending",
                reason=f"{step.reason or '等待画面变化'}（最长 {max_wait_s:.1f}s）",
                window=str(af.window[0] or ""),
            )
            self.session.emit_event(
                "waiting",
                {
                    "reason": step.reason,
                    "until_change": until_change,
                    "max_wait_s": max_wait_s,
                    "consecutive_waits": self._consecutive_waits,
                    "model_meta": step.model_meta,
                },
            )
            if until_change:
                wait_info = await self.vision.wait_for_change(timeout_s=max_wait_s)
            else:
                await asyncio.sleep(max_wait_s)
                wait_info = {"changed": False, "waited_s": round(max_wait_s, 3), "score": 0.0}
            if not self.session.is_generation_current(gen):
                return {"status": "cancelled", "reason": "interrupted_during_wait"}
            self.rolling_context.record_event(
                "wait",
                f"等待 {wait_info['waited_s']}s ({'画面变化' if wait_info['changed'] else '超时'}): {step.reason}",
            )
            return {
                "status": "waiting",
                "ok": True,
                "tier": step.tier,
                "action": "wait",
                "reason": step.reason,
                "wait": wait_info,
                "model_meta": step.model_meta,
            }

        if step.action == "fast_cmd" and step.fast_command is not None:
            self.command_stream.finish_execution(_non_stream_cmd_id, ok=True, status="executed")
            return await self._apply_fast_command(step.fast_command, auto_execute=auto_execute)

        # 通用 ReAct 工具调用（复用 ToolManager + 桌宠白名单；先过 max_steps、隐私与审批门控）
        if step.action in ("tool", "call_tool"):
            return await self._gate_and_execute_tool_step(
                step,
                af,
                gen,
                auto_execute=auto_execute,
            )

        # 界面偏离预期时主动重排待办清单
        if step.action == "replan_todo":
            self.session.set_state(SessionState.PLANNING)
            return {
                "status": "replan_todo",
                "tier": step.tier,
                "reason": step.reason,
                "steps": list(step.params.get("steps") or []),
                "model_meta": step.model_meta,
            }

        # Fast 模式主动升级给 Slow 反思规划器（用于复杂分析或回溯历史记忆）
        if step.action == "escalate":
            self.session.set_state(SessionState.PLANNING)
            self.session.emit_event("escalated", {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
            return {"status": "escalated", "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}

        if step.action in ("done", "ask"):
            self.session.set_state(SessionState.OBSERVING)
            if not (_defer_done_notify and step.action == "done"):
                self._record_chat_summary("assistant", step.reason, source="skydive", update_last_reply=True)
                self.voice.speak_feedback(step.reason)
                self.session.emit_event(step.action, {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
            return {"status": step.action, "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}

        # 区域范围检查使用完整图像坐标系（已补齐 region_offset）
        full_params = mapper.map_action_params_to_full_image(step.params)
        verdict = self.privacy.check_all(
            window=af.window,
            action=step.action,
            params=full_params,
            reason=step.reason,
            image_size=af.full_image_size,
        )
        if not verdict.allowed:
            self.session.record_audit(
                action=step.action,
                executor="privacy_guard",
                status="rejected",
                reason=verdict.message,
                window=str(af.window[0] or ""),
            )
            return {"status": "blocked", "code": verdict.code, "reason": verdict.message}

        # Guide / Dry-run 模式不触碰真实键鼠；但若命中高风险或非引导模式下 auto_execute=False，必须等待二次确认
        needs_confirm = (verdict.requires_confirmation and not self.auto_approve_risk) or (
            not auto_execute and self.session.mode in (ControlMode.BACKGROUND, ControlMode.DRIVE)
        )
        if needs_confirm:
            token = self.session.set_pending_approval(
                {"action": step.action, "params": step.params, "reason": step.reason},
                risk_reason=verdict.message or "等待用户确认",
                proposal_frame=af,
            )
            if "x" in step.params and "y" in step.params:
                sx, sy = mapper.model_to_screen(step.params["x"], step.params["y"])
                self.session.emit_overlay(
                    OverlayCommand(
                        kind="circle",
                        payload={
                            "x": sx,
                            "y": sy,
                            "radius": 28,
                            "label": f"待确认：{step.reason}",
                            "coord_space": "screen",
                        },
                        ttl_ms=8000,
                        generation=gen,
                    )
                )
            self.command_stream.finish_execution(_non_stream_cmd_id, ok=False, status="cancelled", error="waiting_approval")
            return {
                "status": "waiting_approval",
                "approval": token,
                "tier": step.tier,
                "action": step.action,
                "params": step.params,
                "reason": step.reason,
                "risk_reason": verdict.message,
                "model_meta": step.model_meta,
            }

        _res = await self._execute_and_verify(step, af, gen)
        _ok = bool(_res.get("ok"))
        self.command_stream.finish_execution(
            _non_stream_cmd_id,
            ok=_ok,
            status=str(_res.get("status") or ""),
            error=str(_res.get("reason") or ""),
        )
        return _res
