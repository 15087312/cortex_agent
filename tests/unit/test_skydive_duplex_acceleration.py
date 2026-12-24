"""Skydive 全双工加速、预测复用与「边思考边行动」证伪式测试套件（F1–F7）。

覆盖：
- F1: 异步 INITIAL_PLAN 与 Turn 1 Fast 并发运行不破坏 kv_memory 严格 user/assistant 交替不变式；
- F2: 异步 INITIAL_PLAN 在切目标 / Esc 暂停 / 1 步 done 早退时立即取消，零污染与零任务泄漏；
- F3: Speculative Pre-Plan 在 Final 改口或追加条件时立即作废并零副作用回落；
- F4: Speculative Pre-Plan 在目标 128×128 局部弹窗变化或前台窗口切换时被围栏拦截；
- F5: Speculative Pre-Plan 命中后仍强制走 authorize_and_dispatch（高风险审批 / 越界区域零旁路）；
- F6: 同句 Partial 声纹缓存按 utterance epoch 严格隔离，跨句必须重新校验且陌生人 fail-closed；
- F7: 端到端并行提速、推测命中跳过第二次 LLM 调用、Hot Frame 复用、JPEG 单次编码缓存、
      异步慢脑护航（Phase 3）与全链路 timing_stats.pipeline 指标完整性（Phase 4）。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import pytest
from PIL import Image, ImageDraw

from modules.desktop_pet.skydive_runtime.coords import DesktopRect
from modules.desktop_pet.skydive_runtime.dual_llm import DualLLMResult, DualModeVisionLLM
from modules.desktop_pet.skydive_runtime.kv_memory import PostActionReflector, ReflectionDecision
from modules.desktop_pet.skydive_runtime.orchestrator import (
    SkydiveOrchestrator,
    _local_roi_diff_mean,
    _normalize_speculative_text,
)
from modules.desktop_pet.skydive_runtime.planner import HybridPlanner
from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult
from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame, DualPathVisionStream


def _solid_image(color: Tuple[int, int, int] = (40, 50, 60), size: Tuple[int, int] = (640, 400)) -> Image.Image:
    return Image.new("RGB", size, color)


def _image_with_popup_at(
    base: Image.Image,
    cx: int,
    cy: int,
    half: int = 36,
    color: Tuple[int, int, int] = (255, 255, 255),
) -> Image.Image:
    img = base.copy()
    draw = ImageDraw.Draw(img)
    draw.rectangle([cx - half, cy - half, cx + half, cy + half], fill=color)
    return img


class _FakeVisionStream(DualPathVisionStream):
    """可控测试视觉流：支持脚本化帧序列、实时窗口切换与截屏计数。"""

    def __init__(self, frames: List[Tuple[Image.Image, Tuple[str, str]]]):
        super().__init__(frame_buffer=MagicMock())
        self._frames = list(frames)
        self._idx = 0
        self.capture_calls = 0
        self.live_window: Tuple[str, str] = frames[0][1]

    def set_next_frame(self, img: Image.Image, window: Tuple[str, str]) -> None:
        self._frames.append((img, window))
        self._idx = len(self._frames) - 1
        self.live_window = window

    def get_live_window(self) -> Optional[Tuple[str, str]]:
        return self.live_window

    async def capture_action_frame(self) -> Optional[ActionFrame]:
        self.capture_calls += 1
        img, win = self._frames[min(self._idx, len(self._frames) - 1)]
        if self._idx < len(self._frames) - 1:
            self._idx += 1
        self.live_window = win
        return ActionFrame(
            image=img,
            timestamp=time.time(),
            window=win,
            full_image_size=img.size,
            region_offset=(0, 0),
        )

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def build_recent_storyboard(self, seconds: float = 30.0, max_frames: int = 4):
        return None


class _FakePhysicalExecutor:
    def __init__(self):
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    async def execute(self, item: Any, **kwargs) -> ExecutionResult:
        self.calls.append((item.action, dict(item.params)))
        return ExecutionResult(ok=True, executor="physical", status="executed", message=f"ok:{item.action}")


class _FakeDualLLM(DualModeVisionLLM):
    """可控双模视觉 LLM：独立脚本化 Fast 流式输出与 Slow 反思/拆待办输出与耗时。"""

    def __init__(
        self,
        *,
        fast_replies: Optional[List[str]] = None,
        slow_replies: Optional[List[str]] = None,
        fast_delay_s: float = 0.0,
        slow_delay_s: float = 0.0,
    ):
        super().__init__(session_id="test_duplex_accel")
        self.fast_replies = list(fast_replies or ['{"action":"click","x":200,"y":200,"reason":"点击目标"}'])
        self.slow_replies = list(
            slow_replies
            or ['{"plan_summary":"两步完成","steps":["步骤一","步骤二"],"first_action_hint":"先点击目标"}']
        )
        self.fast_delay_s = fast_delay_s
        self.slow_delay_s = slow_delay_s
        self.fast_calls: List[List[Dict[str, Any]]] = []
        self.slow_calls: List[List[Dict[str, Any]]] = []
        self.slow_started = asyncio.Event()
        self.slow_release: Optional[asyncio.Event] = None
        self.fast_in_flight = asyncio.Event()
        self.fast_resume: Optional[asyncio.Event] = None
        self.last_ttft_ms = 12.5

    def is_openai_compatible(self) -> bool:
        return True

    async def probe_max_model_len(self) -> Optional[int]:
        self.server_max_model_len = 65536
        return 65536

    async def stream_fast_action(self, messages: List[Dict[str, Any]]):
        idx = min(len(self.fast_calls), len(self.fast_replies) - 1)
        self.fast_calls.append(list(messages))
        reply = self.fast_replies[idx]
        if self.fast_delay_s > 0:
            await asyncio.sleep(self.fast_delay_s)
        self.last_usage = {"prompt_tokens": 100, "completion_tokens": 20}
        self.last_ttft_ms = 12.5
        half = max(1, len(reply) // 2)
        yield reply[:half]
        self.fast_in_flight.set()
        if self.fast_resume is not None:
            await self.fast_resume.wait()
        yield reply[half:]

    async def call_slow_reflect(
        self,
        messages: List[Dict[str, Any]],
        *,
        rescue_schema_hint: str = "task_completed, should_continue, next_action_plan",
    ) -> DualLLMResult:
        idx = min(len(self.slow_calls), len(self.slow_replies) - 1)
        self.slow_calls.append(list(messages))
        self.slow_started.set()
        if self.slow_release is not None:
            await self.slow_release.wait()
        elif self.slow_delay_s > 0:
            await asyncio.sleep(self.slow_delay_s)
        reply = self.slow_replies[idx]
        usage = {"prompt_tokens": 120, "completion_tokens": 40}
        self.last_usage = usage
        return DualLLMResult(content=reply, usage=usage, mode="slow", model="fake-slow")


def _make_orch(
    *,
    goal: str = "打开设置并调整亮度",
    frames: Optional[List[Tuple[Image.Image, Tuple[str, str]]]] = None,
    dual_llm: Optional[_FakeDualLLM] = None,
    enable_initial_plan: bool = True,
    async_initial_plan: bool = True,
    enable_speculative_partial: bool = True,
    enable_async_critic: bool = False,
    reflector: Any = None,
    allowed_region: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[SkydiveOrchestrator, _FakeVisionStream, _FakePhysicalExecutor, _FakeDualLLM]:
    img0 = _solid_image((30, 40, 50))
    img1 = _solid_image((80, 90, 100))
    vis = _FakeVisionStream(frames or [(img0, ("Notes", "备忘录")), (img1, ("Notes", "备忘录"))])
    phys = _FakePhysicalExecutor()
    llm = dual_llm or _FakeDualLLM()
    sess = SkydiveSession(
        goal=goal,
        mode=ControlMode.DRIVE,
        max_steps=12,
        allowed_region=allowed_region,
    )
    fake_takeover = MagicMock()
    fake_takeover.generation = 0
    orch = SkydiveOrchestrator(
        sess,
        vision_stream=vis,
        planner=HybridPlanner(dual_llm=llm),
        takeover_monitor=fake_takeover,
        physical_executor=phys,
        dual_llm=llm,
        reflector=reflector,
        desktop_rect_fn=lambda: DesktopRect(0, 0, 640, 400),
        post_action_wait_s=0.0,
        post_action_fresh_timeout_s=0.0,
        max_thinking_frames=0,
        enable_initial_plan=enable_initial_plan,
        async_initial_plan=async_initial_plan,
        enable_speculative_partial=enable_speculative_partial,
        enable_async_critic=enable_async_critic,
        cursor_click_anim_s=0.0,
    )
    return orch, vis, phys, llm


# ---------------------------------------------------------------------------
# F1: 异步 INITIAL_PLAN 与 Turn 1 Fast 并发运行不破坏 kv_memory
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f1_async_initial_plan_never_corrupts_kv_memory_interleaving():
    llm = _FakeDualLLM(
        fast_replies=['{"action":"click","x":200,"y":200,"reason":"先点击设置图标"}'],
        slow_replies=['{"plan_summary":"两步","steps":["点设置","调亮度"],"first_action_hint":"点设置"}'],
    )
    llm.slow_release = asyncio.Event()
    llm.fast_resume = asyncio.Event()
    orch, _, phys, _ = _make_orch(dual_llm=llm, enable_initial_plan=True, async_initial_plan=True)

    step_task = asyncio.create_task(orch.run_step(auto_execute=True))
    # 等 Fast 流式已经进入执行中途 & Slow 后台任务已经启动
    await asyncio.wait_for(llm.fast_in_flight.wait(), timeout=2.0)
    await asyncio.wait_for(llm.slow_started.wait(), timeout=2.0)

    # 故意让慢脑在 Fast 流式写 kv_memory 正中间返回！
    llm.slow_release.set()
    await asyncio.sleep(0.03)
    llm.fast_resume.set()

    res = await asyncio.wait_for(step_task, timeout=3.0)
    if orch._initial_plan_task is not None:
        await asyncio.wait_for(orch._initial_plan_task, timeout=2.0)

    assert res["status"] == "executed"
    assert len(phys.calls) == 1
    assert orch.task_checklist is not None
    assert len(orch.task_checklist.items) == 2

    # 严格不变式：kv_memory._turns 必须严格 user/assistant 交替，且绝不含后台 initial_plan 脏写入
    turns = list(orch.kv_memory._turns)
    assert len(turns) >= 2 and len(turns) % 2 == 0
    for i, t in enumerate(turns):
        expected_role = "user" if i % 2 == 0 else "assistant"
        assert t.role == expected_role, f"turn[{i}] 角色错乱: {t.role} != {expected_role}"
        assert "initial_plan" not in (t.tag or ""), f"后台异步 INITIAL_PLAN 不应写入 kv_memory: {t.tag}"


# ---------------------------------------------------------------------------
# F2: 异步 INITIAL_PLAN 在切目标 / Esc 暂停 / 1 步 done 时立即取消，零污染
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f2_async_initial_plan_cancelled_on_goal_switch_esc_and_early_done():
    # F2a: 切新目标时取消旧慢规划，旧待办不得污染新目标
    llm = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":100,"y":100,"reason":"旧目标点击"}',
            '{"action":"done","reason":"新目标一步完成"}',
        ],
        slow_replies=[
            '{"plan_summary":"旧计划","steps":["旧步骤1","旧步骤2"]}',
            '{"plan_summary":"新计划","steps":["新步骤1"]}',
        ],
    )
    llm.slow_release = asyncio.Event()
    orch, _, _, _ = _make_orch(goal="旧目标A", dual_llm=llm, enable_initial_plan=True, async_initial_plan=True)

    await orch.run_step(auto_execute=True)
    await asyncio.wait_for(llm.slow_started.wait(), timeout=2.0)
    old_task = orch._initial_plan_task
    assert old_task is not None and not old_task.done()

    # 切到新目标
    res2 = await orch.handle_instruction("新目标B", continuous=True, auto_execute=True)
    assert res2["status"] == "done"
    assert old_task.cancelled() or old_task.done()
    # F2c: 1 步 done 早退后，新目标的异步慢规划也被取消并计入 async_plan_cancelled_early_count
    pipeline_stats = orch.get_timing_summary()["pipeline"]
    assert pipeline_stats["async_plan_cancelled_early_count"] >= 1
    assert orch.task_checklist is None or orch.task_checklist.goal != "旧目标A"

    # F2b: Esc 暂停后后台慢规划不得偷跑或发射 task_plan_updated
    llm2 = _FakeDualLLM(
        fast_replies=['{"action":"click","x":120,"y":120,"reason":"点击"}'],
        slow_replies=['{"plan_summary":"不应写入","steps":["偷跑步骤"]}'],
    )
    llm2.slow_release = asyncio.Event()
    orch2, _, _, _ = _make_orch(goal="测试Esc暂停", dual_llm=llm2, enable_initial_plan=True, async_initial_plan=True)
    events: List[Dict[str, Any]] = []
    q = orch2.session.subscribe_events()
    await orch2.run_step(auto_execute=True)
    await asyncio.wait_for(llm2.slow_started.wait(), timeout=2.0)
    orch2.pause_session("esc_pressed")
    llm2.slow_release.set()
    await asyncio.sleep(0.05)
    while not q.empty():
        events.append(q.get_nowait())
    assert orch2.task_checklist is None
    assert not any(ev.get("event") == "task_plan_updated" for ev in events)


# ---------------------------------------------------------------------------
# F3: Speculative Pre-Plan 在 Final 改口 / 追加条件时必须丢弃并回落
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f3_speculative_discarded_when_final_changes_intent():
    img = _solid_image((45, 55, 65))
    llm = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":111,"y":111,"reason":"推测点击备忘录"}',
            '{"action":"click","x":333,"y":222,"reason":"正常规划点击新建按钮"}',
        ]
    )
    orch, _, phys, _ = _make_orch(
        goal="",
        frames=[(img, ("Notes", "备忘录")), (img, ("Notes", "备忘录")), (img, ("Notes", "备忘录"))],
        dual_llm=llm,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )

    p_res = await orch.handle_partial_voice("打开备忘录")
    assert p_res["status"] == "speculating"
    assert orch._speculative_task is not None
    await asyncio.wait_for(orch._speculative_task, timeout=2.0)
    assert orch._speculative_draft is not None
    # Partial 期间绝不能触碰物理执行器，也不能污染 kv_memory
    assert phys.calls == []
    assert len(orch.kv_memory._turns) == 0

    # Final 改口追加了新条件 → 必须丢弃草稿并走正常规划
    f_res = await orch.handle_instruction("打开备忘录并新建一条笔记", auto_execute=True)
    assert f_res["status"] == "executed"
    assert f_res.get("speculative_hit") is not True
    assert phys.calls == [("click", {"x": 333, "y": 222})]
    assert len(llm.fast_calls) == 2
    pstats = orch.get_timing_summary()["pipeline"]
    assert pstats["speculative_attempts"] == 1
    assert pstats["speculative_hits"] == 0
    assert pstats["speculative_discards"] == 1


# ---------------------------------------------------------------------------
# F4: Speculative Pre-Plan 局部弹窗 ROI 变化 & 窗口切换围栏证伪
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f4_speculative_blocked_by_local_roi_popup_and_window_switch():
    base_img = _solid_image((40, 40, 40), size=(640, 400))
    # 仅在 (200, 200) 放一个极小 18×18 白色弹窗：整帧 diff 极小 (< 1.5)，但 128×128 ROI diff >= 6.0！
    popup_img = _image_with_popup_at(base_img, 200, 200, half=18, color=(255, 255, 255))
    assert _local_roi_diff_mean(base_img, popup_img, 200, 200, radius=64) >= 6.0

    llm = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":200,"y":200,"reason":"推测点击保存"}',
            '{"action":"click","x":500,"y":300,"reason":"发现弹窗后改点关闭"}',
        ]
    )
    orch, vis, phys, _ = _make_orch(
        goal="",
        frames=[(base_img, ("Editor", "Doc")), (popup_img, ("Editor", "Doc")), (popup_img, ("Editor", "Doc"))],
        dual_llm=llm,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )
    await orch.handle_partial_voice("点击保存按钮")
    assert orch._speculative_task is not None
    await asyncio.wait_for(orch._speculative_task, timeout=2.0)

    # Final 完全一致，但目标点局部出现弹窗 → 门禁 4 必须拦截，不得点击旧坐标 (200, 200)
    res = await orch.handle_instruction("点击保存按钮", auto_execute=True)
    assert res["status"] == "executed"
    assert res.get("speculative_hit") is not True
    assert phys.calls == [("click", {"x": 500, "y": 300})]
    assert orch.get_timing_summary()["pipeline"]["speculative_discards"] == 1

    # F4b: 前台窗口切换 → 门禁 3 拦截
    llm2 = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":200,"y":200,"reason":"推测点击"}',
            '{"action":"done","reason":"窗口变了"}',
        ]
    )
    orch2, vis2, phys2, _ = _make_orch(
        goal="",
        frames=[(base_img, ("Editor", "Doc")), (base_img, ("Terminal", "zsh"))],
        dual_llm=llm2,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )
    await orch2.handle_partial_voice("点击保存按钮")
    assert orch2._speculative_task is not None
    await asyncio.wait_for(orch2._speculative_task, timeout=2.0)
    vis2.live_window = ("Terminal", "zsh")

    res2 = await orch2.handle_instruction("点击保存按钮", auto_execute=True)
    assert res2.get("speculative_hit") is not True
    assert phys2.calls == []
    assert orch2.get_timing_summary()["pipeline"]["speculative_discards"] == 1


# ---------------------------------------------------------------------------
# F5: Speculative 命中后仍强制走统一安全网关（高风险审批 & 越界区域零旁路）
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f5_speculative_hit_enforces_high_risk_approval_and_region_guard():
    img = _solid_image((50, 60, 70))
    # F5a: 高风险点击（删除文件/支付转账）→ 命中推测但必须落入 waiting_approval，零物理执行
    llm_risk = _FakeDualLLM(
        fast_replies=['{"action":"click","x":200,"y":200,"reason":"确认删除全部重要文件并支付转账"}']
    )
    orch_risk, _, phys_risk, _ = _make_orch(
        goal="",
        frames=[(img, ("Notes", "备忘录")), (img, ("Notes", "备忘录"))],
        dual_llm=llm_risk,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )
    await orch_risk.handle_partial_voice("确认删除全部文件")
    assert orch_risk._speculative_task is not None
    await asyncio.wait_for(orch_risk._speculative_task, timeout=2.0)

    res_risk = await orch_risk.handle_instruction("确认删除全部文件吧", auto_execute=True)
    assert res_risk["status"] == "waiting_approval"
    assert res_risk.get("speculative_hit") is True
    assert phys_risk.calls == []
    assert len(llm_risk.fast_calls) == 1

    # F5b: 越界点击 → 命中推测但必须被区域边界拦截，零物理执行
    llm_oob = _FakeDualLLM(
        fast_replies=['{"action":"click","x":500,"y":350,"reason":"点右下角"}']
    )
    orch_oob, _, phys_oob, _ = _make_orch(
        goal="",
        frames=[(img, ("Notes", "备忘录")), (img, ("Notes", "备忘录"))],
        dual_llm=llm_oob,
        enable_initial_plan=False,
        enable_speculative_partial=True,
        allowed_region=(0, 0, 200, 200),
    )
    await orch_oob.handle_partial_voice("点击右下角按钮")
    assert orch_oob._speculative_task is not None
    await asyncio.wait_for(orch_oob._speculative_task, timeout=2.0)

    res_oob = await orch_oob.handle_instruction("点击右下角按钮", auto_execute=True)
    assert res_oob["status"] == "blocked"
    assert phys_oob.calls == []


# ---------------------------------------------------------------------------
# F6: Partial 声纹缓存按 utterance epoch 严格隔离，跨句 fail-closed
# ---------------------------------------------------------------------------
def test_f6_partial_voiceprint_cache_isolated_across_utterance_epochs(monkeypatch):
    import infra.voiceprint_gate as vp_gate
    import modules.desktop_pet.voice.pipeline as vp_pipe
    from modules.desktop_pet.voice.pipeline import RealtimeVoicePipeline

    vp_calls: List[int] = []
    # 第 1 句 partial（主人）通过、第 1 句 final（主人）通过、第 2 句 partial（陌生人）拒绝
    verdicts = iter([
        {"allowed": True, "is_owner": True, "similarity": 0.92, "reason": "verified"},
        {"allowed": True, "is_owner": True, "similarity": 0.92, "reason": "verified"},
        {"allowed": False, "is_owner": False, "similarity": 0.21, "reason": "not_owner"},
    ])

    def _fake_eval_vp(pcm: bytes, **kwargs):
        vp_calls.append(len(pcm))
        return next(verdicts)

    fake_orch = MagicMock()
    fake_orch.voice.handle_partial = MagicMock()
    fake_orch.voice.handle_final = MagicMock(return_value=MagicMock(target="skydive"))

    monkeypatch.setattr(vp_gate, "evaluate_voiceprint", _fake_eval_vp)
    monkeypatch.setattr(vp_pipe, "_get_active_skydive_orchestrator", lambda: fake_orch)

    pipe = RealtimeVoicePipeline(sample_rate=16000, language="zh")
    pipe._speech_active = True

    # 模拟第 1 句：epoch=1，累积 >= 0.6s PCM (16000 * 2 * 0.7 = 22400 bytes)
    pipe._asr._epoch = 1
    pipe._utterance_pcm.extend(b"\x01\x00" * 11200)
    pipe._on_partial("打开设置")
    pipe._on_partial("打开设置面板")
    pipe._on_partial("打开设置面板吧")
    # 同一句 3 次 partial 只跑了 1 次声纹推理，且均放行到 active_orch.voice.handle_partial
    assert len(vp_calls) == 1
    assert fake_orch.voice.handle_partial.call_count == 3

    # 模拟断句结束（_on_final 清空缓存并仍执行权威声纹门控）
    pipe._asr._last_final_pcm = bytes(pipe._utterance_pcm)
    pipe._on_final("打开设置面板")
    assert pipe._partial_owner_verified_epoch is None
    assert pipe._partial_owner_is_owner is False
    assert len(vp_calls) == 2

    # 进入第 2 句（epoch=2，陌生人说话）
    pipe._speech_active = True
    pipe._asr._epoch = 2
    pipe._utterance_pcm.clear()
    pipe._utterance_pcm.extend(b"\x02\x00" * 11200)
    pipe._on_partial("删除所有文件")
    # 跨句必须重新验证声纹，且陌生人被 fail-closed 拦截，不得推送给 Skydive
    assert len(vp_calls) == 3
    assert fake_orch.voice.handle_partial.call_count == 3


# ---------------------------------------------------------------------------
# F7: 端到端并行提速、推测命中跳过二次 LLM、Hot Frame、JPEG 缓存、异步慢脑与指标
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f7_parallel_speedup_speculative_hit_hot_frame_and_observability():
    # F7a: 异步 INITIAL_PLAN (0.35s) 不阻塞 Fast 首动作 (0.02s)
    llm_async = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":150,"y":150,"reason":"第1步点击"}',
            '{"action":"done","reason":"全部完成"}',
        ],
        slow_replies=['{"plan_summary":"两步","steps":["点图标","确认完成"]}'],
        fast_delay_s=0.01,
        slow_delay_s=0.35,
    )
    orch_a, _, phys_a, _ = _make_orch(
        goal="测试边思考边行动",
        dual_llm=llm_async,
        enable_initial_plan=True,
        async_initial_plan=True,
    )
    t0 = time.monotonic()
    res1 = await orch_a.run_step(auto_execute=True)
    first_action_s = time.monotonic() - t0
    assert res1["status"] == "executed"
    # 关键证明：首动作耗时远低于慢脑 0.35s（真正并行，未阻塞）
    assert first_action_s < 0.22, f"首动作被慢脑阻塞: {first_action_s:.3f}s"
    assert orch_a._initial_plan_task is not None
    await asyncio.wait_for(orch_a._initial_plan_task, timeout=2.0)
    assert orch_a.task_checklist is not None
    assert "异步待办已就绪" in orch_a._pending_initial_plan_align_note
    assert orch_a.get_timing_summary()["pipeline"]["async_plan_overlapped_count"] == 1

    # F7b: Speculative 命中（含末尾语气词规范化）跳过第二次 LLM 调用，原子提交 KV
    assert _normalize_speculative_text("打开设置吧！") == _normalize_speculative_text("打开设置")
    same_img = _solid_image((70, 80, 90))
    llm_spec = _FakeDualLLM(
        fast_replies=['{"action":"click","x":240,"y":180,"reason":"打开设置"}'],
        fast_delay_s=0.02,
    )
    orch_s, _, phys_s, _ = _make_orch(
        goal="",
        frames=[(same_img, ("Finder", "桌面")), (same_img, ("Finder", "桌面")), (same_img, ("Finder", "桌面"))],
        dual_llm=llm_spec,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )
    await orch_s.handle_partial_voice("打开设置")
    assert orch_s._speculative_task is not None
    await asyncio.wait_for(orch_s._speculative_task, timeout=2.0)

    res_hit = await orch_s.handle_instruction("打开设置吧！", auto_execute=True)
    assert res_hit["status"] == "executed"
    assert res_hit.get("speculative_hit") is True
    assert phys_s.calls == [("click", {"x": 240, "y": 180})]
    # 只调用了 1 次 Fast LLM（Partial 阶段），Final 零重复调用
    assert len(llm_spec.fast_calls) == 1
    assert len(orch_s.kv_memory._turns) >= 2
    pstats = orch_s.get_timing_summary()["pipeline"]
    assert pstats["speculative_hits"] == 1
    assert pstats["speculative_saved_ms"] > 0.0
    assert pstats["capture_encode_ms"]["count"] >= 1

    # F7c: Hot Frame 复用跳过重复截屏 + ActionFrame.get_jpeg 单次编码缓存
    af = ActionFrame(image=same_img, timestamp=time.time(), window=("Finder", "桌面"), full_image_size=same_img.size)
    b1 = af.get_jpeg(75)
    b2 = af.get_jpeg(75)
    assert b1 is b2 and len(b1) > 100

    llm_hot = _FakeDualLLM(fast_replies=['{"action":"done","reason":"热帧复用完成"}'])
    orch_h, vis_h, _, _ = _make_orch(
        goal="",
        frames=[(same_img, ("Finder", "桌面"))],
        dual_llm=llm_hot,
        enable_initial_plan=False,
        enable_speculative_partial=False,
    )
    async def _noop_partial(*_args, **_kwargs):
        return None
    orch_h.planner.prepare_from_partial = _noop_partial  # 避免触发真实视觉 API
    await orch_h.handle_partial_voice("查")  # len < 4 仅缓存热帧
    assert vis_h.capture_calls == 1
    res_hot = await orch_h.handle_instruction("检查当前窗口", auto_execute=True)
    assert res_hot["status"] == "done"
    # Final 复用了 Hot Frame，没有再次调用 capture_action_frame()
    assert vis_h.capture_calls == 1

    # F7d: Phase 3 异步慢脑护航（只读 KV、不阻塞、反馈写入下一轮 _next_reflection_hint）
    llm_critic = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":100,"y":100,"reason":"第一次点击未生效"}',
            '{"action":"done","reason":"根据后台慢脑纠偏完成"}',
        ],
        slow_replies=[
            '{"task_completed":false,"should_continue":true,"next_action_plan":"改点右上角齿轮按钮"}',
            '{"task_completed":true,"should_continue":false,"next_action_plan":"确认已完成"}',
        ],
    )
    # 前两帧完全一致导致 Turn 1 verified=False（no_effect_streak=1 < 3），触发异步慢脑护航
    reflector = PostActionReflector(dual_llm=llm_critic)
    orch_c, _, _, _ = _make_orch(
        goal="打开齿轮设置",
        frames=[
            (same_img, ("App", "Main")),
            (same_img, ("App", "Main")),
            (_solid_image((120, 120, 120)), ("App", "Main")),
        ],
        dual_llm=llm_critic,
        enable_initial_plan=False,
        enable_speculative_partial=False,
        enable_async_critic=True,
        reflector=reflector,
    )
    loop_res = await orch_c.run_goal_loop(auto_execute=True, max_loop_steps=4)
    assert any(r.get("status") == "done" for r in loop_res)
    assert len(llm_critic.slow_calls) >= 1
    # 验证 kv_memory 仍保持严格 user/assistant 交替
    for i, t in enumerate(orch_c.kv_memory._turns):
        assert t.role == ("user" if i % 2 == 0 else "assistant")


# ---------------------------------------------------------------------------
# F8: 审计缺陷回归 —— 只读推测零 seq 污染 + drag 终点 ROI 拦截 + inter_action_guard KV 交替
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_f8_speculative_readonly_seq_drag_endpoint_roi_and_inter_action_kv_alternation():
    # F8a: 只读推测绝不递增 kv_memory._frame_seq，且 drag 终点 128×128 ROI 弹窗必须拦截
    base_img = _solid_image((40, 40, 40), size=(640, 400))
    # 起点 (100, 100) 不变，仅终点 (450, 280) 弹出 18×18 亮块
    end_popup_img = _image_with_popup_at(base_img, 450, 280, half=18, color=(255, 255, 255))
    llm_drag = _FakeDualLLM(
        fast_replies=[
            '{"action":"drag","x":100,"y":100,"end_x":450,"end_y":280,"reason":"拖拽到目标区"}',
            '{"action":"done","reason":"发现终点弹窗后停止"}',
        ]
    )
    orch_d, _, phys_d, _ = _make_orch(
        goal="",
        frames=[(base_img, ("Finder", "桌面")), (end_popup_img, ("Finder", "桌面")), (end_popup_img, ("Finder", "桌面"))],
        dual_llm=llm_drag,
        enable_initial_plan=False,
        enable_speculative_partial=True,
    )
    seq_before = orch_d.kv_memory._frame_seq
    await orch_d.handle_partial_voice("把文件拖到右边")
    assert orch_d._speculative_task is not None
    await asyncio.wait_for(orch_d._speculative_task, timeout=2.0)
    # 证伪点 1：只读推测不得消耗 kv_memory._frame_seq
    assert orch_d.kv_memory._frame_seq == seq_before

    # 证伪点 2：drag 终点 ROI 变化必须触发门禁 4 丢弃草稿，不得执行旧拖拽
    res_d = await orch_d.handle_instruction("把文件拖到右边", auto_execute=True)
    assert res_d.get("speculative_hit") is not True
    assert phys_d.calls == []
    assert orch_d.get_timing_summary()["pipeline"]["speculative_discards"] == 1

    # F8b: 多步流式执行第 2 步被 inter_action_guard 取消后，kv_memory 仍严格 user/assistant 交替
    changed_img = _solid_image((200, 200, 200), size=(640, 400))
    llm_multi = _FakeDualLLM(
        fast_replies=[
            '{"action":"click","x":120,"y":120,"reason":"第1步点击"}\n'
            '{"action":"click","x":300,"y":200,"reason":"第2步点击"}'
        ]
    )
    orch_m, _, phys_m, _ = _make_orch(
        goal="连续点击两步",
        frames=[
            (base_img, ("Notes", "备忘录")),
            (changed_img, ("Notes", "备忘录")),  # 第 2 步前画面突变，触发 inter_action_guard
            (changed_img, ("Notes", "备忘录")),
        ],
        dual_llm=llm_multi,
        enable_initial_plan=False,
        enable_speculative_partial=False,
    )
    res_m = await orch_m.run_step(auto_execute=True)
    assert res_m["status"] == "cancelled"
    assert res_m.get("executor") == "inter_action_guard"
    assert len(phys_m.calls) == 1
    turns = list(orch_m.kv_memory._turns)
    assert len(turns) >= 4 and len(turns) % 2 == 0
    for i, t in enumerate(turns):
        expected_role = "user" if i % 2 == 0 else "assistant"
        assert t.role == expected_role, f"turn[{i}] 角色错乱: {t.role} != {expected_role}"

