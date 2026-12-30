"""证伪式回归测试：Risk 多轮历史/内心独白隔离 + 桌宠动作/表情包/文字弹窗/语音工具链。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


# ── 1. Risk 模式：多轮历史入黑板上下文（不污染 DB），内心独白仅总指挥可见 ──

@pytest.mark.asyncio
async def test_risk_history_reaches_all_and_conscience_only_commander(tmp_path, monkeypatch):
    from modules.database.connection import DatabaseManager, config as db_config
    from modules.database.risk_repo import RiskRepository
    from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
    from modules.thinking.risk.engine import ModelTurnResult, run_risk_session
    from modules.thinking.risk.model_caller import _extract_conscience_section, _format_board

    db_path = tmp_path / "risk_parity.db"
    monkeypatch.setattr(db_config, "sqlite_path", str(db_path))
    mgr = DatabaseManager()
    mgr.initialize()
    repo = RiskRepository(mgr)

    cmd = MemberSpec(
        member_id="cmd1", instance_id="cmd1", owner_id="large::cmd1",
        tier="large", display_name="总指挥", role="orchestrator",
    )
    sup = MemberSpec(
        member_id="sup1", instance_id="sup1", owner_id="supervisor::sup1",
        tier="supervisor", display_name="架构主管", role="supervisor",
    )
    spec = RunSpec(
        session_id="sess_risk_parity",
        run_id="run_risk_parity_1",
        user_message_id="umsg_1",
        mode="risk",
        config_version=1,
        roster=(cmd, sup),
        generation=1,
        settings=RiskSettingsModel(round_policy="fixed", rounds=1),
    )

    seen = {"open": [], "sup": [], "review": [], "finalize": []}

    class _FakeCaller:
        async def call_commander_open(self, **kw):
            seen["open"].append(list(kw.get("board_posts") or []))
            return ModelTurnResult(
                public_post="请架构主管基于上轮上下文继续评估",
                next_question="基于上轮上下文继续评估",
                assigned_supervisors=["sup1"],
                tokens_used=120,
            )

        async def call_supervisor_report(self, **kw):
            seen["sup"].append(list(kw.get("board_posts") or []))
            return ModelTurnResult(
                public_post="已核对历史要求，无冲突",
                tokens_used=110,
            )

        async def call_commander_review(self, **kw):
            seen["review"].append(list(kw.get("board_posts") or []))
            return ModelTurnResult(
                public_post="审查完成",
                draft_final="初稿结论",
                suggest_stop=True,
                tokens_used=100,
            )

        async def call_commander_finalize(self, **kw):
            seen["finalize"].append(list(kw.get("board_posts") or []))
            return ModelTurnResult(
                public_post="最终答复：已结合历史与独白完成。",
                draft_final="最终答复：已结合历史与独白完成。",
                tokens_used=90,
            )

    history = [
        {"role": "user", "content": "历史秘密锚点_USER_42"},
        {"role": "assistant", "content": "历史秘密锚点_ASST_99"},
    ]
    conscience_text = "内部独白警告_仅总指挥可见_XYZ"

    res = await run_risk_session(
        spec=spec,
        user_input="继续刚刚的方案",
        caller=_FakeCaller(),
        repo=repo,
        history=history,
        conscience_guidance=conscience_text,
    )
    assert res["final_response"].startswith("最终答复")

    # 多轮历史必须进入总指挥和主管视野，但不得落库污染 risk_public_posts
    for bucket in ("open", "sup", "review", "finalize"):
        assert seen[bucket], f"{bucket} 未被调用"
        posts = seen[bucket][0]
        hist_posts = [p for p in posts if p.get("kind") == "history"]
        assert hist_posts, f"{bucket} 丢失多轮历史"
        assert "历史秘密锚点_USER_42" in hist_posts[0]["body"]
        assert "历史秘密锚点_ASST_99" in hist_posts[0]["body"]

    db_posts = repo.list_recent_public_posts(spec.run_id, limit=100)
    assert not any(p.get("kind") == "history" for p in db_posts)
    assert not any(p.get("kind") == "conscience" for p in db_posts)

    # 内心独白必须只出现在总指挥（open/review/finalize），绝不泄露给主管（sup）
    for bucket in ("open", "review", "finalize"):
        cons_posts = [p for p in seen[bucket][0] if p.get("kind") == "conscience"]
        assert cons_posts and conscience_text in cons_posts[0]["body"], f"{bucket} 缺少内心独白"
        # _format_board 必须包含 history、剔除 conscience
        formatted = _format_board(seen[bucket][0])
        assert "历史秘密锚点_USER_42" in formatted
        assert conscience_text not in formatted
        assert conscience_text in _extract_conscience_section(seen[bucket][0])

    sup_posts = seen["sup"][0]
    assert not any(p.get("kind") == "conscience" for p in sup_posts)
    assert conscience_text not in json.dumps(sup_posts, ensure_ascii=False)


# ── 2. 注册表与桌宠白名单完整性 ──

def test_pet_interaction_tools_registered_and_whitelisted():
    import infra.tool_manager.tools  # noqa: F401
    from infra.tool_manager.tool_registry import ToolRegistry
    from modules.desktop_pet.react_loop import CustomLoop

    expected = {"pet_control_action", "send_sticker", "pet_send_popup", "pet_send_voice"}
    for name in expected:
        assert ToolRegistry.get_tool(name) is not None, f"工具 {name} 未注册"
        assert name in CustomLoop.PET_TOOL_WHITELIST, f"工具 {name} 未加入 PET_TOOL_WHITELIST"


# ── 3. pet_control_action 契约与非法参数拦截 ──

def test_pet_control_action_valid_and_rejects_invalid():
    from infra.tool_manager.tools.pet_interaction_tools import pet_control_action

    broadcasts = []
    sse_events = []

    with patch("modules.desktop_pet.api._broadcast_pet_window_event", side_effect=broadcasts.append), \
         patch("infra.tool_manager.tools.pet_interaction_tools._emit_pet_sse", side_effect=lambda e, p: sse_events.append((e, p))):
        ok = pet_control_action(action="expression", expression="happy", text="耶！")
        assert ok["success"] is True
        assert ok["data"]["type"] == "pet_action"
        assert ok["data"]["mood_emoji"] == "😄"
        assert ok["data"]["motion_group"] == "TapBody"
        assert len(broadcasts) == 1
        assert sse_events[0][0] == "pet_action"

        sw = pet_control_action(action="switch_model", model_name="haru")
        assert sw["success"] is True
        assert sw["data"]["model_name"] == "haru"

        dm = pet_control_action(action="display_mode", display_mode="pet_only")
        assert dm["success"] is True
        assert dm["data"]["display_mode"] == "pet_only"

        bad_act = pet_control_action(action="destroy_pc")
        bad_model = pet_control_action(action="switch_model", model_name="nonexistent")
        bad_mode = pet_control_action(action="display_mode", display_mode="fullscreen")
        assert not bad_act["success"]
        assert not bad_model["success"]
        assert not bad_mode["success"]
        assert len(broadcasts) == 3  # 非法调用不得广播


# ── 4. send_sticker：内置/中文/别名/自定义目录与未知拦截 ──

def test_send_sticker_resolution_custom_dir_and_sync(tmp_path):
    from infra.tool_manager.tools import pet_interaction_tools as pit

    (tmp_path / "cat_wave.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    pushed = []
    actions = []

    with patch.object(pit, "_stickers_dir", return_value=tmp_path), \
         patch.object(pit, "_persist_and_push_chat_event", side_effect=lambda sid, **kw: pushed.append((sid, kw)) or True), \
         patch.object(pit, "_emit_pet_sse"), \
         patch.object(pit, "dispatch_pet_action", side_effect=lambda **kw: actions.append(kw) or {"success": True}):
        r_id = pit.send_sticker("love", caption="比心", session_id="s1")
        r_zh = pit.send_sticker("开心", sync_pet=False, session_id="s1")
        r_alias = pit.send_sticker("lol", session_id="s1")
        r_custom = pit.send_sticker("custom_cat_wave", session_id="s1")
        r_bad = pit.send_sticker("totally_unknown_sticker_999", session_id="s1")

    assert r_id["success"] and r_id["data"]["sticker_id"] == "love"
    assert r_zh["success"] and r_zh["data"]["sticker_id"] == "happy"
    assert r_alias["success"] and r_alias["data"]["sticker_id"] == "laugh"
    assert r_custom["success"] and r_custom["data"]["image_url"] == "/stickers/cat_wave.png"
    assert not r_bad["success"]
    assert len(pushed) == 4
    assert all(kw["event"] == "sticker" for _, kw in pushed)
    # love 与 laugh 触发联动动作；开心 sync_pet=False 不触发；自定义无 preset 不触发
    assert len(actions) == 2
    assert actions[0]["expression"] == "love"
    assert actions[1]["expression"] == "happy"


# ── 5. pet_send_popup：默认黑底白字文字弹窗（bubble），绝不误发 dialog 或 osascript ──

def test_pet_send_popup_defaults_to_bubble_and_hide_clean():
    from infra.tool_manager.tools import pet_interaction_tools as pit

    win_events = []
    sse_events = []
    overlay_events = []
    fake_mgr = SimpleNamespace(broadcast_overlay=overlay_events.append)

    with patch("modules.desktop_pet.api._broadcast_pet_window_event", side_effect=win_events.append), \
         patch.object(pit, "_emit_pet_sse", side_effect=lambda e, p: sse_events.append((e, p))), \
         patch("modules.desktop_pet.skydive_runtime.session.get_session_manager", return_value=fake_mgr), \
         patch.object(pit, "_send_os_notification") as mock_os:
        empty_res = pit.pet_send_popup(text="   ")
        assert empty_res["success"] is False

        show_res = pit.pet_send_popup(text="记得喝水！", title="提醒", duration_ms=5000)
        assert show_res["success"] is True
        assert show_res["data"]["target"] == "bubble"
        assert show_res["data"]["os_notified"] is False
        mock_os.assert_not_called()
        assert len(win_events) == 1
        assert win_events[0]["type"] == "pet_popup"
        assert win_events[0]["mode"] == "show"
        assert win_events[0]["display_text"] == "【提醒】记得喝水！"
        assert overlay_events == []  # 默认不得误推毛玻璃指令框

        hide_res = pit.pet_send_popup(mode="hide")
        assert hide_res["success"] is True
        assert win_events[1]["type"] == "pet_popup"
        assert win_events[1]["mode"] == "hide"
        # hide 不得额外伪造 pet_action SSE 事件
        assert all(ev != "pet_action" for ev, _ in sse_events)

        dlg_res = pit.pet_send_popup(text="指令框提示", target="dialog")
        assert dlg_res["success"] is True
        assert len(overlay_events) == 1
        assert overlay_events[0]["kind"] == "dialog_message"

        pit.pet_send_popup(text="原生通知", os_notify=True)
        mock_os.assert_called_once()


# ── 6. pet_send_voice：签名音频 URL + 持久化推送 + 失败处理 ──

def test_pet_send_voice_signs_url_and_handles_errors(monkeypatch, tmp_path):
    from config.settings import settings
    from infra.tool_manager.tools import pet_interaction_tools as pit

    monkeypatch.setattr(settings, "SIMPLE_API_KEY", "test-secret-key-for-voice", raising=True)
    fake_mp3 = tmp_path / "voice_demo.mp3"
    fake_mp3.write_bytes(b"ID3demo")
    pushed = []
    sse_events = []

    with patch("modules.desktop_pet.voice.tts.synthesize", return_value=str(fake_mp3)), \
         patch.object(pit, "_persist_and_push_chat_event", side_effect=lambda sid, **kw: pushed.append((sid, kw)) or True), \
         patch.object(pit, "_emit_pet_sse", side_effect=lambda e, p: sse_events.append((e, p))), \
         patch("modules.desktop_pet.voice.pipeline.notify_tts_ready") as mock_notify:
        bad_empty = pit.pet_send_voice("")
        assert bad_empty["success"] is False

        ok = pit.pet_send_voice("主人晚上好", session_id="s_voice")
        assert ok["success"] is True
        url = ok["data"]["audio_url"]
        assert url.startswith("/audio/voice_demo.mp3?")
        assert "exp=" in url and "sig=" in url
        assert len(pushed) == 1 and pushed[0][1]["event"] == "voice_message"
        assert sse_events[0][0] == "voice_message"
        mock_notify.assert_called_once_with(url)

    with patch("modules.desktop_pet.voice.tts.synthesize", return_value=None):
        fail = pit.pet_send_voice("合成失败测试")
        assert fail["success"] is False


# ── 7. HTTP API 路由契约 ──

def test_pet_interaction_http_routes():
    from modules.desktop_pet.api import router

    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    r_actions = client.get("/stream/pet/actions")
    assert r_actions.status_code == 200
    assert "happy" in r_actions.json()["data"]["moods"]
    assert "haru" in r_actions.json()["data"]["models"]

    r_stickers = client.get("/stream/pet/stickers")
    assert r_stickers.status_code == 200
    assert len(r_stickers.json()["data"]["stickers"]) >= 20

    with patch("modules.desktop_pet.api._broadcast_pet_window_event"):
        r_ok_act = client.post("/stream/pet/action", json={"action": "expression", "expression": "shy"})
        assert r_ok_act.status_code == 200 and r_ok_act.json()["success"] is True

        r_bad_act = client.post("/stream/pet/action", json={"action": "invalid_xyz"})
        assert r_bad_act.status_code == 400 and r_bad_act.json()["success"] is False

        r_ok_pop = client.post("/stream/pet/popup", json={"text": "弹窗测试"})
        assert r_ok_pop.status_code == 200 and r_ok_pop.json()["data"]["target"] == "bubble"

        r_bad_pop = client.post("/stream/pet/popup", json={"text": ""})
        assert r_bad_pop.status_code == 400 and r_bad_pop.json()["success"] is False


# ── 8. Qt 文字弹窗 QTimer 导入与 _apply_popup 分发 + Live2D 动作函数 ──

def test_pet_bubble_window_has_qtimer_and_index_html_has_actions():
    import ast
    import frontend.pet_bubble_window as pbw
    import frontend.pet_widget as pw

    root = Path(__file__).resolve().parents[2]
    pbw_src = (root / "frontend" / "pet_bubble_window.py").read_text(encoding="utf-8")
    pbw_tree = ast.parse(pbw_src)
    qtcore_imports = set()
    for node in ast.walk(pbw_tree):
        if isinstance(node, ast.ImportFrom) and node.module == "PyQt6.QtCore":
            qtcore_imports.update(a.name for a in node.names)
    assert "QTimer" in qtcore_imports, "PetBubbleWindow 使用 QTimer 却未从 PyQt6.QtCore 导入"

    pw_src = (root / "frontend" / "pet_widget.py").read_text(encoding="utf-8")
    assert "def _apply_popup(" in pw_src
    assert 'm.get("type") == "pet_popup"' in pw_src
    assert "_apply_popup_signal" in pw_src

    if pbw._QT_AVAILABLE and isinstance(pw.PetWidget, type) and hasattr(pw.PetWidget, "_apply_popup"):
        fake_self = MagicMock()
        fake_self._bubble = MagicMock()
        pw.PetWidget._apply_popup(
            fake_self,
            json.dumps({"type": "pet_popup", "mode": "show", "display_text": "你好", "duration_ms": 3000}),
        )
        fake_self._bubble.show_bubble.assert_called_once_with(
            "你好", x=None, y=None, coord_space="screen", duration_ms=3000
        )
        pw.PetWidget._apply_popup(fake_self, json.dumps({"type": "pet_popup", "mode": "hide"}))
        fake_self._bubble._on_close_clicked.assert_called_once()

    index_html = (root / "frontend" / "pet" / "index.html").read_text(encoding="utf-8")
    assert "window.__runPetAction" in index_html
    for mood in ("happy", "excited", "shy", "love", "surprised", "thinking", "sad", "angry", "sleepy", "wave", "nod"):
        assert f"{mood}:" in index_html or f'"{mood}"' in index_html
    # 美术风格一致性证伪：不得残留旧版霓虹青/芭比粉配色
    for banned in ("#38bdf8", "#ff5f8f", "#ff7eb3"):
        assert banned not in index_html, f"index.html 残留旧配色 {banned}"


# ── 9. 边界与安全证伪：常驻弹窗、OS 通知零 shell 注入、长语音截断、时长夹紧 ──

def test_pet_interaction_security_and_boundary_clamping():
    from infra.tool_manager.tools import pet_interaction_tools as pit

    # os_notify=True 时必须走参数列表（shell=False），且双引号/反斜杠被清洗防脚本注入
    with patch("subprocess.Popen") as mock_popen, patch.object(sys, "platform", "darwin"):
        ok = pit._send_os_notification('Ti"tle\\', 'Msg " ; rm -rf / \\')
        assert ok is True
        args, kwargs = mock_popen.call_args
        assert kwargs.get("shell") is not True
        cmd = args[0]
        assert isinstance(cmd, list) and cmd[0] == "osascript"
        assert 'Ti"tle' not in cmd[2]
        assert "\\" not in cmd[2]

    # duration_ms 必须被夹紧到 [500, 30000]
    with patch("modules.desktop_pet.api._broadcast_pet_window_event"), \
         patch.object(pit, "_emit_pet_sse"):
        low = pit.pet_control_action(action="expression", expression="happy", duration_ms=10)
        high = pit.pet_control_action(action="expression", expression="happy", duration_ms=999999)
        assert low["data"]["duration_ms"] == 500
        assert high["data"]["duration_ms"] == 30000

    # pet_send_popup duration_ms=0 表示常驻 sticky=True
    with patch("modules.desktop_pet.api._broadcast_pet_window_event"), \
         patch.object(pit, "_emit_pet_sse"):
        sticky = pit.pet_send_popup(text="常驻提示", duration_ms=0)
        assert sticky["success"] is True
        assert sticky["data"]["sticky"] is True
        assert sticky["data"]["duration_ms"] == 0

    # pet_send_voice 超过 1000 字必须截断，不透传超长 payload
    seen_texts = []
    with patch("modules.desktop_pet.voice.tts.synthesize", side_effect=lambda t: seen_texts.append(t) or "/tmp/v.mp3"), \
         patch.object(pit, "_persist_and_push_chat_event", return_value=True), \
         patch.object(pit, "_emit_pet_sse"), \
         patch("modules.desktop_pet.voice.pipeline.notify_tts_ready"):
        long_res = pit.pet_send_voice("啊" * 1500, session_id="s_long")
        assert long_res["success"] is True
        assert len(seen_texts[0]) == 1000
        assert len(long_res["data"]["text"]) == 1000
