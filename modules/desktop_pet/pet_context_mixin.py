"""桌宠上下文构建、多模态截屏与回复后处理 Mixin。

拆分自 modules/desktop_pet/pet_engine.py，由 PetEngine 继承。
"""
from __future__ import annotations

import asyncio
import math
import sqlite3
import os
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("pet_engine")


class PetContextMixin:
    """上下文拼装、视觉截屏编码、消息构建与回复落盘/去重能力。"""

    if TYPE_CHECKING:
        _running: bool
        @property
        def config(self) -> Dict[str, Any]: ...

    async def build_context(self, query: str = "") -> str:
        """上下文：时间/用户身份 + 感知环境（仅自主探索开启时）+ 桌宠独立记忆（不用全局事件库）"""
        extras = []
        try:
            from datetime import datetime
            from config.settings import settings as _cfg
            extras.append(f"【当前时间】{datetime.now().strftime('%Y-%m-%d %H:%M')}")
            extras.append(f"【对话对象】{getattr(_cfg, 'USER_NAME', '用户') or '用户'}")
        except Exception as _swallowed_err:
            logger.warning(f"[build_context] 上下文片段获取失败，prompt 将缺少该部分: {_swallowed_err}")
        # 自主探索关闭时不采集屏幕/窗口/剪贴板等感知内容，避免隐私被动注入上下文。
        if self.config.get("self_exploration_enabled", False):
            try:
                from modules.thinking.context.sources.perception_source import PerceptionSource
                frag = await PerceptionSource().collect()
                if frag and getattr(frag, "content", ""):  # type: ignore[arg-type]
                    extras.append(frag.content)
            except Exception as _swallowed_err:
                logger.warning(f"[build_context] 上下文片段获取失败，prompt 将缺少该部分: {_swallowed_err}")
        try:
            from modules.desktop_pet.skydive_runtime.pet_memory import SkydivePetMemory
            from modules.desktop_pet.store import PetStore
            # memory_enabled 开关：关闭时跳过记忆检索（只保留 Skydive 记忆）
            if self.config.get("memory_enabled", True):
                store = PetStore.get_instance()
                pid = store.get_active_persona_id()
                mem_text = SkydivePetMemory.get_instance().build_context_text(
                    pid, query=query or "用户与桌宠互动", max_facts=4
                )
                if mem_text:
                    extras.append(mem_text)
        except (sqlite3.Error, ImportError, RuntimeError, OSError) as _swallowed_err:
            logger.warning(f"[build_context] Skydive 记忆上下文获取失败: {_swallowed_err}")
        return "\n\n".join(extras)

    # ── 同 API 多模态直传判定（不再做独立的视觉文本注入） ──

    _SCREEN_IMG_CACHE_TTL = 8.0

