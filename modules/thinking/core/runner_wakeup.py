"""ModelRunner 唤醒等待、父级通知与用户交互响应 Mixin。

拆分自 modules/thinking/core/model_runner.py（Phase 3），由 ModelRunner 继承。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict, Optional

from utils.logger import setup_logger

logger = setup_logger("model_runner")


class RunnerWakeupMixin:
    """事件唤醒、委派汇总、父级通知与 ask_user 等待响应能力。"""

    if TYPE_CHECKING:
        _return_to_model_id: str
        _return_to_session_id: str
        _running: bool
        _task_id: str
        _thinker: Any
        _wakeup_event: Any
        _wakeup_loop: Any
        _wait_checkpoint: Any
        _final_delivery: Any
        model_id: str
        session_id: str
        tier: str
        async def _check_messages(self) -> list: ...

    def _signal_wakeup(self) -> None:
        """线程安全地触发 _wakeup_event（同循环直接 set，跨线程经 call_soon_threadsafe，闭环容错）。"""
        ev = getattr(self, "_wakeup_event", None)
        if ev is None:
            return
        loop = getattr(self, "_wakeup_loop", None)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or running is loop:
            ev.set()
        elif not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def _on_wakeup_message(self, _msg: Any = None) -> None:
        """MessageBus 订阅回调 — 收到消息时立即唤醒等待循环（支持工作线程回调）。"""
        self._signal_wakeup()

# @link:block FnModulesThinkingCoreModelRunnerGetBusAddr_b4ee9f = Structure
    def _get_bus_addr(self) -> str:
        """返回本 runner 在 MessageBus 上的收发地址（session 隔离）。

        正常构造时 __init__ 已设置 _bus_addr；测试或用 __new__ 构造的实例可能
        没有该属性，这里兜底即时计算，确保收发两端始终用同一隔离地址。
        """
        addr = getattr(self, "_bus_addr", "")
        if addr:
            return addr
        from modules.thinking.communication.addressing import runner_bus_addr
        return runner_bus_addr(self.model_id, getattr(self, "session_id", ""))

# @link:block FnModulesThinkingCoreModelRunnerCountPendingDelegations_68a1c5 = Structure
    def _count_pending_delegations(self) -> int:
        """返回仍在 pending 状态的委托数量"""
        if not self._thinker or not hasattr(self._thinker, '_pending_delegations'):
            return 0
        return sum(
            1 for v in self._thinker._pending_delegations.values()
            if v.get("status") == "pending"
        )

# @link:block FnModulesThinkingCoreModelRunnerCollectFinalDelegationSummary_3f84d8 = Structure
    def _collect_final_delegation_summary(self) -> str:
        """所有委托完成后，收集汇总结果供唤醒提示词使用"""
        if not self._thinker or not hasattr(self._thinker, '_pending_delegations'):
            return ""
        lines = ["【所有委托任务已完成】"]
        for key, v in self._thinker._pending_delegations.items():
            role = v.get("role", "")
            task = v.get("task", "")
            status = v.get("status", "")
            response = v.get("response", "")
            line = f"- {role}: {task} [{status}]"
            if response:
                line += f"\n  结果: {response}"
            lines.append(line)
        return "\n".join(lines)

# @link:block FnModulesThinkingCoreModelRunnerWaitForWakeupEvent_f73978 = Structure
    async def _wait_for_wakeup_event(
        self,
        timeout: float = 300.0,
        progress_interval: float = 300.0,
    ) -> Optional[str]:
        """事件驱动等待唤醒消息（主管结果 / 用户输入 / 进度汇报）

        通过 MessageBus 订阅回调立即唤醒，无需轮询。
        在 progress_interval 间隔到期时自动收集活跃专家进度并返回进度汇报，
        让主管/大模型有机会做出决策（继续等待、重新委托或输出部分结果）。
        超时或被停止返回 None。
        """
        import asyncio as _asyncio
        import inspect as _inspect

        event = self._wakeup_event
        if event is None:
            return None

        loop = _asyncio.get_running_loop()
        self._wakeup_loop = loop
        deadline = time.time() + timeout
        next_progress_at = time.time() + progress_interval
        consecutive_drains = 0

        while time.time() < deadline and self._running:
            remaining = max(min(deadline - time.time(), next_progress_at - time.time()), 0.01)

            try:
                await _asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                signaled = True
            except _asyncio.TimeoutError:
                # 另一个进程写入或租约过期不会触发本进程回调。
                signaled = False
                from modules.thinking.communication.interface import get_message_bus_port
                durable_bus = get_message_bus_port()
                get_size = getattr(durable_bus, "get_queue_size", None)
                if hasattr(durable_bus, "delivery_status") and _inspect.iscoroutinefunction(get_size):
                    signaled = await get_size(self._get_bus_addr()) > 0

            if not self._running:
                return None

            if signaled:
                # 严守顺序：紧接 event.wait() 返回后零 await 立即 clear()，防 _check_messages 期间新消息丢唤醒
                event.clear()

                # 从 MessageBus 中取出实际消息内容
                msgs = await self._check_messages()
                for m in msgs:
                    content = m.get('content', '')
                    if isinstance(content, dict):
                        action = content.get('action', '')
                        if action == 'thinking_result':
                            result = content.get('result', '')
                            source = content.get('source_model_id', '')
                            source_tier = content.get('source_tier', '')
                            source_role = content.get('source_role', '')
                            delegation_id = content.get('delegation_id', '')  # 委托链 key（probe_id）
                            task_id = content.get('task_id', '')              # 本地 pending key

                            # 本地 pending 追踪用 delegation_id（probe_id，每个委托唯一）；
                            # 旧逻辑用 task_id（caller 共享），多委托并行时会重复匹配同一个 key。
                            # 超时提醒只是唤醒上级，不代表委托已完成/失败：
                            # 子模型仍在运行，真正结果稍后还会到，保持 pending 状态。
                            _is_timeout = bool(content.get("timeout"))
                            delivery = m.get("_delivery")
                            if delivery and self._thinker:
                                # 可靠队列中的旧结果不能走单 pending 猜测兜底，更不能唤醒同地址的新任务。
                                pending = getattr(self._thinker, "_pending_delegations", {}) or {}
                                if delegation_id not in pending:
                                    continue
                                if pending[delegation_id].get("status") in ("completed", "failed"):
                                    from modules.thinking.communication.interface import get_message_bus_port
                                    await get_message_bus_port().ack(delivery)
                                    continue
                            _is_failed = bool(content.get("failed"))
                            if self._thinker and delegation_id and not _is_timeout:
                                matched = self._thinker._process_delegation_response(
                                    result, delegation_id,
                                    failed=_is_failed,
                                )
                                # 仅在明确返回 False（已终态/陈旧历史返工回复/失配丢弃）时拦截；
                                # 兼容测试中 MagicMock 返回真值对象。
                                if matched is False:
                                    logger.info(
                                        f"[ModelRunner] {self.model_id} 忽略陈旧或未匹配的委托响应 "
                                        f"(delegation_id={delegation_id})"
                                    )
                                    continue

                            # 回写黑板委托链：超时提醒保持 pending/running，绝不误标为 replied("已完成")
                            bb = getattr(self, "blackboard", None)
                            if delegation_id and not _is_timeout and bb is not None and hasattr(bb, "get_delegation"):
                                try:
                                    if bb.get_delegation(delegation_id):
                                        bb.update_delegation_progress(
                                            delegation_id,
                                            progress=("失败" if _is_failed else f"已完成，结果来自 {source}"),
                                            status="failed" if _is_failed else "replied",
                                            context_summary=result,
                                        )
                                        bb.update_delegation_status(
                                            delegation_id,
                                            "failed" if _is_failed else "replied",
                                            metadata={"response": result},
                                            error=result[:500] if _is_failed else "",
                                        )
                                        if hasattr(bb, "persist"):
                                            bb.persist()
                                except Exception as _swallowed_err:
                                    logger.debug(f"[_wait_for_wakeup_event] ignored Exception: {_swallowed_err}")

                            tier_label = {
                                "supervisor": "主管",
                                "expert": "专家",
                                "large": "大模型",
                            }.get(source_tier, "委托方")
                            role_label = f"({source_role})" if source_role else ""
                            if _is_failed:
                                _has_cp = bool(content.get("has_resume_checkpoint"))
                                _is_budget_exhausted = bool(content.get("budget_exhausted"))
                                if _is_budget_exhausted:
                                    _resume_hint = (
                                        "会话或任务委托预算已耗尽，禁止继续调用 resume_delegation 或 delegate_task，"
                                        "请立即基于已有结果如实汇总未完成项并调用 continue_thinking(continue=False, result_summary=...) 硬收口。"
                                    )
                                    _extra_flags = " | budget_exhausted=True"
                                else:
                                    _resume_hint = (
                                        f"该委托已保留断点记忆，请优先调用 resume_delegation(delegation_id=\"{delegation_id}\", wait_seconds=300) 从中断处继续，不要重新 delegate_task 从头开始。"
                                        if delegation_id
                                        else "请检查委托状态后决定续跑或调整任务。"
                                    )
                                    _extra_flags = ""
                                wakeup_msg = (
                                    f"【{tier_label}{role_label}执行失败 from {source}】\n"
                                    f"source_tier={source_tier} | delegation_id={delegation_id} | failed=True | has_checkpoint={_has_cp}{_extra_flags}\n"
                                    f"失败原因: {result}\n"
                                    f"【建议】{_resume_hint}"
                                )
                            else:
                                wakeup_msg = (
                                    f"【{tier_label}{role_label}任务结果 from {source}】\n"
                                    f"source_tier={source_tier} | delegation_id={delegation_id}\n"
                                    f"{result}"
                                )
                            logger.info(
                                f"[ModelRunner] {self.model_id} 收到 {source} "
                                f"({source_tier}) 的任务结果 (delegation_id={delegation_id})"
                            )
                            # ── 批量唤醒：检查是否所有委托都已完成 ──
                            # 有待处理委托时，等所有委托都完成才唤醒（并行场景）；
                            # 无 pending 委托时直接唤醒（单委托或非委托场景）。
                            pending_count = self._count_pending_delegations()
                            delivery = m.get("_delivery")
                            cp = getattr(self, "_wait_checkpoint", None)
                            if delivery and cp is not None:
                                if pending_count > 0:
                                    from modules.thinking.core.workflow_checkpoint import CheckpointConflict, get_checkpoint_manager
                                    from modules.thinking.communication.interface import get_message_bus_port
                                    pending = self._thinker._pending_delegations
                                    next_id = next(key for key, detail in pending.items()
                                                   if detail.get("status") == "pending")
                                    # 并行委托每收到一个结果就更新挂起快照，提交后才确认该消息。
                                    self._wait_checkpoint = None
                                    try:
                                        self._wait_checkpoint = get_checkpoint_manager().suspend(
                                            cp.session_id, cp.model_id, cp.node_id,
                                            {**cp.state, "pending_delegations": pending},
                                            next_id, scope=getattr(self, "_checkpoint_scope", ""),
                                            expected_revision=cp.revision,
                                        )
                                    except CheckpointConflict:
                                        await get_message_bus_port().nack(delivery)
                                        return None
                                    await get_message_bus_port().ack(delivery)
                                else:
                                    self._final_delivery = delivery
                            if pending_count > 0:
                                # 还有未完成的委托，继续等待
                                logger.info(
                                    f"[ModelRunner] {self.model_id} 还有 {pending_count} 个委托未完成，继续等待"
                                )
                                continue
                            else:
                                # 所有委托已完成（或无委托），唤醒
                                # 如果有多个委托的结果，生成汇总摘要
                                if self._thinker is not None and len(self._thinker._pending_delegations) > 1:
                                    final_summary = self._collect_final_delegation_summary()
                                    if final_summary:
                                        return final_summary
                                return wakeup_msg
                        elif action in ('user_input', 'new_message'):
                            msg_content = str(content.get('content', ''))
                            if msg_content.strip():
                                logger.info(f"[ModelRunner] {self.model_id} 被唤醒：收到新消息")
                                return msg_content
                        elif action == 'progress_report':
                            # 外部主动推送的进度汇报
                            next_progress_at = time.time() + progress_interval
                            report = content.get('report', '')
                            if report:
                                logger.info(f"[ModelRunner] {self.model_id} 收到外部进度汇报")
                                return f"【进度汇报】\n{report}"
                    elif isinstance(content, str) and content.strip():
                        logger.info(f"[ModelRunner] {self.model_id} 被唤醒：收到文本消息")
                        return content

                # limit=10 批量取消息防饥饿：若真实队列仍有未读消息（例如前 10 条为广播噪声、第 11 条是 thinking_result），
                # 立即置位 event 连续消费；对仅返回单条 mock 列表的测试桩按 len(msgs)>=10 降级，绝不死循环。
                if msgs and self._running and time.time() < deadline and consecutive_drains < 100:
                    has_more = False
                    try:
                        from modules.thinking.communication.interface import get_message_bus_port
                        _bus = get_message_bus_port()
                        _get_qsize = getattr(_bus, "get_queue_size", None)
                        if _get_qsize is not None and _inspect.iscoroutinefunction(_get_qsize):
                            has_more = (await _get_qsize(self._get_bus_addr())) > 0
                        else:
                            has_more = len(msgs) >= 10
                    except Exception:
                        has_more = len(msgs) >= 10
                    if has_more:
                        consecutive_drains += 1
                        event.set()
                        continue
                consecutive_drains = 0

                # 事件被触发但没有可解析的消息（可能是订阅回调误触发）
                # 重置进度计时器继续等待
                next_progress_at = time.time() + progress_interval
                continue

            # 到达进度汇报时间 —— 自动收集活跃专家状态
            if time.time() >= next_progress_at:
                next_progress_at = time.time() + progress_interval
                progress = await self._collect_expert_progress()
                if progress:
                    logger.info(
                        f"[ModelRunner] {self.model_id} 进度汇报触发唤醒"
                    )
                    return f"【进度汇报】\n{progress}"
                # 无进度信息则继续等待

        # 正常超时：收集当前进度作为最终信息
        if self._running:
            logger.debug(f"[ModelRunner] {self.model_id} 等待唤醒超时 (timeout={timeout}s)")
            # 检查是否仍有待处理的委托（只认 status == "pending"，避免已完成残留误触发超时清理）
            has_pending = self._count_pending_delegations() > 0
            if has_pending:
                # 超时清理：把仍 pending 的委托标记 failed 并写黑板，避免编排器
                # _has_pending_delegations 永远返回 True 挂到 600s 上限。
                failed_ids = []
                try:
                    pending = getattr(self._thinker, "_pending_delegations", {}) or {}
                    bb = getattr(self, "blackboard", None)
                    for k, v in pending.items():
                        if isinstance(v, dict) and v.get("status") == "pending":
                            v["status"] = "failed"
                            v["error"] = "等待委托结果超时"
                            v["reply_time"] = time.time()
                            failed_ids.append(k)
                            if bb and hasattr(bb, "update_delegation_status"):
                                try:
                                    bb.update_delegation_status(
                                        k, "failed", error="等待委托结果超时",
                                        metadata={"response": "等待委托结果超时"},
                                    )
                                except (KeyError, ValueError, RuntimeError) as _exc:
                                    logger.warning("[_wait_for_wakeup_event] 更新超时委托状态失败: %s", _exc)
                    if failed_ids:
                        logger.warning(
                            f"[ModelRunner] {self.model_id} 等待超时，已将 {len(failed_ids)} "
                            f"条 pending 委托标记 failed: {failed_ids}"
                        )
                except Exception as e:
                    logger.debug(f"[ModelRunner] 超时清理 pending 失败 (非致命): {e}")
                progress = await self._collect_expert_progress()
                timeout_note = (
                    f"⚠️ 等待超时，{len(failed_ids)} 条委托已标记失败（下级可能已停止或超时）。"
                    if failed_ids else ""
                )
                if progress:
                    return f"【等待超时-专家仍在运行】\n{timeout_note}\n{progress}"
                return f"【等待超时】部分委托超时失败，请决定下一步行动。\n{timeout_note}"

        return None

# @link:block FnModulesThinkingCoreModelRunnerBuildAwakeningPrompt_f4e23a = Structure
    def _build_awakening_prompt(self, supervisor_result: str) -> str:
        """构建智能唤醒提示词

        当大模型/主管被唤醒时，生成清晰的提示词包含：
        1. 唤醒信息（被谁唤醒、任务进度）
        2. 已获得的结果
        3. 下一步选择（继续委托或确认完成）
        4. 如果决定完成，要求输出给用户的最终结果

        支持以下唤醒类型：
        - 专家/主管的任务结果
        - 定期进度汇报（每 PROGRESS_INTERVAL 秒）
        - 等待超时提醒
        - 用户新消息
        """
        # 判断唤醒类型
        is_progress_report = "【进度汇报】" in supervisor_result
        is_timeout_report = "【等待超时" in supervisor_result
        is_failed_report = "failed=True" in supervisor_result or "执行失败 from " in supervisor_result
        is_budget_exhausted = (
            "budget_exhausted=True" in supervisor_result
            or "【预算已耗尽】" in supervisor_result
        )

        # 从唤醒消息中解析来源层级
        source_tier = ""
        if "source_tier=" in supervisor_result:
            import re
            m = re.search(r"source_tier=(\w+)", supervisor_result)
            if m:
                source_tier = m.group(1)

        tier_label = {
            "supervisor": "主管",
            "expert": "专家",
            "large": "大模型",
        }.get(source_tier, "委托方")

        # 统计待处理的委托信息
        completed_count = 0
        failed_count = 0
        pending_count = 0
        has_results = False

        if self._thinker and hasattr(self._thinker, '_pending_delegations'):
            _real_pending = {
                k: v for k, v in self._thinker._pending_delegations.items()
                if k != "natural_delegation"
            }
            pending_count = sum(1 for v in _real_pending.values() if v.get("status") == "pending")
            completed_count = sum(
                1 for v in _real_pending.values()
                if v.get("result_received") or v.get("status") == "completed"
            )
            failed_count = sum(1 for v in _real_pending.values() if v.get("status") == "failed")
            has_results = completed_count > 0

        # 兜底：若唤醒消息本身就是下级任务结果（即使本地 pending 已被清空或未命中 key），也视为已有结果
        if (
            not has_results
            and not is_progress_report
            and not is_timeout_report
            and not is_failed_report
            and (
                "任务结果 from " in supervisor_result
                or "【所有委托任务已完成】" in supervisor_result
            )
        ):
            has_results = True
            completed_count = max(completed_count, 1)

        # 根据已有结果调整提示词
        delegation_summary = f"已完成 {completed_count} 个委托任务"
        if failed_count > 0:
            delegation_summary += f"，失败 {failed_count} 个"
        if pending_count > 0:
            delegation_summary += f"，还有 {pending_count} 个待处理"

        _is_large = getattr(self, "tier", "") == "large"
        _audience = "用户" if _is_large else "上级"

        # 根据唤醒类型构建核心提示（预算耗尽优先级最高，防止多委托/失败分支误导继续续跑或返工）
        if is_budget_exhausted:
            core_prompt = f"""【重要：委托/返工预算已耗尽 — 必须立即硬收口】
