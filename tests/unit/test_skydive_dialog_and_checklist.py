"""Skydive 待办收尾、AI 自主控制毛玻璃对话框（show_dialog）与空指令静默等待回归测试。"""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from PIL import Image

from modules.desktop_pet.skydive_runtime.planner import (
    HybridPlanner,
    PlanStep,
    TaskChecklist,
    parse_v2_decision,
)
from modules.desktop_pet.skydive_runtime.orchestrator import SkydiveOrchestrator
from modules.desktop_pet.skydive_runtime.session import ControlMode, SkydiveSession
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame


def _make_dummy_frame() -> ActionFrame:
    img = Image.new("RGB", (640, 360), color=(30, 32, 36))
    return ActionFrame(
        image=img,
        full_image=img,
        full_image_size=(640, 360),
        region_offset=(0, 0),
        window=("Cortex", "Skydive"),
        timestamp=1000.0,
    )


class _StubVision:
    def __init__(self, frame: ActionFrame):
        self._frame = frame
        self.last_blocked_verdict = None
        self.last_raw_image_size = frame.full_image_size
        self._privacy_guard = None

    def set_privacy_guard(self, g):
        self._privacy_guard = g

    def set_allowed_region_ratio(self, r):
        pass

    def set_allowed_region(self, r):
        pass

    def set_pace(self, p):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def build_recent_storyboard(self, **kwargs):
        return None

    async def capture_action_frame(self):
        return self._frame

    async def wait_for_change(self, timeout_s: float = 1.0):
        return {"changed": False, "waited_s": 0.01, "score": 0.0}


def test_parse_v2_decision_show_dialog_direct_and_call_tool():
    d1 = parse_v2_decision(
        '{"action":"show_dialog","text":"你好，需要我帮你做什么？","ttl_ms":0,"done_steps":[1]}',
        (1280, 720),
    )
    assert d1["action"] == "show_dialog"
    assert d1["mode"] == "show"
    assert d1["text"] == "你好，需要我帮你做什么？"
    assert d1["ttl_ms"] == 0
    assert d1["_todo_meta"]["done_steps"] == [1]

    d2 = parse_v2_decision(
        '{"action":"call_tool","tool":"show_dialog","params":{"mode":"hide"}}',
        (1280, 720),
    )
    assert d2["action"] == "show_dialog"
    assert d2["mode"] == "hide"


@pytest.mark.parametrize("raw", ["", "   ", "{}", "null", "[]", '{"action":"noop"}', '{"action":"silent"}'])
def test_parse_v2_decision_empty_or_noop_maps_to_wait(raw: str):
    res = parse_v2_decision(raw, (1280, 720))
    assert res["action"] == "wait"
    assert res["until_change"] is True


def test_done_marks_all_checklist_items_done_and_records_reply():
    """回归：纯问候场景下直接返回 done 时，待办清单不得永远停在 ▸ 1 / ○ 2，且必须落盘最新回复与审计记录。"""
    async def _run():
        sess = SkydiveSession(goal="你好", mode=ControlMode.DRIVE)
        events = []
        sess.subscribe_events = getattr(sess, "subscribe_events", None)
        orig_emit = sess.emit_event

        def _capture_emit(name, data):
            events.append((name, data))
            orig_emit(name, data)

        sess.emit_event = _capture_emit  # type: ignore[method-assign]

        async def _fast_plan(jpeg, size, goal, history):
            return {"action": "done", "reason": "你好！有什么我可以帮你的？"}

        planner = HybridPlanner(fast_plan_fn=_fast_plan, deep_plan_fn=None)
        orch = SkydiveOrchestrator(
            sess,
            vision_stream=_StubVision(_make_dummy_frame()),
            planner=planner,
            streaming_dispatch=False,
            post_action_wait_s=0.0,
        )
        orch.task_checklist = TaskChecklist("你好")
        orch.task_checklist.apply_plan(
            plan_summary="纯问候，无需桌面操作",
            steps=["识别为纯问候，不执行点击/输入等操作", "以对话方式向用户问好并询问需要帮忙做什么"],
        )
        orch._checklist_goal = "你好"

        results = await orch.run_goal_loop(max_loop_steps=3)
        assert len(results) == 1
        assert results[0]["status"] == "done"

        # 全部待办项都应变为 done，并发出 task_plan_updated
        assert [it.status for it in orch.task_checklist.items] == ["done", "done"]
        plan_events = [d for name, d in events if name == "task_plan_updated"]
        assert len(plan_events) == 1
        assert [it["status"] for it in plan_events[0]["items"]] == ["done", "done"]

        # 最新回复与审计记录均已同步
        assert orch._last_assistant_message is not None
        assert orch._last_assistant_message["text"] == "你好！有什么我可以帮你的？"
        audits = sess.audit_entries(limit=10)
        assert any(a["action"] == "done" and "你好" in a["reason"] for a in audits)

    asyncio.run(_run())


