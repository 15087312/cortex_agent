"""Skydive 动作审批、执行验证与多通道执行器分发 Mixin。

拆分自 modules/desktop_pet/skydive_runtime/orchestrator.py，由 SkydiveOrchestrator 继承。
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, Optional, Tuple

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

    if TYPE_CHECKING:
        auto_execute_default: bool
        capture_timeout_s: float
        cursor_click_anim_s: float
        _last_verification: Optional[VerificationReport]
        frame_buffer: Any
        history_store: Any
        kv_memory: Any
        physical: Any
        privacy: Any
        rolling_context: Any
        scheduler: Any
        session: Any
        state_manager: Any
        verifier: Any
        vision: Any
        voice: Any
        async def _capture_post_action_frame(self, *args: Any, **kwargs: Any) -> Any: ...
        async def _execute_tool_step(self, step: PlanStep, gen: int, **kwargs: Any) -> Dict[str, Any]: ...
        def _launch_goal_loop(self, gen: int, *, auto_execute: bool = True) -> Optional[asyncio.Task[Any]]: ...
        def _make_coord_mapper(self, af: ActionFrame) -> Any: ...
        def _record_action_signature(self, action: str, params: Dict[str, Any]) -> None: ...

    def _build_scheduled_action(
        self,
        step: PlanStep,
        af: ActionFrame,
        gen: int,
        *,
        command_id: Optional[str] = None,
    ) -> Tuple[ScheduledAction, Dict[str, Any]]:
        """构造统一坐标映射后的 ScheduledAction 及屏幕坐标元数据。"""
        mapper = self._make_coord_mapper(af)
        sm = getattr(self, "state_manager", None)
        metadata: Dict[str, Any] = {
            "target_window": af.window,
            "region_offset": af.region_offset,
            "full_image_size": af.full_image_size,
            "model_meta": dict(step.model_meta),
            "focus_generation": sm.focus_generation if sm is not None else None,
            "action_frame": af,
        }
        if command_id:
            metadata["command_id"] = command_id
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
            requires_physical=(self.session.mode in (ControlMode.DRIVE, ControlMode.BACKGROUND)),
            window=str(af.window[0] or ""),
            metadata=metadata,
        )
        return item, metadata

    async def authorize_and_dispatch(
        self,
        step: PlanStep,
        af: ActionFrame,
        gen: int,
        *,
        auto_execute: bool = True,
        approved: bool = False,
        defer_post_verify: bool = False,
        emit_approval_overlay: bool = False,
        refresh_proposal_frame: Optional[Callable[[], Awaitable[Optional[ActionFrame]]]] = None,
        pre_dispatch_check: Optional[Callable[[], Awaitable[Optional[Dict[str, Any]]]]] = None,
        command_id: Optional[str] = None,
        batch_seq: Optional[int] = None,
        frame_seq: Optional[int] = None,
        display_generation: Optional[int] = None,
        config: Optional[Dict[str, Any]] = None,
        source_tag: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Skydive 单一动作授权与派发网关：统一覆盖 generation、max_steps、隐私/坐标校验、审批与执行。"""
        cs = getattr(self, "command_stream", None)

        def _finish_cmd(ok: bool, status: str, error: str = "") -> None:
            if cs is not None and command_id:
                cs.finish_execution(command_id, ok=ok, status=status, error=error)

        if not self.session.is_generation_current(gen):
            _finish_cmd(False, "cancelled", "stale_generation")
            return {"status": "cancelled", "ok": False, "executor": "auth_gateway", "reason": "stale_generation"}

        if self.session.step_count >= self.session.max_steps:
            self.session.stop("max_steps_reached")
            _finish_cmd(False, "cancelled", "max_steps_reached")
            return {"status": "finished", "reason": "已达到最大任务步数上限"}

        mapper = self._make_coord_mapper(af)
        full_params = mapper.map_action_params_to_full_image(step.params)
        verdict = self.privacy.check_all(
            window=af.window,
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
            _finish_cmd(False, "cancelled", verdict.message)
            return {"status": "blocked", "code": verdict.code, "reason": verdict.message}

        is_tool = step.action in ("tool", "call_tool")
        tool_name = str(step.params.get("tool") or step.params.get("name") or "").strip() if is_tool else ""

        if not approved:
            auto_approve_risk = bool(getattr(self, "auto_approve_risk", False))
            if is_tool:
                needs_confirm = (
                    (verdict.requires_confirmation and not auto_approve_risk)
                    or (not auto_execute and self.session.mode in (ControlMode.BACKGROUND, ControlMode.DRIVE))
                    or (self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN) and tool_name != "sleep")
                )
            elif source_tag == "fast_path":
                needs_confirm = (verdict.requires_confirmation and not auto_approve_risk) or (not auto_execute)
            else:
                needs_confirm = (verdict.requires_confirmation and not auto_approve_risk) or (
                    not auto_execute and self.session.mode in (ControlMode.BACKGROUND, ControlMode.DRIVE)
                )

            if needs_confirm:
                proposal_af = af
                if refresh_proposal_frame is not None:
                    refreshed_af = await refresh_proposal_frame()
                    if not self.session.is_generation_current(gen):
                        _finish_cmd(False, "cancelled", "interrupted_before_approval")
                        return {"status": "cancelled", "reason": "interrupted_before_approval"}
                    if refreshed_af is not None:
                        proposal_af = refreshed_af
                default_risk = (
                    f"调用工具 {tool_name or step.action} 等待用户确认"
                    if is_tool
                    else ("自动执行已关闭，等待用户确认" if source_tag == "fast_path" else "等待用户确认")
                )
                token = self.session.set_pending_approval(
                    {"action": step.action, "params": step.params, "reason": step.reason},
                    risk_reason=verdict.message or default_risk,
                    proposal_frame=proposal_af,
                )
                if emit_approval_overlay and "x" in step.params and "y" in step.params:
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
                _finish_cmd(False, "cancelled", "waiting_approval")
                waiting: Dict[str, Any] = {
                    "status": "waiting_approval",
                    "approval": token,
                    "tier": step.tier,
                    "action": step.action,
                    "params": step.params,
                    "reason": step.reason,
                    "risk_reason": verdict.message or ("等待用户确认" if (is_tool or source_tag == "fast_path") else ""),
                    "model_meta": step.model_meta,
                }
                if is_tool:
                    waiting["tool"] = tool_name
                return waiting

        if pre_dispatch_check is not None:
            short_circuit = await pre_dispatch_check()
            if short_circuit is not None:
                return short_circuit

        if not self.session.is_generation_current(gen):
            _finish_cmd(False, "cancelled", "stale_generation_before_dispatch")
            return {"status": "cancelled", "ok": False, "executor": "auth_gateway", "reason": "stale_generation_before_dispatch"}

        if is_tool:
            res = await self._execute_tool_step(step, gen, config=config)
            _finish_cmd(bool(res.get("ok")), str(res.get("status") or ""), str(res.get("reason") or ""))
            return res

        if defer_post_verify:
            item, _metadata = self._build_scheduled_action(step, af, gen, command_id=command_id)
            if cs is not None and command_id:
                fence_res = cs.begin_execution(
                    command_id,
                    batch_seq=int(batch_seq or 0),
                    command={"action": step.action, "reason": step.reason, **dict(step.params or {})},
                    frame_seq=frame_seq,
                    display_generation=display_generation,
                )
                if fence_res is not None:
                    self.session.emit_event("command_cancelled", fence_res.to_payload())
                    return {
                        "status": "cancelled",
                        "ok": False,
                        "executor": "display_fence",
                        "reason": fence_res.error,
                    }
            exec_res = await self.scheduler.execute_one(item)
            _finish_cmd(
                exec_res.ok,
                "executed" if exec_res.ok else exec_res.status,
                "" if exec_res.ok else exec_res.message,
            )
            return {
                "status": "executed" if exec_res.ok else exec_res.status,
                "ok": exec_res.ok,
                "executor": exec_res.executor,
                "reason": exec_res.message,
                "_exec_result": exec_res,
            }

        res = await self._execute_and_verify(step, af, gen)
        _finish_cmd(bool(res.get("ok")), str(res.get("status") or ""), str(res.get("reason") or ""))
        return res

    async def approve_pending(self, token: str, *, continue_loop: bool = False) -> Dict[str, Any]:
        """用户二次确认提案后执行：强制重新采集最新帧并交由 authorize_and_dispatch 复核隐私与执行。"""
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

        # P0-04：绝不直接复用旧帧！强制重新拉取最新画面（带超时保护）
        cap_timeout = float(getattr(self, "capture_timeout_s", 5.0) or 5.0)
        try:
            fresh_af = await asyncio.wait_for(self.vision.capture_action_frame(), timeout=cap_timeout)
        except TimeoutError:
            return {"status": "failed", "code": "CAPTURE_TIMEOUT", "reason": "获取最新画面超时，已取消执行"}
        if not self.session.is_generation_current(pending["generation"]):
            return {"status": "cancelled", "reason": "interrupted_during_approval_capture"}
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

        async def _verify_approval_frame() -> Optional[Dict[str, Any]]:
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
            return None

        res = await self.authorize_and_dispatch(
            step,
            fresh_af,
            pending["generation"],
            auto_execute=True,
            approved=True,
            pre_dispatch_check=_verify_approval_frame,
            source_tag="approval",
        )
        if continue_loop and res.get("ok") and self.session.is_generation_current(pending["generation"]):
            self._launch_goal_loop(pending["generation"], auto_execute=self.auto_execute_default)
        return res

    async def _execute_and_verify(self, step: PlanStep, af: ActionFrame, gen: int) -> Dict[str, Any]:
        item, metadata = self._build_scheduled_action(step, af, gen)
        exec_started_at = time.monotonic()
        res = await self.scheduler.execute_one(item)
        if not res.ok:
            try:
                self.history_store.log_action(
                    self.session.step_count,
                    action=step.action,
                    params=step.params,
                    reason=step.reason,
                    ok=False,
                    executor=res.executor,
                    elapsed_ms=float((step.model_meta or {}).get("elapsed_ms") or 0.0),
                    ttft_ms=(step.model_meta or {}).get("ttft_ms"),
                    detail=res.message,
                )
            except (OSError, ValueError, RuntimeError) as _exc:
                logger.warning("[_execute_and_verify] 写入失败动作历史失败: %s", _exc)
            self.kv_memory.append_user(
                f"[ACTION_NOT_EXECUTED] {step.action} ({res.status}/{res.executor}): {res.message}",
                frame=None,
                tag=f"skip_{step.action}",
            )
            self.kv_memory.append_assistant("Understood — I will re-observe the current screen.", tag=f"ack_skip_{step.action}")
            return {
                "status": res.status,
                "ok": False,
                "executor": res.executor,
                "reason": res.message,
            }

        # 消费非流式步骤的 todo_meta（完成项标记与动态重排）
        replan_override: Optional[Dict[str, Any]] = None
        _tmeta = (step.model_meta or {}).get("todo_meta") if isinstance(step.model_meta, dict) else None
        if isinstance(_tmeta, dict):
            if _tmeta.get("done_steps"):
                _mark = getattr(self, "_mark_checklist_done", None)
                if callable(_mark):
                    _mark(_tmeta["done_steps"])
            if _tmeta.get("replan_todo"):
                replan_override = {
                    "status": "replan_todo",
                    "ok": True,
                    "tier": step.tier,
                    "reason": step.reason,
                    "steps": list(_tmeta.get("todo_steps") or []),
                    "model_meta": step.model_meta,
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
            assert verification is not None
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
        if replan_override is not None:
            replan_override["verification"] = verification.to_dict() if verification else None
            replan_override["post_action_wait"] = fresh_meta
            return replan_override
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
        """统一坐标映射后直接通过真实鼠标/键盘执行器执行（可叠加虚拟光标提示动画）。"""
        bound_af = item.metadata.get("action_frame") if isinstance(item.metadata, dict) else None
        af = bound_af if bound_af is not None else self._last_action_frame
        if af is None:
            return ExecutionResult(ok=False, status="failed", executor="none", message="缺少当前精确画面")

        mapper = self._make_coord_mapper(af)
        screen_params = mapper.map_action_params_to_screen(item.params)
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
            metadata={
                **item.metadata,
                **({"screen_x": screen_params["x"], "screen_y": screen_params["y"]} if "x" in screen_params and "y" in screen_params else {}),
                **({"screen_end_x": screen_params["end_x"], "screen_end_y": screen_params["end_y"]} if "end_x" in screen_params and "end_y" in screen_params else {}),
            },
        )
        if item.requires_physical:
            sm = getattr(self, "state_manager", None)
            live_fn = getattr(self.vision, "get_live_window", None)
            live_window = live_fn() if callable(live_fn) else None
            if sm is not None:
                ok, code, reason = sm.validate_pre_action(
                    expected_window=af.window,
                    expected_focus_gen=item.metadata.get("focus_generation"),
                    current_window=live_window,
                    frame_ts=af.timestamp,
                )
                if not ok:
                    self.session.record_audit(
                        action=item.action,
                        executor="focus_guard",
                        status="cancelled",
                        reason=f"[{code}] {reason}",
                        window=str((live_window or af.window)[0] or ""),
                    )
                    return ExecutionResult(
                        ok=False,
                        status="cancelled",
                        executor="focus_guard",
                        message=f"[{code}] {reason}",
                    )
            if getattr(self, "privacy", None) is not None:
                if live_window is None:
                    self.session.record_audit(
                        action=item.action,
                        executor="focus_guard",
                        status="cancelled",
                        reason="[LIVE_WINDOW_UNVERIFIED] 无法读取实时前台窗口，已 fail-closed 拒绝执行物理动作",
                        window=str(af.window[0] or ""),
                    )
                    return ExecutionResult(
                        ok=False,
                        status="cancelled",
                        executor="focus_guard",
                        message="[LIVE_WINDOW_UNVERIFIED] 无法读取实时前台窗口，已 fail-closed 拒绝执行物理动作",
                    )
                win_v = self.privacy.check_window(live_window)
                if not win_v.allowed:
                    self.session.record_audit(
                        action=item.action,
                        executor="privacy_guard",
                        status="rejected",
                        reason=win_v.message,
                        window=str(live_window[0] or ""),
                    )
                    return ExecutionResult(
                        ok=False,
                        status="blocked",
                        executor="privacy_guard",
                        message=win_v.message,
                    )
        if "x" in screen_params and "y" in screen_params:
            import math as _math
            sx_raw, sy_raw = screen_params["x"], screen_params["y"]
            try:
                if isinstance(sx_raw, bool) or isinstance(sy_raw, bool):
                    raise ValueError("bool coordinate")
                sxf, syf = float(sx_raw), float(sy_raw)
                if not (_math.isfinite(sxf) and _math.isfinite(syf)):
                    raise ValueError("non-finite coordinate")
                sx_i, sy_i = int(round(sxf)), int(round(syf))
            except (TypeError, ValueError, OverflowError):
                return ExecutionResult(
                    ok=False,
                    status="cancelled",
                    executor="coord_guard",
                    message="[INVALID_COORDS] 屏幕坐标非法（非有限数值或类型错误），已拒绝执行",
                )
            is_click = item.action in ("click", "double")
            glide_dur = (
                round(min(0.18, max(0.04, self.cursor_click_anim_s)), 3)
                if self.cursor_click_anim_s > 0
                else 0.0
            )
            self.session.emit_overlay(
                OverlayCommand(
                    kind="cursor_click" if is_click else "cursor_move",
                    payload={
                        "x": sx_i,
                        "y": sy_i,
                        "label": item.reason,
                        "duration": glide_dur,
                        "clicks": 2 if item.action == "double" else 1,
                        "glide_then_click": glide_dur > 0,
                        "coord_space": "screen",
                    },
                    ttl_ms=2200,
                    generation=item.generation,
                )
            )
            if is_click and self.cursor_click_anim_s > 0:
                await asyncio.sleep(self.cursor_click_anim_s)
                if not self.session.is_generation_current(item.generation):
                    return ExecutionResult(ok=False, status="cancelled", executor="physical", message="虚拟光标点击动画期间被打断")
        held = getattr(self, "held_inputs", None)
        held_buttons: list[str] = []
        held_mods: list[str] = []
        if held is not None:
            if item.action == "drag":
                held.press_button("left")
                held_buttons.append("left")
            elif item.action == "hotkey":
                for raw_k in item.params.get("keys") or []:
                    nk = str(raw_k).strip().lower()
                    if nk in ("command", "cmd", "super"):
                        norm_mod = "command"
                    elif nk in ("control", "ctrl"):
                        norm_mod = "ctrl"
                    elif nk in ("option", "alt"):
                        norm_mod = "alt"
                    elif nk == "shift":
                        norm_mod = "shift"
                    else:
                        continue
                    held.press_modifier(norm_mod)
                    held_mods.append(norm_mod)

        try:
            res = await self.physical.execute(
                full_item,
                image=af.full_image or af.image,
                window=af.window,
                cancelled=lambda: not self.session.is_generation_current(item.generation),
            )
        except BaseException:
            if held is not None and (held_buttons or held_mods):
                rel = getattr(self, "_release_held_inputs_with_nack", None)
                if callable(rel):
                    rel(f"exception_during_{item.action}")
                else:
                    from modules.desktop_pet.skydive_runtime.takeover import release_specific_inputs
                    held.release_all(release_fn=release_specific_inputs)
            raise

        if held is not None and (held_buttons or held_mods):
            if res.ok:
                for btn in held_buttons:
                    held.release_button(btn)
                for mod in held_mods:
                    held.release_modifier(mod)
            else:
                rel = getattr(self, "_release_held_inputs_with_nack", None)
                if callable(rel):
                    rel(f"{res.status}_during_{item.action}")
                else:
                    from modules.desktop_pet.skydive_runtime.takeover import release_specific_inputs
                    held.release_all(release_fn=release_specific_inputs)
        return res
