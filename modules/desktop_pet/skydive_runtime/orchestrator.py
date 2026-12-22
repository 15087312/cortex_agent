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
from modules.desktop_pet.skydive_runtime.coords import CoordinateMapper, DesktopRect, detect_primary_desktop_rect
from modules.desktop_pet.skydive_runtime.dual_llm import DualModeVisionLLM
from modules.desktop_pet.skydive_runtime.executors import (
    AccessibilityExecutor,
    BrowserExecutor,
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
from modules.desktop_pet.skydive_runtime.takeover import HeldInputLedger, UserTakeoverMonitor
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
            parts.append(f"{math.floor(float(p['x']) / g + 0.5)},{math.floor(float(p['y']) / g + 0.5)}")
        except (TypeError, ValueError) as _exc:
            logger.debug("[action_signature] 忽略 (TypeError, ValueError): %s", _exc)
    if act == "drag" and "end_x" in p and "end_y" in p:
        try:
            parts.append(f"to:{math.floor(float(p['end_x']) / g + 0.5)},{math.floor(float(p['end_y']) / g + 0.5)}")
        except (TypeError, ValueError) as _exc:
            logger.debug("[action_signature] 忽略 (TypeError, ValueError): %s", _exc)
    elif act == "scroll":
        clicks = int(p.get("clicks", 0) or 0)
        parts.append("up" if clicks > 0 else ("down" if clicks < 0 else "0"))
    elif act == "type":
        parts.append(str(p.get("text") or "")[:40])
    elif act == "press":
        parts.append(str(p.get("key") or "").lower())
    elif act == "hotkey":
        parts.append("+".join(str(k).lower() for k in (p.get("keys") or [])))
    elif act == "focus_app":
        parts.append(str(p.get("app") or "").strip().lower())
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
        accessibility_executor: Optional[AccessibilityExecutor] = None,
        browser_executor: Optional[BrowserExecutor] = None,
        desktop_rect_fn: Optional[Callable[[], DesktopRect]] = None,
        post_action_wait_s: float = 0.18,
        post_action_fresh_timeout_s: Optional[float] = None,
        post_action_poll_interval_s: float = 0.05,
        thinking_frame_interval_s: float = 0.40,
        max_thinking_frames: int = 1,
        streaming_dispatch: bool = True,
        enable_cycle_detection: bool = True,
        auto_execute_default: bool = True,
        mac_ax_only: Optional[bool] = None,
        cursor_click_anim_s: Optional[float] = None,
        dual_llm: Optional[DualModeVisionLLM] = None,
        history_store: Optional[SkydiveHistoryStore] = None,
        reflector: Any = _ORCH_UNSET,
        tool_bridge: Optional[SkydiveToolBridge] = None,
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
        self.timing_recorder = ActionTimingRecorder()
        self.held_inputs = HeldInputLedger()
        self.takeover = takeover_monitor or UserTakeoverMonitor(on_takeover=self._on_user_takeover)
        self.physical = physical_executor or PhysicalExecutor(takeover_monitor=self.takeover)
        self.accessibility = accessibility_executor or AccessibilityExecutor()
        self.browser = browser_executor or BrowserExecutor()
        self.scheduler = ActionScheduler(session, self._dispatch_action)
        self.voice = voice_bridge or SkydiveVoiceBridge(
            on_partial=self._schedule_partial,
            on_final=self._schedule_final,
            on_interrupt=self._on_voice_interrupt,
            is_skydive_active=lambda: not self.session.is_stopped,
        )
        self.post_action_wait_s = max(0.0, float(post_action_wait_s))
        if post_action_fresh_timeout_s is None:
            self.post_action_fresh_timeout_s = max(0.40, self.post_action_wait_s) if self.post_action_wait_s > 0 else 0.0
        else:
            self.post_action_fresh_timeout_s = max(0.0, float(post_action_fresh_timeout_s))
        self.post_action_poll_interval_s = max(0.01, float(post_action_poll_interval_s))
        self.thinking_frame_interval_s = max(0.01, float(thinking_frame_interval_s))
        self.max_thinking_frames = max(0, int(max_thinking_frames))
        self.streaming_dispatch = bool(streaming_dispatch)
        self.enable_cycle_detection = bool(enable_cycle_detection)
        self.auto_execute_default = bool(auto_execute_default)
        # macOS 默认强制仅走无障碍控件 + 模拟虚拟光标动画点击，绝不劫持物理鼠标；
        # 单元测试显式注入自定义 physical_executor 时保持原有跨平台模拟测试兼容
        if mac_ax_only is None:
            self.mac_ax_only = (
                (sys.platform == "darwin")
                and (physical_executor is None)
                and (takeover_monitor is None)
            )
            self._explicit_mac_ax_only = False
        else:
            self.mac_ax_only = bool(mac_ax_only)
            self._explicit_mac_ax_only = bool(mac_ax_only)
        # 模拟虚拟光标滑行到位后再按压点击的动画节拍（测试中 post_action_wait_s=0 时默认 0s 不拖慢单测）
        if cursor_click_anim_s is None:
            self.cursor_click_anim_s = 0.20 if self.post_action_wait_s > 0 else 0.0
        else:
            self.cursor_click_anim_s = max(0.0, float(cursor_click_anim_s))
        self.rolling_context = RollingVisualContext(max_images=3)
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

        # 默认在真实运行时（未注入单步 mock planner 且配置了 OpenAI 兼容视觉接口）自动挂载 Slow 反思器
        if reflector is _ORCH_UNSET:
            if planner is None and self.dual_llm.is_openai_compatible():
                self.reflector: Optional[PostActionReflector] = PostActionReflector(dual_llm=self.dual_llm)
            else:
                self.reflector = None
        else:
            self.reflector = reflector
        self._next_reflection_hint: str = ""
        self._last_reflection: Optional[ReflectionDecision] = None
        self.max_consecutive_waits: int = 12
        self._consecutive_waits: int = 0
        self._last_action_frame: Optional[ActionFrame] = None
        self._last_verification: Optional[VerificationReport] = None
        self._goal_loop_task: Optional[asyncio.Task] = None
        self._last_voice_task: Optional[asyncio.Task] = None
        self._last_voice_future: Any = None
        self._prefer_accessibility_next: bool = False
        self._pending_thinking_frames: List[KVScreenFrame] = []
        self._action_cycle_history: List[str] = []
        self._prefill_task: Optional[asyncio.Task] = None
        self._auto_think_task: Optional[asyncio.Task] = None
        self._auto_think_stop: Optional[asyncio.Event] = None
        self._auto_think_last_reply: str = ""
        self._auto_think_last_end: float = 0.0
        self._auto_think_empty_streak: int = 0
        self._last_prefilled_epoch: int = -1
        self._server_len_probed: bool = False
        self._cleaned_up: bool = False
        self.plan_timeout_s: float = 60.0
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
        mapper = CoordinateMapper(
            full_image_size=full_size,
            region_offset=((eff_region[0], eff_region[1]) if eff_region else (0, 0)),
            desktop_rect_fn=self._desktop_rect_fn,
        )
        return [mapper.screen_region_to_image(r) for r in raw_regions]

    def update_scope(
        self,
        *,
        allowed_apps: Optional[List[str]] = None,
        allowed_region: Optional[Tuple[int, int, int, int]] = None,
        allowed_region_ratio: Optional[Tuple[float, float, float, float]] = None,
    ) -> Dict[str, Any]:
        """P1：运行中热更新会话授权应用与授权区域（同步更新 session / privacy / vision 并清空旧帧缓存）。"""
        if allowed_region_ratio is not None:
            allowed_region = None
        self.session.set_scope(
            allowed_apps=allowed_apps,
            allowed_region=allowed_region,
            allowed_region_ratio=allowed_region_ratio,
        )
        self.privacy.update_scope(
            allowed_apps=self.session.allowed_apps,
            allowed_region=allowed_region,
            allowed_region_ratio=allowed_region_ratio,
        )
        if allowed_region_ratio is not None:
            self.vision.set_allowed_region_ratio(allowed_region_ratio)
        else:
            self.vision.set_allowed_region_ratio(None)
            self.vision.set_allowed_region(allowed_region)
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
    ) -> None:
        """将控屏关键摘要（用户指令/最终结论/提问/报错）写入统一 pet_history，避免过程日志污染聊天上下文。"""
        clean = (text or "").strip()
        if not clean:
            return
        try:
            from modules.desktop_pet.store import PetStore

            PetStore.get_instance().add_history(role, clean, source=source)
        except Exception as exc:
            logger.debug(f"[SkydiveOrchestrator] 写入统一历史摘要失败: {exc}")
        if update_last_reply and role == "assistant":
            try:
                from modules.desktop_pet.pet_engine import get_running_pet_engine

                eng = get_running_pet_engine()
                if eng is not None:
                    eng.last_reply = {"time": time.time(), "text": clean}
            except (ImportError, AttributeError) as _exc:
                logger.debug("[_record_chat_summary] 同步桌宠 last_reply 跳过: %s", _exc)

    def get_timing_summary(self) -> Dict[str, Any]:
        """返回按动作类型汇总的单调时钟延迟统计（median / p95 / timeout_rate）。"""
        return self.timing_recorder.summarize()

    def _release_held_inputs_with_nack(self, reason: str = "interrupted") -> Optional[Dict[str, Any]]:
        """若存在按住的鼠标键或修饰键，立即统一释放并发出结构化 pointer_nack 事件。"""
        if not self.held_inputs.has_held_inputs():
            return None
        nack = self.held_inputs.build_pointer_nack(reason=reason, auto_release=True)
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
        self.stop_auto_think()
        self.scheduler.cancel_pending(reason)
        self.frame_buffer.clear()
        self.rolling_context.clear()
        self.kv_memory.clear()
        self._pending_thinking_frames.clear()
        self._action_cycle_history.clear()
        self._next_reflection_hint = ""
        self.verifier.reset()
        self._restore_voice_pipelines()
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.dual_llm.aclose())
        except RuntimeError as _exc:
            logger.debug("[_cleanup_resources] 忽略 RuntimeError: %s", _exc)
        get_session_manager().unregister_orchestrator(self)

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
        eff_timeout_s = self.post_action_fresh_timeout_s
        if eff_timeout_s > 0.0 and state_changing:
            eff_timeout_s = max(eff_timeout_s, 0.90)

        def _record(changed: bool, timed_out: bool) -> None:
            if not action:
                return
            now = time.monotonic()
            self.timing_recorder.record(
                ActionTimingSample(
                    action_kind=action,
                    started_at=t_start,
                    ack_at=t0,
                    first_change_at=(now if changed else None),
                    timed_out=timed_out,
                )
            )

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
                    _record(changed=True, timed_out=False)
                    return cur, {
                        "fresh": True,
                        "polls": polls,
                        "waited_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "state_changing": state_changing,
                        "timeout_s": round(eff_timeout_s, 3),
                    }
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
    ) -> None:
        """启动实时视觉流、用户接管监听、语音低延迟配置，并在带目标时自动启动规划循环。"""
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError as _exc:
            logger.debug("[start] 忽略 RuntimeError: %s", _exc)
        if register_global:
            get_session_manager().register_orchestrator(self)
        self.vision.start()
        if self.session.mode == ControlMode.DRIVE and not self.mac_ax_only:
            self.takeover.start()
        self._apply_voice_latency_to_pipelines()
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

    async def _run_slow_reflection(self, *, trigger: str, loop_note: str = "") -> Optional[ReflectionDecision]:
        """Slow 模式（低思考反思 + 自动执行 recall_history 回溯归档日志与历史截图）。"""
        if self.reflector is None or self._last_action_frame is None:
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
        decision = await self.reflector.evaluate(
            goal=self.session.goal,
            step_count=self.session.step_count,
            executed_summary=executed_lines,
            post_action_image=self._last_action_frame.image,
            memory=self.kv_memory,
            loop_note=loop_note or (f"Triggered by {trigger}" if trigger != "done_verify" else ""),
            session_index=session_idx,
        )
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
            decision = await self.reflector.evaluate_with_recall(
                goal=self.session.goal,
                step_count=self.session.step_count,
                recalled_text=recalled.format_text(),
                recalled_frames=recalled.frames,
                memory=self.kv_memory,
                recall_index=recall_idx,
            )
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

        for _ in range(max(1, limit)):
            if not self.session.is_generation_current(gen):
                break
            try:
                res = await self.run_step(generation=gen, auto_execute=eff_auto)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[SkydiveOrchestrator] 目标循环异常: {exc}")
                err_code, err_reason = _classify_runtime_error(exc)
                err_res = {
                    "status": "failed",
                    "code": err_code,
                    "reason": err_reason,
                }
                self.session.emit_event("step_failed", err_res)
                self._record_chat_summary("assistant", err_reason, source="skydive_event", update_last_reply=True)
                results.append(err_res)
                break

            results.append(res)
            status = res.get("status")
            if status == "waiting":
                # Skydive 风格静默观察：已等待画面变化或超时，未超上限则继续下一轮读取新帧
                if self._consecutive_waits >= self.max_consecutive_waits:
                    ask_msg = "持续观察期间画面未出现进一步进展，我先停下来等你指示。"
                    self.session.state = SessionState.OBSERVING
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
                    )
                    if ref_dec is not None:
                        res["reflection"] = ref_dec.to_dict()
                        if not ref_dec.task_completed and ref_dec.should_continue:
                            self._next_reflection_hint = ref_dec.next_action_plan or "反思器判断目标尚未完整完成，请检查画面继续执行。"
                            self.rolling_context.record_event("reflect", self._next_reflection_hint)
                            self.session.emit_event("reflection_continue", ref_dec.to_dict())
                            continue
                        if status == "escalated" and ref_dec.task_completed:
                            res["status"] = "done"
                            break
                except Exception as exc:
                    logger.debug(f"[SkydiveOrchestrator] PostActionReflector 异常，保持原结果: {exc}")
            if status in ("done", "ask", "escalated", "waiting_approval", "blocked", "cancelled", "finished", "failed", "rejected"):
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
                        if self.verifier._no_effect_streak < 3:
                            continue
                        cycle_escalations += 1
                        try:
                            ref_dec = await self._run_slow_reflection(
                                trigger="no_effect_streak",
                                loop_note=str(ver.get("reason") or "连续多次操作未产生预期画面变化"),
                            )
                            if ref_dec is not None:
                                res["reflection"] = ref_dec.to_dict()
                                if not ref_dec.task_completed and ref_dec.should_continue:
                                    self.verifier.reset()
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
                                break
                        except Exception as exc:
                            logger.debug(f"[SkydiveOrchestrator] 无变化升级 Slow 反思器异常: {exc}")
                    ask_msg = "多次尝试未产生预期画面变化，我先停下来请你确认或接手。"
                    self.session.state = SessionState.OBSERVING
                    self.session.emit_event("ask_user", {"reason": ask_msg, "verification": ver})
                    self._record_chat_summary("assistant", ask_msg, source="skydive", update_last_reply=True)
                    self.voice.speak_feedback(ask_msg)
                    break
                if strategy == "switch_accessibility":
                    self._prefer_accessibility_next = True
                # replan_deep / switch_accessibility 会带着 self._last_verification 进入下一轮循环自动升级深度规划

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
        """B3 / P0：支持从 takeover 工作线程安全投递到主事件循环，带双世代校验防止旧回调暂停重启后的新会话。"""
        takeover_gen = self.takeover.generation
        session_gen = self.session.generation

        def _apply() -> None:
            # 跨线程投递期间若监听已重启或会话已进入新世代/停止，直接丢弃旧接管事件
            if self.takeover.generation != takeover_gen:
                return
            if self.session.is_stopped or self.session.generation != session_gen:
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
            loop.call_soon_threadsafe(_apply)
        else:
            _apply()

    def resume_session(self) -> int:
        """统一恢复会话：DRIVE 模式下自动重新启用用户接管监听。"""
        gen = self.session.resume()
        if self.session.mode == ControlMode.DRIVE and not self.session.is_stopped and not self.mac_ax_only:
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
            loop.call_soon_threadsafe(_do_interrupt)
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
    ) -> Dict[str, Any]:
        """处理一条完整语音或文本指令：本地直达 → 双路视觉 → 快慢规划 → 守卫校验 → 执行与结果验证。"""
        if not owner_verified:
            return {"status": "rejected", "reason": "not_owner"}

        clean = (instruction or "").strip()
        if not clean:
            return {"status": "ignored", "reason": "empty"}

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

        # 切换新目标时清空旧目标遗留的验证失败态、死循环历史、思考帧与无障碍优先标志，避免污染新任务
        self._last_verification = None
        self._prefer_accessibility_next = False
        self._action_cycle_history.clear()
        self._pending_thinking_frames.clear()
        self.verifier.reset()
        gen = self.session.set_goal(clean)
        # High #1：set_goal() 会解除暂停态，非 macOS 无障碍纯模式下的 DRIVE 必须重启接管监听
        if self.session.mode == ControlMode.DRIVE and not self.session.is_stopped and not self.mac_ax_only:
            self.takeover.start()
        if continuous:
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
        gen = self.session.generation if generation is None else generation
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "stale_generation"}

        if self.session.step_count >= self.session.max_steps:
            self.session.stop("max_steps_reached")
            return {"status": "finished", "reason": "已达到最大任务步数上限"}

        self.session.state = SessionState.PLANNING
        self.vision.set_pace("thinking")

        # 精确操作通路：前置隐私校验 + 获取最新高清原始帧（不从拼图取坐标）
        af = await self.vision.capture_action_frame()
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
        mapper = self._make_coord_mapper(af)
        storyboard = self.vision.build_recent_storyboard(seconds=30.0, max_frames=4)

        plan_goal = self.session.goal
        if self._next_reflection_hint:
            plan_goal = f"{plan_goal}\n[反思纠偏计划] {self._next_reflection_hint}"
            self._next_reflection_hint = ""

        thinking_frames = list(self._pending_thinking_frames)
        self._pending_thinking_frames.clear()

        if self.streaming_dispatch and self.planner.can_stream_fast_actions(
            goal=plan_goal,
            kv_memory=self.kv_memory,
            last_verification=self._last_verification,
            history_len=len(self.session._history),
        ):
            await self._probe_server_context_limit()
            streamed = await self._run_streaming_fast_step(
                af=af,
                gen=gen,
                plan_goal=plan_goal,
                auto_execute=auto_execute,
                thinking_frames=thinking_frames,
            )
            if streamed is not None:
                return streamed

        new_think_frames: List[KVScreenFrame] = []
        think_task = asyncio.create_task(
            self._record_frames_during_think(af, gen=gen, collected=new_think_frames)
        )
        try:
            step: PlanStep = await asyncio.wait_for(
                self.planner.plan_next(
                    goal=plan_goal,
                    action_image=af.image,
                    history=list(self.session._history),
                    memory_context=self.frame_buffer.summary_context(),
                    storyboard=storyboard,
                    last_verification=self._last_verification,
                    rolling_context=self.rolling_context,
                    kv_memory=self.kv_memory,
                    window=af.window,
                    thinking_frames=thinking_frames,
                ),
                timeout=self.plan_timeout_s,
            )
        except TimeoutError:
            self.session.state = SessionState.OBSERVING
            self.session.record_audit(
                action="plan",
                executor="planner",
                status="failed",
                reason="视觉模型规划超时，已中止本步",
                window=str(af.window[0] or ""),
            )
            return {"status": "failed", "code": "PLAN_TIMEOUT", "reason": "视觉模型响应超时，已中止"}
        finally:
            think_task.cancel()
            try:
                await think_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug("[run_step] 忽略 (asyncio.CancelledError, Exception): %s", _exc)
            if new_think_frames:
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

        # Skydive 风格静默等待（空回复 / wait）：不打扰用户、不动键鼠，等待画面变化或超时后再接收下一帧
        if step.action == "wait":
            self._consecutive_waits += 1
            max_wait_s = max(0.5, min(30.0, float(step.params.get("max_wait_s", 5.0) or 5.0)))
            until_change = bool(step.params.get("until_change", True))
            self.session.state = SessionState.OBSERVING
            self.vision.set_pace("active" if until_change else "idle")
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

        # 通用 ReAct 工具调用（复用 ToolManager + 桌宠白名单；先过 max_steps、隐私与审批门控）
        if step.action in ("tool", "call_tool"):
            return await self._gate_and_execute_tool_step(
                step,
                af,
                gen,
                auto_execute=auto_execute,
            )

        # Fast 模式主动升级给 Slow 反思规划器（用于复杂分析或回溯历史记忆）
        if step.action == "escalate":
            self.session.state = SessionState.PLANNING
            self.session.emit_event("escalated", {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
            return {"status": "escalated", "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}

        if step.action in ("done", "ask"):
            self.session.state = SessionState.OBSERVING
            self._record_chat_summary("assistant", step.reason, source="skydive", update_last_reply=True)
            self.voice.speak_feedback(step.reason)
            self.session.emit_event(step.action, {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
            return {"status": step.action, "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}

        # 区域范围检查使用完整图像坐标系（已补齐 region_offset）；focus_app 额外按目标应用做隐私白名单/黑名单校验
        full_params = mapper.map_action_params_to_full_image(step.params)
        target_window_for_check = (
            (str(step.params.get("app") or "").strip(), "")
            if step.action == "focus_app"
            else af.window
        )
        verdict = self.privacy.check_all(
            window=target_window_for_check,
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
        needs_confirm = verdict.requires_confirmation or (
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

        return await self._execute_and_verify(step, af, gen)
