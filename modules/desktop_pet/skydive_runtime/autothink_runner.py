"""Skydive 原生通用 ReAct 工具执行与空闲自主思考循环 Mixin。

拆分自 modules/desktop_pet/skydive_runtime/orchestrator.py，由 SkydiveOrchestrator 继承。
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from modules.desktop_pet.skydive_runtime.planner import PlanStep
from modules.desktop_pet.skydive_runtime.session import ControlMode
from modules.desktop_pet.skydive_runtime.vision_stream import ActionFrame
from utils.logger import setup_logger

logger = setup_logger("skydive_orchestrator")


class SkydiveAutothinkMixin:
    """Skydive 编排循环内的 ReAct 工具门控执行与空闲自主思考后台循环。"""

    if TYPE_CHECKING:
        _auto_think_task: Optional[asyncio.Task[Any]]
        _auto_think_stop: Optional[asyncio.Event]
        _auto_think_empty_streak: int
        _auto_think_last_end: float
        _auto_think_last_reply: str
        history_store: Any
        kv_memory: Any
        privacy: Any
        rolling_context: Any
        session: Any
        tool_bridge: Any
        vision: Any
        def _make_coord_mapper(self, af: ActionFrame) -> Any: ...
        def _record_chat_summary(self, *args: Any, **kwargs: Any) -> None: ...

    # ── 方案 B：Skydive 原生通用 ReAct 工具执行 + 自主调用思考循环 ──

    @staticmethod
    def _get_pet_config(engine: Optional[Any] = None) -> Dict[str, Any]:
        if engine is not None:
            return dict(getattr(engine, "config", None) or {})
        try:
            from modules.desktop_pet.pet_engine import get_running_pet_engine

            eng = get_running_pet_engine()
            if eng is not None:
                return dict(getattr(eng, "config", None) or {})
        except (ImportError, AttributeError) as _exc:
            logger.debug("[_get_pet_config] 读取桌宠配置失败，回退空配置: %s", _exc)
        return {}

    async def _gate_and_execute_tool_step(
        self,
        step: PlanStep,
        af: ActionFrame,
        gen: int,
        *,
        auto_execute: bool = True,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """call_tool 统一安全门控：max_steps、隐私边界与 auto_execute/GUIDE 二次确认。"""
        if self.session.step_count >= self.session.max_steps:
            self.session.stop("max_steps_reached")
            return {"status": "finished", "reason": "已达到最大任务步数上限"}

        tool_name = str(step.params.get("tool") or step.params.get("name") or "").strip()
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
            return {"status": "blocked", "code": verdict.code, "reason": verdict.message}

        needs_confirm = (
            (verdict.requires_confirmation and not getattr(self, "auto_approve_risk", False))
            or (not auto_execute and self.session.mode in (ControlMode.BACKGROUND, ControlMode.DRIVE))
            or (self.session.mode in (ControlMode.GUIDE, ControlMode.DRY_RUN) and tool_name != "sleep")
        )
        if needs_confirm:
            token = self.session.set_pending_approval(
                {"action": step.action, "params": step.params, "reason": step.reason},
                risk_reason=verdict.message or f"调用工具 {tool_name or step.action} 等待用户确认",
                proposal_frame=af,
            )
            return {
                "status": "waiting_approval",
                "approval": token,
                "tier": step.tier,
                "action": step.action,
                "tool": tool_name,
                "params": step.params,
                "reason": step.reason,
                "risk_reason": verdict.message or "等待用户确认",
                "model_meta": step.model_meta,
            }

        return await self._execute_tool_step(step, gen, config=config)

    async def _execute_tool_step(
        self,
        step: PlanStep,
        gen: int,
        *,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """在 Skydive 编排循环内直接执行单个常规 ReAct 工具，并将观察回填到共享记忆。"""
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "interrupted_before_tool"}
        tool_name = str(step.params.get("tool") or step.params.get("name") or "").strip()
        raw_params = step.params.get("params")
        tool_params = dict(raw_params) if isinstance(raw_params, dict) else {
            k: v for k, v in step.params.items() if k not in ("tool", "name", "params")
        }
        step_no = self.session.record_step({
            "action": "call_tool",
            "tool": tool_name,
            "params": tool_params,
            "reason": step.reason,
        })
        call_id = f"skydive_tool_{step_no}_{tool_name}"
        self.session.emit_event(
            "tool_call",
            {"call_id": call_id, "name": tool_name, "args": tool_params, "status": "running"},
        )
        eff_cfg = config if config is not None else self._get_pet_config()
        out = await self.tool_bridge.execute_tool(
            tool_name,
            tool_params,
            config=eff_cfg,
            allow_evolve_self=False,
        )
        ok = bool(out.get("ok"))
        obs_text = str(out.get("result") or "")
        self.session.emit_event(
            "tool_result",
            {
                "call_id": call_id,
                "name": tool_name,
                "args": tool_params,
                "status": "ok" if ok else "error",
                "preview": obs_text[:400],
            },
        )
        self.rolling_context.record_event("tool", f"{tool_name}: {obs_text[:160]}")
        self.kv_memory.append_user(
            f"[TOOL_OBSERVATION] {tool_name} ({'ok' if ok else 'error'}): {obs_text[:800]}",
            frame=None,
            tag=f"tool_{tool_name}",
        )
        self.kv_memory.append_assistant(f"Received observation from {tool_name}.", tag=f"tool_ack_{tool_name}")
        try:
            self.history_store.log_action(
                self.session.step_count,
                action="call_tool",
                params={"tool": tool_name, "params": tool_params},
                reason=step.reason or f"调用工具 {tool_name}",
                ok=ok,
                executor="skydive_tool_bridge",
                detail=obs_text[:240],
            )
        except (OSError, ValueError, RuntimeError) as _exc:
            logger.warning("[_execute_tool_step] 记录工具步骤到 history_store 失败: %s", _exc)
        if not self.session.is_generation_current(gen):
            return {"status": "cancelled", "reason": "interrupted_after_tool"}
        return {
            "status": "tool_executed",
            "ok": ok,
            "tier": step.tier,
            "action": "call_tool",
            "tool": tool_name,
            "params": tool_params,
            "result": obs_text,
            "reason": step.reason,
            "model_meta": step.model_meta,
        }

    async def run_tool_react_turn(
        self,
        text: str,
        *,
        engine: Optional[Any] = None,
        max_steps: int = 10,
        on_token: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        on_message: Optional[Callable[..., None]] = None,
        on_tool: Optional[Callable[[str, dict], None]] = None,
        extra_system: str = "",
    ) -> str:
        """在 SkydiveOrchestrator 内原生运行一轮常规 ReAct（对话 + 工具调用 + 观察）。"""
        from modules.desktop_pet.react_loop import CustomLoop, _tool_message

        if engine is None:
            from modules.desktop_pet.pet_engine import get_running_pet_engine

            engine = get_running_pet_engine()
        if engine is None:
            return ""

        cfg = dict(getattr(engine, "config", None) or {})
        max_tokens = max(1, int(cfg.get("max_output_tokens") or 512))
        tools_enabled = bool(cfg.get("tools_enabled", True))
        allowed = self.tool_bridge.allowed_tools(cfg)
        native_tools = self.tool_bridge.native_tools(cfg) if tools_enabled else []

        context = await engine.build_context(text)
        combined = "\n\n".join(x for x in [context, extra_system] if x)
        messages = engine.build_messages(text, extra_system=combined)
        if tools_enabled:
            listing = self.tool_bridge.tool_listing(cfg)
            if listing:
                messages.append(_tool_message(listing))

        loop_runner = CustomLoop()
        # 将内置 sleep 工具状态同步到 orchestrator 的 tool_bridge
        loop_runner._extra_sleep = self.tool_bridge._extra_sleep
        reply = await loop_runner._react_cycle(
            engine,
            messages,
            max_tokens,
            native_tools,
            tools_enabled,
            on_token,
            on_reasoning,
            on_message,
            max_steps=max_steps,
            allowed_tools=allowed,
            on_tool=on_tool,
            budget_chars=CustomLoop._resolve_context_budget(cfg),
        )
        self.tool_bridge._extra_sleep = max(
            float(self.tool_bridge._extra_sleep or 0.0),
            float(loop_runner._extra_sleep or 0.0),
        )
        if reply:
            self._record_chat_summary("assistant", reply, source="skydive_react", update_last_reply=True)
        return reply

    def start_auto_think(
        self,
        *,
        engine: Optional[Any] = None,
        think_fn: Optional[Callable[[], Any]] = None,
        interval_s: Optional[float] = None,
        idle_backoff_max: Optional[float] = None,
        max_cycles: int = 0,
    ) -> Optional[asyncio.Task]:
        """启动 Skydive 原生空闲自主调用思考后台循环。"""
        if self._auto_think_task is not None and not self._auto_think_task.done():
            return self._auto_think_task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        stop_event = asyncio.Event()
        self._auto_think_stop = stop_event
        task = loop.create_task(
            self.run_auto_think_loop(
                engine=engine,
                think_fn=think_fn,
                interval_s=interval_s,
                idle_backoff_max=idle_backoff_max,
                max_cycles=max_cycles,
                stop_event=stop_event,
            )
        )
        self._auto_think_task = task
        self.session.register_task(task)
        return task

    def stop_auto_think(self) -> None:
        """停止空闲自主调用思考后台循环。"""
        if self._auto_think_stop is not None:
            self._auto_think_stop.set()
        if self._auto_think_task is not None and not self._auto_think_task.done():
            self._auto_think_task.cancel()
        self._auto_think_task = None
        self._auto_think_stop = None

    async def _wait_auto_think_interval(
        self,
        wait_s: float,
        *,
        exploration_on: bool,
        extra_sleep: float,
        stop_event: Optional[asyncio.Event],
    ) -> str:
        """空闲思考等待：开启自主探索且无显式 sleep 时，优先使用 Skydive 关键帧变化唤醒。"""
        if wait_s <= 0:
            return ""
        if stop_event is not None and stop_event.is_set():
            return ""
        if exploration_on and extra_sleep <= 0 and wait_s > 1.2 and self.vision is not None:
            try:
                info = await self.vision.wait_for_change(timeout_s=wait_s)
                if info and info.get("changed"):
                    ts = time.strftime("%H:%M:%S", time.localtime())
                    score = float(info.get("score") or 0.0)
                    waited = float(info.get("waited_s") or 0.0)
                    return (
                        f"（[t={ts}] 桌面画面发生变化，变化强度 {score:.2f}，距上次观察 {waited:.1f}s。"
                        "请结合最新画面判断：有值得搭话或需要协助的变化再开口，否则保持沉默继续观察。）"
                    )
                return ""
            except asyncio.CancelledError:
                raise
            except (OSError, RuntimeError, ValueError) as _exc:
                logger.warning("[_wait_auto_think_interval] 等待画面变化失败，回退定时等待: %s", _exc)
        if stop_event is None:
            await asyncio.sleep(wait_s)
        else:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
            except TimeoutError as _exc:
                logger.debug("[_wait_auto_think_interval] 忽略 TimeoutError: %s", _exc)
        return ""

    async def run_auto_think_loop(
        self,
        *,
        engine: Optional[Any] = None,
        think_fn: Optional[Callable[[], Any]] = None,
        interval_s: Optional[float] = None,
        idle_backoff_max: Optional[float] = None,
        max_cycles: int = 0,
        stop_event: Optional[asyncio.Event] = None,
    ) -> List[str]:
        """Skydive 空闲自主调用思考循环（退避 + extra_sleep + 画面变化唤醒 + 重复回复护栏）。"""
        outputs: List[str] = []
        cycle = 0

        while not self.session.is_stopped:
            if stop_event is not None and stop_event.is_set():
                break
            cycle += 1
            if max_cycles > 0 and cycle > max_cycles:
                break

            # 每轮实时重读配置，确保运行中切换 self_exploration_enabled 等参数立即生效
            cfg = self._get_pet_config(engine)
            base_interval = (
                float(interval_s)
                if interval_s is not None
                else max(0.0, float(cfg.get("min_think_interval") or 0.0))
            )
            backoff_cap = (
                float(idle_backoff_max)
                if idle_backoff_max is not None
                else max(1.0, float(cfg.get("idle_backoff_max") or 8.0))
            )
            exploration_on = self.tool_bridge.exploration_enabled(cfg)

            extra_sleep = self.tool_bridge.consume_extra_sleep()
            backoff = self.tool_bridge.idle_backoff_mult(self._auto_think_empty_streak, backoff_cap)
            eff_base = base_interval if base_interval > 0 else (1.0 if self._auto_think_empty_streak > 0 else 0.0)
            wait_s = 0.0
            if self._auto_think_last_end > 0 and (eff_base > 0 or extra_sleep > 0):
                wait_s = max(0.0, self._auto_think_last_end + eff_base * backoff + extra_sleep - time.monotonic())
            elif extra_sleep > 0:
                wait_s = extra_sleep

            change_note = ""
            if wait_s > 0:
                change_note = await self._wait_auto_think_interval(
                    wait_s,
                    exploration_on=exploration_on,
                    extra_sleep=extra_sleep,
                    stop_event=stop_event,
                )
                if self.session.is_stopped or (stop_event is not None and stop_event.is_set()):
                    break

            try:
                if think_fn is not None:
                    res = think_fn()
                    reply = str(await res if asyncio.iscoroutine(res) else res or "").strip()
                else:
                    guide = (
                        "（主人这会儿没说话。你可以顺着刚才的思绪和当前氛围判断要不要开口；"
                        "有共鸣或想调侃就用 <say>…</say> 轻声搭话，没必要打扰就保持沉默，不要输出内心独白。）"
                    )
                    if change_note:
                        guide = f"{change_note}\n{guide}"
                    reply = (await self.run_tool_react_turn("", engine=engine, extra_system=guide)).strip()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[SkydiveOrchestrator] 自主思考单轮异常: {exc}")
                reply = ""

            self._auto_think_last_end = time.monotonic()
            if self.session.is_stopped or (stop_event is not None and stop_event.is_set()):
                break
            if not reply:
                self._auto_think_empty_streak += 1
                self.session.emit_event(
                    "auto_think_idle",
                    {"cycle": cycle, "empty_streak": self._auto_think_empty_streak, "backoff": backoff},
                )
                continue

            # 重复回复护栏：与上轮相同则跳过不刷屏
            is_dup = reply == self._auto_think_last_reply
            if not is_dup and engine is not None and callable(getattr(engine, "_last_assistant_same_as", None)):
                try:
                    is_dup = bool(engine._last_assistant_same_as(reply))
                except (AttributeError, TypeError, RuntimeError) as _exc:
                    logger.debug("[run_auto_think_loop] 重复回复检查跳过: %s", _exc)
            if is_dup:
                self._auto_think_empty_streak += 1
                self.session.emit_event("auto_think_dedup", {"cycle": cycle})
                continue

            self._auto_think_empty_streak = 0
            self._auto_think_last_reply = reply
            outputs.append(reply)
            if len(outputs) > 50:
                del outputs[:-50]
            self.session.emit_event("auto_think_reply", {"cycle": cycle, "text": reply[:400]})

        return outputs