本会话或当前任务的委托/返工次数已达硬上限，系统已停止自动续跑。

你必须立即：
1️⃣ 停止发起新的 delegate_task、delegate_pipeline 或 resume_delegation
2️⃣ 如实汇总目前已验证通过的成果，以及受预算/超时限制尚未完成或未验证的项目与原因
3️⃣ 立即调用 continue_thinking(result_summary=<含已完成项与未完成缺口的如实汇报>, continue=False) 向{_audience}硬收口"""
        elif is_progress_report:
            # 进度汇报 → 确认进展正常，允许继续等待或干预
            core_prompt = f"""【进度汇报】
委托任务仍在执行中，以下为各专家的最新状态：
{supervisor_result}

你的选择：
1️⃣ **继续等待**：专家运行正常，调用 continue_thinking(wait_seconds=N) 继续等待
2️⃣ **检查进度**：如果觉得进展太慢或偏离目标，可以发指令检查或纠偏
3️⃣ **如实汇报未完成**：仅当已全部验收达标，或客观受阻无法继续时，才调用 continue_thinking(result_summary=..., continue=False)（若未完成须明确列出未完成项与原因）"""
        elif is_failed_report and not has_results:
            # 下级执行失败且保留断点 → 优先引导 resume_delegation 续跑，避免从头重派
            core_prompt = f"""【下级执行失败 — 建议断点续跑】
{tier_label}在执行中遇到异常/超时中断，但已完成工具结果已保存在断点中。

