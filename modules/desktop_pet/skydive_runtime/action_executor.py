"""Skydive 动作审批、执行验证与多通道执行器分发 Mixin。

拆分自 modules/desktop_pet/skydive_runtime/orchestrator.py，由 SkydiveOrchestrator 继承。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Optional

from modules.desktop_pet.skydive_runtime.frame_buffer import ActionSnapshot
from modules.desktop_pet.skydive_runtime.kv_memory import (
    KVScreenFrame,
    annotate_pointer_marker,
)
from modules.desktop_pet.skydive_runtime.planner import PlanStep
from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
from modules.desktop_pet.skydive_runtime.session import ControlMode, OverlayCommand
from modules.desktop_pet.skydive_runtime.verifier import VerificationReport
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame
from utils.logger import setup_logger

logger = setup_logger("skydive_orchestrator")


class SkydiveActionExecutorMixin:
    """二次确认审批复核、动作执行与视觉验证、执行器通道分发能力。"""

    async def approve_pending(self, token: str, *, continue_loop: bool = False) -> Dict[str, Any]:
        """用户二次确认提案后执行：强制重新采集最新帧、复核隐私边界与窗口/画面一致性（恢复 V1 安全校验）。"""
        pending = self.session.consume_approval(token)
        if pending is None:
            return {"status": "rejected", "reason": "确认令牌无效或已因打断失效"}

        dec = pending["decision"]
        step = PlanStep(
            tier="approved",
            action=dec["action"],
            params=dict(dec.get("params") or {}),
            reason=dec.get("reason") or "",
        )
        proposal_af: Optional[ActionFrame] = pending.get("proposal_frame")

        # P0-04：绝不直接复用旧帧！强制重新拉取最新画面
        fresh_af = await self.vision.capture_action_frame()
        if fresh_af is None:
            blocked = self.vision.last_blocked_verdict
            if blocked is not None and not blocked.allowed:
                self.session.record_audit(
                    action=step.action,
                    executor="privacy_guard",
                    status="rejected",
                    reason=blocked.message,
                )
                return {"status": "blocked", "code": blocked.code, "reason": blocked.message}
            return {"status": "failed", "reason": "无法获取最新画面，已取消执行"}

        mapper = self._make_coord_mapper(fresh_af)
        full_params = mapper.map_action_params_to_full_image(step.params)
        target_window_for_check = (
            (str(step.params.get("app") or "").strip(), "")
            if step.action == "focus_app"
            else fresh_af.window
        )
        verdict = self.privacy.check_all(
            window=target_window_for_check,
            action=step.action,
            params=full_params,
            reason=step.reason,
            image_size=fresh_af.full_image_size,
        )
        if not verdict.allowed:
            self.session.record_audit(
                action=step.action,
                executor="privacy_guard",
                status="rejected",
                reason=verdict.message,
                window=str(fresh_af.window[0] or ""),
            )
            return {"status": "blocked", "code": verdict.code, "reason": verdict.message}

        if proposal_af is not None:
            from modules.desktop_pet.skydive_runtime import orchestrator as _orch_mod

            matched, reason = _orch_mod._frames_match_for_approval(proposal_af, fresh_af, step.action, step.params)
            if not matched:
                self.session.record_audit(
                    action=step.action,
                    executor="approval_guard",
                    status="rejected",
                    reason=reason,
                    window=str(fresh_af.window[0] or ""),
                )
                return {
                    "status": "rejected",
                    "code": "FRAME_CHANGED",
                    "reason": f"窗口或画面已变化，未执行操作：{reason}",
                }

        self._last_action_frame = fresh_af
        if step.action in ("tool", "call_tool"):
            if self.session.step_count >= self.session.max_steps:
                self.session.stop("max_steps_reached")
                return {"status": "finished", "reason": "已达到最大任务步数上限"}
            res = await self._execute_tool_step(step, pending["generation"])
        else:
            res = await self._execute_and_verify(step, fresh_af, pending["generation"])
        if continue_loop and res.get("ok") and self.session.is_generation_current(pending["generation"]):
            self._launch_goal_loop(pending["generation"], auto_execute=self.auto_execute_default)
        return res

    async def _execute_and_verify(self, step: PlanStep, af: ActionFrame, gen: int) -> Dict[str, Any]:
        mapper = self._make_coord_mapper(af)
        metadata: Dict[str, Any] = {
            "target_window": af.window,
            "region_offset": af.region_offset,
            "full_image_size": af.full_image_size,
            "model_meta": dict(step.model_meta),
        }
        if "x" in step.params and "y" in step.params:
            sx, sy = mapper.model_to_screen(step.params["x"], step.params["y"])
            metadata["screen_x"] = sx
            metadata["screen_y"] = sy
        if "end_x" in step.params and "end_y" in step.params:
            esx, esy = mapper.model_to_screen(step.params["end_x"], step.params["end_y"])
            metadata["screen_end_x"] = esx
            metadata["screen_end_y"] = esy

        item = ScheduledAction(
            action=step.action,
            params=step.params,
            generation=gen,
            reason=step.reason,
            requires_physical=(self.session.mode == ControlMode.DRIVE and not self.mac_ax_only),
            window=str(af.window[0] or ""),
            metadata=metadata,
        )
        exec_started_at = time.monotonic()
        res = await self.scheduler.execute_one(item)
        if not res.ok:
            return {
                "status": res.status,
                "ok": False,
                "executor": res.executor,
                "reason": res.message,
            }

        # Guide / Dry-Run 不改动真实画面，直接返回并语音解释
        if self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN):
            self.voice.speak_feedback(step.reason)
            return {
                "status": "executed",
                "ok": True,
                "tier": step.tier,
                "executor": res.executor,
                "action": step.action,
                "params": step.params,
                "screen_coords": (metadata["screen_x"], metadata["screen_y"])
                if "screen_x" in metadata
                else None,
                "reason": step.reason,
                "model_meta": step.model_meta,
            }

        self._record_action_signature(step.action, step.params)

        # 动作后不死等固定毫秒，按动作是否改变状态动态延长屏障窗口并记录单调时钟延迟
        after_af, fresh_meta = await self._capture_post_action_frame(
            af,
            gen=gen,
            action=step.action,
            params=step.params,
            started_at=exec_started_at,
        )
        verification: Optional[VerificationReport] = None
        if after_af is not None:
            self._last_action_frame = after_af
            verification = self.verifier.verify(
                action=step.action,
                params=step.params,
                before_image=af.image,
                after_image=after_af.image,
                before_window=af.window,
                after_window=after_af.window,
                executor=res.executor,
                expected_effect=step.expected_effect,
            )
            self._last_verification = verification
            # 移植自 MiniSkydive：在操作后画面绘制红色十字准星标注落点，写入滚动上下文与 KV 记忆供下一步校准
            post_img_for_memory = after_af.image
            if step.action in ("click", "double", "scroll", "move") and "x" in step.params and "y" in step.params:
                post_img_for_memory = annotate_pointer_marker(after_af.image, step.params["x"], step.params["y"])
            self.rolling_context.record_frame(
                post_img_for_memory,
                window=after_af.window,
                timestamp=after_af.timestamp,
                summary=f"post:{step.action} ({'ok' if verification.verified else 'unverified'})",
            )
            import io as _io
            _mbuf = _io.BytesIO()
            post_img_for_memory.convert("RGB").save(_mbuf, format="JPEG", quality=70)
            _post_jpeg = _mbuf.getvalue()
            _post_frame = KVScreenFrame(
                jpeg_bytes=_post_jpeg,
                width=post_img_for_memory.width,
                height=post_img_for_memory.height,
                seq=self.kv_memory.next_seq(),
                ts=after_af.timestamp,
                app=str(after_af.window[0] or ""),
                title=str(after_af.window[1] or ""),
            )
            try:
                self.history_store.save_frame(_post_frame, label=f"post_{step.action}")
                self.history_store.log_action(
                    self.session.step_count,
                    action=step.action,
                    params=step.params,
                    reason=step.reason,
                    ok=res.ok,
                    executor=res.executor,
                    elapsed_ms=float((step.model_meta or {}).get("elapsed_ms") or 0.0),
                    ttft_ms=(step.model_meta or {}).get("ttft_ms"),
                    detail=res.message,
                )
            except (OSError, ValueError, RuntimeError) as _exc:
                logger.warning("[_execute_and_verify] 写入动作历史失败: %s", _exc)
            self.kv_memory.append_user(
                f"[MODE: FAST_ACTION] post-action after {step.action} ({step.reason}): verified={verification.verified}",
                frame=_post_frame,
                tag=f"post_{step.action}",
            )
            self.kv_memory.append_assistant(f"{step.action}: {step.reason}", tag=f"act_{step.action}")
            self.kv_memory.prune_old_images(keep_recent_frames=2)
            self.frame_buffer.record_action_snapshot(
                ActionSnapshot(
                    timestamp=time.time(),
                    action=step.action,
                    params=step.params,
                    verified=verification.verified,
                    summary=verification.reason,
                )
            )

        self.session.emit_event(
            "step_completed",
            {
                "action": step.action,
                "params": step.params,
                "executor": res.executor,
                "tier": step.tier,
                "model_meta": step.model_meta,
                "verification": verification.to_dict() if verification else None,
            },
        )
        return {
            "status": "executed",
            "ok": True,
            "tier": step.tier,
            "executor": res.executor,
            "action": step.action,
            "params": step.params,
            "reason": step.reason,
            "model_meta": step.model_meta,
            "post_action_wait": fresh_meta,
            "verification": verification.to_dict() if verification else None,
        }

    async def _dispatch_action(self, item: ScheduledAction) -> ExecutionResult:
        """按当前模式与统一坐标映射路由到后台浏览器 / 系统无障碍控件 / 真实键鼠。"""
        af = self._last_action_frame
        if af is None:
            return ExecutionResult(ok=False, status="failed", executor="none", message="缺少当前精确画面")

        mapper = self._make_coord_mapper(af)
        screen_params = mapper.map_action_params_to_screen(item.params)
        screen_item = ScheduledAction(
            action=item.action,
            params=screen_params,
            generation=item.generation,
            reason=item.reason,
            executor_hint=item.executor_hint,
            requires_physical=item.requires_physical,
            is_partial_preview=item.is_partial_preview,
            window=item.window,
            metadata=dict(
                item.metadata,
                target_window=af.window,
                allow_cross_app=(not self.session.allowed_apps),
            ),
        )

        if self.session.mode == ControlMode.BACKGROUND or self.mac_ax_only:
            # macOS 无障碍模式 / 后台模式：先播放模拟虚拟光标滑行与按压点击动画，再仅通过 macOS 无障碍控件（AXUIElement）执行，绝不移动物理鼠标
            if "x" in screen_params and "y" in screen_params:
                is_click = item.action in ("click", "double")
                self.session.emit_overlay(
                    OverlayCommand(
                        kind="cursor_click" if is_click else "cursor_move",
                        payload={
                            "x": int(screen_params["x"]),
                            "y": int(screen_params["y"]),
                            "label": item.reason,
                            "duration": 0.18,
                            "clicks": 2 if item.action == "double" else 1,
                            "glide_then_click": True,
                            "coord_space": "screen",
                        },
                        ttl_ms=2200,
                        generation=item.generation,
                    )
                )
                if is_click and self.cursor_click_anim_s > 0:
                    await asyncio.sleep(self.cursor_click_anim_s)
                    if not self.session.is_generation_current(item.generation):
                        return ExecutionResult(ok=False, status="cancelled", executor="accessibility_macos", message="虚拟光标点击动画期间被打断")
            if (not self._explicit_mac_ax_only) and self.browser.is_available() and self.browser.is_browser_window(af.window):
                res = await self.browser.execute(screen_item)
                if res.ok:
                    return res
                # P0：CDP 因标签页歧义/未命中目标页等安全原因拒绝时，严禁回退系统无障碍误点当前页面
                if res.status == "rejected" or res.data.get("fallback_needed") is False:
                    return res
            res = await self.accessibility.execute(screen_item)
            if res.ok:
                return res
            return ExecutionResult(
                ok=False,
                status="failed",
                executor=res.executor,
                message=f"macOS 无障碍模式无法操作此控件（已播放虚拟光标动画，未移动物理鼠标）：{res.message}",
                data={"moved_physical_mouse": False, "fallback_needed": True, "mac_ax_only": self.mac_ax_only},
            )

        # P1-08：若上一步物理点击无效果且验证器建议切无障碍控件，优先尝试一次 Accessibility
        if self._prefer_accessibility_next and self.accessibility.is_available():
            self._prefer_accessibility_next = False
            ax_res = await self.accessibility.execute(screen_item)
            if ax_res.ok:
                return ax_res

        # DRIVE 模式：使用真实键鼠（带完整图像坐标系还原、桌面预期坐标与接管防护）
        full_params = mapper.map_action_params_to_full_image(item.params)
        full_item = ScheduledAction(
            action=item.action,
            params=full_params,
            generation=item.generation,
            reason=item.reason,
            executor_hint=item.executor_hint,
            requires_physical=item.requires_physical,
            is_partial_preview=item.is_partial_preview,
            window=item.window,
            metadata=dict(item.metadata, screen_x=screen_params.get("x"), screen_y=screen_params.get("y")),
        )
        if "x" in screen_params and "y" in screen_params:
            self.session.emit_overlay(
                OverlayCommand(
                    kind="cursor_click" if item.action in ("click", "double") else "cursor_move",
                    payload={
                        "x": int(screen_params["x"]),
                        "y": int(screen_params["y"]),
                        "label": item.reason,
                        "coord_space": "screen",
                    },
                    ttl_ms=1500,
                    generation=item.generation,
                )
            )
        return await self.physical.execute(
            full_item,
            image=af.full_image or af.image,
            window=af.window,
            cancelled=lambda: not self.session.is_generation_current(item.generation),
        )
