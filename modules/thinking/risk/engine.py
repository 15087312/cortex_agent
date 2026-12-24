"""Risk 模式多轮讨论执行引擎。

设计依据：docs/RISK_MODE_ARCHITECTURE.md §4 / §5.2 / §7。
- 由服务器递增轮次并执行固定/自适应终止判定，模型无权跳过固定轮数。
- 每次调用前通过 RiskBudgetTracker 预占额度，调用后按实际 usage 结算。
- 所有公开结果先落库再发射事件；终态通过 finalize_run_once 保证唯一正式答复。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol

from modules.database.risk_repo import RiskRepository, get_risk_repo
from modules.thinking.risk.budget import RiskBudgetTracker
from modules.thinking.risk.contracts import (
    MemberSpec,
    RunSpec,
    RunState,
    StopReason,
)
from modules.thinking.risk.rounds import (
    ActiveRiskRun,
    get_active_risk_run_registry,
    should_continue_after_review,
)
from utils.logger import setup_logger

logger = setup_logger("risk_engine")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass
class ModelTurnResult:
    """单次有界模型讨论/评审调用的返回结构。"""
    public_post: str
    evidence_refs: List[str] = field(default_factory=list)
    open_items: List[str] = field(default_factory=list)
    checks: Dict[str, bool] = field(default_factory=dict)
    has_blocking_issues: bool = False
    has_new_evidence: bool = True
    has_feasible_checks: bool = False
    next_question: str = ""
    draft_final: str = ""
    suggest_stop: bool = False
    tokens_used: Optional[int] = None


class RiskModelCaller(Protocol):
    async def call_commander_open(
        self,
        *,
        spec: RunSpec,
        round_no: int,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        interjections: List[Dict[str, Any]],
    ) -> ModelTurnResult: ...

    async def call_supervisor_report(
        self,
        *,
        spec: RunSpec,
        supervisor: MemberSpec,
        round_no: int,
        question: str,
        board_posts: List[Dict[str, Any]],
    ) -> ModelTurnResult: ...

    async def call_commander_review(
        self,
        *,
        spec: RunSpec,
        round_no: int,
        question: str,
        reports: List[Dict[str, Any]],
        missing_members: List[str],
        board_posts: List[Dict[str, Any]],
    ) -> ModelTurnResult: ...

    async def call_commander_finalize(
        self,
        *,
        spec: RunSpec,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        stop_reason: str,
    ) -> ModelTurnResult: ...


EventEmitter = Callable[[Dict[str, Any]], Awaitable[None]]


async def run_risk_session(
    *,
    spec: RunSpec,
    user_input: str,
    caller: RiskModelCaller,
    repo: Optional[RiskRepository] = None,
    emit_event: Optional[EventEmitter] = None,
    final_message_id_factory: Optional[Callable[[str], str]] = None,
    output_reviewer: Optional[Callable[[str], Awaitable[str]]] = None,
    recall_stats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """执行一次完整的 Risk 多轮协作运行。"""
    db = repo or get_risk_repo()
    cfg = spec.settings
    commanders = [m for m in spec.roster if m.tier == "large"]
    supervisors = [m for m in spec.roster if m.tier == "supervisor"][: cfg.max_supervisors]
    commander = commanders[0] if commanders else MemberSpec(
        member_id="orchestrator",
        instance_id="orchestrator",
        owner_id="large::orchestrator",
        tier="large",
        display_name="总指挥",
        role="orchestrator",
    )

    async def _emit(event_name: str, round_no: int = 0, data: Optional[Dict[str, Any]] = None) -> None:
        if emit_event is None:
            return
        try:
            await emit_event({
                "type": "risk",
                "event": event_name,
                "event_id": f"rev_{uuid.uuid4().hex[:12]}",
                "session_id": spec.session_id,
                "run_id": spec.run_id,
                "round_no": round_no,
                "data": data or {},
            })
        except Exception as exc:
            logger.debug("[risk_engine] 事件推送失败 (非致命): %s", exc)

    # 1. 创建运行记录（幂等）
    run_rec, created = db.create_run(
        session_id=spec.session_id,
        run_id=spec.run_id,
        client_request_id=spec.client_request_id,
        user_message_id=spec.user_message_id,
        mode="risk",
        config_version=spec.config_version,
        config_snapshot=cfg.model_dump(mode="json"),
        memory_lib_id=spec.memory_lib_id,
        target_rounds=cfg.rounds,
        round_policy=cfg.round_policy,
        generation=spec.generation,
    )
    if not created:
        return run_rec

    # 登记成员
    db.register_member(
        run_id=spec.run_id,
        member_id=commander.member_id,
        instance_id=commander.instance_id,
        owner_id=commander.owner_id,
        tier="large",
        display_name=commander.display_name,
        role=commander.role,
        can_delegate_experts=True,
        joined_seq=0,
    )
    for sup in supervisors:
        db.register_member(
            run_id=spec.run_id,
            member_id=sup.member_id,
            instance_id=sup.instance_id,
            owner_id=sup.owner_id,
            tier="supervisor",
            display_name=sup.display_name,
            role=sup.role,
            can_delegate_experts=sup.can_delegate_experts,
            joined_seq=0,
        )

    if recall_stats is not None:
        db.update_run_state(spec.run_id, recall_stats=recall_stats, expected_generation=spec.generation)

    # 预检：未配置可用主管直接明确失败
    if not supervisors:
        msg = "未配置可用主管，无法启动 Risk 多轮讨论。请先在编排页启用至少 1 位主管。"
        final_msg_id = (
            final_message_id_factory(msg) if final_message_id_factory else f"msg_{uuid.uuid4().hex[:12]}"
        )
        db.finalize_run_once(
            spec.run_id,
            terminal_state=RunState.FAILED.value,
            stop_reason=StopReason.NO_SUPERVISORS.value,
            final_response=msg,
            final_message_id=final_msg_id,
            completed_rounds=0,
            attempted_rounds=0,
            expected_generation=spec.generation,
        )
        await _emit("run.finished", 0, {
            "state": RunState.FAILED.value,
            "stop_reason": StopReason.NO_SUPERVISORS.value,
            "completed_rounds": 0,
            "attempted_rounds": 0,
        })
        return db.get_run(spec.run_id) or {}

    registry = get_active_risk_run_registry()
    active = ActiveRiskRun(
        session_id=spec.session_id,
        run_id=spec.run_id,
        generation=spec.generation,
        task=asyncio.current_task(),
    )
    registry.register(active)

    budget = RiskBudgetTracker(
        max_model_calls=cfg.max_model_calls,
        max_total_tokens=cfg.max_total_tokens,
        reserve_final_calls=1,
    )

    attempted_rounds = 0
    completed_rounds = 0
    consecutive_stagnant = 0
    draft_final = ""
    terminal_state = RunState.COMPLETED
    stop_reason = StopReason.FIXED_COMPLETED
    deadline = _utcnow() + timedelta(seconds=cfg.run_timeout_s)

    try:
        # 发布初始用户目标到公共黑板
        db.append_public_post(
            run_id=spec.run_id,
            round_no=0,
            sender_id="user",
            sender_name="用户",
            sender_tier="user",
            kind="goal",
            body=user_input,
            request_id=f"goal_{spec.run_id}",
        )
        await _emit("run.started", 0, {
            "target_rounds": cfg.rounds,
            "round_policy": cfg.round_policy,
            "supervisors": [s.display_name for s in supervisors],
        })

        # 为每名主管登记初始正式指派
        for sup in supervisors:
            db.create_assignment(
                run_id=spec.run_id,
                supervisor_id=sup.member_id,
                issued_by=commander.member_id,
                objective=user_input,
                allowed_actions=["analyze", "post_public", "report"],
                criteria=[],
                scope_version=1,
            )

        # 第 1 轮发起
        round_no = 1
        current_question = user_input
        db.update_run_state(
            spec.run_id,
            state=RunState.DISCUSSING.value,
            expected_generation=spec.generation,
        )

        # 首次总指挥发起调用
        ok, _, rsv_id = budget.reserve(category="required")
        if not ok:
            terminal_state = RunState.PARTIAL
            stop_reason = StopReason.BUDGET_EXHAUSTED
        else:
            try:
                board_now = db.list_public_posts(spec.run_id, after_seq=0, limit=100)["items"]
                open_res = await caller.call_commander_open(
                    spec=spec,
                    round_no=1,
                    user_input=user_input,
                    board_posts=board_now,
                    interjections=[],
                )
                budget.settle(rsv_id, actual_tokens=open_res.tokens_used)
                current_question = open_res.next_question or open_res.public_post or user_input
                db.append_public_post(
                    run_id=spec.run_id,
                    round_no=1,
                    sender_id=commander.member_id,
                    sender_name=commander.display_name,
                    sender_tier="large",
                    kind="question",
                    body=open_res.public_post or current_question,
                    evidence_refs=open_res.evidence_refs,
                    request_id=f"open_r1",
                )
            except Exception:
                budget.refund(rsv_id)
                raise

        sem = asyncio.Semaphore(max(1, cfg.max_parallel))

        while not active.cancel_event.is_set() and stop_reason != StopReason.BUDGET_EXHAUSTED:
            if _utcnow() >= deadline:
                terminal_state = RunState.PARTIAL
                stop_reason = StopReason.TIMEOUT
                break

            attempted_rounds = round_no
            # 拉取阶段边界上的用户补充
            interjections: List[Dict[str, Any]] = []
            while not active.interjections.empty():
                item = active.interjections.get_nowait()
                interjections.append(item)
                db.append_public_post(
                    run_id=spec.run_id,
                    round_no=round_no,
                    sender_id="user",
                    sender_name="用户",
                    sender_tier="user",
                    kind="interjection",
                    body=item["content"],
                    request_id=f"ij_{item.get('message_id') or uuid.uuid4().hex[:8]}",
                )

            round_deadline = _utcnow() + timedelta(seconds=cfg.round_timeout_s)
            db.upsert_round(
                run_id=spec.run_id,
                round_no=round_no,
                question=current_question,
                expected_members=[s.member_id for s in supervisors],
                state="open",
                deadline_at=round_deadline,
            )
            db.update_run_state(
                spec.run_id,
                state=RunState.DISCUSSING.value,
                attempted_rounds=attempted_rounds,
                completed_rounds=completed_rounds,
                usage=budget.snapshot(),
                expected_generation=spec.generation,
            )
            await _emit("round.opened", round_no, {"question": current_question})

            # 并行收集主管报告
            board_snapshot = db.list_public_posts(spec.run_id, after_seq=0, limit=100)["items"]

            async def _run_sup(sup: MemberSpec) -> tuple[str, Optional[Dict[str, Any]]]:
                async with sem:
                    if active.cancel_event.is_set():
                        return sup.member_id, None
                    ok_s, _, rsv_s = budget.reserve(category="required")
                    if not ok_s:
                        return sup.member_id, None
                    try:
                        res = await asyncio.wait_for(
                            caller.call_supervisor_report(
                                spec=spec,
                                supervisor=sup,
                                round_no=round_no,
                                question=current_question,
                                board_posts=board_snapshot,
                            ),
                            timeout=cfg.round_timeout_s,
                        )
                        budget.settle(rsv_s, actual_tokens=res.tokens_used)
                        post, _ = db.append_public_post(
                            run_id=spec.run_id,
                            round_no=round_no,
                            sender_id=sup.member_id,
                            sender_name=sup.display_name,
                            sender_tier="supervisor",
                            kind="report",
                            body=res.public_post,
                            evidence_refs=res.evidence_refs,
                            request_id=f"rep_r{round_no}_{sup.member_id}",
                        )
                        await _emit("board.posted", round_no, {
                            "post_id": post["post_id"],
                            "public_seq": post["public_seq"],
                            "sender_id": sup.member_id,
                            "sender_name": sup.display_name,
                            "kind": "report",
                        })
                        return sup.member_id, {
                            "member_id": sup.member_id,
                            "post_id": post["post_id"],
                            "public_post": res.public_post,
                            "evidence_refs": res.evidence_refs,
                            "open_items": res.open_items,
                            "has_new_evidence": res.has_new_evidence,
                        }
                    except Exception as exc:
                        budget.refund(rsv_s)
                        logger.warning(
                            "[risk_engine] 主管回报失败 round=%s member=%s: %s",
                            round_no, sup.member_id, exc,
                        )
                        return sup.member_id, None

            sup_results = await asyncio.gather(*[_run_sup(s) for s in supervisors])
            reports: List[Dict[str, Any]] = []
            report_refs: Dict[str, str] = {}
            missing_members: List[str] = []
            for mid, rep in sup_results:
                if rep is None:
                    missing_members.append(mid)
                else:
                    reports.append(rep)
                    report_refs[mid] = rep["post_id"]

            if not reports:
                terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
                stop_reason = StopReason.ALL_SUPERVISORS_FAILED
                break

            # 固定本轮高水位，进入评审
            public_cutoff = db.latest_public_seq(spec.run_id)
            db.update_run_state(
                spec.run_id,
                state=RunState.REVIEWING.value,
                usage=budget.snapshot(),
                expected_generation=spec.generation,
            )

            ok_rev, _, rsv_rev = budget.reserve(category="required")
            if not ok_rev:
                terminal_state = RunState.PARTIAL
                stop_reason = StopReason.BUDGET_EXHAUSTED
                break

            try:
                board_for_review = db.list_public_posts(spec.run_id, after_seq=0, limit=100)["items"]
                rev_res = await caller.call_commander_review(
                    spec=spec,
                    round_no=round_no,
                    question=current_question,
                    reports=reports,
                    missing_members=missing_members,
                    board_posts=board_for_review,
                )
                budget.settle(rsv_rev, actual_tokens=rev_res.tokens_used)
            except Exception:
                budget.refund(rsv_rev)
                raise

            # 至少一份有效主管回报且总指挥成功评审 → 完成轮数 +1
            completed_rounds += 1
            if rev_res.draft_final:
                draft_final = rev_res.draft_final

            if rev_res.has_new_evidence or any(r.get("has_new_evidence") for r in reports):
                consecutive_stagnant = 0
            else:
                consecutive_stagnant += 1

            all_checks_passed = bool(rev_res.checks) and all(rev_res.checks.values())
            should_cont, stop_opt = should_continue_after_review(
                settings=cfg,
                completed_rounds=completed_rounds,
                all_checks_passed=all_checks_passed,
                has_blocking_issues=rev_res.has_blocking_issues,
                has_new_evidence=(consecutive_stagnant == 0),
                has_feasible_checks=rev_res.has_feasible_checks,
                consecutive_stagnant_rounds=consecutive_stagnant,
            )

            db.complete_round_review(
                run_id=spec.run_id,
                round_no=round_no,
                report_refs=report_refs,
                missing_members=missing_members,
                public_cutoff=public_cutoff,
                decision={
                    "continue": should_cont,
                    "stop_reason": stop_opt.value if stop_opt else "",
                    "checks": rev_res.checks,
                    "has_blocking_issues": rev_res.has_blocking_issues,
                    "next_question": rev_res.next_question,
                },
            )
            db.append_public_post(
                run_id=spec.run_id,
                round_no=round_no,
                sender_id=commander.member_id,
                sender_name=commander.display_name,
                sender_tier="large",
                kind="review",
                body=rev_res.public_post,
                evidence_refs=rev_res.evidence_refs,
                request_id=f"rev_r{round_no}",
            )
            db.update_run_state(
                spec.run_id,
                completed_rounds=completed_rounds,
                attempted_rounds=attempted_rounds,
                usage=budget.snapshot(),
                expected_generation=spec.generation,
            )
            await _emit("round.reviewed", round_no, {
                "completed_rounds": completed_rounds,
                "continue": should_cont,
                "missing_members": missing_members,
            })
            await _emit("budget.updated", round_no, budget.snapshot())

            if not should_cont:
                stop_reason = stop_opt or StopReason.FIXED_COMPLETED
                break

            round_no += 1
            current_question = rev_res.next_question or f"第 {round_no} 轮：请继续核实反例、证据与约束。"

        # 取消优先：不再启动收尾模型
        if active.cancel_event.is_set():
            terminal_state = RunState.CANCELLED
            stop_reason = StopReason.USER_CANCELLED
            final_text = "[任务已停止] 已保留当前已完成的公开讨论记录。"
        else:
            db.update_run_state(
                spec.run_id,
                state=RunState.FINALIZING.value,
                expected_generation=spec.generation,
            )
            final_text = draft_final
            ok_fin, _, rsv_fin = budget.reserve(category="required")
            if ok_fin:
                try:
                    board_all = db.list_public_posts(spec.run_id, after_seq=0, limit=200)["items"]
                    fin_res = await caller.call_commander_finalize(
                        spec=spec,
                        user_input=user_input,
                        board_posts=board_all,
                        stop_reason=stop_reason.value,
                    )
                    budget.settle(rsv_fin, actual_tokens=fin_res.tokens_used)
                    if fin_res.draft_final or fin_res.public_post:
                        final_text = fin_res.draft_final or fin_res.public_post
                except Exception:
                    budget.refund(rsv_fin)
                    if not final_text:
                        final_text = f"已完成 {completed_rounds} 轮讨论（收尾生成失败，停止原因：{stop_reason.value}）。"
            if not final_text:
                final_text = f"已完成 {completed_rounds} 轮讨论（停止原因：{stop_reason.value}）。"
            if output_reviewer is not None:
                final_text = await output_reviewer(final_text)

    except asyncio.CancelledError:
        terminal_state = RunState.CANCELLED
        stop_reason = StopReason.USER_CANCELLED
        final_text = "[任务已停止] 已保留当前已完成的公开讨论记录。"
    except Exception as exc:
        logger.error("[risk_engine] 运行异常: %s", exc)
        terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
        stop_reason = StopReason.UNRECOVERABLE_ERROR
        final_text = f"Risk 运行异常中止（已完成 {completed_rounds} 轮）。"
    finally:
        registry.unregister(spec.session_id, spec.run_id)

    final_msg_id = (
        final_message_id_factory(final_text) if final_message_id_factory else f"msg_{uuid.uuid4().hex[:12]}"
    )
    db.finalize_run_once(
        spec.run_id,
        terminal_state=terminal_state.value,
        stop_reason=stop_reason.value,
        final_response=final_text,
        final_message_id=final_msg_id,
        completed_rounds=completed_rounds,
        attempted_rounds=attempted_rounds,
        usage=budget.snapshot(),
        expected_generation=spec.generation,
    )
    await _emit("run.finished", completed_rounds, {
        "state": terminal_state.value,
        "stop_reason": stop_reason.value,
        "completed_rounds": completed_rounds,
        "attempted_rounds": attempted_rounds,
        "final_message_id": final_msg_id,
        "usage": budget.snapshot(),
    })
    return db.get_run(spec.run_id) or {}