你的选择：
1️⃣ **优先断点续跑**：调用 resume_delegation(delegation_id=<上方反馈中的 delegation_id>, wait_seconds=300)，让{tier_label}带着上一次记忆从中断处继续（不要直接 delegate_task 从头重派）
2️⃣ **调整方案重派**：仅当原任务本身需要拆分或更换角色时，才调用 delegate_task
3️⃣ **如实汇报**：若已多次重试仍失败，调用 continue_thinking(result_summary=..., continue=False) 向{_audience}如实说明失败原因与未完成项"""
        elif is_timeout_report:
            # 超时提醒 → 委托已超时，需要决策
            core_prompt = f"""【等待超时】
{supervisor_result}

你的选择：
1️⃣ **继续等待**：专家可能仍在工作，调用 continue_thinking(wait_seconds=N)
2️⃣ **断点续跑**：若专家已停止，调用 resume_delegation(delegation_id=..., wait_seconds=300) 从断点继续
3️⃣ **如实汇报进展与缺口**：若无法继续等待，必须明确列出已完成与未验证/未完成项后向{_audience}汇报，不得假装全部完成"""
        elif has_results:
            # 已获得结果 → 强制逐条验收，达标才收口，未达标必须返工或复核
            core_prompt = f"""【重要：任务已有结果，必须逐条验收】