def test_show_dialog_is_ai_controlled_and_continues_goal_loop():
    """验证 AI 可通过 show_dialog 主动决定展示给用户的内容，且展示后能继续执行下一轮（如 done 或 wait）。"""
    async def _run():
        sess = SkydiveSession(goal="你好", mode=ControlMode.DRIVE)
        overlays = []
        orig_overlay = sess.emit_overlay

        def _capture_overlay(cmd):
            overlays.append(cmd.to_dict())
            orig_overlay(cmd)

        sess.emit_overlay = _capture_overlay  # type: ignore[method-assign]

        turns = [
            {"action": "wait", "reason": "先静默观察一轮", "until_change": False, "max_wait_s": 0.5},
            {"action": "show_dialog", "text": "你好！我是桌面助手，需要帮忙做什么？", "ttl_ms": 0, "_todo_meta": {"done_steps": [1]}},
            {"action": "done", "reason": "已完成问候"},
        ]

        async def _fast_plan(jpeg, size, goal, history):
            return turns.pop(0)

        planner = HybridPlanner(fast_plan_fn=_fast_plan, deep_plan_fn=None)
        orch = SkydiveOrchestrator(
            sess,
            vision_stream=_StubVision(_make_dummy_frame()),
            planner=planner,
            streaming_dispatch=False,
            post_action_wait_s=0.0,
        )
        orch.task_checklist = TaskChecklist("你好")
        orch.task_checklist.apply_plan(steps=["展示问候", "结束对话"])
        orch._checklist_goal = "你好"

        results = await orch.run_goal_loop(max_loop_steps=5)
        assert [r["status"] for r in results] == ["waiting", "executed", "done"]

        # 只有 show_dialog 推送了 dialog_message，wait 思考过程绝不推送到对话框
        dialog_cmds = [c for c in overlays if c["kind"] == "dialog_message"]
        assert len(dialog_cmds) == 1
        assert dialog_cmds[0]["payload"]["text"] == "你好！我是桌面助手，需要帮忙做什么？"
        assert dialog_cmds[0]["payload"]["sticky"] is True
        assert [it.status for it in orch.task_checklist.items] == ["done", "done"]

    asyncio.run(_run())


def test_skydive_dialog_window_handles_ai_dialog_message_and_overlay_ignores_it():
    """证伪式回归：
    1) SkydiveDialogWindow 输入框绝不在底部渲染 dialog_message 文字；
    2) 黑色 SkydiveBubbleWindow 仅响应非 desktop_pet 的 dialog_message；
    3) 浅雾蓝 PetBubbleWindow 仅响应 desktop_pet 的 dialog_message；
    4) SkydiveOverlayWindow 全屏覆盖层忽略 dialog_message。
    """
    import frontend.pet_bubble_window as pbw_mod
    import frontend.pet_dialog_window as dlg_mod
    import frontend.skydive_overlay as ov_mod

    if not dlg_mod._QT_AVAILABLE:
        pytest.skip("PyQt6 不可用")

    # 1) 输入框忽略 dialog_message（输入框底下绝不挂文字）
    fake_dlg = MagicMock()
    dlg_mod.SkydiveDialogWindow._on_overlay_event(
        fake_dlg,
        {"kind": "dialog_message", "ttl_ms": 0, "payload": {"text": "任务已完成", "sticky": True, "source": "skydive"}},
    )
    fake_dlg._refresh_status_bar.assert_not_called()
    fake_dlg.show_on_top.assert_not_called()

    # 1b) 桌宠 hide 不得关闭桌面操作输入框
    dlg_mod.SkydiveDialogWindow._on_overlay_event(
        fake_dlg,
        {"kind": "dialog_hide", "payload": {"source": "desktop_pet"}},
    )
    fake_dlg.hide.assert_not_called()

    # 2) 黑色 SkydiveBubbleWindow 只接 Skydive，拒接 desktop_pet
    fake_skydive_bubble = MagicMock()
    fake_skydive_bubble._theme = "skydive"
    fake_skydive_bubble._matches_overlay_source = lambda pl: pbw_mod.PetBubbleWindow._matches_overlay_source(fake_skydive_bubble, pl)
    pbw_mod.PetBubbleWindow._on_overlay_event(
        fake_skydive_bubble,
        {"kind": "dialog_message", "ttl_ms": 5000, "payload": {"text": "桌宠消息", "source": "desktop_pet"}},
    )
    fake_skydive_bubble.show_bubble.assert_not_called()
    pbw_mod.PetBubbleWindow._on_overlay_event(
        fake_skydive_bubble,
        {"kind": "dialog_message", "ttl_ms": 5000, "payload": {"text": "正在打开浏览器", "source": "skydive"}},
    )
    fake_skydive_bubble.show_bubble.assert_called_once_with(
        "正在打开浏览器", x=None, y=None, coord_space="screen", duration_ms=5000
    )

    # 3) 浅雾蓝 PetBubbleWindow 只接 desktop_pet，拒接 skydive
    fake_pet_bubble = MagicMock()
    fake_pet_bubble._theme = "pet"
    fake_pet_bubble._matches_overlay_source = lambda pl: pbw_mod.PetBubbleWindow._matches_overlay_source(fake_pet_bubble, pl)
    pbw_mod.PetBubbleWindow._on_overlay_event(
        fake_pet_bubble,
        {"kind": "dialog_message", "ttl_ms": 5000, "payload": {"text": "桌面操作消息", "source": "skydive"}},
    )
    fake_pet_bubble.show_bubble.assert_not_called()
    pbw_mod.PetBubbleWindow._on_overlay_event(
        fake_pet_bubble,
        {"kind": "dialog_message", "ttl_ms": 0, "payload": {"text": "喝口水吧", "sticky": True, "source": "desktop_pet"}},
    )
    fake_pet_bubble.show_bubble.assert_called_once_with(
        "喝口水吧", x=None, y=None, coord_space="screen", duration_ms=0
    )

    # 4) 全屏覆盖层忽略 dialog_message，不唤醒透明画布
    fake_ov = MagicMock()
    ov_mod.SkydiveOverlayWindow._on_command(
        fake_ov,
        {"kind": "dialog_message", "payload": {"text": "不应画在全屏画布上"}},
    )
    fake_ov.engine.apply_command.assert_not_called()
    fake_ov.show.assert_not_called()


