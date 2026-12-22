"""Skydive 实时快速命令与流式快路径执行 Mixin。

拆分自 modules/desktop_pet/skydive_runtime/orchestrator.py，由 SkydiveOrchestrator 继承。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

from modules.desktop_pet.skydive_runtime.fast_path import FastCommand
from modules.desktop_pet.skydive_runtime.frame_buffer import ActionSnapshot
from modules.desktop_pet.skydive_runtime.kv_memory import (
    KVScreenFrame,
    annotate_pointer_marker,
)
from modules.desktop_pet.skydive_runtime.planner import PlanStep
from modules.desktop_pet.skydive_runtime.scheduler import ExecutionResult, ScheduledAction
from modules.desktop_pet.skydive_runtime.session import (
    ControlMode,
    OverlayCommand,
    SessionState,
)
from modules.desktop_pet.skydive_runtime.verifier import VerificationReport
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame, WatchConfig
from utils.logger import setup_logger

logger = setup_logger("skydive_orchestrator")


class SkydiveFastExecutorMixin:
    """本地零模型快速指令与 Fast SSE 流式并发分发执行能力。"""

    async def _apply_fast_command(self, fast: FastCommand, *, auto_execute: bool = True) -> Dict[str, Any]:
        """执行本地零模型即时指令（控制类瞬时执行；输入类统一经过隐私、区域、高风险与审批守卫）。"""
        if fast.kind == "stop":
            self.voice.interrupt_all("fast_stop")
            self.stop("fast_stop")
            return {"status": "stopped", "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "pause":
            self.pause_session("fast_pause")
            self.voice.speak_feedback("好的，先暂停。")
            return {"status": "paused", "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "resume":
            gen = self.resume_session()
            self.voice.speak_feedback("好的，继续。")
            return {"status": "resumed", "generation": gen, "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "clear_overlay":
            self.session.emit_overlay(OverlayCommand(kind="clear", ttl_ms=0, generation=self.session.generation))
            return {"status": "overlay_cleared", "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "switch_guide":
            gen = self.session.set_mode(ControlMode.GUIDE)
            self.takeover.stop()
            self.voice.speak_feedback("已切换到引导模式，只指给你看不点击。")
            return {"status": "mode_guide", "generation": gen, "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "watch":
            self.vision.start_watch(WatchConfig(goal=fast.params.get("goal") or self.session.goal))
            self.voice.speak_feedback("好的，我帮你盯着这个画面，有变化就告诉你。")
            return {"status": "watching", "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind == "recall":
            mem = self.frame_buffer.summary_context()
            return {"status": "recalled", "memory": mem, "fast_path": True, "latency_ms": fast.latency_ms}

        if fast.kind in ("scroll", "press"):
            # P0-02：快速输入指令只跳过模型推理，绝不绕过步数上限、隐私、区域、高风险与手动审批！
            if self.session.step_count >= self.session.max_steps:
                self.session.stop("max_steps_reached")
                return {"status": "finished", "reason": "已达到最大任务步数上限", "fast_path": True}

            # 推进世代号隔离并发任务，防止旧规划与快速输入共享同一 _last_action_frame 产生竞态
            gen = self.session.bump_generation(f"fast:{fast.kind}")
            af = await self.vision.capture_action_frame()
            if af is None:
                blocked = self.vision.last_blocked_verdict
                if blocked is not None and not blocked.allowed:
                    self.session.record_audit(
                        action=fast.kind,
                        executor="privacy_guard",
                        status="rejected",
                        reason=blocked.message,
                    )
                    return {"status": "blocked", "code": blocked.code, "reason": blocked.message, "fast_path": True}
                return {"status": "failed", "reason": "无法获取当前屏幕", "fast_path": True}
            if not self.session.is_generation_current(gen):
                return {"status": "cancelled", "reason": "interrupted_during_capture", "fast_path": True}

            self._last_action_frame = af
            params = dict(fast.params)
            if fast.kind == "scroll":
                params.setdefault("x", af.image.width // 2)
                params.setdefault("y", af.image.height // 2)

            mapper = self._make_coord_mapper(af)
            full_params = mapper.map_action_params_to_full_image(params)
            verdict = self.privacy.check_all(
                window=af.window,
                action=fast.kind,
                params=full_params,
                reason=fast.reason,
                image_size=af.full_image_size,
            )
            if not verdict.allowed:
                self.session.record_audit(
                    action=fast.kind,
                    executor="privacy_guard",
                    status="rejected",
                    reason=verdict.message,
                    window=str(af.window[0] or ""),
                )
                return {"status": "blocked", "code": verdict.code, "reason": verdict.message, "fast_path": True}

            # 回车键在可能提交表单/发消息的场景下，若关闭自动执行或命中高风险则必须等待确认
            if verdict.requires_confirmation or not auto_execute:
                token = self.session.set_pending_approval(
                    {"action": fast.kind, "params": params, "reason": fast.reason},
                    risk_reason=verdict.message or "自动执行已关闭，等待用户确认",
                    proposal_frame=af,
                )
                return {
                    "status": "waiting_approval",
                    "approval": token,
                    "tier": "local_fast",
                    "action": fast.kind,
                    "params": params,
                    "reason": fast.reason,
                    "risk_reason": verdict.message or "等待用户确认",
                    "fast_path": True,
                    "latency_ms": fast.latency_ms,
                }

            step = PlanStep(
                tier="local_fast",
                action=fast.kind,
                params=params,
                reason=fast.reason,
                expected_effect=f"快速执行 {fast.kind}",
                fast_command=fast,
            )
            res = await self._execute_and_verify(step, af, gen)
            res["fast_path"] = True
            res["latency_ms"] = fast.latency_ms
            return res

        return {"status": "ignored", "fast_path": True}

    async def _run_streaming_fast_step(
        self,
        *,
        af: ActionFrame,
        gen: int,
        plan_goal: str,
        auto_execute: bool,
        thinking_frames: List[KVScreenFrame],
    ) -> Optional[Dict[str, Any]]:
        """移植自 MiniSkydive：Fast SSE 流式边生成边分发给并发 executor_worker 执行，无需等整条回复结束。"""
        mapper = self._make_coord_mapper(af)
        queue: asyncio.Queue[Optional[PlanStep]] = asyncio.Queue()
        executed_steps: List[Tuple[PlanStep, ExecutionResult]] = []
        terminal_result: Optional[Dict[str, Any]] = None
        stop_dispatch = asyncio.Event()
        producer_error: Optional[BaseException] = None
        new_think_frames: List[KVScreenFrame] = []
        think_task = asyncio.create_task(
            self._record_frames_during_think(af, gen=gen, collected=new_think_frames)
        )

        async def _producer() -> None:
            nonlocal producer_error
            try:
                async for s in self.planner.stream_fast_plan(
                    goal=plan_goal,
                    action_image=af.image,
                    kv_memory=self.kv_memory,
                    history=list(self.session._history),
                    memory_context=self.frame_buffer.summary_context(),
                    last_verification=self._last_verification,
                    window=af.window,
                    thinking_frames=thinking_frames,
                ):
                    if stop_dispatch.is_set() or not self.session.is_generation_current(gen):
                        break
                    await queue.put(s)
            except BaseException as exc:
                producer_error = exc
            finally:
                await queue.put(None)

        async def _executor_worker() -> None:
            nonlocal terminal_result
            while True:
                step = await queue.get()
                if step is None:
                    break
                if stop_dispatch.is_set():
                    continue
                if not self.session.is_generation_current(gen):
                    terminal_result = {"status": "cancelled", "reason": "interrupted_during_planning"}
                    stop_dispatch.set()
                    continue

                self.rolling_context.record_event("plan", f"{step.action} ({step.reason})"[:160])

                if step.action == "wait":
                    self._consecutive_waits += 1
                    max_wait_s = max(0.5, min(30.0, float(step.params.get("max_wait_s", 5.0) or 5.0)))
                    until_change = bool(step.params.get("until_change", True))
                    self.session.state = SessionState.OBSERVING
                    self.vision.set_pace("active" if until_change else "idle")
                    wait_info = (
                        await self.vision.wait_for_change(timeout_s=max_wait_s)
                        if until_change
                        else {"changed": False, "waited_s": round(max_wait_s, 3), "score": 0.0}
                    )
                    if not until_change:
                        await asyncio.sleep(max_wait_s)
                    terminal_result = {
                        "status": "waiting",
                        "ok": True,
                        "tier": step.tier,
                        "action": "wait",
                        "reason": step.reason,
                        "wait": wait_info,
                        "model_meta": step.model_meta,
                    }
                    stop_dispatch.set()
                    continue

                if step.action in ("tool", "call_tool"):
                    proposal_af = af
                    if executed_steps:
                        refreshed_af, _ = await self._capture_post_action_frame(af, gen=gen)
                        if refreshed_af is not None:
                            proposal_af = refreshed_af
                    terminal_result = await self._gate_and_execute_tool_step(
                        step,
                        proposal_af,
                        gen,
                        auto_execute=auto_execute,
                    )
                    stop_dispatch.set()
                    continue

                if step.action == "escalate":
                    self.session.state = SessionState.PLANNING
                    self.session.emit_event("escalated", {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
                    terminal_result = {"status": "escalated", "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}
                    stop_dispatch.set()
                    continue

                if step.action in ("done", "ask"):
                    self.session.state = SessionState.OBSERVING
                    self._record_chat_summary("assistant", step.reason, source="skydive", update_last_reply=True)
                    self.voice.speak_feedback(step.reason)
                    self.session.emit_event(step.action, {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
                    terminal_result = {"status": step.action, "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}
                    stop_dispatch.set()
                    continue

                if self.session.step_count >= self.session.max_steps:
                    self.session.stop("max_steps_reached")
                    terminal_result = {"status": "finished", "reason": "已达到最大任务步数上限"}
                    stop_dispatch.set()
                    continue

                full_params = mapper.map_action_params_to_full_image(step.params)
                target_window_for_check = (
                    (str(step.params.get("app") or "").strip(), "")
                    if step.action == "focus_app"
                    else af.window
                )
                verdict = self.privacy.check_all(
                    window=target_window_for_check,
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
                    terminal_result = {"status": "blocked", "code": verdict.code, "reason": verdict.message}
                    stop_dispatch.set()
                    continue

                needs_confirm = verdict.requires_confirmation or (
                    not auto_execute and self.session.mode in (ControlMode.BACKGROUND, ControlMode.DRIVE)
                )
                if needs_confirm:
                    # 若同一流式回复里前面已执行了若干动作（如先 click + type 再 press enter），
                    # 必须重新抓取执行后的最新画面作为审批基准帧，否则用户点击批准时会误判 FRAME_CHANGED
                    proposal_af = af
                    if executed_steps:
                        refreshed_af, _ = await self._capture_post_action_frame(af, gen=gen)
                        if refreshed_af is not None:
                            proposal_af = refreshed_af
                    token = self.session.set_pending_approval(
                        {"action": step.action, "params": step.params, "reason": step.reason},
                        risk_reason=verdict.message or "等待用户确认",
                        proposal_frame=proposal_af,
                    )
                    terminal_result = {
                        "status": "waiting_approval",
                        "approval": token,
                        "tier": step.tier,
                        "action": step.action,
                        "params": step.params,
                        "reason": step.reason,
                        "risk_reason": verdict.message,
                        "model_meta": step.model_meta,
                    }
                    stop_dispatch.set()
                    continue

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
                exec_res = await self.scheduler.execute_one(item)
                executed_steps.append((step, exec_res))
                if not exec_res.ok:
                    terminal_result = {
                        "status": exec_res.status,
                        "ok": False,
                        "executor": exec_res.executor,
                        "reason": exec_res.message,
                    }
                    stop_dispatch.set()
                    continue
                self._record_action_signature(step.action, step.params)
                if self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN):
                    self.voice.speak_feedback(step.reason)
                    terminal_result = {
                        "status": "executed",
                        "ok": True,
                        "tier": step.tier,
                        "executor": exec_res.executor,
                        "action": step.action,
                        "params": step.params,
                        "reason": step.reason,
                        "model_meta": step.model_meta,
                    }
                    stop_dispatch.set()

        try:
            await asyncio.wait_for(asyncio.gather(_producer(), _executor_worker()), timeout=self.plan_timeout_s)
        except TimeoutError:
            self.session.state = SessionState.OBSERVING
            return {"status": "failed", "code": "PLAN_TIMEOUT", "reason": "视觉模型流式规划超时，已中止"}
        finally:
            think_task.cancel()
            try:
                await think_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug("[_run_streaming_fast_step] 忽略 (asyncio.CancelledError, Exception): %s", _exc)
            if new_think_frames:
                self._pending_thinking_frames = new_think_frames[-self.max_thinking_frames :]

        if producer_error is not None and not executed_steps and terminal_result is None:
            logger.warning(
                f"[SkydiveOrchestrator] 流式快路径未吐出动作，回退常规 plan_next: "
                f"{type(producer_error).__name__}: {str(producer_error)[:200]}"
            )
            return None

        if executed_steps:
            last_step, last_res = executed_steps[-1]
            if self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN):
                if terminal_result is not None:
                    terminal_result["streamed_count"] = len(executed_steps)
                    return terminal_result
            after_af, fresh_meta = await self._capture_post_action_frame(
                af,
                gen=gen,
                action=last_step.action,
                params=last_step.params,
            )
            verification: Optional[VerificationReport] = None
            if after_af is not None:
                self._last_action_frame = after_af
                verification = self.verifier.verify(
                    action=last_step.action,
                    params=last_step.params,
                    before_image=af.image,
                    after_image=after_af.image,
                    before_window=af.window,
                    after_window=after_af.window,
                    executor=last_res.executor,
                    expected_effect=last_step.expected_effect,
                )
                self._last_verification = verification
                post_img_for_memory = after_af.image
                if last_step.action in ("click", "double", "scroll", "move") and "x" in last_step.params and "y" in last_step.params:
                    post_img_for_memory = annotate_pointer_marker(after_af.image, last_step.params["x"], last_step.params["y"])
                self.rolling_context.record_frame(
                    post_img_for_memory,
                    window=after_af.window,
                    timestamp=after_af.timestamp,
                    summary=f"post:{last_step.action} ({'ok' if verification.verified else 'unverified'})",
                )
                import io as _io
                _mbuf = _io.BytesIO()
                post_img_for_memory.convert("RGB").save(_mbuf, format="JPEG", quality=70)
                _post_frame = KVScreenFrame(
                    jpeg_bytes=_mbuf.getvalue(),
                    width=post_img_for_memory.width,
                    height=post_img_for_memory.height,
                    seq=self.kv_memory.next_seq(),
                    ts=after_af.timestamp,
                    app=str(after_af.window[0] or ""),
                    title=str(after_af.window[1] or ""),
                )
                try:
                    self.history_store.save_frame(_post_frame, label=f"post_{last_step.action}")
                    for s, er in executed_steps:
                        self.history_store.log_action(
                            self.session.step_count,
                            action=s.action,
                            params=s.params,
                            reason=s.reason,
                            ok=er.ok,
                            executor=er.executor,
                            elapsed_ms=float((s.model_meta or {}).get("elapsed_ms") or 0.0),
                            ttft_ms=(s.model_meta or {}).get("ttft_ms"),
                            detail=er.message,
                        )
                except (OSError, ValueError, RuntimeError) as _exc:
                    logger.warning("[_run_streaming_fast_step] 写入动作历史失败: %s", _exc)
                self.kv_memory.append_user(
                    f"[MODE: FAST_ACTION] post-action after {len(executed_steps)} streamed action(s) (last={last_step.action}): verified={verification.verified}",
                    frame=_post_frame,
                    tag=f"post_{last_step.action}",
                )
                self.kv_memory.append_assistant(f"{last_step.action}: {last_step.reason}", tag=f"act_{last_step.action}")
                self.kv_memory.prune_old_images(keep_recent_frames=2)
                self.frame_buffer.record_action_snapshot(
                    ActionSnapshot(
                        timestamp=time.time(),
                        action=last_step.action,
                        params=last_step.params,
                        verified=verification.verified,
                        summary=verification.reason,
                    )
                )
            for s, er in executed_steps:
                self.session.emit_event(
                    "step_completed",
                    {
                        "action": s.action,
                        "params": s.params,
                        "executor": er.executor,
                        "tier": s.tier,
                        "model_meta": s.model_meta,
                        "verification": verification.to_dict() if (verification and s is last_step) else None,
                    },
                )
            if terminal_result is not None:
                terminal_result["streamed_actions"] = [s.action for s, _ in executed_steps]
                terminal_result["post_action_wait"] = fresh_meta
                return terminal_result
            return {
                "status": "executed",
                "ok": True,
                "tier": last_step.tier,
                "executor": last_res.executor,
                "action": last_step.action,
                "params": last_step.params,
                "reason": last_step.reason,
                "model_meta": last_step.model_meta,
                "streamed_actions": [s.action for s, _ in executed_steps],
                "streamed_count": len(executed_steps),
                "post_action_wait": fresh_meta,
                "verification": verification.to_dict() if verification else None,
            }

        return terminal_result