你已获得{tier_label}的委托结果。现在必须：
1️⃣ 逐条对照【原始任务】与本层验收标准核对结果是否完整、正确且有实际验证证据
2️⃣ 若全部达标且已核验 → 调用 continue_thinking(result_summary=<含验收结论与证据的完整结果>, continue=False) 汇报给{_audience}
3️⃣ 若存在缺漏、未验证、报错或不符合要求 → 必须再次呼叫对应主管/专家返工，或调用检查/验收专家，或用自身工具亲自验收（不要盲目重复发送完全相同的旧指令）

【纪律】
- 不得未经验收就草率结束并向{_audience}交差
- 不得用毫无变化的重复委托制造死循环；每次返工必须指出具体缺陷与验收标准"""
        else:
            # 还没有结果 → 可以继续委托
            total_delegations = pending_count + completed_count
            core_prompt = f"""【任务状态】
已发送 {total_delegations} 个委托，但暂未收到结果。

你的选择：
1️⃣ **继续等待结果**：有些委托需要时间，可以再次调用 continue_thinking(wait_seconds=N)
2️⃣ **重新委托**：如果觉得需要不同的方法，使用 delegate_task(role=..., task=...) 重新组织任务"""

        prompt = f"""【唤醒通知】
你已被{tier_label}唤醒。当前任务进度：{delegation_summary}

