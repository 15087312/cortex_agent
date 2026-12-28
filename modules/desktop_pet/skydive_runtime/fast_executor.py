"""Skydive 实时快速命令与流式快路径执行 Mixin。

拆分自 modules/desktop_pet/skydive_runtime/orchestrator.py，由 SkydiveOrchestrator 继承。
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from PIL import ImageChops, ImageStat

from modules.desktop_pet.skydive_runtime.command_stream import (
    CommandStageTiming,
    CommandUpdate,
    now_ms,
)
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

    if TYPE_CHECKING:
        _cmd_batch_seq: int
        _consecutive_waits: int
        _last_verification: Optional[VerificationReport]
        command_stream: Any
        frame_buffer: Any
        frame_fence: Any
        history_store: Any
        kv_memory: Any
        max_thinking_frames: int
        plan_timeout_s: float
        planner: Any
        privacy: Any
        rolling_context: Any
        scheduler: Any
        session: Any
        state_manager: Any
        takeover: Any
        verifier: Any
        vision: Any
        voice: Any
        def _handle_show_dialog_step(self, step: PlanStep) -> Dict[str, Any]: ...
        def _finalize_terminal_step(self, step: PlanStep, *, defer_done_notify: bool = False) -> Dict[str, Any]: ...
        async def _capture_post_action_frame(self, *args: Any, **kwargs: Any) -> Any: ...
        async def authorize_and_dispatch(self, step: PlanStep, af: ActionFrame, gen: int, **kwargs: Any) -> Dict[str, Any]: ...
        async def _gate_and_execute_tool_step(self, step: PlanStep, af: ActionFrame, gen: int, **kwargs: Any) -> Dict[str, Any]: ...
        def _make_coord_mapper(self, af: ActionFrame) -> Any: ...
        def _record_action_signature(self, action: str, params: Dict[str, Any]) -> None: ...
        def _record_chat_summary(self, *args: Any, **kwargs: Any) -> None: ...
        async def _record_frames_during_think(self, *args: Any, **kwargs: Any) -> None: ...
        def pause_session(self, reason: str = "") -> int: ...
        def resume_session(self) -> int: ...
        def stop(self, reason: str = "") -> None: ...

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

            step = PlanStep(
                tier="local_fast",
                action=fast.kind,
                params=params,
                reason=fast.reason,
                expected_effect=f"快速执行 {fast.kind}",
                fast_command=fast,
            )
            res = await self.authorize_and_dispatch(
                step,
                af,
                gen,
                auto_execute=auto_execute,
                source_tag="fast_path",
            )
            res["fast_path"] = True
            res["latency_ms"] = fast.latency_ms
            return res

        return {"status": "ignored", "fast_path": True}

    async def _stream_handle_control_step(
        self,
        step: PlanStep,
        af: ActionFrame,
        gen: int,
        *,
        executed_steps: List[Tuple[PlanStep, ExecutionResult]],
        auto_execute: bool,
        defer_done_notify: bool,
    ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """处理流式快路径中的控制类步骤（wait/tool/replan_todo/escalate/done/ask）。"""
        if step.action == "wait":
            _consume = getattr(self, "_consume_step_done_todos", None)
            if callable(_consume):
                _consume(step)
            self._consecutive_waits += 1
            max_wait_s = max(0.5, min(5.0, float(step.params.get("max_wait_s", 5.0) or 5.0)))
            until_change = bool(step.params.get("until_change", True))
            self.session.set_state(SessionState.OBSERVING)
            self.vision.set_pace("active" if until_change else "idle")
            wait_info = (
                await self.vision.wait_for_change(timeout_s=max_wait_s)
                if until_change
                else {"changed": False, "waited_s": round(max_wait_s, 3), "score": 0.0}
            )
            if not until_change:
                await asyncio.sleep(max_wait_s)
            if not self.session.is_generation_current(gen):
                return True, {"status": "cancelled", "reason": "interrupted_during_wait"}
            return True, {
                "status": "waiting",
                "ok": True,
                "tier": step.tier,
                "action": "wait",
                "reason": step.reason,
                "wait": wait_info,
                "model_meta": step.model_meta,
            }

        if step.action in ("tool", "call_tool"):
            proposal_af = af
            if executed_steps:
                refreshed_af, _ = await self._capture_post_action_frame(af, gen=gen)
                if not self.session.is_generation_current(gen):
                    return True, {"status": "cancelled", "reason": "interrupted_before_tool_gate"}
                if refreshed_af is not None:
                    proposal_af = refreshed_af
            res = await self._gate_and_execute_tool_step(
                step,
                proposal_af,
                gen,
                auto_execute=auto_execute,
            )
            return True, res

        if step.action == "replan_todo":
            self.session.set_state(SessionState.PLANNING)
            return True, {
                "status": "replan_todo",
                "tier": step.tier,
                "reason": step.reason,
                "steps": list(step.params.get("steps") or []),
                "model_meta": step.model_meta,
            }

        if step.action == "escalate":
            self.session.set_state(SessionState.PLANNING)
            self.session.emit_event("escalated", {"tier": step.tier, "reason": step.reason, "model_meta": step.model_meta})
            return True, {"status": "escalated", "tier": step.tier, "reason": step.reason, "model_meta": step.model_meta}

        if step.action == "show_dialog":
            return True, self._handle_show_dialog_step(step)

        if step.action in ("done", "ask"):
            return True, self._finalize_terminal_step(step, defer_done_notify=defer_done_notify)

        return False, None

    async def _stream_begin_and_guard(
        self,
        step: PlanStep,
        af: ActionFrame,
        *,
        executed_steps: List[Tuple[PlanStep, ExecutionResult]],
        cmd_batch_seq: int,
        cmd_id: str,
        cmd_timing: CommandStageTiming,
        cs: Any,
        fence: Any,
        anc: Any,
    ) -> Optional[Dict[str, Any]]:
        """登记 CommandStream begin/delta 并在连续动作间执行动态画面与坐标安全复查。"""
        if cs is not None:
            cs.apply(
                CommandUpdate(
                    batch_seq=cmd_batch_seq,
                    command_id=cmd_id,
                    op="begin",
                    command={"action": step.action, "reason": step.reason, **dict(step.params or {})},
                    frame_seq=anc.frame_seq if anc else None,
                    display_generation=anc.display_generation if anc else None,
                    timing=cmd_timing,
                )
            )
            if step.action == "type" and isinstance(step.params.get("text"), str) and step.params["text"]:
                cs.apply(
                    CommandUpdate(
                        batch_seq=cmd_batch_seq,
                        command_id=cmd_id,
                        op="delta",
                        delta_text=step.params["text"],
                        frame_seq=anc.frame_seq if anc else None,
                        display_generation=anc.display_generation if anc else None,
                    )
                )
        if not executed_steps:
            return None

        mid_af = await self.vision.capture_action_frame()
        if mid_af is None:
            bv = getattr(self.vision, "last_blocked_verdict", None)
            cancel_reason = (
                bv.message if bv is not None else "连续动作间无法确认当前窗口或画面被拦截，取消剩余动作"
            )
            if cs is not None:
                cs.finish_execution(cmd_id, ok=False, status="cancelled", error=cancel_reason)
            executor_name = "privacy_guard" if bv is not None else "inter_action_guard"
            self.session.record_audit(
                action=step.action,
                executor=executor_name,
                status="rejected" if bv is not None else "cancelled",
                reason=cancel_reason,
                window=str(af.window[0] or ""),
            )
            self.session.emit_event("command_cancelled", {"command_id": cmd_id, "action": step.action, "reason": cancel_reason})
            return {
                "status": "blocked" if bv is not None else "cancelled",
                "ok": False,
                "executor": executor_name,
                "reason": cancel_reason,
            }

        win_changed = mid_af.window != af.window
        diff_mean = 255.0
        local_diff = 0.0
        if mid_af.image.size == af.image.size:
            _d = ImageChops.difference(af.image.convert("RGB"), mid_af.image.convert("RGB")).convert("L")
            diff_mean = float(ImageStat.Stat(_d).mean[0])
            if "x" in step.params and "y" in step.params:
                import math as _math
                raw_x, raw_y = step.params["x"], step.params["y"]
                try:
                    if isinstance(raw_x, bool) or isinstance(raw_y, bool):
                        raise TypeError("boolean coord")
                    fx, fy = float(raw_x), float(raw_y)
                    if not (_math.isfinite(fx) and _math.isfinite(fy)):
                        raise ValueError("non-finite coord")
                    _px, _py = int(round(fx)), int(round(fy))
                except (TypeError, ValueError, OverflowError):
                    cancel_reason = "目标坐标参数非法，取消过期/异常动作"
                    if cs is not None:
                        cs.finish_execution(cmd_id, ok=False, status="cancelled", error=cancel_reason)
                    self.session.record_audit(
                        action=step.action,
                        executor="inter_action_guard",
                        status="cancelled",
                        reason=cancel_reason,
                        window=str(mid_af.window[0] or ""),
                    )
                    return {
                        "status": "cancelled",
                        "ok": False,
                        "executor": "inter_action_guard",
                        "reason": cancel_reason,
                        "_hard_stop": True,
                    }
                _x1, _y1 = max(0, _px - 64), max(0, _py - 64)
                _x2, _y2 = min(_d.width, _px + 64), min(_d.height, _py + 64)
                if _x2 > _x1 and _y2 > _y1:
                    local_diff = float(ImageStat.Stat(_d.crop((_x1, _y1, _x2, _y2))).mean[0])
        else:
            local_diff = 255.0

        _is_coordless = step.action in ("type", "press", "hotkey")
        _prev_act = executed_steps[-1][0].action
        _step_key = str(step.params.get("key") or "").strip().lower()
        _step_keys = {str(k).strip().lower() for k in (step.params.get("keys") or [])}
        _allow_dropdown_shift = not win_changed and (
            step.action == "type"
            or (step.action == "hotkey" and "a" in _step_keys)
            or (step.action == "press" and _step_key in ("enter", "return") and _prev_act == "type")
        )
        _global_thresh = 28.0 if _allow_dropdown_shift else (12.0 if _is_coordless else 15.0)
        if not (win_changed or diff_mean >= _global_thresh or local_diff >= 10.0):
            return None

        if fence is not None:
            fence.advance_display_generation("inter_action_change")
        if win_changed:
            cancel_reason = f"连续动作间窗口已切换 ({af.window} -> {mid_af.window})"
        elif local_diff >= 10.0 and diff_mean < _global_thresh:
            cancel_reason = f"连续动作间目标区域发生局部变化 (local_diff={local_diff:.1f})，取消过期动作重新规划"
        else:
            cancel_reason = f"连续动作间画面发生突变 (global={diff_mean:.1f}, local={local_diff:.1f})，取消过期动作重新规划"
        if cs is not None:
            cs.apply(CommandUpdate(batch_seq=cmd_batch_seq, command_id=cmd_id, op="cancelled", command={"reason": cancel_reason}))
        self.session.record_audit(
            action=step.action,
            executor="inter_action_guard",
            status="cancelled",
            reason=cancel_reason,
            window=str(mid_af.window[0] or ""),
        )
        self.session.emit_event("command_cancelled", {"command_id": cmd_id, "action": step.action, "reason": cancel_reason})
        self.kv_memory.append_user(f"[COMMAND_CANCELLED] {step.action}: {cancel_reason}", frame=None, tag=f"cancel_{step.action}")
        self.kv_memory.append_assistant("Understood — remaining stale actions cancelled.", tag=f"ack_cancel_{step.action}")
        return {
            "status": "cancelled",
            "ok": False,
            "executor": "inter_action_guard",
            "reason": cancel_reason,
        }

    def _stream_log_executed_history(self, executed_steps: List[Tuple[PlanStep, ExecutionResult]], *, label: str) -> None:
        try:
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
            logger.warning("[_run_streaming_fast_step] 写入%s失败: %s", label, _exc)

    async def _stream_finalize_batch(
        self,
        af: ActionFrame,
        gen: int,
        executed_steps: List[Tuple[PlanStep, ExecutionResult]],
        terminal_result: Optional[Dict[str, Any]],
        *,
        batch_seq_start: int,
        stream_timed_out: bool,
    ) -> Dict[str, Any]:
        """流式批次收尾：统一后验采帧校验、KV/历史落盘、事件分发与超时标记。"""
        last_step, last_res = executed_steps[-1]
        if self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN) and terminal_result is not None:
            terminal_result["streamed_count"] = len(executed_steps)
            return terminal_result

        verification: Optional[VerificationReport] = None
        fresh_meta: Dict[str, Any] = {}
        if not last_res.ok:
            # 最后一个流式动作未实际执行时绝不跑 verifier 或写假 post_click 帧污染下一轮上下文
            self._stream_log_executed_history(executed_steps, label="未执行动作历史")
            self.kv_memory.append_user(
                f"[ACTION_NOT_EXECUTED] {last_step.action} ({last_res.status}/{last_res.executor}): {last_res.message}",
                frame=None,
                tag=f"skip_{last_step.action}",
            )
            self.kv_memory.append_assistant("Understood — I will re-observe the current screen.", tag=f"ack_skip_{last_step.action}")
        else:
            after_af, fresh_meta = await self._capture_post_action_frame(
                af,
                gen=gen,
                action=last_step.action,
                params=last_step.params,
            )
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
                assert verification is not None
                self._last_verification = verification
                post_img = after_af.image
                if (
                    last_step.action in ("click", "double", "scroll", "move")
                    and "x" in last_step.params
                    and "y" in last_step.params
                ):
                    post_img = annotate_pointer_marker(after_af.image, last_step.params["x"], last_step.params["y"])
                self.rolling_context.record_frame(
                    post_img,
                    window=after_af.window,
                    timestamp=after_af.timestamp,
                    summary=f"post:{last_step.action} ({'ok' if verification.verified else 'unverified'})",
                )
                import io as _io
                _mbuf = _io.BytesIO()
                post_img.convert("RGB").save(_mbuf, format="JPEG", quality=70)
                _post_frame = KVScreenFrame(
                    jpeg_bytes=_mbuf.getvalue(),
                    width=post_img.width,
                    height=post_img.height,
                    seq=self.kv_memory.next_seq(),
                    ts=after_af.timestamp,
                    app=str(after_af.window[0] or ""),
                    title=str(after_af.window[1] or ""),
                )
                try:
                    self.history_store.save_frame(_post_frame, label=f"post_{last_step.action}")
                except (OSError, ValueError, RuntimeError) as _exc:
                    logger.warning("[_run_streaming_fast_step] 保存动作后画面失败: %s", _exc)
                self._stream_log_executed_history(executed_steps, label="动作历史")
                _cs = getattr(self, "command_stream", None)
                _recent_res = (
                    [r for r in _cs.recent_results(limit=max(16, len(executed_steps) + 8)) if int(r.get("batch_seq") or 0) > batch_seq_start]
                    if _cs is not None
                    else []
                )
                _bad = [r for r in _recent_res if not r.get("ok")]
                if _bad:
                    _detail = "; ".join(
                        f"{r.get('command_id')}:{r.get('action')}={r.get('status')}({str(r.get('error') or '')[:48]})"
                        for r in _bad[-2:]
                    )
                    _res_note = f" command_issues=[{_detail}]"
                elif _recent_res:
                    _res_note = f" command_ok={len(_recent_res)}"
                else:
                    _res_note = ""
                self.kv_memory.append_user(
                    f"[MODE: FAST_ACTION] post-action after {len(executed_steps)} streamed action(s) (last={last_step.action}): verified={verification.verified}{_res_note}",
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
            if er.ok:
                _tmeta = (s.model_meta or {}).get("todo_meta") if isinstance(s.model_meta, dict) else None
                if isinstance(_tmeta, dict):
                    if _tmeta.get("done_steps"):
                        _mark = getattr(self, "_mark_checklist_done", None)
                        if callable(_mark):
                            _mark(_tmeta["done_steps"])
                    if _tmeta.get("replan_todo") and terminal_result is None:
                        terminal_result = {
                            "status": "replan_todo",
                            "tier": s.tier,
                            "reason": s.reason,
                            "steps": list(_tmeta.get("todo_steps") or []),
                            "model_meta": s.model_meta,
                        }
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
            else:
                self.session.emit_event(
                    "command_cancelled" if er.status == "cancelled" else "step_failed",
                    {
                        "action": s.action,
                        "params": s.params,
                        "executor": er.executor,
                        "status": er.status,
                        "reason": er.message,
                    },
                )

        if terminal_result is not None:
            terminal_result["streamed_actions"] = [s.action for s, _ in executed_steps]
            terminal_result["post_action_wait"] = fresh_meta
            if verification is not None and "verification" not in terminal_result:
                terminal_result["verification"] = verification.to_dict()
            if stream_timed_out:
                terminal_result["timed_out"] = True
                terminal_result["timeout_reason"] = "流式快路径中途超时，已取消剩余未执行动作"
            return terminal_result

        out_res: Dict[str, Any] = {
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
        if stream_timed_out:
            out_res["timed_out"] = True
            out_res["timeout_reason"] = "流式快路径中途超时，已取消剩余未执行动作"
        return out_res

    async def _run_streaming_fast_step(
        self,
        *,
        af: ActionFrame,
        gen: int,
        plan_goal: str,
        auto_execute: bool,
        thinking_frames: List[KVScreenFrame],
        checklist_block: str = "",
        _defer_done_notify: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """移植自 MiniSkydive：Fast SSE 流式边生成边分发给并发 executor_worker 执行，无需等整条回复结束。"""
        queue: asyncio.Queue[Optional[PlanStep]] = asyncio.Queue()
        executed_steps: List[Tuple[PlanStep, ExecutionResult]] = []
        terminal_result: Optional[Dict[str, Any]] = None
        stop_dispatch = asyncio.Event()
        producer_error: Optional[BaseException] = None
        producer_task_ref: List[Optional[asyncio.Task[Any]]] = [None]
        new_think_frames: List[KVScreenFrame] = []
        think_task = asyncio.create_task(self._record_frames_during_think(af, gen=gen, collected=new_think_frames))
        batch_seq_start = getattr(self, "_cmd_batch_seq", 0)
        eff_mem_ctx = self.frame_buffer.summary_context()

        def _request_stop() -> None:
            stop_dispatch.set()
            pt = producer_task_ref[0]
            if pt is not None and not pt.done():
                pt.cancel()

        llm_t0 = time.monotonic()

        async def _producer() -> None:
            nonlocal producer_error
            from contextlib import aclosing
            try:
                jpeg_bytes = af.get_jpeg(75)
                async with aclosing(
                    self.planner.stream_fast_plan(
                        goal=plan_goal,
                        action_image=af.image,
                        kv_memory=self.kv_memory,
                        history=list(self.session._history),
                        memory_context=eff_mem_ctx,
                        last_verification=self._last_verification,
                        window=af.window,
                        thinking_frames=thinking_frames,
                        checklist_block=checklist_block,
                        jpeg_bytes=jpeg_bytes,
                    )
                ) as stream:
                    async for s in stream:
                        if stop_dispatch.is_set() or not self.session.is_generation_current(gen):
                            break
                        await queue.put(s)
            except asyncio.CancelledError:
                if not stop_dispatch.is_set():
                    raise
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
                    _request_stop()
                    continue

                self.rolling_context.record_event("plan", f"{step.action} ({step.reason})"[:160])
                handled, ctrl_res = await self._stream_handle_control_step(
                    step,
                    af,
                    gen,
                    executed_steps=executed_steps,
                    auto_execute=auto_execute,
                    defer_done_notify=_defer_done_notify,
                )
                if handled:
                    terminal_result = ctrl_res
                    _request_stop()
                    continue

                cs = getattr(self, "command_stream", None)
                fence = getattr(self, "frame_fence", None)
                anc = fence.last_anchor if fence is not None else None
                self._cmd_batch_seq = getattr(self, "_cmd_batch_seq", 0) + 1
                cmd_batch_seq = self._cmd_batch_seq
                cmd_id = f"stream_{cmd_batch_seq}"
                cmd_timing = CommandStageTiming(
                    capture_ts_ms=(af.timestamp * 1000.0 if af.timestamp else None),
                    first_token_ts_ms=now_ms(),
                )

                async def _refresh_stream_proposal() -> Optional[ActionFrame]:
                    if not executed_steps:
                        return af
                    refreshed_af, _ = await self._capture_post_action_frame(af, gen=gen)
                    return refreshed_af if refreshed_af is not None else af

                async def _pre_stream_dispatch() -> Optional[Dict[str, Any]]:
                    return await self._stream_begin_and_guard(
                        step,
                        af,
                        executed_steps=executed_steps,
                        cmd_batch_seq=cmd_batch_seq,
                        cmd_id=cmd_id,
                        cmd_timing=cmd_timing,
                        cs=cs,
                        fence=fence,
                        anc=anc,
                    )

                dispatch_res = await self.authorize_and_dispatch(
                    step,
                    af,
                    gen,
                    auto_execute=auto_execute,
                    defer_post_verify=True,
                    refresh_proposal_frame=_refresh_stream_proposal,
                    pre_dispatch_check=_pre_stream_dispatch,
                    command_id=cmd_id,
                    batch_seq=cmd_batch_seq,
                    frame_seq=anc.frame_seq if anc else None,
                    display_generation=anc.display_generation if anc else None,
                    source_tag="streaming_fast",
                )
                exec_res = dispatch_res.pop("_exec_result", None)
                if exec_res is None:
                    hard_stop = bool(dispatch_res.pop("_hard_stop", False))
                    terminal_result = dispatch_res
                    if hard_stop or dispatch_res.get("reason") == "interrupted_before_approval":
                        _request_stop()
                    else:
                        _request_stop()
                    continue
                executed_steps.append((step, exec_res))
                if not exec_res.ok:
                    terminal_result = {"status": exec_res.status, "ok": False, "executor": exec_res.executor, "reason": exec_res.message}
                    _request_stop()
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
                    _request_stop()

        producer_task = asyncio.create_task(_producer())
        producer_task_ref[0] = producer_task
        worker_task = asyncio.create_task(_executor_worker())
        outer_cancelled = False
        stream_timed_out = False
        try:
            await asyncio.wait_for(asyncio.gather(producer_task, worker_task), timeout=self.plan_timeout_s)
        except asyncio.CancelledError:
            outer_cancelled = True
            producer_task.cancel()
            worker_task.cancel()
            await asyncio.gather(producer_task, worker_task, return_exceptions=True)
            raise
        except TimeoutError:
            stream_timed_out = True
            producer_task.cancel()
            worker_task.cancel()
            await asyncio.gather(producer_task, worker_task, return_exceptions=True)
            self.session.set_state(SessionState.OBSERVING)
            if not executed_steps:
                logger.warning("[SkydiveOrchestrator] 流式快路径超时，回退常规规划重试")
                self.session.emit_event("plan_retry", {"source": "streaming_fast", "reason": "流式规划超时，自动重试"})
                return None
            timeout_msg = "流式快路径中途超时，已取消剩余未执行动作"
            logger.warning("[SkydiveOrchestrator] %s (executed=%d)", timeout_msg, len(executed_steps))
            self.session.record_audit(
                action="stream_timeout",
                executor="streaming_fast",
                status="cancelled",
                reason=timeout_msg,
                window=str(af.window[0] or ""),
            )
            self.session.emit_event("command_cancelled", {"reason": timeout_msg, "executed_count": len(executed_steps), "timed_out": True})
        finally:
            think_task.cancel()
            try:
                await think_task
            except asyncio.CancelledError:
                if outer_cancelled:
                    raise
            except Exception as _exc:
                logger.debug("[_run_streaming_fast_step] 忽略 think_task 异常: %s", _exc)
            if new_think_frames and not outer_cancelled and self.session.is_generation_current(gen):
                self._pending_thinking_frames = new_think_frames[-self.max_thinking_frames :]

        if producer_error is not None and not executed_steps and terminal_result is None:
            logger.warning(
                f"[SkydiveOrchestrator] 流式快路径未吐出动作，回退常规 plan_next: "
                f"{type(producer_error).__name__}: {str(producer_error)[:200]}"
            )
            return None

        rec = getattr(self, "timing_recorder", None)
        if rec is not None and (executed_steps or terminal_result is not None):
            ttft_val = getattr(getattr(self, "dual_llm", None), "last_ttft_ms", None)
            rec.record_llm_timing(
                ttft_ms=ttft_val,
                total_ms=round((time.monotonic() - llm_t0) * 1000.0, 1),
            )

        if executed_steps:
            return await self._stream_finalize_batch(
                af,
                gen,
                executed_steps,
                terminal_result,
                batch_seq_start=batch_seq_start,
                stream_timed_out=stream_timed_out,
            )
        return terminal_result

    async def _execute_speculative_steps(
        self,
        *,
        steps: List[PlanStep],
        af: ActionFrame,
        gen: int,
        auto_execute: bool,
        _defer_done_notify: bool = False,
    ) -> Dict[str, Any]:
        """命中推测预规划后，所有候选动作强制通过统一 authorize_and_dispatch 安全网关顺序执行，绝不走旁路。"""
        executed_steps: List[Tuple[PlanStep, ExecutionResult]] = []
        terminal_result: Optional[Dict[str, Any]] = None
        batch_seq_start = getattr(self, "_cmd_batch_seq", 0)
        cs = getattr(self, "command_stream", None)
        fence = getattr(self, "frame_fence", None)
        anc = fence.last_anchor if fence is not None else None

        for step in steps:
            if not self.session.is_generation_current(gen):
                terminal_result = {"status": "cancelled", "reason": "interrupted_during_speculative_exec"}
                break
            self.rolling_context.record_event("plan", f"[spec] {step.action} ({step.reason})"[:160])
            handled, ctrl_res = await self._stream_handle_control_step(
                step,
                af,
                gen,
                executed_steps=executed_steps,
                auto_execute=auto_execute,
                defer_done_notify=_defer_done_notify,
            )
            if handled:
                terminal_result = ctrl_res
                break

            self._cmd_batch_seq = getattr(self, "_cmd_batch_seq", 0) + 1
            cmd_batch_seq = self._cmd_batch_seq
            cmd_id = f"spec_{cmd_batch_seq}"
            cmd_timing = CommandStageTiming(
                capture_ts_ms=(af.timestamp * 1000.0 if af.timestamp else None),
                first_token_ts_ms=now_ms(),
            )

            async def _refresh_spec_proposal() -> Optional[ActionFrame]:
                if not executed_steps:
                    return af
                refreshed_af, _ = await self._capture_post_action_frame(af, gen=gen)
                return refreshed_af if refreshed_af is not None else af

            async def _pre_spec_dispatch() -> Optional[Dict[str, Any]]:
                return await self._stream_begin_and_guard(
                    step,
                    af,
                    executed_steps=executed_steps,
                    cmd_batch_seq=cmd_batch_seq,
                    cmd_id=cmd_id,
                    cmd_timing=cmd_timing,
                    cs=cs,
                    fence=fence,
                    anc=anc,
                )

            dispatch_res = await self.authorize_and_dispatch(
                step,
                af,
                gen,
                auto_execute=auto_execute,
                defer_post_verify=True,
                emit_approval_overlay=True,
                refresh_proposal_frame=_refresh_spec_proposal,
                pre_dispatch_check=_pre_spec_dispatch,
                command_id=cmd_id,
                batch_seq=cmd_batch_seq,
                frame_seq=anc.frame_seq if anc else None,
                display_generation=anc.display_generation if anc else None,
                source_tag="speculative_fast",
            )
            exec_res = dispatch_res.pop("_exec_result", None)
            if exec_res is None:
                dispatch_res.pop("_hard_stop", None)
                terminal_result = dispatch_res
                break
            executed_steps.append((step, exec_res))
            if not exec_res.ok:
                terminal_result = {
                    "status": exec_res.status,
                    "ok": False,
                    "executor": exec_res.executor,
                    "reason": exec_res.message,
                }
                break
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
                break

        if executed_steps:
            res = await self._stream_finalize_batch(
                af,
                gen,
                executed_steps,
                terminal_result,
                batch_seq_start=batch_seq_start,
                stream_timed_out=False,
            )
            res["speculative_hit"] = True
            return res
        out = dict(terminal_result or {"status": "cancelled", "reason": "empty_speculative_steps"})
        out["speculative_hit"] = True
        return out
