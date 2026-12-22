"""单元测试：Skydive 方案 B（原生通用 ReAct 工具调用 + 自主调用思考循环）。"""
from __future__ import annotations

import asyncio
from PIL import Image
import pytest

from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.planner import HybridPlanner, parse_v2_decision
from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
from modules.desktop_pet.skydive_runtime.tool_bridge import SkydiveToolBridge
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame


class _FakeVision:
    def __init__(self):
        self._img = Image.new("RGB", (640, 360), (20, 20, 20))
        self.last_blocked_verdict = None
        self.last_raw_image_size = (640, 360)

    def start(self):
        pass

    def stop(self):
        pass

    def set_pace(self, pace):
        pass

    def set_privacy_guard(self, guard):
        pass

    def set_allowed_region(self, region):
        pass

    def set_allowed_region_ratio(self, ratio):
        pass

    def resolve_allowed_region_for_size(self, size):
        return None

    def clear_pending_storyboard(self):
        pass

    def build_recent_storyboard(self, seconds=30.0, max_frames=4):
        return None

    async def capture_action_frame(self):
        return ActionFrame(
            image=self._img,
            full_image=self._img,
            full_image_size=self._img.size,
            region_offset=(0, 0),
            window=("Finder", "Desktop"),
            timestamp=100.0,
        )

    async def wait_for_change(self, timeout_s=5.0):
        await asyncio.sleep(min(0.01, timeout_s))
        return {"changed": False, "waited_s": 0.01, "score": 0.0}


def test_parse_v2_decision_call_tool():
    parsed = parse_v2_decision(
        '{"action":"call_tool","tool":"sleep","params":{"seconds":5,"reason":"休息"},"reason":"安静一会"}',
        (1280, 720),
    )
    assert parsed["action"] == "call_tool"
    assert parsed["tool"] == "sleep"
    assert parsed["params"] == {"seconds": 5, "reason": "休息"}

    parsed_alias = parse_v2_decision(
        '{"action":"tool","name":"calc","params":{"expr":"1+1"}}',
        (1280, 720),
    )
    assert parsed_alias["action"] == "call_tool"
    assert parsed_alias["tool"] == "calc"
    assert parsed_alias["params"] == {"expr": "1+1"}


@pytest.mark.asyncio
async def test_tool_bridge_sleep_and_privacy_gate():
    bridge = SkydiveToolBridge()
    # sleep 始终允许且累计 extra_sleep
    res = await bridge.execute_tool("sleep", {"seconds": 12.5, "reason": "专注"}, config={})
    assert res["ok"] is True
    assert bridge.consume_extra_sleep() == pytest.approx(12.5)
    assert bridge.consume_extra_sleep() == pytest.approx(0.0)

    # 自主探索关闭时，web_search 被拦截
    blocked = await bridge.execute_tool(
        "web_search",
        {"query": "test"},
        config={"self_exploration_enabled": False},
    )
    assert blocked["ok"] is False
    assert "不可用" in blocked["result"]

    # 不在白名单的工具被拦截
    denied = await bridge.execute_tool("rm_rf_everything", {}, config={"self_exploration_enabled": True})
    assert denied["ok"] is False
    assert "不可用" in denied["result"]


