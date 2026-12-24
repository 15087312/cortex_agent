"""Skydive 2.0 双路实时视觉流与主动盯屏监视器（VisionStream）。

严格区分两条视觉通路：
1. 实时观察通路（Observation Path）：
   - 持续采集（活跃 120–220ms，普通 600ms，思考期间仍持续取帧不中断）；
   - 经 64×36 HSV KeyframeSelector 过滤（排除桌宠与虚拟指针区域，静止画面 0 模型请求）；
   - 存入 SessionFrameBuffer，变化驱动合成多帧拼图（allow_coordinates=False）供理解上下文。
2. 精确操作通路（Action Path）：
   - 动作驱动，直接采集最新高清单帧（allow_coordinates=True），绝不从多帧拼图提取操作坐标。
3. 主动盯屏（Watch Region）：
   - 支持监控指定区域（如构建终端/下载进度条），仅在区域变化时唤醒检查，出现完成/报错即主动反馈。
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from PIL import Image

from modules.desktop_pet.skydive_runtime.frame_buffer import BufferedFrame, SessionFrameBuffer
from modules.desktop_pet.skydive_runtime.keyframes import KeyframeDecision, KeyframeSelector
from modules.desktop_pet.skydive_runtime.privacy import GuardVerdict
from modules.desktop_pet.skydive_runtime.storyboard import (
    StoryboardInput,
    StoryboardResult,
    build_storyboard_sheet,
)
from utils.logger import setup_logger

logger = setup_logger("skydive_vision_stream")

# 视觉模型目标接收分辨率（常规画面 / 高清精确操作画面）
STANDARD_FRAME_SIZE: Tuple[int, int] = (1022, 664)
HIGH_RES_FRAME_SIZE: Tuple[int, int] = (1152, 750)


def _resize_frame(image: Image.Image, target_size: Tuple[int, int]) -> Image.Image:
    """将全屏画面缩放到目标分辨率，确保模型接收的常规/高清尺寸严格符合预期（BILINEAR 兼顾速度与 VLM 清晰度）。"""
    tw, th = max(1, int(target_size[0])), max(1, int(target_size[1]))
    if image.size == (tw, th):
        return image
    return image.resize((tw, th), Image.Resampling.BILINEAR)


@dataclass
class ActionFrame:
    """精确操作通路输出的高清原始单帧。"""

    image: Image.Image
    window: Tuple[Optional[str], Optional[str]]
    timestamp: float
    allow_coordinates: bool = True
    region_offset: Tuple[int, int] = (0, 0)
    full_image_size: Tuple[int, int] = (0, 0)
    full_image: Optional[Image.Image] = None
    cached_jpeg: Optional[bytes] = None
    _cached_jpeg_quality: int = 0

    def __post_init__(self) -> None:
        if self.full_image_size == (0, 0):
            self.full_image_size = self.image.size

    def get_jpeg(self, quality: int = 75) -> bytes:
        """按需编码并缓存本帧 JPEG，避免在 partial / initial_plan / fast_plan / history_store 间重复编码。"""
        q = max(1, min(95, int(quality)))
        if self.cached_jpeg is not None and (self._cached_jpeg_quality == 0 or self._cached_jpeg_quality == q):
            return self.cached_jpeg
        import io

        buf = io.BytesIO()
        self.image.convert("RGB").save(buf, format="JPEG", quality=q)
        data = buf.getvalue()
        self.cached_jpeg = data
        self._cached_jpeg_quality = q
        return data


@dataclass
class WatchConfig:
    """主动视觉盯屏配置。"""

    goal: str
    region: Optional[Tuple[int, int, int, int]] = None  # (x1, y1, x2, y2)
    change_threshold: float = 0.08
    cooldown_s: float = 2.0


def _normalize_native_window(native_window: Tuple[Optional[str], ...]) -> Tuple[Optional[str], ...]:
    """C2：将 WindowDetector 原生返回的 (title, app[, identity]) 统一规范化为 Skydive 2.x 约定的 (app, title[, identity])。"""
    if not native_window or len(native_window) < 2:
        return None, None
    raw_title, raw_app = native_window[0], native_window[1]
    if len(native_window) >= 3:
        return raw_app, raw_title, native_window[2]
    return raw_app, raw_title


def _default_capture() -> Optional[Tuple[Image.Image, Tuple[Optional[str], ...]]]:
    try:
        from modules.desktop_pet.skydive_runtime.primitives import capture
        from modules.desktop_pet.window_detector import WindowDetector

        frame = capture()
        win = frame.window
        if len(win) >= 3:
            if not win[2]:
                logger.debug(f"[VisionStream] 截图窗口缺少进程/Bundle ID 身份，已拒绝降级: {win!r}")
                return None
            return frame.image, _normalize_native_window(win)
        if len(win) == 2 and win[1]:
            detector = WindowDetector()
            if not detector.is_available():
                logger.debug("[VisionStream] 窗口检测器不可用，无法验证窗口身份，已拒绝本帧")
                return None
            live_title, live_app, identity = detector.get_active_window_with_identity()
            if not identity or live_app != win[1] or live_title != win[0]:
                # P0：截图与身份查询的窗口标题/应用不一致或缺少真实身份，严禁降级为仅按显示名放行
                logger.debug(
                    f"[VisionStream] 窗口身份校验不一致，已拒绝本帧: capture={win!r}, "
                    f"live={(live_title, live_app, identity)!r}"
                )
                return None
            win = (win[0], win[1], identity)
        elif len(win) < 2 or not win[1]:
            logger.debug(f"[VisionStream] 截图缺少有效窗口身份，已 fail-closed 拒绝本帧: {win!r}")
            return None
        return frame.image, _normalize_native_window(win)
    except Exception as e:
        logger.debug(f"[VisionStream] 截屏失败: {e}")
        return None


def _get_active_window_tuple() -> Optional[Tuple[Optional[str], ...]]:
    """查询当前前台窗口并规范化为 (app_name, window_title, identity)；无法校验身份时 fail-closed 返回 None。"""
    try:
        from modules.desktop_pet.window_detector import WindowDetector

        detector = WindowDetector()
        if not detector.is_available():
            return None
        title, app, identity = detector.get_active_window_with_identity()
        if not app or not identity:
            logger.debug(
                f"[VisionStream] SCK 前台窗口缺少进程/Bundle ID 身份，已拒绝降级: {(title, app, identity)!r}"
            )
            return None
        return _normalize_native_window((title, app, identity))
    except Exception as e:
        logger.debug(f"[VisionStream] SCK 查询前台窗口失败: {e}")
        return None


def _detect_pet_window_pids() -> List[int]:
    try:
        from modules.desktop_pet.window_supervisor import get_pet_window_supervisor

        st = get_pet_window_supervisor().status()
        pid = int(st.get("pid") or 0)
        return [pid] if pid > 0 else []
    except (ImportError, RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError):
        return []


class DualPathVisionStream:
    """双路实时视觉引擎（macOS 自动优先使用移植自 MiniSkydive 的 ScreenCaptureKit 原生高频流）。"""

    def __init__(
        self,
        frame_buffer: SessionFrameBuffer,
        *,
        capture_fn: Optional[Callable[[], Optional[Tuple[Image.Image, Tuple[Optional[str], Optional[str]]]]]] = None,
        selector: Optional[KeyframeSelector] = None,
        idle_interval_s: float = 0.60,
        active_interval_s: float = 0.12,
        thinking_interval_s: float = 0.22,
        exclude_regions_fn: Optional[Callable[[], List[Tuple[int, int, int, int]]]] = None,
        privacy_guard: Optional[Any] = None,
        on_observation: Optional[Callable[[StoryboardResult, BufferedFrame], Awaitable[None]]] = None,
        on_watch_trigger: Optional[Callable[[WatchConfig, BufferedFrame, float], Awaitable[None]]] = None,
        enable_native_sck: Optional[bool] = None,
    ):
        self.frame_buffer = frame_buffer
        self._custom_capture_fn = capture_fn is not None
        self._capture_fn = capture_fn or self._default_or_sck_capture
        if enable_native_sck is None:
            self._enable_native_sck = (
                (sys.platform == "darwin")
                and (not self._custom_capture_fn)
                and (not os.environ.get("PYTEST_CURRENT_TEST"))
            )
        else:
            self._enable_native_sck = bool(enable_native_sck) and (not self._custom_capture_fn)
        self._sck: Optional[Any] = None
        self._sck_owner: str = f"vision_stream:{id(self)}"
        self._sck_acquired_shared: bool = False
        self.selector = selector or KeyframeSelector()
        self.idle_interval_s = max(0.05, float(idle_interval_s))
        self.active_interval_s = max(0.05, float(active_interval_s))
        self.thinking_interval_s = max(0.05, float(thinking_interval_s))
        self._exclude_regions_fn = exclude_regions_fn or (lambda: [])
        self._privacy_guard = privacy_guard
        self._last_blocked_verdict: Optional[Any] = None
        self._on_observation = on_observation
        self._on_watch_trigger = on_watch_trigger

        self._mode = "idle"  # "idle" | "active" | "thinking"
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._watch: Optional[WatchConfig] = None
        self._watch_selector: Optional[KeyframeSelector] = None
        self._last_watch_notify_ts: float = 0.0
        self._pending_storyboard_frames: List[StoryboardInput] = []
        self._observation_requests: int = 0
        self._allowed_region: Optional[Tuple[int, int, int, int]] = None
        self._allowed_region_ratio: Optional[Tuple[float, float, float, float]] = None
        self._last_raw_image_size: Tuple[int, int] = (1280, 720)
        self._last_capture_ts: Optional[float] = None
        self._change_seq: int = 0
        self._last_change_score: float = 0.0
        self._change_event: Optional[asyncio.Event] = None
        self._change_event_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_change_event(self) -> Optional[asyncio.Event]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if self._change_event is None or self._change_event_loop is not loop:
            self._change_event = asyncio.Event()
            self._change_event_loop = loop
        return self._change_event

    def _notify_screen_changed(self, score: float) -> None:
        self._change_seq += 1
        self._last_change_score = float(score or 0.0)
        ev = self._get_change_event()
        if ev is not None:
            ev.set()

    async def wait_for_change(
        self,
        timeout_s: float = 5.0,
        *,
        min_wait_s: float = 0.15,
        poll_interval_s: float = 0.25,
    ) -> Dict[str, Any]:
        """静默等待下一次有效画面变化（支持 Skydive wait 空回复机制），变化即刻唤醒、超时安全返回。"""
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        started = time.monotonic()
        if min_wait_s > 0:
            await asyncio.sleep(min(float(min_wait_s), max(0.0, float(timeout_s))))

        start_seq = self._change_seq
        ev = self._get_change_event()
        if ev is not None:
            ev.clear()

        # 若后台采集循环正在运行，直接等待事件唤醒；否则按 poll_interval_s 主动抽帧检测变化
        while True:
            if self._change_seq > start_seq:
                return {
                    "changed": True,
                    "waited_s": round(time.monotonic() - started, 3),
                    "score": round(self._last_change_score, 4),
                }
            remain = deadline - time.monotonic()
            if remain <= 0:
                return {
                    "changed": False,
                    "waited_s": round(time.monotonic() - started, 3),
                    "score": 0.0,
                }
            if self._running and self._task is not None and not self._task.done() and ev is not None:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=min(remain, 0.5))
                except asyncio.TimeoutError:
                    continue
            else:
                dec = await self.poll_observation_once()
                if dec.accepted and dec.reason != "first_frame":
                    return {
                        "changed": True,
                        "waited_s": round(time.monotonic() - started, 3),
                        "score": round(dec.score, 4),
                    }
                await asyncio.sleep(min(max(0.02, float(poll_interval_s)), max(0.01, deadline - time.monotonic())))

    @property
    def last_raw_image_size(self) -> Tuple[int, int]:
        return self._last_raw_image_size

    @property
    def observation_requests(self) -> int:
        return self._observation_requests

    @property
    def last_blocked_verdict(self) -> Optional[Any]:
        return self._last_blocked_verdict

    def set_privacy_guard(self, guard: Optional[Any]) -> None:
        self._privacy_guard = guard
        self._pending_storyboard_frames.clear()
        self._last_blocked_verdict = None

    def set_exclude_regions_fn(self, fn: Callable[[], List[Tuple[int, int, int, int]]]) -> None:
        self._exclude_regions_fn = fn

    def _check_window_privacy(self, window: Tuple[Optional[str], Optional[str]]) -> bool:
        if self._privacy_guard is None:
            self._last_blocked_verdict = None
            return True
        verdict = self._privacy_guard.check_window(window)
        if not verdict.allowed:
            self._last_blocked_verdict = verdict
            return False
        self._last_blocked_verdict = None
        return True

    def set_pace(self, pace: str) -> None:
        if pace in ("idle", "active", "thinking"):
            self._mode = pace

    def set_allowed_region(self, region: Optional[Tuple[int, int, int, int]]) -> None:
        """限制观察与采集区域（绝对像素坐标）。"""
        self._allowed_region = region
        if region is not None:
            self._allowed_region_ratio = None

    def set_allowed_region_ratio(self, ratio: Optional[Tuple[float, float, float, float]]) -> None:
        """限制观察与采集区域（归一化比例 [rx1, ry1, rx2, ry2]，按每帧真实分辨率动态换算）。"""
        self._allowed_region_ratio = ratio
        if ratio is not None:
            self._allowed_region = None

    def clear_pending_storyboard(self) -> None:
        """授权范围变更时清空旧拼图缓存，防止原授权外画面混入后续视觉请求。"""
        self._pending_storyboard_frames.clear()

    def resolve_allowed_region_for_size(self, image_size: Tuple[int, int]) -> Optional[Tuple[int, int, int, int]]:
        """根据当前画面的真实宽高解析生效裁剪区域（比例模式自适应 1024×768 / 1280×800 等任意分辨率）。"""
        if self._allowed_region_ratio is not None:
            import math as _math
            w, h = max(1, int(image_size[0])), max(1, int(image_size[1]))
            rx1, ry1, rx2, ry2 = self._allowed_region_ratio
            if not all(_math.isfinite(float(v)) for v in (rx1, ry1, rx2, ry2)):
                return None
            x1, y1, x2, y2 = int(round(rx1 * w)), int(round(ry1 * h)), int(round(rx2 * w)), int(round(ry2 * h))
            return (x1, y1, x2, y2) if x2 > x1 and y2 > y1 else None
        return self._allowed_region

    def start_watch(self, config: WatchConfig) -> None:
        self._watch = config
        self._watch_selector = KeyframeSelector(
            cut_threshold=config.change_threshold,
            integral_threshold=config.change_threshold * 1.4,
            motion_noise_floor=config.change_threshold * 0.25,
            min_keyframe_interval_s=min(0.12, max(0.0, float(config.cooldown_s))),
        )
        self._last_watch_notify_ts = 0.0

    def stop_watch(self) -> None:
        self._watch = None
        self._watch_selector = None

    @staticmethod
    def _intersect_regions(
        a: Optional[Tuple[int, int, int, int]],
        b: Optional[Tuple[int, int, int, int]],
    ) -> Tuple[bool, Optional[Tuple[int, int, int, int]]]:
        """计算两个屏幕区域交集；若无重叠返回 (False, None)。"""
        if a is None:
            return True, b
        if b is None:
            return True, a
        import math as _math
        try:
            vals = [float(v) for v in (*a[:4], *b[:4])]
            if not all(_math.isfinite(v) for v in vals):
                return False, None
        except (TypeError, ValueError):
            return False, None
        x1 = max(int(vals[0]), int(vals[4]))
        y1 = max(int(vals[1]), int(vals[5]))
        x2 = min(int(vals[2]), int(vals[6]))
        y2 = min(int(vals[3]), int(vals[7]))
        if x2 <= x1 or y2 <= y1:
            return False, None
        return True, (x1, y1, x2, y2)

    def _crop_region(
        self,
        image: Image.Image,
        region: Optional[Tuple[int, int, int, int]],
    ) -> Optional[Tuple[Image.Image, Tuple[int, int]]]:
        """严格按图像边界求交集裁剪；若授权区域完全位于屏幕之外（无有效交集），返回 None 拒绝采集。"""
        if not region:
            return image, (0, 0)
        has_overlap, box = self._intersect_regions((0, 0, image.width, image.height), region)
        if not has_overlap or box is None:
            return None
        x1, y1, x2, y2 = box
        return image.crop((x1, y1, x2, y2)), (x1, y1)

    async def poll_observation_once(self) -> KeyframeDecision:
        """执行一次实时观察通路采样：前置隐私守卫 → 变化检测 → 缓冲 → 变化驱动拼图唤醒。"""
        captured = await asyncio.to_thread(self._capture_fn)
        if captured is None:
            return KeyframeDecision(accepted=False, tier="skip", score=0.0, integral=0.0, reason="capture_failed")

        raw_img, window = captured
        if self._capture_fn != self._default_or_sck_capture:
            self._last_mock_window = window
        if self._capture_fn == self._default_or_sck_capture:
            raw_img = _resize_frame(raw_img, STANDARD_FRAME_SIZE)
        self._last_raw_image_size = raw_img.size
        # P0-03：隐私边界前移到统一采集入口，非授权应用画面绝不写入帧缓冲、拼图或模型
        if not self._check_window_privacy(window):
            return KeyframeDecision(accepted=False, tier="skip", score=0.0, integral=0.0, reason="privacy_blocked")

        effective_allowed = self.resolve_allowed_region_for_size(raw_img.size)
        cropped = self._crop_region(raw_img, effective_allowed)
        if cropped is None:
            self._last_blocked_verdict = GuardVerdict(
                allowed=False,
                code="REGION_OUT_OF_SCOPE",
                message="已授权观察区域完全位于当前屏幕范围之外，已拒绝采集",
            )
            return KeyframeDecision(accepted=False, tier="skip", score=0.0, integral=0.0, reason="region_out_of_bounds")
        img, _ = cropped
        excludes = self._exclude_regions_fn()
        decision = self.selector.evaluate(img, exclude_regions=excludes)

        if decision.accepted:
            bf = self.frame_buffer.push_frame(
                img,
                window=window,
                tier=decision.tier,
                score=decision.score,
                tag="observation",
            )
            if self._on_observation is not None:
                self._pending_storyboard_frames.append(
                    StoryboardInput(image=img, timestamp=bf.timestamp, tier=decision.tier)
                )
                if len(self._pending_storyboard_frames) > 8:
                    self._pending_storyboard_frames = self._pending_storyboard_frames[-8:]
                sheet = build_storyboard_sheet(self._pending_storyboard_frames)
                self._observation_requests += 1
                await self._on_observation(sheet, bf)
            if decision.reason != "first_frame":
                self._notify_screen_changed(decision.score)

        # 主动盯屏区域检查：严格受当前分辨率解析后的授权区域与屏幕实际边界交集约束，并应用排除掩码
        if self._watch is not None and self._watch_selector is not None:
            has_overlap, effective_watch_region = self._intersect_regions(effective_allowed, self._watch.region)
            if has_overlap:
                w_cropped = self._crop_region(raw_img, effective_watch_region)
                if w_cropped is not None:
                    w_img, (wx_off, wy_off) = w_cropped
                    ox, oy = (effective_allowed[0], effective_allowed[1]) if effective_allowed else (0, 0)
                    watch_excludes = [
                        (rx1 + ox - wx_off, ry1 + oy - wy_off, rx2 + ox - wx_off, ry2 + oy - wy_off)
                        for (rx1, ry1, rx2, ry2) in excludes
                    ]
                    w_dec = self._watch_selector.evaluate(w_img, exclude_regions=watch_excludes)
                    now = time.monotonic()
                    if (
                        w_dec.accepted
                        and w_dec.reason != "first_frame"
                        and (now - self._last_watch_notify_ts) >= self._watch.cooldown_s
                    ):
                        self._last_watch_notify_ts = now
                        w_bf = self.frame_buffer.push_frame(
                            w_img,
                            window=window,
                            tier="high",
                            score=w_dec.score,
                            tag="watch_alert",
                        )
                        if self._on_watch_trigger is not None:
                            await self._on_watch_trigger(self._watch, w_bf, w_dec.score)

        return decision

    async def capture_action_frame(self) -> Optional[ActionFrame]:
        """精确操作通路：前置隐私守卫 + 始终拉取最新高清原始单帧（绝不用多帧拼图）。"""
        if self._capture_fn == self._default_or_sck_capture:
            captured = await asyncio.to_thread(self._default_or_sck_capture, fresh=True)
        else:
            captured = await asyncio.to_thread(self._capture_fn)
        if captured is None:
            return None
        raw_img, window = captured
        if self._capture_fn != self._default_or_sck_capture:
            self._last_mock_window = window
        if self._capture_fn == self._default_or_sck_capture:
            raw_img = _resize_frame(raw_img, HIGH_RES_FRAME_SIZE)
        self._last_raw_image_size = raw_img.size
        if not self._check_window_privacy(window):
            return None
        effective_allowed = self.resolve_allowed_region_for_size(raw_img.size)
        cropped = self._crop_region(raw_img, effective_allowed)
        if cropped is None:
            self._last_blocked_verdict = GuardVerdict(
                allowed=False,
                code="REGION_OUT_OF_SCOPE",
                message="已授权操作区域完全位于当前屏幕范围之外，已拒绝采集",
            )
            return None
        img, offset = cropped
        now_ts = time.time()
        cap_ts = self._last_capture_ts
        self._last_capture_ts = None
        ts = cap_ts if (cap_ts is not None and 0.0 <= (now_ts - cap_ts) <= 5.0) else now_ts
        self.frame_buffer.push_frame(img, window=window, tier="high", score=0.0, tag="action_fresh", now=ts)
        return ActionFrame(
            image=img,
            window=window,
            timestamp=ts,
            allow_coordinates=True,
            region_offset=offset,
            full_image_size=raw_img.size,
            full_image=raw_img,
        )

    def build_recent_storyboard(self, *, seconds: float = 30.0, max_frames: int = 6) -> Optional[StoryboardResult]:
        """从短期记忆缓冲区合成近期屏幕变化拼图（供深度规划/回溯理解上下文）。"""
        frames = self.frame_buffer.recent_frames(seconds=seconds, limit=max_frames)
        if not frames:
            return None
        inputs = [StoryboardInput(image=f.image, timestamp=f.timestamp, tier=f.tier) for f in frames]
        return build_storyboard_sheet(inputs, max_frames=max_frames)

    def _current_interval(self) -> float:
        if self._mode == "active":
            return self.active_interval_s
        if self._mode == "thinking":
            return self.thinking_interval_s
        return self.idle_interval_s

    def get_live_window(self) -> Optional[Tuple[Optional[str], ...]]:
        """获取实时前台窗口（自定义/mock capture_fn 下返回最近一次采样到的 mock 窗口，避免误调宿主 API 且不推进状态序列）。"""
        if self._custom_capture_fn or self._capture_fn != self._default_or_sck_capture:
            return getattr(self, "_last_mock_window", None)
        return _get_active_window_tuple()

    def _default_or_sck_capture(
        self,
        *,
        fresh: bool = False,
    ) -> Optional[Tuple[Image.Image, Tuple[Optional[str], ...]]]:
        """优先读取 ScreenCaptureKit 内存最新帧（毫秒级），静止或未就绪时走 SCK 单帧/默认截图。"""
        sck = getattr(self, "_sck", None)
        if sck is not None and sck.running and self._running:
            win_before = _get_active_window_tuple()
            if win_before is None:
                return None
            last_win = getattr(self, "_last_observed_win", None)
            if last_win is None or last_win != win_before:
                self._last_observed_win = win_before
                self._last_window_change_ts = time.time()
            last_win_change_ts = float(getattr(self, "_last_window_change_ts", 0.0) or 0.0)

            def _is_pkt_fresh_for_window(packet: Any) -> bool:
                import math as _math
                raw = getattr(packet, "timestamp", None) or getattr(packet, "ts", None)
                if not isinstance(raw, (int, float)) or isinstance(raw, bool):
                    return False
                ts_val = float(raw)
                return _math.isfinite(ts_val) and ts_val > last_win_change_ts

            pkt = None
            if fresh:
                cached = sck.get_latest_frame(max_age_s=0.35)
                if cached is not None and _is_pkt_fresh_for_window(cached):
                    pkt = cached
                if pkt is None and hasattr(sck, "request_fresh_frame"):
                    pkt = sck.request_fresh_frame(timeout_s=2.5)
                if pkt is None and self._running and hasattr(sck, "capture_fresh_once"):
                    pkt = sck.capture_fresh_once(timeout_s=3.5)
            else:
                cached = sck.get_latest_frame(max_age_s=1.5)
                if cached is not None and _is_pkt_fresh_for_window(cached):
                    pkt = cached
            if pkt is not None:
                win_after = _get_active_window_tuple()
                if win_after is None or win_after != win_before:
                    logger.debug(
                        f"[VisionStream] SCK 抓帧前后窗口发生变化或无法验证，丢弃本帧: {win_before!r} -> {win_after!r}"
                    )
                    return None
                raw_ts = getattr(pkt, "timestamp", None) or getattr(pkt, "ts", None)
                if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                    self._last_capture_ts = float(raw_ts)
                return pkt.image, win_after
        return _default_capture()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self._enable_native_sck and self._sck is None:
            try:
                from modules.desktop_pet.skydive_runtime.native_capture import acquire_shared_sck_stream

                sck = acquire_shared_sck_stream(
                    self._sck_owner,
                    max_edge=HIGH_RES_FRAME_SIZE[0],
                    jpeg_quality=0.68,
                    fps=5.0,
                    exclude_pids=_detect_pet_window_pids(),
                )
                if sck is not None:
                    self._sck = sck
                    self._sck_acquired_shared = True
                    logger.info("[VisionStream] 已接入共享 macOS ScreenCaptureKit 原生高频采集流")
            except Exception as exc:
                logger.debug(f"[VisionStream] ScreenCaptureKit 启用失败，回落默认截图: {exc}")
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._loop())
        except RuntimeError:
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.poll_observation_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"[VisionStream] 观察循环异常: {e}")
            await asyncio.sleep(self._current_interval())

    def stop(self) -> None:
        self._running = False
        ev = getattr(self, "_change_event", None)
        if ev is not None:
            try:
                ev.set()
            except RuntimeError:
                pass
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None
        sck, self._sck = self._sck, None
        acquired_shared = bool(getattr(self, "_sck_acquired_shared", False))
        self._sck_acquired_shared = False
        if acquired_shared:
            try:
                from modules.desktop_pet.skydive_runtime.native_capture import release_shared_sck_stream

                release_shared_sck_stream(self._sck_owner)
            except (OSError, RuntimeError) as _exc:
                logger.warning("[stop] 释放共享 ScreenCaptureKit 采集流失败: %s", _exc)
        elif sck is not None:
            try:
                sck.stop()
            except (OSError, RuntimeError) as _exc:
                logger.warning("[stop] 停止 ScreenCaptureKit 采集流失败: %s", _exc)
