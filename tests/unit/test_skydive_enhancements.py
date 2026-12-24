"""测试新增的 Skydive 增强模块：语义判停器、技能自动沉淀与健康度熔断、后台虚拟屏管理器。"""
from __future__ import annotations

import io

from PIL import Image

from modules.desktop_pet.skydive_runtime.skill_learner import SkydiveSkillLearner, sanitize_text
from modules.desktop_pet.skydive_runtime.turn_detector import HeuristicSemanticTurnDetector
from modules.desktop_pet.skydive_runtime.virtual_display import (
    SoftwareVirtualDisplay,
    VirtualDisplayManager,
    VirtualDisplaySpec,
    probe_macos_virtual_display,
)
from modules.desktop_pet.skydive_runtime.voice_bridge import SkydiveVoiceBridge


def test_semantic_turn_detector_handles_pauses_and_urgent_stops():
    det = HeuristicSemanticTurnDetector(base_silence_s=0.30, pause_grace_s=0.85, max_wait_s=1.60)

    # 急停词立刻判定完结
    stop_res = det.evaluate("暂停", silence_s=0.05)
    assert stop_res.is_complete is True
    assert stop_res.reason == "immediate_command"

    # 思考停顿（句尾“然后/打开”）在 0.35s 时不抢话
    pause_early = det.evaluate("帮我先打开", silence_s=0.35)
    assert pause_early.is_complete is False
    assert pause_early.recommended_wait_s == 0.85
    assert det.evaluate("帮我先打开", silence_s=0.90).is_complete is True

    # 未闭合括号延长至 max_wait_s
    unclosed = det.evaluate("搜索（人工智能", silence_s=0.90)
    assert unclosed.is_complete is False
    assert unclosed.reason == "unclosed_delimiter"
    assert det.evaluate("搜索（人工智能", silence_s=1.65).is_complete is True

    # 普通完整句在基础静默后完成
    normal = det.evaluate("指出运行按钮在哪里", silence_s=0.35)
    assert normal.is_complete is True

    # VoiceBridge 默认接入语义判停
    bridge = SkydiveVoiceBridge()
    assert bridge.evaluate_turn_end("呃", silence_s=0.30).is_complete is False
    assert bridge.evaluate_turn_end("停下", silence_s=0.05).is_complete is True


def test_skill_learner_sanitizes_and_circuit_breaks():
    raw = '登录 alice@example.com 密码: mySecret123 转账 ¥199.50 给 "张三" 卡号 6222021234567890'
    cleaned = sanitize_text(raw)
    assert "alice@example.com" not in cleaned
    assert "mySecret123" not in cleaned
    assert "199.50" not in cleaned
    assert "张三" not in cleaned
    assert "6222021234567890" not in cleaned

    learner = SkydiveSkillLearner(enabled=True, max_drafts=20)
    # 步骤 < 3 或用户打断都不起草
    assert learner.maybe_draft_from_task(
        goal="点一下",
        actions=[{"action": "click", "status": "executed"}],
    ) is None
    assert learner.maybe_draft_from_task(
        goal="打断的任务",
        actions=[{"action": "click"}, {"action": "type"}, {"action": "press"}],
        user_interrupted=True,
    ) is None

    draft = learner.maybe_draft_from_task(
        goal="导出本月报销单",
        apps=["Chrome"],
        actions=[
            {"action": "click", "reason": "打开导出菜单", "x": 100, "y": 200},
            {"action": "type", "text": "secret_value", "reason": "填写筛选词"},
            {"action": "click", "reason": "确认导出"},
        ],
    )
    assert draft is not None
    assert draft.status == "draft"
    assert draft.name.startswith("desk-")
    assert "secret_value" not in draft.markdown
    assert "100" not in draft.markdown
    assert "## 步骤" in draft.markdown

    # 采纳进入 trial，成功一次转 active
    assert learner.accept_draft(draft.name).status == "trial"
    assert learner.record_outcome(draft.name, "success").status == "active"

    # neutral 不计入失败熔断
    learner.record_outcome(draft.name, "neutral")
    learner.record_outcome(draft.name, "failure")
    learner.record_outcome(draft.name, "failure")
    assert learner.skills[draft.name].status == "active"
    # 最近 5 次可评价使用内失败满 3 次自动停用
    learner.record_outcome(draft.name, "failure")
    assert learner.skills[draft.name].status == "disabled"

    # 手动恢复清零失败计数
    assert learner.reenable_skill(draft.name).status == "trial"
    assert learner.skills[draft.name].recent_outcomes == []