@pytest.mark.asyncio
async def test_orchestrator_run_step_executes_call_tool():
    session = SkydiveSession(mode=ControlMode.GUIDE, goal="安静休息")
    event_q = session.subscribe_events()

    async def _fake_fast(jpeg, size, goal, history):
        return {
            "action": "call_tool",
            "tool": "sleep",
            "params": {"seconds": 3, "reason": "稍等"},
            "reason": "让桌宠休息 3 秒",
        }

    orch = SkydiveOrchestrator(
        session,
        vision_stream=_FakeVision(),
        planner=HybridPlanner(fast_plan_fn=_fake_fast, deep_plan_fn=None),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    res = await orch.run_step(auto_execute=True)
    assert res["status"] == "tool_executed"
    assert res["ok"] is True
    assert res["tool"] == "sleep"
    assert orch.tool_bridge.consume_extra_sleep() == pytest.approx(3.0)
    ev_types = []
    while not event_q.empty():
        ev = event_q.get_nowait()
        if isinstance(ev, dict):
            ev_types.append(ev.get("event") or ev.get("kind") or ev.get("type"))
    assert "tool_call" in ev_types
    assert "tool_result" in ev_types
    orch.stop("done")


@pytest.mark.asyncio
async def test_orchestrator_auto_think_loop_dedup_and_stop():
    session = SkydiveSession(mode=ControlMode.GUIDE, goal="")
    orch = SkydiveOrchestrator(
        session,
        vision_stream=_FakeVision(),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )

    replies = iter(["<say>早呀</say>", "<say>早呀</say>", "", "<say>休息一下吧</say>"])
    out = await orch.run_auto_think_loop(
        think_fn=lambda: next(replies),
        interval_s=0.0,
        idle_backoff_max=2.0,
        max_cycles=4,
    )
    # 第 2 条重复、第 3 条为空，均被过滤
    assert out == ["<say>早呀</say>", "<say>休息一下吧</say>"]
    assert orch._auto_think_empty_streak == 0

    # 验证 start_auto_think + _cleanup_resources 清理无泄漏
    task = orch.start_auto_think(
        think_fn=lambda: "",
        interval_s=10.0,
        idle_backoff_max=2.0,
    )
    assert task is not None
    orch.stop("test_cleanup")
    await asyncio.sleep(0.02)
    assert task.cancelled() or task.done()


@pytest.mark.asyncio
async def test_orchestrator_call_tool_gated_by_auto_execute_guide_and_max_steps():
    async def _fake_mem_tool(jpeg, size, goal, history):
        return {
            "action": "call_tool",
            "tool": "memory_manage",
            "params": {"action": "remember", "content": "注入内容"},
            "reason": "尝试写入记忆",
        }

    # 1) BACKGROUND + auto_execute=False -> 必须进入 waiting_approval，不能直接执行
    sess_bg = SkydiveSession(mode=ControlMode.BACKGROUND, goal="测试确认门控")
    orch_bg = SkydiveOrchestrator(
        sess_bg,
        vision_stream=_FakeVision(),
        planner=HybridPlanner(fast_plan_fn=_fake_mem_tool, deep_plan_fn=None),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    res_bg = await orch_bg.run_step(auto_execute=False)
    assert res_bg["status"] == "waiting_approval"
    assert res_bg["tool"] == "memory_manage"
    assert sess_bg.step_count == 0
    orch_bg.stop("done")

    # 2) GUIDE + auto_execute=True 对非 sleep 工具 -> 必须进入 waiting_approval
    sess_guide = SkydiveSession(mode=ControlMode.GUIDE, goal="检查当前桌面")
    orch_guide = SkydiveOrchestrator(
        sess_guide,
        vision_stream=_FakeVision(),
        planner=HybridPlanner(fast_plan_fn=_fake_mem_tool, deep_plan_fn=None),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    res_guide = await orch_guide.run_step(auto_execute=True)
    assert res_guide["status"] == "waiting_approval"
    assert res_guide["tool"] == "memory_manage"
    orch_guide.stop("done")

    # 3) max_steps 已满 -> 直接 finished，不执行工具
    sess_max = SkydiveSession(mode=ControlMode.BACKGROUND, goal="测试步数上限", max_steps=1)
    sess_max.record_step({"action": "noop", "reason": "占位步"})
    orch_max = SkydiveOrchestrator(
        sess_max,
        vision_stream=_FakeVision(),
        planner=HybridPlanner(fast_plan_fn=_fake_mem_tool, deep_plan_fn=None),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    res_max = await orch_max.run_step(auto_execute=True)
    assert res_max["status"] == "finished"
    orch_max.stop("done")


@pytest.mark.asyncio
async def test_orchestrator_auto_think_loop_rereads_dynamic_config():
    class _FakeEngine:
        def __init__(self):
            self.config = {"self_exploration_enabled": True, "min_think_interval": 0.05}

    eng = _FakeEngine()
    sess = SkydiveSession(mode=ControlMode.GUIDE, goal="")
    orch = SkydiveOrchestrator(
        sess,
        vision_stream=_FakeVision(),
        post_action_wait_s=0.0,
        streaming_dispatch=False,
    )
    seen_exploration = []

    async def _spy_wait(wait_s, *, exploration_on, extra_sleep, stop_event):
        seen_exploration.append(exploration_on)
        return ""

    orch._wait_auto_think_interval = _spy_wait  # type: ignore[method-assign]
    count = 0

    def _think():
        nonlocal count
        count += 1
        if count == 1:
            eng.config["self_exploration_enabled"] = False
        return f"<say>第{count}轮</say>"

    await orch.run_auto_think_loop(engine=eng, think_fn=_think, max_cycles=3)
    # 第 2 轮等待时应立即读到已关闭的 self_exploration_enabled=False
    assert seen_exploration and seen_exploration[0] is False
    orch.stop("done")