【已收到的反馈】
{supervisor_result}

{core_prompt}

【工作流规范】
- ✅ 全部验收通过后必须调用 continue_thinking(result_summary=..., continue=False)
- ✅ result_summary 是{_audience}最终看到的内容，必须包含完整结果与验收证据
- ❌ 不要在验收已通过且无新缺陷时无故重复发送完全相同的委托
- ❌ 不要输出杂乱中间过程，只输出整理后的完整结论与验收依据

请立即做出决策："""
        return prompt

# @link:block FnModulesThinkingCoreModelRunnerCollectExpertProgress_bdae2d = Structure
    async def _collect_expert_progress(self) -> str:
        """收集当前会话中所有活跃专家的进度信息

        用于 _wait_for_wakeup_event 的定期进度汇报，让主管/大模型
        在等待期间了解专家的工作状态。
        """
        try:
            from modules.thinking.core import model_runner as _mr
            with _mr._runner_managers_lock:
                rm = _mr._runner_managers.get(self.session_id)
            if not rm:
                return ""

            parts = []
            now = time.time()
            for info in rm.list_runners():
                tier = info.get("tier", "")
                running = info.get("running", False)
                if tier == "expert" and running:
                    elapsed = now - info.get("started_at", now)
                    name = info.get("name") or info.get("role", "unknown")
                    task = (info.get("task") or "")[:60]
                    elapsed_str = f"{int(elapsed)}s"
                    if elapsed > 60:
                        elapsed_str = f"{int(elapsed/60)}m{int(elapsed%60)}s"
                    parts.append(
                        f"  - {name}: 已运行 {elapsed_str}, 任务: {task}"
                    )

            if not parts:
                return ""

            header = f"当前活跃专家（{time.strftime('%H:%M:%S')}）:"
            return header + "\n" + "\n".join(parts)
        except Exception as e:
            logger.debug(f"[进度收集] 失败: {e}")
            return ""


# @link:block FnModulesThinkingCoreModelRunnerNotifyTimeoutToParent_f2cde6 = Structure
    async def _notify_timeout_to_parent(self) -> None:
        """委托等待超时（工具设定时间到）后，自动激活上一级模型

        给 return_to_model_id 发 thinking_result，携带进度与委托 id，
        让上一级可调用 query_delegation 查看进度或 resume_delegation 继续委托。
        """
        try:
            if not self._return_to_model_id:
                logger.debug("[ModelRunner] 无上一级可通知（return_to_model_id 为空），跳过超时激活")
                return
            from modules.thinking.communication.interface import (
                Message, MessageType, get_message_bus_port,
            )
            from modules.thinking.communication.addressing import return_bus_addr
            bus = get_message_bus_port()
            progress = await self._collect_expert_progress()
            origin_tid = str(getattr(self, "_origin_task_id", "") or getattr(self, "_task_id", "") or "").strip()
            budget_exhausted = bool(getattr(self, "_wakeup_budget_exhausted", False))
            if not budget_exhausted:
                try:
                    from modules.thinking.core.delegation_budget import get_session_budget
                    budget_exhausted = get_session_budget(getattr(self, "session_id", "")).is_exhausted(origin_tid)
                except Exception:
                    budget_exhausted = False
            if budget_exhausted:
                payload = {
                    "action": "thinking_result",
                    "result": (
                        f"【预算已耗尽】{self.model_id} 已达会话/任务委托或返工预算上限，停止继续重试。"
                        f"当前进度：{progress or '无'}。"
                    ),
                    "delegation_id": getattr(self, "_delegation_id", "") or self._task_id,
                    "task_id": self._task_id,
                    "source_model_id": self.model_id,
                    "source_tier": self.tier,
                    "failed": True,
                    "budget_exhausted": True,
                }
            else:
                payload = {
                    "action": "thinking_result",
                    "result": (
                        f"【委托等待超时】{self.model_id} 等待委托结果超过设定时间。"
                        f"当前进度：{progress or '无'}。\n"
                        f"可用 query_delegation(delegation_id=...) 查看进度，"
                        f"或用 resume_delegation(delegation_id=...) 继续该委托。"
                    ),
                    "delegation_id": getattr(self, "_delegation_id", "") or self._task_id,
                    "task_id": self._task_id,
                    "source_model_id": self.model_id,
                    "source_tier": self.tier,
                    "timeout": True,
                }
            await bus.send(Message(
                msg_type=MessageType.SYSTEM,
                sender=self.model_id,
                recipient=return_bus_addr(
                    self._return_to_model_id,
                    self._return_to_session_id or self.session_id,
                ),
                content=payload,
                acknowledges=getattr(self, "_dispatch_receipt", None) if budget_exhausted else None,
            ))
            logger.info(
                f"[ModelRunner] {self.model_id} 委托等待超时，已激活上一级 {self._return_to_model_id}"
            )
        except Exception as e:
            logger.warning(f"[ModelRunner] 超时通知父级失败，父级可能等到超时: {e}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerNotifyFailureToParent_8b5480 = Structure
    async def _notify_failure_to_parent(self, error: str) -> None:
        """runner 崩溃/异常时把 failed=True 的 thinking_result 发给父级，避免父级 pending 到超时。

        与委托创建失败回传（_handle_probe_started 失败分支）同一机制，父级
        _wait_for_wakeup_event 会据此把本地委托标 failed 并唤醒下一轮思考。
        """
        if not self._return_to_model_id:
            return
        try:
            from modules.thinking.communication.interface import (
                Message, MessageType, get_message_bus_port,
            )
            from modules.thinking.communication.addressing import return_bus_addr
            bus = get_message_bus_port()
            await bus.send(Message(
                msg_type=MessageType.SYSTEM,
                sender=self.model_id,
                recipient=return_bus_addr(
                    self._return_to_model_id,
                    self._return_to_session_id or self.session_id,
                ),
                acknowledges=getattr(self, "_dispatch_receipt", None),
                content={
                    "action": "thinking_result",
                    "result": f"【下级执行失败】{self.model_id} 运行异常：{error}",
                    "delegation_id": getattr(self, "_delegation_id", "") or self._task_id,
                    "task_id": self._task_id,
                    "source_model_id": self.model_id,
                    "source_tier": self.tier,
                    "failed": True,
                },
            ))
            logger.info(f"[ModelRunner] {self.model_id} 失败已通知上一级 {self._return_to_model_id}")
        except Exception as e:
            logger.warning(f"[ModelRunner] 失败通知父级失败，父级可能等到超时: {e}", exc_info=True)

# @link:block FnModulesThinkingCoreModelRunnerNotifyThinkingComplete_6ea41d = Structure
    async def _notify_thinking_complete(self) -> None:
        """通知 orchestrator 思考已完成"""
        try:
            from modules.thinking.communication.interface import (
                Message, MessageType, get_message_bus_port,
            )
            from modules.thinking.communication.addressing import orch_channel as _orch_channel
            bus = get_message_bus_port()
            msg = Message(
                msg_type=MessageType.SYSTEM,
                sender=self.model_id,
                recipient=_orch_channel(self.session_id),
                content={
                    "action": "thinking_complete",
                    "model_id": self.model_id,
                    "tier": self.tier,
                    "session_id": self.session_id,
                    "task_id": self._task_id,
                },
            )
            await bus.send(msg)
            logger.info(
                f"[ModelRunner] thinking_complete 已发送: {self.model_id} "
                f"→ {_orch_channel(self.session_id)}"
            )
        except Exception as e:
            logger.warning(
                f"[ModelRunner] thinking_complete 发送失败 ({self.model_id}): {e}",
                exc_info=True
            )

    # ── 交互式工具处理 ──

# @link:block FnModulesThinkingCoreModelRunnerWaitForUserResponse_3dbe29 = Structure
    async def _wait_for_user_response(self, event_type: str, event_data: Dict[str, Any], timeout: float = None) -> Dict[str, Any]:
        """发送交互事件到 TUI 并等待用户响应

        timeout: None 时取 CORTEX_USER_INTERACTION_TIMEOUT（默认 30 分钟）；
        显式传 0 或负数表示不限时。超时返回 {"timeout": True} 并释放全局挂起。
        """
        if timeout is None:
            from modules.thinking.core import model_runner as _mr
            timeout = _mr.USER_INTERACTION_TIMEOUT
        future = asyncio.get_running_loop().create_future()
        request_id = f"{event_type}_{uuid.uuid4().hex[:8]}"
        event_data["request_id"] = request_id

        # 存储 Future 以便响应时 resolve
        if not hasattr(self, '_pending_user_responses'):
            self._pending_user_responses = {}
        self._pending_user_responses[request_id] = future

        # 通过安全事件回调直接推送到 TUI（与 security_review 同一通道）
        try:
            from infra.security_gate import emit_security_event as _emit_security_event
            # 提取交互式工具的额外字段，通过 extra_fields 传入 payload
            extra = {k: v for k, v in event_data.items()
                     if k not in ("action", "request_id") and v is not None}
            _emit_security_event(
                event_type=event_type,
                tool_name=event_type,
                caller_model_id=self.model_id,
                success=True,
                detail=event_data.get("reason", "") or event_data.get("question", ""),
                request_id=request_id,
                extra_fields=extra,
                session_id=self.session_id,
            )
            # 额外数据已通过 extra_fields 传入安全事件 payload
            # 同时通过 MessageBus 广播供其他订阅者使用
            from modules.thinking.communication.message_bus import (
                Message, MessageType, get_message_bus,
            )
            msg = Message(
                msg_type=MessageType.BROADCAST,
                sender=self.model_id,
                recipient="broadcast",
                content={"action": event_type, "request_id": request_id, **event_data},
                metadata={"event": event_type, "session_id": self.session_id, "request_id": request_id},
            )
            await get_message_bus().broadcast(msg)
        except Exception as e:
            self._pending_user_responses.pop(request_id, None)
            logger.warning(f"[ModelRunner] 交互事件发送失败: {e}")
            return {"response": "事件发送失败", "error": str(e)}

        try:
            # 挂起全局计时器：等待用户响应期间所有思考/轮次超时暂停
            from utils.suspension import Suspension
            Suspension.suspend()
            try:
                # 有上限等待（CORTEX_USER_INTERACTION_TIMEOUT，默认 1800s；0/负数不限时），
                # 由前端 interactive_response 或超时兜底结束，绝不永久挂起。
                wait_timeout = None if (timeout is None or timeout <= 0) else timeout
                return await asyncio.wait_for(future, timeout=wait_timeout)
            except asyncio.TimeoutError:
                return {"response": "用户未响应（超时）", "timeout": True}
            finally:
                Suspension.resume()
        finally:
            self._pending_user_responses.pop(request_id, None)

# @link:block FnModulesThinkingCoreModelRunnerResolveUserResponse_d0f093 = Structure
    def resolve_user_response(self, request_id: str, response: Dict[str, Any]):
        """TUI 调用此方法 resolve 等待中的 Future"""
        if hasattr(self, '_pending_user_responses'):
            future = self._pending_user_responses.get(request_id)
            if future and not future.done():
                future.set_result(response)
