"""Risk 模式主管自主任务执行器（autonomous_task）。

核心规则：
- 自主任务先通过 RiskRepository.reserve_autonomous_action 原子登记配额、去重与连锁深度。
- 复用既有 Agent / ModelRunner 执行边界（通过 runner_fn 回调注入），不另建多智能体引擎。
- 允许主管委派自己有权管理的专家；永久禁止主管正式委派同级主管。
- 严禁把私聊原文直接作为专家任务参数或公共黑板正文。
- 完成后可回传：私聊答复、公共黑板证据帖、总指挥汇报。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from modules.database.risk_repo import RiskRepository
from modules.thinking.risk.access import can_delegate
from modules.thinking.risk.autonomous_executor import AutonomousBudgetExhausted, AutonomousToolRunner
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class AutonomousTaskResult:
    action_id: str
    executed: bool
    status: str  # "completed" | "rejected" | "cancelled" | "failed" | "timeout"
    reason: str = ""
    public_evidence: str = ""
    commander_report: str = ""
    private_reply: str = ""
    has_new_clue: bool = False
    tokens_used: Optional[int] = None
    tool_trace: tuple = ()


# 复用现有 Runner 的执行回调：(supervisor, objective, target_expert, check_kind) -> dict
AutonomousRunnerFn = Callable[
    [MemberSpec, str, Optional[MemberSpec], str],
    Awaitable[Dict[str, Any]],
]


def _sanitize_objective(objective: str, private_body: str) -> str:
    """防止私聊原文或其敏感片段直接作为下级任务参数或公共黑板正文（忽略大小写，含短数字验证码）。"""
    import re
    obj = (objective or "").strip()
    priv = (private_body or "").strip()
    if not priv or not obj:
        return obj or "核查当前用户目标相关的只读事实与证据"
    obj = re.sub(re.escape(priv), "[已脱敏的私聊线索]", obj, flags=re.IGNORECASE)
    segments = [
        s.strip()
        for s in re.split(r"[\s，。；：、,:;!?！？()（）\[\]{}\"'<>]+", priv)
        if len(s.strip()) >= 6 or (len(s.strip()) >= 4 and s.strip().isdigit())
    ]
    for seg in sorted(set(segments), key=len, reverse=True):
        obj = re.sub(re.escape(seg), "[已脱敏]", obj, flags=re.IGNORECASE)
    return obj.strip() or "核查当前用户目标相关的只读事实与证据"


async def execute_autonomous_task(
    *,
    run_id: str,
    round_no: int,
    supervisor: MemberSpec,
    assignment_id: str,
    scope_version: int,
    operation_key: str,
    check_kind: str,
    objective: str,
    settings: RiskSettingsModel,
    repo: RiskRepository,
    budget: RiskBudgetTracker,
    runner_fn: AutonomousRunnerFn,
    autonomy_depth: int = 1,
    target_expert: Optional[MemberSpec] = None,
    private_body_to_redact: str = "",
    cancel_event: Optional[asyncio.Event] = None,
    deadline: Optional[datetime] = None,
) -> AutonomousTaskResult:
    """登记、鉴权、执行并回报一次主管自主任务。"""
    action_id = f"act_{uuid.uuid4().hex[:12]}"

    if cancel_event is not None and cancel_event.is_set():
        return AutonomousTaskResult(
            action_id=action_id,
            executed=False,
            status="cancelled",
            reason="run_cancelled",
        )

    # 1. 若委派专家，强制权限校验（永久禁止同级主管正式委派）
    if target_expert is not None:
        ok, perm_reason = can_delegate(
            supervisor,
            target_expert,
            allow_expert_delegation=settings.allow_autonomous_expert_delegation,
        )
        if not ok:
            return AutonomousTaskResult(
                action_id=action_id,
                executed=False,
                status="rejected",
                reason=perm_reason,
            )

    # 2. 先校验剩余时间与共享预算，避免后续失败白白扣减自主任务配额
    rem: float = float(settings.round_timeout_s)
    if deadline is not None:
        rem = min(rem, (deadline - _utcnow()).total_seconds())
    if rem <= 0:
        return AutonomousTaskResult(
            action_id=action_id,
            executed=False,
            status="timeout",
            reason="deadline_exceeded",
        )

    ok_b, b_reason, rsv_id = budget.reserve(category="autonomous", estimated_tokens=1024)
    if not ok_b:
        return AutonomousTaskResult(
            action_id=action_id,
            executed=False,
            status="rejected",
            reason=b_reason or "budget_exhausted",
        )

    # 3. 原子登记配额、跨轮去重与连锁深度；若被拒绝则归还预占预算
    reserved, res_reason, _ = repo.reserve_autonomous_action(
        run_id=run_id,
        action_id=action_id,
        round_no=round_no,
        supervisor_id=supervisor.member_id,
        assignment_id=assignment_id or f"self_{supervisor.member_id}",
        scope_version=scope_version,
        operation_key=operation_key,
        check_kind=check_kind,
        max_per_supervisor=settings.max_autonomous_tasks_per_supervisor,
        autonomy_depth=autonomy_depth,
        max_autonomy_depth=settings.max_autonomy_depth,
    )
    if not reserved:
        budget.refund(rsv_id)
        return AutonomousTaskResult(
            action_id=action_id,
            executed=False,
            status="rejected",
            reason=res_reason,
        )

    safe_objective = _sanitize_objective(objective, private_body_to_redact)
    try:
        args = (supervisor, safe_objective, target_expert, check_kind)
        if isinstance(runner_fn, AutonomousToolRunner):
            work = runner_fn.run_metered(
                *args, budget=budget, first_reservation=rsv_id, cancel_event=cancel_event,
            )
        else:
            budget.mark_dispatched(rsv_id)
            work = runner_fn(*args)
        out = await asyncio.wait_for(work, timeout=rem)
        out = out or {}
        tokens = out.get("tokens_used")
        if not isinstance(runner_fn, AutonomousToolRunner):
            budget.settle(rsv_id, actual_tokens=tokens if isinstance(tokens, int) else None)
    except AutonomousBudgetExhausted as exc:
        return AutonomousTaskResult(
            action_id=action_id, executed=True, status="rejected", reason=str(exc),
        )
    except asyncio.TimeoutError:
        budget.settle(rsv_id, actual_tokens=None)
        return AutonomousTaskResult(
            action_id=action_id,
            executed=True,
            status="timeout",
            reason="task_timeout",
        )
    except asyncio.CancelledError:
        budget.settle(rsv_id, actual_tokens=None)
        return AutonomousTaskResult(
            action_id=action_id,
            executed=True,
            status="cancelled",
            reason="cancelled_in_flight",
        )
    except Exception as exc:
        budget.settle(rsv_id, actual_tokens=None)
        return AutonomousTaskResult(
            action_id=action_id,
            executed=True,
            status="failed",
            reason=str(exc),
        )

    # 4. 结构化输出防私聊原文泄漏
    pub_ev = _sanitize_objective(str(out.get("public_evidence") or ""), private_body_to_redact)
    if not str(out.get("public_evidence") or "").strip():
        pub_ev = ""
    cmd_rep = _sanitize_objective(str(out.get("commander_report") or ""), private_body_to_redact)
    if not str(out.get("commander_report") or "").strip():
        cmd_rep = ""
    priv_rep = str(out.get("private_reply") or "").strip()

    # 5. 发布公开证据到公共黑板（仅公开脱敏证据）
    if pub_ev:
        repo.append_public_post(
            run_id=run_id,
            round_no=round_no,
            sender_id=supervisor.member_id,
            sender_name=supervisor.display_name,
            sender_tier="supervisor",
            kind="evidence",
            body=pub_ev,
            request_id=f"auto_ev_{action_id}",
        )

    return AutonomousTaskResult(
        action_id=action_id,
        executed=True,
        status="completed",
        reason="ok",
        public_evidence=pub_ev,
        commander_report=cmd_rep,
        private_reply=priv_rep,
        has_new_clue=bool(out.get("has_new_clue", False)),
        tokens_used=out.get("tokens_used") if isinstance(out.get("tokens_used"), int) else None,
        tool_trace=tuple(out.get("tool_trace") or ()),
    )