def test_privacy_risk_confirmation_only_triggers_for_genuinely_risky_actions():
    """回归：常规操作（发普通消息、提交搜索、清空输入框、按退格/delete、打开终端等）不再弹出确认；只有真正高风险动作才确认。"""
    from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard

    guard = PrivacyAndRiskGuard()

    # 1) 常规安全操作：一律不触发二次确认
    benign_cases = [
        ("press", {"key": "enter"}, "按回车发送消息"),
        ("press", {"key": "enter"}, "按回车提交搜索"),
        ("press", {"key": "delete"}, "退格删除错别字"),
        ("press", {"key": "backspace"}, "清空搜索框旧内容"),
        ("click", {"x": 100, "y": 100}, "清空输入框旧文字"),
        ("click", {"x": 120, "y": 120}, "打开终端"),
        ("click", {"x": 140, "y": 140}, "点击提交查询"),
        ("type", {"text": "open terminal and install guide"}, "输入搜索关键词"),
        ("type", {"text": "tokenizer secretary"}, "输入普通英文词"),
        ("wait", {"until_change": True}, "等待支付页面加载"),
        ("show_dialog", {"text": "已帮你打开支付页面，请自行核对"}, "向用户展示提示"),
    ]
    for action, params, reason in benign_cases:
        v = guard.assess_action_risk(action, params, reason=reason)
        assert v.allowed is True
        assert v.requires_confirmation is False, f"常规操作不应触发确认: {(action, params, reason)}"

    # 2) 真正高风险操作：必须触发二次确认
    risky_cases = [
        ("click", {"x": 100, "y": 100}, "点击确认支付按钮"),
        ("click", {"x": 100, "y": 100}, "确认转账给对方"),
        ("click", {"x": 100, "y": 100}, "点击下单购买"),
        ("click", {"x": 100, "y": 100}, "点击删除全部文件"),
        ("click", {"x": 100, "y": 100}, "清空废纸篓"),
        ("click", {"x": 100, "y": 100}, "卸载该应用"),
        ("type", {"text": "rm -rf ./build"}, "执行清理命令"),
        ("type", {"text": "sudo apt update"}, "提权执行命令"),
        ("click", {"x": 100, "y": 100}, "输入密码"),
        ("click", {"x": 100, "y": 100}, "点击发送邮件"),
        ("click", {"x": 100, "y": 100}, "点击群发公告"),
        ("click", {"x": 100, "y": 100}, "公开发布文章"),
    ]
    for action, params, reason in risky_cases:
        v = guard.assess_action_risk(action, params, reason=reason)
        assert v.allowed is True
        assert v.requires_confirmation is True, f"高风险操作必须触发确认: {(action, params, reason)}"
        assert v.code == "HIGH_RISK_CONFIRM"
