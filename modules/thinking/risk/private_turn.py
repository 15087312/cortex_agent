"""Risk 模式双人私聊、唤醒与独立循环控制模块（private_turn）。

核心规则：
- 仅允许两位不同主管建立私聊线程；第三者与非参与总指挥无权读写。
- 严格维护独立循环计数器：
  - pair_exchanges[(lo, hi)] <= settings.private_exchanges_per_pair（默认 4）
  - total_pairs_used <= settings.max_pairs
  - 全局讨论轮次、私聊往返、自主任务配额、连锁深度分别计数，共享总预算。
- 收到已提交私信后，唤醒对方主管进行自主判断 → 可选自主任务 → 回帖/汇报/回复。
- 收到回复后允许再次自主判断，但若无新线索、决策拒绝、达到往返上限、取消或预算耗尽立即停止。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from modules.database.risk_private_repo import RiskPrivateRepository
from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.autonomous_task import (
    AutonomousRunnerFn,
    AutonomousTaskResult,
    execute_autonomous_task,
)
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import (
    MemberSpec,
    PrivateDecisionChoice,
    RiskSettingsModel,
)
from modules.thinking.risk.supervisor_decision import (
    DecisionModelFn,
    SupervisorDecisionContext,
    decide_after_dm,
)


@dataclass
class PrivateTurnOutcome:
    thread_id: str
    exchanges_completed: int
    stop_reason: str
    messages_posted: int = 0
    decisions: List[Dict[str, Any]] = field(default_factory=list)
    autonomous_results: List[AutonomousTaskResult] = field(default_factory=list)
    commander_reports: List[Dict[str, str]] = field(default_factory=list)


class PrivateTurnCoordinator:
    """管理单次 Risk 运行内主管间的双人私聊、唤醒与循环上限。"""

    def __init__(
        self,
        *,
        session_id: str,
        run_id: str,
        user_goal: str,
        settings: RiskSettingsModel,
        public_repo: RiskRepository,
        private_repo: RiskPrivateRepository,
        budget: RiskBudgetTracker,
        assignments_by_supervisor: Optional[Dict[str, Dict[str, Any]]] = None,
        cancel_event: Optional[asyncio.Event] = None,
        deadline: Optional[datetime] = None,
    ) -> None:
        self._session_id = session_id
        self._run_id = run_id
        self._user_goal = user_goal
        self._settings = settings
        self._public_repo = public_repo
        self._private_repo = private_repo
        self._budget = budget
        self._assignments = assignments_by_supervisor or {}
        self._cancel_event = cancel_event
        self._deadline = deadline
        self._pair_exchanges: Dict[Tuple[str, str], int] = {}
        self._used_pairs: set[Tuple[str, str]] = set()

    @staticmethod
    def _pair_key(a: MemberSpec, b: MemberSpec) -> Tuple[str, str]:
        return (a.member_id, b.member_id) if a.member_id < b.member_id else (b.member_id, a.member_id)

    def counters(self) -> Dict[str, Any]:
        return {
            "pairs_used": len(self._used_pairs),
            "max_pairs": self._settings.max_pairs,
            "pair_exchanges": {f"{k[0]}::{k[1]}": v for k, v in self._pair_exchanges.items()},
            "max_exchanges_per_pair": self._settings.private_exchanges_per_pair,
        }

    async def run_exchange(
        self,
        *,
        round_no: int,
        initiator: MemberSpec,
        peer: MemberSpec,
        initial_body: str,
        decision_fn: Optional[DecisionModelFn] = None,
        runner_fn: Optional[AutonomousRunnerFn] = None,
        target_expert_for_member: Optional[Dict[str, MemberSpec]] = None,
    ) -> PrivateTurnOutcome:
        """发起一次双人私聊并按规则有界唤醒对方持续判断。"""
        if not self._settings.private_enabled:
            return PrivateTurnOutcome(thread_id="", exchanges_completed=0, stop_reason="private_disabled")
        allowed_tiers = {"large", "supervisor", "expert"}
        if initiator.tier not in allowed_tiers or peer.tier not in allowed_tiers:
            return PrivateTurnOutcome(thread_id="", exchanges_completed=0, stop_reason="invalid_member_tier")
        if initiator.member_id == peer.member_id:
            return PrivateTurnOutcome(thread_id="", exchanges_completed=0, stop_reason="same_member")

        pk = self._pair_key(initiator, peer)
        if pk not in self._used_pairs and len(self._used_pairs) >= self._settings.max_pairs:
            return PrivateTurnOutcome(thread_id="", exchanges_completed=0, stop_reason="max_pairs_reached")
        self._used_pairs.add(pk)

        th = self._private_repo.get_or_create_thread(
            session_id=self._session_id,
            run_id=self._run_id,
            member_a=initiator.member_id,
            member_b=peer.member_id,
            retention_days=self._settings.private_retention_days,
        )
        thread_id = str(th["thread_id"])
        members_by_id = {initiator.member_id: initiator, peer.member_id: peer}

        # 发送首条私信
        cur_msg, _ = self._private_repo.post_message(
            thread_id=thread_id,
            sender_id=initiator.member_id,
            body=initial_body,
            round_no=round_no,
            request_id=f"dm_init_{uuid.uuid4().hex[:10]}",
        )
        outcome = PrivateTurnOutcome(
            thread_id=thread_id,
            exchanges_completed=0,
            stop_reason="completed",
            messages_posted=1,
        )
        if not self._settings.wake_supervisor_on_dm:
            outcome.stop_reason = "wake_disabled"
            return outcome

        has_new_clue = True
        is_plain_reply = False
        depth = 1

        while True:
            if self._cancel_event is not None and self._cancel_event.is_set():
                outcome.stop_reason = "cancelled"
                break

            done_cnt = self._pair_exchanges.get(pk, 0)
            if done_cnt >= self._settings.private_exchanges_per_pair:
                outcome.stop_reason = "max_exchanges_reached"
                break

            # 从服务端已提交消息和线程成员确定真实收信人
            sender_id = str(cur_msg["sender_id"])
            recipient_id = th["member_hi"] if sender_id == th["member_lo"] else th["member_lo"]
            sender = members_by_id[sender_id]
            recipient = members_by_id[recipient_id]

            asg = self._assignments.get(recipient.member_id) or {}
            target_exp = (target_expert_for_member or {}).get(recipient.member_id)
            thread_history: Tuple[Dict[str, Any], ...] = ()
            read_for_member = getattr(self._private_repo, "read_messages_for_member", None)
            if callable(read_for_member):
                try:
                    raw_hist = read_for_member(
                        thread_id=thread_id,
                        member_id=recipient.member_id,
                        after_seq=0,
                        limit=12,
                    )
                    cur_msg_id = str(cur_msg.get("message_id") or "")
                    hist_items: List[Dict[str, Any]] = []
                    for hm in (raw_hist or []):
                        if str(hm.get("message_id") or "") == cur_msg_id:
                            continue
                        hs_id = str(hm.get("sender_id") or "")
                        hs_obj = members_by_id.get(hs_id)
                        hist_items.append({
                            "seq": hm.get("seq"),
                            "round_no": hm.get("round_no", 0),
                            "sender_id": hs_id,
                            "sender_name": hs_obj.display_name if hs_obj else hs_id,
                            "body": str(hm.get("body") or ""),
                        })
                    thread_history = tuple(hist_items[-10:])
                except Exception:
                    thread_history = ()
            dec_ctx = SupervisorDecisionContext(
                run_id=self._run_id,
                round_no=round_no,
                thread_id=thread_id,
                message_id=str(cur_msg["message_id"]),
                sender=sender,
                recipient=recipient,
                message_body=str(cur_msg["body"]),
                user_goal=self._user_goal,
                has_assignment=bool(asg),
                assignment_id=str(asg.get("assignment_id") or ""),
                scope_version=int(asg.get("scope_version") or 1),
                has_new_clue=has_new_clue,
                is_plain_reply=is_plain_reply,
                autonomy_depth=depth,
                target_member=target_exp,
                thread_history=thread_history,
            )
            dec = await decide_after_dm(
                ctx=dec_ctx,
                settings=self._settings,
                private_repo=self._private_repo,
                decision_fn=decision_fn,
            )
            outcome.decisions.append({
                "recipient_id": recipient.member_id,
                "message_id": str(cur_msg["message_id"]),
                "decision": dec.decision.value,
                "accepted": dec.accepted,
                "reason_code": dec.reason_code,
                "duplicate": dec.duplicate,
            })
            if not dec.duplicate:
                self._pair_exchanges[pk] = done_cnt + 1
            outcome.exchanges_completed = self._pair_exchanges.get(pk, done_cnt)

            if dec.decision == PrivateDecisionChoice.DECLINE:
                outcome.stop_reason = f"declined:{dec.reason_code}"
                break

            if dec.decision == PrivateDecisionChoice.REQUEST_SCOPE:
                outcome.commander_reports.append({
                    "supervisor_id": recipient.member_id,
                    "kind": "scope_request",
                    "reason_code": dec.reason_code,
                    "body": f"[{recipient.display_name}] 请求扩大任务授权范围（原因代码：{dec.reason_code}）。",
                })
                outcome.stop_reason = "scope_requested"
                break

            reply_text = dec.reply_body
            next_has_clue = dec.has_new_clue

            if dec.accepted and runner_fn is not None:
                auto_res = await execute_autonomous_task(
                    run_id=self._run_id,
                    round_no=round_no,
                    supervisor=recipient,
                    assignment_id=str(asg.get("assignment_id") or ""),
                    scope_version=int(asg.get("scope_version") or 1),
                    operation_key=dec.operation_key,
                    check_kind=dec.check_kind,
                    objective=dec.structured_objective,
                    settings=self._settings,
                    repo=self._public_repo,
                    budget=self._budget,
                    runner_fn=runner_fn,
                    autonomy_depth=depth,
                    target_expert=target_exp if dec.decision == PrivateDecisionChoice.CONSULT_EXPERT else None,
                    private_body_to_redact=str(cur_msg["body"]),
                    cancel_event=self._cancel_event,
                    deadline=self._deadline,
                )
                outcome.autonomous_results.append(auto_res)
                if auto_res.commander_report:
                    outcome.commander_reports.append({
                        "supervisor_id": recipient.member_id,
                        "kind": "autonomous_report",
                        "body": auto_res.commander_report,
                    })
                if auto_res.private_reply:
                    reply_text = auto_res.private_reply
                next_has_clue = auto_res.has_new_clue
                if auto_res.executed:
                    depth += 1

            if not reply_text:
                outcome.stop_reason = "no_reply"
                break

            cur_msg, _ = self._private_repo.post_message(
                thread_id=thread_id,
                sender_id=recipient.member_id,
                body=reply_text,
                round_no=round_no,
                request_id=f"dm_rep_{uuid.uuid4().hex[:10]}",
            )
            outcome.messages_posted += 1
            has_new_clue = next_has_clue
            is_plain_reply = True

        return outcome