# @link:block FnModulesDesktopPetPetEngineIsVisionSameAsTextApi_5e2a91 = Structure
    def is_vision_same_as_text_api(self) -> bool:
        """判断云端视觉 API 与桌宠当前文本 API 是否一致。

        - 一致时：本轮消息可按标准多模态格式（image_url / image）随文本一起附屏截图，
          不额外多调一次独立视觉 API。
        - 不一致时：绝不自动调用视觉 API，仅由桌宠按需调用 understand_screen 工具。
        """
        try:
            if getattr(self, "_client_override", None) is not None:
                return settings.vision_matches_text_api("large")
            cfg = self.config or {}
            return settings.vision_matches_text_api(
                "large",
                api_url=str(cfg.get("api_url") or ""),
                api_key=str(cfg.get("api_key") or ""),
                model_name=str(cfg.get("api_model") or ""),
            )
        except Exception:
            return False

    _PET_SCK_OWNER = "pet_engine"
    _PET_MAX_THINKING_FRAMES = 2

    def _acquire_shared_sck(self, max_width: int = 1152):
        """接入进程级共享 ScreenCaptureKit 单实例（与 Skydive 共用，绝不另起第二个截图进程）。"""
        import sys

        if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        from modules.desktop_pet.skydive_runtime.native_capture import acquire_shared_sck_stream
        from modules.desktop_pet.skydive_runtime.vision_stream import _detect_pet_window_pids

        sck = acquire_shared_sck_stream(
            self._PET_SCK_OWNER,
            max_edge=max(1152, int(max_width)),
            jpeg_quality=0.72,
            fps=5.0,
            exclude_pids=_detect_pet_window_pids(),
        )
        self._sck_stream = sck
        return sck

    def _release_shared_sck(self) -> None:
        """释放桌宠对共享 ScreenCaptureKit 单实例的引用（若 Skydive 仍在运行则不中断它）。"""
        self._sck_stream = None
        try:
            from modules.desktop_pet.skydive_runtime.native_capture import release_shared_sck_stream

            release_shared_sck_stream(self._PET_SCK_OWNER)
        except Exception as exc:
            logger.debug("[Pet] 释放共享 ScreenCaptureKit 引用失败: %s", exc)

    def _get_pet_rolling_visual(self, max_images: int = 3):
        rv = getattr(self, "_pet_rolling_visual", None)
        if rv is None:
            from modules.desktop_pet.skydive_runtime.planner import RollingVisualContext

            rv = RollingVisualContext(max_images=max(1, int(max_images)), max_timeline=24, thumb_max_width=768)
            self._pet_rolling_visual = rv
        return rv

    def _get_pet_keyframe_selector(self):
        sel = getattr(self, "_pet_keyframe_selector", None)
        if sel is None:
            from modules.desktop_pet.skydive_runtime.keyframes import KeyframeSelector

            sel = KeyframeSelector(cut_threshold=0.10, integral_threshold=0.22, min_keyframe_interval_s=0.35)
            self._pet_keyframe_selector = sel
        return sel

    def reset_continuous_visual_context(self) -> None:
        """清空桌宠滚动多帧上下文与思考期暂存帧，并释放共享 SCK 引用。"""
        rv = getattr(self, "_pet_rolling_visual", None)
        if rv is not None:
            rv.clear()
        pending = getattr(self, "_pet_pending_thinking_frames", None)
        if isinstance(pending, list):
            pending.clear()
        self._pet_keyframe_selector = None
        self._screen_img_cache = {"time": 0.0, "dataurl": ""}
        self._release_shared_sck()

    @staticmethod
    def _encode_image_dataurl(img, *, quality: int = 80, max_width: int = 0) -> str:
        import base64
        import io
        from PIL import Image

        rgb = img.convert("RGB")
        if max_width > 0 and rgb.width > max_width:
            ratio = max_width / float(rgb.width)
            rgb = rgb.resize((max_width, max(1, int(rgb.height * ratio))), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    def capture_screen_frame_with_window(self, max_width: int = 1024):
        """优先从共享 ScreenCaptureKit 单实例抓帧并返回 `(PIL.Image, window_tuple, ts)`；含隐私守卫。"""
        import io
        import threading as _threading
        from PIL import Image

        lock = getattr(self, "_sck_lock", None)
        if lock is None:
            lock = _threading.Lock()
            self._sck_lock = lock
        try:
            from modules.desktop_pet.skydive_runtime.privacy import PrivacyAndRiskGuard
            from modules.desktop_pet.skydive_runtime.vision_stream import _get_active_window_tuple

            win = _get_active_window_tuple()
            if win is None:
                logger.debug("[Pet] 无法确认当前前台窗口身份，跳过自动截屏")
                return None
            if not PrivacyAndRiskGuard().check_window(win).allowed:
                logger.debug("[Pet] 当前窗口命中隐私黑名单，跳过自动截屏")
                return None

            img = None
            frame_ts = time.time()
            try:
                with lock:
                    sck = self._acquire_shared_sck(max_width=max(1152, int(max_width)))
                if sck is not None and sck.running:
                    pkt = sck.get_latest_frame(max_age_s=1.2)
                    if pkt is not None and pkt.image is not None:
                        win_after = _get_active_window_tuple()
                        if win_after is not None and win_after == win:
                            img = pkt.image.convert("RGB")
                            if getattr(pkt, "timestamp", 0):
                                frame_ts = float(pkt.timestamp)
            except Exception as _sck_err:
                logger.debug(f"[Pet] 共享 ScreenCaptureKit 抓帧跳过，回落默认截图: {_sck_err}")

            if img is None:
                from utils.screen_capture import capture_screen_bytes

                raw = capture_screen_bytes(max_width=max_width)
                if not raw:
                    return None
                win_after = _get_active_window_tuple()
                if win_after is None or win_after != win or not PrivacyAndRiskGuard().check_window(win_after).allowed:
                    return None
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                frame_ts = time.time()

            if max_width > 0 and img.width > max_width:
                ratio = max_width / float(img.width)
                img = img.resize((max_width, max(1, int(img.height * ratio))), Image.Resampling.BILINEAR)
            return img, win, frame_ts
        except Exception as e:
            logger.debug(f"[Pet] 共享截屏获取失败: {e}")
            return None

    def sample_mid_think_frame(self, max_width: int = 768) -> bool:
        """Skydive 同款思考期变化帧采样：复用共享截图实例，仅在画面发生实质变化时暂存。"""
        captured = self.capture_screen_frame_with_window(max_width=max_width)
        if captured is None:
            return False
        img, win, ts = captured
        sel = self._get_pet_keyframe_selector()
        dec = sel.evaluate(img, now=ts)
        if not dec.accepted or dec.reason == "first_frame":
            return False
        dataurl = self._encode_image_dataurl(img, quality=68, max_width=max_width)
        pending = getattr(self, "_pet_pending_thinking_frames", None)
        if not isinstance(pending, list):
            pending = []
            self._pet_pending_thinking_frames = pending
        raw_score = getattr(dec, "score", 0.0)
        try:
            score_val = float(raw_score or 0.0)
            if not math.isfinite(score_val):
                score_val = 0.0
        except (TypeError, ValueError):
            score_val = 0.0
        pending.append(
            {
                "dataurl": dataurl,
                "ts": ts,
                "app": str(win[0] or "") if len(win) >= 1 else "",
                "title": str(win[1] or "") if len(win) >= 2 else "",
                "score": round(score_val, 3),
            }
        )
        if len(pending) > self._PET_MAX_THINKING_FRAMES:
            del pending[: -self._PET_MAX_THINKING_FRAMES]
        return True

    def collect_continuous_visual_injection(
        self,
        *,
        round_idx: int = 1,
        max_width: int = 1024,
        max_images: int = 3,
    ) -> Dict[str, Any]:
        """Skydive 同款持续多帧注入：共享单截图实例 + RollingVisualContext 滑动多图 + 思考期变化帧。"""
        import base64

        captured = self.capture_screen_frame_with_window(max_width=max_width)
        if captured is None:
            return {"images": [], "timeline_note": ""}
        img, win, ts = captured
        sel = self._get_pet_keyframe_selector()
        dec = sel.evaluate(img, now=ts)

        pending = getattr(self, "_pet_pending_thinking_frames", None)
        think_items = list(pending) if isinstance(pending, list) else []
        if isinstance(pending, list):
            pending.clear()

        # ReAct 后续工具步（round_idx > 1）：仅在思考/工具期间画面确实发生变化时增量注入，静止画面零额外开销
        if round_idx > 1 and not think_items and (not dec.accepted or dec.reason == "first_frame"):
            return {"images": [], "timeline_note": ""}

        rv = self._get_pet_rolling_visual(max_images=max_images)
        extra_jpegs, frame_meta, _ = rv.build_comparison_payload(current_ts=ts)
        current_dataurl = self._encode_image_dataurl(img, quality=80)
        self._screen_img_cache = {"time": time.monotonic(), "dataurl": current_dataurl}
        rv.record_frame(
            img,
            window=(win[0] if len(win) >= 1 else None, win[1] if len(win) >= 2 else None),
            timestamp=ts,
            summary=f"round={round_idx}",
        )

        # 组装滑动窗口图像：[近期对比帧..., 思考期变化帧..., 当前最新帧]，总张数不超过 max_images 且最后一张始终为最新帧
        prior_dataurls: list[str] = [
            "data:image/jpeg;base64," + base64.b64encode(jb).decode("ascii")
            for jb in extra_jpegs
            if jb
        ]
        think_dataurls: list[str] = [
            str(it.get("dataurl") or "")
            for it in think_items
            if it.get("dataurl")
        ]
        cap = max(1, int(max_images))
        history_slots = max(0, cap - 1)
        combined_prior = (prior_dataurls + think_dataurls)[-history_slots:] if history_slots > 0 else []
        images = combined_prior + [current_dataurl]

        ts_str = rv._fmt_ts(ts)
        app_name = str(win[0] or "") if len(win) >= 1 else ""
        win_title = str(win[1] or "")[:60] if len(win) >= 2 else ""
        win_desc = f"{app_name} — {win_title}".strip(" —")
        parts = [f"【持续视觉画面】当前时刻 {ts_str}"]
        if win_desc:
            parts.append(f"窗口：{win_desc}")
        if len(images) > 1:
            parts.append(
                f"共附 {len(images)} 张按时间顺序排列的屏幕画面（前 {len(images) - 1} 张为近期历史/变化对比帧，最后 1 张为当前最新画面）"
            )
        if think_items:
            parts.append(f"含 {len(think_items)} 张思考期间捕获的画面变化帧")
        timeline_lines = []
        for fm in frame_meta[-4:]:
            t_label = fm.get("t") or ""
            w_label = " / ".join(x for x in (fm.get("app"), fm.get("title")) if x)
            if t_label or w_label:
                timeline_lines.append(f"- [{t_label}] {w_label}".strip())
        timeline_note = "；".join(parts)
        if timeline_lines:
            timeline_note += "\n近期帧时间线：\n" + "\n".join(timeline_lines)
        return {"images": images, "timeline_note": timeline_note}

# @link:block FnModulesDesktopPetPetEngineCaptureScreenImageDataurl_91b4c2 = Structure
    def capture_screen_image_dataurl(self, max_width: int = 1024) -> Optional[str]:
        """优先通过共享 ScreenCaptureKit 单实例截屏并编码为 JPEG dataURL，失败时回落 capture_screen_bytes；含隐私守卫。"""
        now = time.monotonic()
        cache = getattr(self, "_screen_img_cache", None)
        if cache and cache.get("dataurl") and (now - cache.get("time", 0.0) < self._SCREEN_IMG_CACHE_TTL):
            return cache["dataurl"]
        captured = self.capture_screen_frame_with_window(max_width=max_width)
        if captured is None:
            return None
        img, _, _ = captured
        dataurl = self._encode_image_dataurl(img, quality=80)
        self._screen_img_cache = {"time": time.monotonic(), "dataurl": dataurl}
        return dataurl

# @link:block FnModulesDesktopPetPetEngineBuildMessages_d7f109 = Structure
    def build_messages(self, text: str, extra_system: str = ""):
        """独立历史（最近 max_history 条，默认 8）+ 配置化桌宠人设 + 用户消息。
        text 为空时 = 主动思考模式：不加 user 消息，让模型自己决定说什么。"""
        from infra.model.base_model import ChatMessage

        cfg = {}
        try:
            cfg = self.config
        except Exception:
            logger.warning("[Pet] 读取桌宠配置失败，使用默认人设")

        history = []
        try:
            from modules.desktop_pet.store import PetStore
            raw_limit = cfg.get("max_history")
            try:
                limit = int(8 if (raw_limit is None or isinstance(raw_limit, bool)) else raw_limit)
            except (TypeError, ValueError):
                limit = 8
            limit = max(1, min(200, limit))
            for m in PetStore.get_instance().get_history(limit=limit, include_sources=["chat", "skydive"]):
                role = m.get("role")
                content = m.get("content")
                if role in ("user", "assistant") and content:
                    history.append(ChatMessage(role=role, content=content))
        except (sqlite3.Error, ImportError, RuntimeError, OSError) as _swallowed_err:
            logger.warning(f"[build_messages] 上下文获取失败，prompt 将缺少该部分: {_swallowed_err}")

        system = cfg.get("persona") or (
            "你是桌面上的 AI 桌宠助手，像 Siri 一样用语音和用户交流。"
            "性格友善、可爱、贴心。回答要简短自然（通常一两句话），适合语音朗读。"
            "用中文回答。"
        )
        # 输出规则：正文只写说出口的话；内心活动不写进正文，避免气泡里全是画外音。
        system = system + (
            "\n\n【输出规则】\n"
            "- 正文只写要对主人说的话，不要写内心独白、观察、回忆、计划、犹豫等画外音；\n"
            "- 说出口的话可以包在 <say>…</say> 里（会被语音朗读）；用户正在说话时也可以直接用正文回答；\n"
            "- 自己安静思考时，没有想说的就保持沉默，不要用内心独白填充正文。\n"
            "示例：<say>你今天看起来好累，要不要休息一下？</say>"
        )
        # 自主探索开关：关闭时不注入探索提示、不自动截屏，并明确隐私边界。
        exploration_on = bool(cfg.get("self_exploration_enabled", False))
        if exploration_on:
            system = system + (
                "\n\n【自主探索 · 当前开启】\n"
                "- 可以在有分寸的前提下主动查看屏幕、本地文件和搜索网络，用来更好地理解主人；\n"
                "- 不要翻看与当前话题无关的隐私内容，也不要主动打开密码、聊天记录等敏感内容。\n"
            )
            # 屏幕截图是系统自动附带的上下文，不是用户特意发送的新消息。
            # 明确告诉模型，避免它每次回复都复述「你发了截图 / 我看到了屏幕」。
            system = system + (
                "\n\n【关于屏幕截图】\n"
                "- 系统在自动调用/主动思考时会自动截取当前屏幕，并随本轮消息一起发送给你；\n"
                "- 这是系统行为，不是用户特意发送的截图，也不代表用户在向你展示屏幕；\n"
                "- 不要每次回复都特地提及截图、屏幕或「你发了截图」，"
                "除非当前话题确实与屏幕内容有关。\n"
            )
        if extra_system:
            system = system + "\n\n" + extra_system
        # 隐私边界放在最后：即使人设或外部注入的 extra_system 提到探索，也以本段为准。
        if not exploration_on:
            system = system + (
                "\n\n【隐私边界 · 自主探索已关闭】\n"
                "- 不要主动查看屏幕、窗口、剪贴板、本地文件，也不要主动搜索网络；\n"
                "- 不要主动引用或提及之前自动采集的屏幕、窗口或文件细节；\n"
                "- 只使用当前对话、记忆和基础工具；即使人设里写了「探索/观察」，本段优先；\n"
                "- 如果主人要求查看屏幕/文件或搜索，告诉主人需要先在设置里打开「自主探索」。\n"
            )
        msgs = [ChatMessage(role="system", content=system)] + history
        if text and text.strip():
            msgs.append(ChatMessage(role="user", content=text))
        else:
            # 主动思考：spark 等本地服务器对「assistant 结尾续写」的请求会返回空
            # content/reasoning（实测 real[:6] 以 assistant 结尾 → 完全空回）。
            # 补一条弱引导 user 消息触发正式输出（仅本轮请求使用，不落库）。
            if exploration_on:
                guide = (
                    "（主人这会儿没说话。你可以感受一下当前氛围，看看他在忙什么、在看什么；"
                    "或者去看看用户的电脑都有什么东西，亦或探索搜索自己喜欢的东西。"
                    "有想聊的再用 <say>…</say> 轻声搭话，没什么想说的就保持沉默，不要输出内心独白。）"
                )
            else:
                guide = (
                    "（主人这会儿没说话。你可以安静陪着，回想刚才的对话；"
                    "有想聊的再用 <say>…</say> 轻声搭话，没什么想说的就保持沉默，"
                    "不要输出内心独白，也不要主动查看屏幕、文件或搜索。）"
                )
            msgs.append(ChatMessage(role="user", content=guide))
        return msgs

# @link:block FnModulesDesktopPetPetEngineSavePair_777b9e = Structure
    def save_pair(self, text: str, reply: str) -> None:
        """写入桌宠独立历史（pet.db，不再写 sessions 表）"""
        try:
            from modules.desktop_pet.store import PetStore
            store = PetStore.get_instance()
            now_ts = time.time()
            uid = store.add_history("user", text)
            aid = store.add_history("assistant", reply)
            emit = getattr(self, "_emit_pet_event", None)
            if callable(emit):
                if text and text.strip():
                    emit("message", {"id": int(uid or 0), "role": "user", "content": text, "source": "chat", "created_at": now_ts})
                if reply and reply.strip():
                    emit("message", {"id": int(aid or 0), "role": "assistant", "content": reply, "source": "chat", "created_at": now_ts})
                    emit("reply", {"time": now_ts, "text": reply})
        except Exception as e:
            # 桌宠历史的唯一落库点：失败会让整段对话从历史中消失
            logger.warning(f"[Pet] 对话历史落库失败: {e}", exc_info=True)

# @link:block FnModulesDesktopPetPetEngineEmitReply_5140bb = Structure
    async def emit_reply(self, reply: str) -> None:
        """广播回复（统一推送出口；历史已由 save_pair 持久化，不重复落库）"""
        try:
            from modules.thinking.frontend_channel import push_content
            await push_content(
                "pet",
                msg_type="pet",
                event="pet_reply",
                content=reply,
                role="assistant",
                data={"session_id": "pet"},
                persist=False,
            )
        except Exception as e:
            logger.warning(f"[Pet] 广播回复失败，前端看不到回复气泡: {e}", exc_info=True)

# @link:block FnModulesDesktopPetPetEngineAfterReply_0aef08 = Structure
    async def _after_reply(self, reply: str, user_turn: bool = True) -> None:
        """回复后：只朗读 <say> 内容 + 广播完整文本（气泡显示全部）

        发声规则（桌宠自己决定）：
        - 打了 <say> 标签 → 只读标签内的内容，其余是内心独白
        - 没打标签 + 用户刚说话 → 整段当回答读出来
        - 没打标签 + 自己思考 → 内心独白，不朗读
        """
        from modules.desktop_pet.speech import resolve_spoken_text, split_speech
        visible, _ = split_speech(reply)
        voice_enabled = False
        auto_speak = False
        try:
            from modules.desktop_pet.store import PetStore
            _cfg = PetStore.get_instance().get_config()
            voice_enabled = bool(_cfg.get("voice_enabled"))
            auto_speak = bool(_cfg.get("auto_speak"))
        except (sqlite3.Error, ImportError, RuntimeError, OSError) as e:
            logger.debug(f"[Pet] 读取语音配置失败: {e}")
        tts_text = resolve_spoken_text(
            reply,
            voice_enabled=voice_enabled,
            auto_speak=auto_speak,
            user_turn=user_turn,
        )
        reply_text = (visible or reply).strip()
        prev = getattr(self, "last_reply", None)
        prev_recent_same = False
        if isinstance(prev, dict) and str(prev.get("text") or "").strip() == reply_text:
            try:
                prev_ts = float(prev.get("time") or 0.0)
                if math.isfinite(prev_ts) and (time.time() - prev_ts) < 5.0:
                    prev_recent_same = True
            except (TypeError, ValueError):
                prev_recent_same = False
        if not prev_recent_same:
            self.last_reply = {"time": time.time(), "text": reply_text}

        # 实时语音：把状态机从 THINKING 推进到 SPEAKING，并在 TTS 就绪时推 URL 给前端。
        # 没有活跃的实时语音管线时这些调用是 no-op（半双工路径不受影响）。
        notify_reply_started: Any = None
        notify_tts_ready: Any = None
        notify_tts_finished: Any = None
        realtime_active = False
        try:
            from modules.desktop_pet.voice.pipeline import (
                notify_reply_started, notify_tts_ready, notify_tts_finished,
                has_active_pipeline,
            )
            notify_reply_started()
            # 全双工连接存在时音频只经 WS 推给浏览器播放，避免本地 afplay 双播放
            realtime_active = has_active_pipeline()
        except Exception as e:
            logger.warning(f"[Pet] 实时语音通知不可用: {e}")

        if tts_text:
            try:
                from modules.desktop_pet.voice import tts as pet_tts
                path = await asyncio.to_thread(pet_tts.synthesize, tts_text)
                player = getattr(self, "_player", None)
                if path and player is not None and not realtime_active:
                    player.play_async(path)
                if path and notify_tts_ready:
                    notify_tts_ready(path)
                elif not path and notify_tts_finished:
                    # 合成返回空路径时也要通知状态机回 IDLE，避免实时语音卡死在 SPEAKING/THINKING
                    notify_tts_finished()
            except Exception as e:
                logger.warning(f"[Pet] TTS 失败，用户听不到回复: {e}", exc_info=True)
                if notify_tts_finished:
                    notify_tts_finished()
        elif notify_tts_finished:
            # 无需播报（内心独白）→ 直接回 IDLE，避免状态机卡住
            notify_tts_finished()
        await self.emit_reply(visible or reply)

# @link:block FnModulesDesktopPetPetEngineIsActive_71f960 = Structure
    def is_active(self) -> bool:
        return self._running

# @link:block FnModulesDesktopPetPetEngineLastAssistantSameAs_6f3911 = Structure
    @staticmethod
    def _normalize_reply_text(message: str) -> str:
        """归一化回复文本（剥离 <say> 标签并折叠空白），用于精确防重。"""
        import re as _re
        from modules.desktop_pet.speech import split_speech
        raw = str(message or "")
        visible, _ = split_speech(raw)
        text = visible or raw
        return _re.sub(r"\s+", " ", text).strip()

    @staticmethod
    def _last_assistant_same_as(engine_self, message: str, store) -> bool:
        """主动思考防重轴缘：库内最近一条 assistant 是否与 message 内容一致

        纯函数路径，便于测试直接调用（不走实例生命周期/队列/事件总线）。
        基于最新一条 assistant 做比对（get_history 已改为取最新 N 条）。
        """
        try:
            norm_msg = PetContextMixin._normalize_reply_text(message)
            if not norm_msg:
                return False
            rows = store.get_history(limit=10, include_sources=["chat"])
            if not rows:
                return False
            last_assistant = None
            for r in reversed(rows):
                if r.get("role") == "assistant" and r.get("content"):
                    last_assistant = r.get("content")
                    break
            if not last_assistant:
                return False
            return PetContextMixin._normalize_reply_text(last_assistant) == norm_msg
        except Exception:
            return False