def test_virtual_display_software_backend_and_privacy_guard():
    probe = probe_macos_virtual_display()
    assert probe["recommended_backend"] == "software"

    mgr = VirtualDisplayManager(SoftwareVirtualDisplay(display_id="vd-test"))
    st = mgr.start(VirtualDisplaySpec(width=640, height=360, name="Test VD"))
    assert st.active is True
    assert st.backend == "software"

    # 敏感应用被隐私守卫拦截
    ok, msg = mgr.open_app("1Password")
    assert ok is False
    assert "隐私保护" in msg

    # 普通应用可正常打开并推送画面 + 叠加透明标注 PNG
    ok2, err2 = mgr.open_app("Safari")
    assert ok2 is True and err2 == ""
    frame = Image.new("RGB", (320, 180), (30, 64, 175))
    seq = mgr.push_frame(frame)
    assert seq >= 3

    overlay_img = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    overlay_buf = io.BytesIO()
    overlay_img.save(overlay_buf, format="PNG")
    assert mgr.backend.overlay_annotation_png(overlay_buf.getvalue()) is True

    preview = mgr.get_preview_jpeg(max_width=320, quality=70)
    assert preview is not None and preview[:2] == b"\xff\xd8"

    # Bug 4a: 损坏的 PNG 字节应返回 False 而非抛异常
    assert mgr.backend.overlay_annotation_png(b"not-a-valid-png") is False

    mgr.stop()
    assert mgr.status().active is False
    assert mgr.get_preview_jpeg() is None


def test_regression_sanitize_and_privacy_fail_closed():
    # Bug 3e: 中文“密码是/为”脱敏
    assert "123456" not in sanitize_text("我的密码是123456")
    assert "abc999" not in sanitize_text("验证码为abc999")
    # Bug 3f: 带分隔符的手机号脱敏
    assert "138-1234-5678" not in sanitize_text("联系 138-1234-5678 确认")
    assert "138 1234 5678" not in sanitize_text("电话 138 1234 5678")
    # 红队回归: access_token / auth_token / 18 位身份证 / 4 组银行卡号
    assert "abc123def" not in sanitize_text("access_token=abc123def")
    assert "xyz98765" not in sanitize_text("auth_token: xyz98765")
    assert "11010119900101123X" not in sanitize_text("身份证 11010119900101123X")
    assert "1111" not in sanitize_text("卡号 4111-1111-1111-1111")
    assert "1111" not in sanitize_text("卡号 4111 1111 1111 1111")
    # 红队回归: “你好啊”不应被误判为思考停顿
    det = HeuristicSemanticTurnDetector(base_silence_s=0.30, pause_grace_s=0.85, max_wait_s=1.60)
    assert det.evaluate("你好啊", silence_s=0.35).is_complete is True
    # 红队回归: VirtualDisplaySpec 限制极大尺寸防 OOM，Manager 暴露 overlay_annotation_png
    try:
        VirtualDisplaySpec(width=50000, height=50000)
        raise AssertionError("expected ValueError for huge VirtualDisplaySpec")
    except ValueError:
        pass
    mgr = VirtualDisplayManager(SoftwareVirtualDisplay(display_id="vd-proxy"))
    assert hasattr(mgr, "overlay_annotation_png")

    # Bug 4c: PrivacyAndRiskGuard 抛异常时必须 fail-closed 拒绝启动应用
    import sys
    import types

    vd = SoftwareVirtualDisplay(display_id="vd-fail-closed")
    vd.start(VirtualDisplaySpec(width=320, height=240))
    mod_name = "modules.desktop_pet.skydive_runtime.privacy"
    old_mod = sys.modules.get(mod_name)
    fake_mod = types.ModuleType(mod_name)

    class _BoomGuard:
        def check_window(self, _info):
            raise RuntimeError("guard unavailable")

    fake_mod.PrivacyAndRiskGuard = _BoomGuard
    sys.modules[mod_name] = fake_mod
    try:
        ok, msg = vd.open_app("Safari")
        assert ok is False
        assert "隐私校验异常" in msg
    finally:
        if old_mod is not None:
            sys.modules[mod_name] = old_mod
        else:
            sys.modules.pop(mod_name, None)
