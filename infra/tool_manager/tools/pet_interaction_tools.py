"""桌宠互动与多模态表达工具集 — 控制桌宠动作、会话表情包、桌面弹窗与发语音。

设计：
- 自动通过 infra/tool_manager/tools/__init__.py 发现并注册。
- 同步加入桌宠 CustomLoop.PET_TOOL_WHITELIST，主对话 AI（agent/supervisor）与桌宠 AI 均可调用。
- 表情包内置 20 款离线可用语义表情，同时动态扫描 data/stickers/ 目录下的自定义图片（经 /stickers/ 提供）。
- 语音合成复用桌宠 TTS 链（Qwen3-TTS MLX → Kokoro → Piper → say → edge-tts），并经 sign_audio_url 零摩擦鉴权。
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("pet_interaction_tools")

PET_MODEL_NAMES = ("haru", "hiyori", "natori", "ren", "rice", "shizuku", "wanko")
PET_DISPLAY_MODES = ("both", "pet_only", "bar_only")
PET_MOTION_GROUPS = ("Idle", "TapBody", "Tap", "Flick", "Shake")

# 语义动作/情绪 → Live2D 动作组 + 表情参数预设（前端 index.html 按同一套名称驱动 Live2D coreModel）
PET_MOOD_PRESETS: Dict[str, Dict[str, Any]] = {
    "happy":     {"label": "开心", "emoji": "😄", "motion_group": "TapBody"},
    "excited":   {"label": "兴奋", "emoji": "🤩", "motion_group": "TapBody"},
    "shy":       {"label": "害羞", "emoji": "😊", "motion_group": "Idle"},
    "love":      {"label": "喜欢", "emoji": "🥰", "motion_group": "TapBody"},
    "surprised": {"label": "惊讶", "emoji": "😲", "motion_group": "TapBody"},
    "thinking":  {"label": "思考", "emoji": "🤔", "motion_group": "Idle"},
    "sad":       {"label": "难过", "emoji": "😢", "motion_group": "Idle"},
    "angry":     {"label": "生气", "emoji": "😠", "motion_group": "TapBody"},
    "sleepy":    {"label": "困倦", "emoji": "😴", "motion_group": "Idle"},
    "wave":      {"label": "招手", "emoji": "👋", "motion_group": "TapBody"},
    "nod":       {"label": "点头", "emoji": "😌", "motion_group": "Idle"},
}

STICKER_CATALOG: List[Dict[str, Any]] = [
    {"id": "happy", "label": "开心", "emoji": "😄", "aliases": ["笑", "高兴", "smile", "joy"]},
    {"id": "love", "label": "比心", "emoji": "🥰", "aliases": ["喜欢", "爱你", "heart", "adore"]},
    {"id": "thumbs_up", "label": "点赞", "emoji": "👍", "aliases": ["赞", "棒", "nice", "good"]},
    {"id": "thinking", "label": "思考", "emoji": "🤔", "aliases": ["想想", "琢磨", "think"]},
    {"id": "confused", "label": "疑惑", "emoji": "🧐", "aliases": ["不懂", "问号", "huh"]},
    {"id": "laugh", "label": "大笑", "emoji": "🤣", "aliases": ["哈哈", "笑死", "lol"]},
    {"id": "cry", "label": "哭哭", "emoji": "😭", "aliases": ["呜呜", "难过", "sad", "tears"]},
    {"id": "angry", "label": "生气", "emoji": "😠", "aliases": ["哼", "气死", "mad"]},
    {"id": "sleepy", "label": "困了", "emoji": "😴", "aliases": ["晚安", "睡觉", "sleep", "tired"]},
    {"id": "clap", "label": "鼓掌", "emoji": "👏", "aliases": ["厉害", "牛", "bravo"]},
    {"id": "ok", "label": "好的", "emoji": "👌", "aliases": ["收到", "没问题", "roger"]},
    {"id": "shock", "label": "震惊", "emoji": "😱", "aliases": ["哇", "天哪", "omg", "surprised"]},
    {"id": "shy", "label": "害羞", "emoji": "😳", "aliases": ["脸红", "不好意思", "blush"]},
    {"id": "bye", "label": "再见", "emoji": "👋", "aliases": ["拜拜", "挥手", "wave"]},
    {"id": "coffee", "label": "喝茶", "emoji": "☕", "aliases": ["摸鱼", "休息", "tea", "break"]},
    {"id": "rocket", "label": "冲鸭", "emoji": "🚀", "aliases": ["出发", "加速", "go"]},
    {"id": "heart", "label": "爱心", "emoji": "❤️", "aliases": ["温暖", "感谢", "love_heart"]},
    {"id": "sparkle", "label": "闪闪", "emoji": "✨", "aliases": ["期待", "棒呆", "magic"]},
    {"id": "hug", "label": "抱抱", "emoji": "🤗", "aliases": ["安慰", "贴贴", "comfort"]},
    {"id": "sorry", "label": "道歉", "emoji": "🙏", "aliases": ["抱歉", "对不起", "please"]},
]

_STICKER_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"})


def _stickers_dir() -> Path:
    root = Path(__file__).resolve().parents[3]
    return root / "data" / "stickers"


def list_available_stickers() -> List[Dict[str, Any]]:
    """返回全部可用表情包（内置 20 款 + data/stickers/ 自定义图片）。"""
    out = [
        {"id": s["id"], "label": s["label"], "emoji": s["emoji"], "image_url": "", "source": "builtin"}
        for s in STICKER_CATALOG
    ]
    sdir = _stickers_dir()
    if sdir.is_dir():
        for entry in sorted(sdir.iterdir()):
            if not entry.is_file() or entry.suffix.lower() not in _STICKER_EXTS:
                continue
            out.append({
                "id": f"custom_{entry.stem}",
                "label": entry.stem,
                "emoji": "🖼️",
                "image_url": f"/stickers/{entry.name}",
                "source": "custom",
            })
    return out


def resolve_sticker(sticker_id: str) -> Optional[Dict[str, Any]]:
    """按 id、中文名、英文别名或自定义文件名解析表情包。"""
    key = str(sticker_id or "").strip().lower()
    if not key:
        return None
    for s in list_available_stickers():
        if s["id"].lower() == key or s["label"].lower() == key:
            return dict(s)
    for s in STICKER_CATALOG:
        if key in [a.lower() for a in s.get("aliases", [])]:
            return {"id": s["id"], "label": s["label"], "emoji": s["emoji"], "image_url": "", "source": "builtin"}
    # 关键词包含匹配
    for s in STICKER_CATALOG:
        if key in s["label"].lower() or any(key in a.lower() for a in s.get("aliases", [])):
            return {"id": s["id"], "label": s["label"], "emoji": s["emoji"], "image_url": "", "source": "builtin"}
    return None


def _resolve_active_session_id(explicit_sid: str = "") -> str:
    if explicit_sid:
        return str(explicit_sid).strip()
    try:
        from modules.thinking.probes.probe_tools import get_current_session_id
        sid = get_current_session_id()
        if sid:
            return str(sid)
    except Exception:
        pass
    try:
        from modules.thinking.stream_thinking_system import get_stream_thinking_system
        sys_inst = get_stream_thinking_system()
        sessions = getattr(sys_inst, "sessions", None) or {}
        if sessions:
            return next(reversed(list(sessions.keys())))
    except Exception:
        pass
    return ""


def _emit_pet_sse(event: str, payload: Dict[str, Any]) -> None:
    try:
        from modules.desktop_pet.pet_engine import get_running_pet_engine
        eng = get_running_pet_engine()
        if eng is not None and hasattr(eng, "_emit_pet_event"):
            eng._emit_pet_event(event, payload)
    except Exception as exc:
        logger.debug("[pet_interaction] 广播桌宠 SSE (%s) 跳过: %s", event, exc)


def _broadcast_pet_action_payload(payload: Dict[str, Any]) -> None:
    try:
        from modules.desktop_pet.api import _broadcast_pet_window_event
        _broadcast_pet_window_event(payload)
    except Exception as exc:
        logger.debug("[pet_interaction] 广播桌宠动作窗口事件跳过: %s", exc)
    _emit_pet_sse("pet_action", payload)


def _persist_and_push_chat_event(
    session_id: str,
    *,
    event: str,
    content: str,
    data: Dict[str, Any],
    identity_name: str = "总指挥",
) -> bool:
    """将表情包/语音消息持久化到 chat_messages 并实时推送到主会话 WS/SSE。"""
    if not session_id:
        return False
    saved = False
    try:
        from modules.database.session_repo import get_session_repo
        repo = get_session_repo()
        if repo is not None:
            meta = {"identity_name": identity_name, "kind": data.get("kind") or event}
            if event == "sticker":
                meta["sticker"] = data.get("sticker") or data
            elif event == "voice_message":
                meta["voice"] = {"audio_url": data.get("audio_url", ""), "text": data.get("text", "")}
            msg_id = repo.save_message(session_id, "assistant", content, metadata=meta)
            if msg_id:
                data["message_id"] = msg_id
            saved = True
    except Exception as exc:
        logger.debug("[pet_interaction] 持久化会话 %s 消息失败: %s", event, exc)

    try:
        from modules.thinking.api_stream import connection_manager
        from modules.thinking.stream_thinking_system import _build_event
        env = _build_event(
            session_id=session_id,
            msg_type="message",
            event=event,
            content=content,
            role="main",
            data={**data, "identity_name": identity_name},
        )
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(connection_manager.send_event(session_id, env))
        except RuntimeError:
            asyncio.run(connection_manager.send_event(session_id, env))
    except Exception as exc:
        logger.debug("[pet_interaction] 推送主会话 %s 事件跳过: %s", event, exc)
    return saved


def _send_os_notification(title: str, text: str) -> bool:
    """跨平台轻量系统通知（零 shell 拼接，环境变量传参防命令注入）。"""
    safe_title = (title or "Cortex").replace('"', "'").replace("\\", "")[:80]
    safe_text = (text or "").replace('"', "'").replace("\\", "")[:240]
    if not safe_text:
        return False
    try:
        if sys.platform == "darwin":
            script = f'display notification "{safe_text}" with title "{safe_title}"'
            subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if sys.platform == "win32":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms;"
                "Add-Type -AssemblyName System.Drawing;"
                "$n = New-Object System.Windows.Forms.NotifyIcon;"
                "$n.Icon = [System.Drawing.SystemIcons]::Information;"
                "$n.Visible = $true;"
                "$n.ShowBalloonTip(5000, $env:CORTEX_NOTIFY_TITLE, $env:CORTEX_NOTIFY_BODY, "
                "[System.Windows.Forms.ToolTipIcon]::Info);"
                "Start-Sleep -Seconds 6;"
                "$n.Dispose()"
            )
            env = dict(os.environ)
            env["CORTEX_NOTIFY_TITLE"] = safe_title
            env["CORTEX_NOTIFY_BODY"] = safe_text
            subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
            return True
        if sys.platform.startswith("linux"):
            subprocess.Popen(["notify-send", safe_title, safe_text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("[pet_interaction] 系统通知发送失败: %s", exc)
    return False


def dispatch_pet_action(
    *,
    action: str = "expression",
    expression: str = "",
    motion_group: str = "",
    index: int = -1,
    text: str = "",
    model_name: str = "",
    display_mode: str = "",
    duration_ms: int = 4000,
) -> Dict[str, Any]:
    """统一执行桌宠动作/表情/气泡/换装/显示模式广播（供工具与 HTTP API 共用）。"""
    act = str(action or "expression").strip().lower()
    if act not in ("motion", "expression", "bubble", "switch_model", "display_mode", "reset_pose"):
        return {"success": False, "error": f"不支持的动作类型: {act}"}

    payload: Dict[str, Any] = {
        "type": "pet_action",
        "action": act,
        "duration_ms": max(500, min(30000, int(duration_ms or 4000))),
        "ts": time.time(),
    }
    mood_key = str(expression or "").strip().lower()
    if mood_key in PET_MOOD_PRESETS:
        preset = PET_MOOD_PRESETS[mood_key]
        payload["expression"] = mood_key
        payload["mood_emoji"] = preset["emoji"]
        payload["mood_label"] = preset["label"]
        if not motion_group:
            motion_group = preset["motion_group"]
    elif mood_key:
        payload["expression"] = mood_key

    mg = str(motion_group or "").strip()
    if mg:
        payload["motion_group"] = mg
    if isinstance(index, int) and index >= 0:
        payload["index"] = index

    clean_text = re.sub(r"[\r\n]+", " ", str(text or "")).strip()[:160]
    if clean_text:
        payload["text"] = clean_text

    if act == "switch_model":
        mn = str(model_name or "").strip().lower()
        if mn not in PET_MODEL_NAMES:
            return {"success": False, "error": f"不支持的模型名: {mn}（可选: {', '.join(PET_MODEL_NAMES)}）"}
        payload["model_name"] = mn

    if act == "display_mode":
        dm = str(display_mode or "").strip().lower()
        if dm not in PET_DISPLAY_MODES:
            return {"success": False, "error": f"不支持的显示模式: {dm}（可选: {', '.join(PET_DISPLAY_MODES)}）"}
        payload["display_mode"] = dm

    _broadcast_pet_action_payload(payload)
    return {"success": True, "data": payload}


@ToolRegistry.register(
    "pet_control_action",
    description=(
        "控制桌面宠物（Live2D）做动作、切换表情/情绪、发头顶气泡、换装或切换显示模式。"
        "支持 action=motion|expression|bubble|switch_model|display_mode|reset_pose；"
        "情绪 expression 支持 happy/excited/shy/love/surprised/thinking/sad/angry/sleepy/wave/nod；"
        "模型 model_name 支持 haru/hiyori/natori/ren/rice/shizuku/wanko。"
    ),
    params={
        "action": "动作类型：motion / expression / bubble / switch_model / display_mode / reset_pose",
        "expression": "可选，表情/情绪名（happy/excited/shy/love/surprised/thinking/sad/angry/sleepy/wave/nod）",
        "motion_group": "可选，Live2D 动作组（如 Idle / TapBody）",
        "index": "可选，动作索引（>=0）",
        "text": "可选，同时在桌宠气泡展示的短文本（<=160字）",
        "model_name": "可选，switch_model 时的模型名",
        "display_mode": "可选，display_mode 时的模式：both / pet_only / bar_only",
        "duration_ms": "可选，表情/气泡持续毫秒数（默认 4000）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def pet_control_action(
    action: str = "expression",
    expression: str = "",
    motion_group: str = "",
    index: int = -1,
    text: str = "",
    model_name: str = "",
    display_mode: str = "",
    duration_ms: int = 4000,
) -> Dict[str, Any]:
    """控制桌面宠物执行动作、表情、气泡、换装或切换显示模式。"""
    return dispatch_pet_action(
        action=action,
        expression=expression,
        motion_group=motion_group,
        index=int(index) if isinstance(index, (int, float)) and not isinstance(index, bool) else -1,
        text=text,
        model_name=model_name,
        display_mode=display_mode,
        duration_ms=int(duration_ms) if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) else 4000,
    )


@ToolRegistry.register(
    "send_sticker",
    description=(
        "在当前会话与桌宠界面发送一个可爱表情包（支持内置 20 款及 data/stickers/ 自定义图片），"
        "并可联动桌宠做对应表情。常用 id: happy/love/thumbs_up/thinking/confused/laugh/cry/"
        "angry/sleepy/clap/ok/shock/shy/bye/coffee/rocket/heart/sparkle/hug/sorry。"
    ),
    params={
        "sticker": "表情包 ID、中文名或别名（如 happy、开心、love、thumbs_up、hug、cry）",
        "caption": "可选，随表情包附带的简短配文",
        "sync_pet": "可选，是否同步触发桌宠表情（默认 true）",
        "session_id": "可选，目标会话 ID（留空自动定位当前会话）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def send_sticker(
    sticker: str,
    caption: str = "",
    sync_pet: bool = True,
    session_id: str = "",
) -> Dict[str, Any]:
    """在会话中发送表情包，并可选联动桌宠表情。"""
    resolved = resolve_sticker(sticker)
    if resolved is None:
        avail = ", ".join(s["id"] for s in STICKER_CATALOG[:12])
        return {"success": False, "error": f"未找到表情包 '{sticker}'，可选: {avail} 等"}
    clean_cap = str(caption or "").strip()[:120]
    sticker_payload = {
        "kind": "sticker",
        "sticker": resolved,
        "sticker_id": resolved["id"],
        "label": resolved["label"],
        "emoji": resolved["emoji"],
        "image_url": resolved.get("image_url", ""),
        "caption": clean_cap,
    }
    display_text = f"{resolved['emoji']} [{resolved['label']}]" + (f" {clean_cap}" if clean_cap else "")
    target_sid = _resolve_active_session_id(session_id)
    _persist_and_push_chat_event(
        target_sid,
        event="sticker",
        content=display_text,
        data=sticker_payload,
    )
    _emit_pet_sse("sticker", {**sticker_payload, "text": display_text, "ts": time.time()})
    if sync_pet:
        mood = resolved["id"] if resolved["id"] in PET_MOOD_PRESETS else ("happy" if resolved["id"] in ("thumbs_up", "clap", "laugh", "sparkle", "ok") else "")
        if mood:
            dispatch_pet_action(action="expression", expression=mood, text=clean_cap or resolved["label"], duration_ms=3500)
    return {"success": True, "data": {**sticker_payload, "session_id": target_sid}}


@ToolRegistry.register(
    "pet_send_popup",
    description=(
        "在桌面弹出独立的文字气泡弹窗（不抢占焦点，不在输入框底下显示文字）。"
        "默认 target='bubble' 为桌宠专用浅雾蓝文字弹窗；"
        "传 target='skydive'（兼容别名 'dialog'）为桌面操作专用黑色文字弹窗。"
        "支持 mode=show（弹出）或 hide（收起）。"
    ),
    params={
        "text": "文字弹窗内容（<=300字）",
        "title": "可选，弹窗标题（留空则直接展示正文）",
        "duration_ms": "可选，自动收起毫秒数（默认 8000，0 表示常驻直到用户点击关闭）",
        "mode": "可选，show 或 hide（默认 show）",
        "target": "可选，bubble（桌宠浅雾蓝弹窗，默认）或 skydive/dialog（桌面操作黑色弹窗）",
        "os_notify": "可选，是否同时发送操作系统原生通知（默认 false）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def pet_send_popup(
    text: str = "",
    title: str = "",
    duration_ms: int = 8000,
    mode: str = "show",
    target: str = "bubble",
    os_notify: bool = False,
) -> Dict[str, Any]:
    """弹出独立文字气泡弹窗：bubble=桌宠浅雾蓝弹窗；skydive/dialog=桌面操作黑色弹窗。"""
    clean_mode = str(mode or "show").strip().lower()
    if clean_mode not in ("show", "hide"):
        clean_mode = "show"
    clean_target = str(target or "bubble").strip().lower()
    if clean_target not in ("bubble", "skydive", "dialog"):
        clean_target = "bubble"
    is_skydive = clean_target in ("skydive", "dialog")
    clean_title = re.sub(r"[\r\n]+", " ", str(title or "")).strip()[:60]
    clean_text = re.sub(r"[\r\n]+", " ", str(text or "")).strip()[:300]
    ttl = 0 if int(duration_ms or 0) <= 0 else max(1000, min(60000, int(duration_ms)))

    if clean_mode == "hide":
        if is_skydive:
            from modules.desktop_pet.skydive_runtime.session import OverlayCommand, get_session_manager
            get_session_manager().broadcast_overlay(
                OverlayCommand(kind="dialog_hide", payload={"source": "skydive"}, ttl_ms=0).to_dict()
            )
        else:
            try:
                from modules.desktop_pet.api import _broadcast_pet_window_event
                _broadcast_pet_window_event({"type": "pet_popup", "mode": "hide", "ts": time.time()})
            except Exception as exc:
                logger.debug("[pet_interaction] 广播文字弹窗 hide 跳过: %s", exc)
        _emit_pet_sse("popup", {"mode": "hide", "target": clean_target, "ts": time.time()})
        return {"success": True, "data": {"mode": "hide", "target": clean_target}}

    if not clean_text:
        return {"success": False, "error": "弹窗内容 text 不能为空"}

    display = f"【{clean_title}】{clean_text}" if clean_title else clean_text
    payload = {
        "title": clean_title,
        "text": clean_text,
        "display_text": display,
        "target": clean_target,
        "sticky": ttl == 0,
        "duration_ms": ttl,
        "source": "skydive" if is_skydive else "desktop_pet",
    }
    if is_skydive:
        from modules.desktop_pet.skydive_runtime.session import OverlayCommand, get_session_manager
        cmd = OverlayCommand(kind="dialog_message", payload=payload, ttl_ms=ttl)
        get_session_manager().broadcast_overlay(cmd.to_dict())
    else:
        try:
            from modules.desktop_pet.api import _broadcast_pet_window_event
            _broadcast_pet_window_event({"type": "pet_popup", "mode": "show", **payload, "ts": time.time()})
        except Exception as exc:
            logger.debug("[pet_interaction] 广播文字弹窗 SSE 跳过: %s", exc)
    _emit_pet_sse("popup", {**payload, "mode": "show", "ts": time.time()})
    os_sent = _send_os_notification(clean_title or "Cortex", clean_text) if os_notify else False
    return {"success": True, "data": {**payload, "mode": "show", "os_notified": os_sent}}


@ToolRegistry.register(
    "pet_send_voice",
    description=(
        "合成语音并在当前会话与桌宠界面发送一条可播放的语音消息（自动签名鉴权），"
        "可选同时在本机扬声器直接播报。"
    ),
    params={
        "text": "要朗读/发送为语音的文本（1~1000 字）",
        "play_local": "可选，是否同时在本机扬声器播报（默认 false）",
        "session_id": "可选，目标会话 ID（留空自动定位当前会话）",
    },
    risk_level="LOW",
    category="query",
    core=True,
)
def pet_send_voice(
    text: str,
    play_local: bool = False,
    session_id: str = "",
) -> Dict[str, Any]:
    """合成 TTS 语音消息并推送到会话与桌宠播放。"""
    clean_text = str(text or "").strip()[:1000]
    if not clean_text:
        return {"success": False, "error": "语音文本 text 不能为空"}

    from modules.desktop_pet.voice import tts as pet_tts
    from infra.local_session import sign_audio_url

    audio_path = pet_tts.synthesize(clean_text)
    if not audio_path:
        return {"success": False, "error": "语音合成失败，请检查 TTS 引擎配置"}

    raw_url = "/audio/" + os.path.basename(audio_path)
    signed_url = sign_audio_url(raw_url)
    voice_payload = {
        "kind": "voice",
        "audio_url": signed_url,
        "text": clean_text,
    }
    target_sid = _resolve_active_session_id(session_id)
    _persist_and_push_chat_event(
        target_sid,
        event="voice_message",
        content=f"🔊 {clean_text}",
        data=voice_payload,
    )
    _emit_pet_sse("voice_message", {**voice_payload, "ts": time.time()})
    try:
        from modules.desktop_pet.voice.pipeline import notify_tts_ready
        notify_tts_ready(signed_url)
    except Exception:
        pass
    if play_local:
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["afplay", str(audio_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif sys.platform == "win32":
                ps_audio = (
                    "Add-Type -AssemblyName presentationCore;"
                    "$mp = New-Object System.Windows.Media.MediaPlayer;"
                    "$mp.Open([Uri]$env:CORTEX_AUDIO_PATH);"
                    "$mp.Play();"
                    "$t = 0;"
                    "while (-not $mp.NaturalDuration.HasTimeSpan -and $t -lt 50) { Start-Sleep -Milliseconds 100; $t++ }"
                    "if ($mp.NaturalDuration.HasTimeSpan) {"
                    "$ms = [int]$mp.NaturalDuration.TimeSpan.TotalMilliseconds;"
                    "if ($ms -gt 0 -and $ms -lt 120000) { Start-Sleep -Milliseconds ($ms + 150) }"
                    "} else { Start-Sleep -Seconds 3 }"
                    "$mp.Close()"
                )
                env = dict(os.environ)
                env["CORTEX_AUDIO_PATH"] = os.path.abspath(str(audio_path))
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-NonInteractive", "-STA", "-WindowStyle", "Hidden", "-Command", ps_audio],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
        except OSError as exc:
            logger.debug("[pet_send_voice] 本地播放失败: %s", exc)
    return {"success": True, "data": {**voice_payload, "session_id": target_sid}}
