"""Risk 模式多轮讨论执行引擎。

设计依据：docs/RISK_MODE_ARCHITECTURE.md §4 / §5.2 / §7。
- 先抢占 session 活跃槽位再写库或调用模型，防并发两个不同 run_id 同时执行。
- 严格按 supervisor_ids 解析激活主管后再应用 max_supervisors。
- 校验主管报告非空且支持 retry_limit 重试；空白/无效报告不得计数。
- 调用发起前 mark_dispatched()，已发起调用异常时保守结算而非退款。
- 开场、主管、评审、收尾统一受剩余截止时间约束。
- 仅当 finalize_run_once 返回 True 时才发射 run.finished。
"""
from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Protocol, Tuple

from modules.database.risk_repo import RiskRepository, get_risk_repo
from modules.thinking.risk.budget import RiskBudgetTracker, TurnBudget, TurnBudgetExhausted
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


def _remaining_seconds(deadline: datetime, cap: Optional[float] = None) -> float:
    rem = (deadline - _utcnow()).total_seconds()
    if cap is not None:
        rem = min(rem, float(cap))
    return max(0.0, rem)


def _resolve_supervisors(spec: RunSpec) -> tuple[List[MemberSpec], List[str]]:
    """按 supervisor_ids 稳定 ID 解析激活主管，再应用 max_supervisors。

    Returns: (selected_supervisors, missing_or_invalid_ids)
    """
    cfg = spec.settings
    available = [m for m in spec.roster if m.tier == "supervisor"]
    by_id: Dict[str, MemberSpec] = {}
    for m in available:
        by_id.setdefault(m.member_id, m)
        if m.instance_id:
            by_id.setdefault(m.instance_id, m)

    missing: List[str] = []
    if cfg.supervisor_ids:
        selected: List[MemberSpec] = []
        seen_members: set[str] = set()
        for sid in cfg.supervisor_ids:
            found = by_id.get(sid)
            if found is None:
                missing.append(sid)
                continue
            m = found
            if m.member_id in seen_members:
                continue
            seen_members.add(m.member_id)
            selected.append(m)
            if len(selected) >= cfg.max_supervisors:
                break
        return selected, missing
    return available[: cfg.max_supervisors], missing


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
    private_requests: List[Dict[str, Any]] = field(default_factory=list)
    assigned_supervisors: List[str] = field(default_factory=list)
    assigned_experts: List[str] = field(default_factory=list)
    # 调度模式 override：""=跟随配置；"parallel"=并发；"sequential"=顺序（后者可见前者刚发帖）
    dispatch_mode: str = ""
    # 总指挥开场时自行决定：False = 无需主管协作，直接给用户答复（仅 min_rounds=0 的自适应策略生效）
    need_supervisors: bool = True


class RiskModelCaller(Protocol):
    async def call_commander_open(
        self,
        *,
        spec: RunSpec,
        round_no: int,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        interjections: List[Dict[str, Any]],
        on_delta: Optional[Callable[[str], Any]] = None,
        meter: Optional[TurnBudget] = None,
    ) -> ModelTurnResult: ...

    async def call_supervisor_report(
        self,
        *,
        spec: RunSpec,
        supervisor: MemberSpec,
        round_no: int,
        question: str,
        board_posts: List[Dict[str, Any]],
        dm_receipts: Optional[List[Dict[str, Any]]] = None,
        meter: Optional[TurnBudget] = None,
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
        private_receipts: Optional[List[Dict[str, Any]]] = None,
        meter: Optional[TurnBudget] = None,
    ) -> ModelTurnResult: ...

    async def call_commander_finalize(
        self,
        *,
        spec: RunSpec,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        stop_reason: str,
        meter: Optional[TurnBudget] = None,
        on_delta: Optional[Callable[[str], Any]] = None,
    ) -> ModelTurnResult: ...


EventEmitter = Callable[[Dict[str, Any]], Awaitable[None]]


def _estimate_call_tokens(board_posts: List[Dict[str, Any]], extra_text: str = "") -> int:
    chars = len(extra_text) + sum(len(str(p.get("body", ""))) for p in board_posts)
    return max(512, chars // 2 + 512)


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
    defer_finalize: bool = False,
    recaller: Optional[Any] = None,
    private_repo: Optional[Any] = None,
    decision_fn: Optional[Any] = None,
    autonomous_runner_fn: Optional[Any] = None,
    history: Optional[List[Dict[str, Any]]] = None,
    conscience_guidance: str = "",
) -> Dict[str, Any]:
    """执行一次完整的 Risk 多轮协作运行。"""
    db = repo or get_risk_repo()
    cfg = spec.settings
    registry = get_active_risk_run_registry()

    # 1. 先按 session 抢占活跃槽位（阻止并发不同 run_id 同时写库或调模型）
    active = ActiveRiskRun(
        session_id=spec.session_id,
        run_id=spec.run_id,
        generation=spec.generation,
        task=asyncio.current_task(),
    )
    if not registry.register(active):
        return {
            "run_id": spec.run_id,
            "session_id": spec.session_id,
            "state": "conflict",
            "stop_reason": "session_busy",
            "completed_rounds": 0,
            "attempted_rounds": 0,
            "final_response": "",
        }

    commanders = [m for m in spec.roster if m.tier == "large"]
    supervisors, missing_sup_ids = _resolve_supervisors(spec)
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

    _stream_loop = asyncio.get_running_loop()
    _stream_tasks: list = []

    def _emit_chunk(delta: str) -> None:
        if emit_event is None or not delta:
            return
        payload = {
            "type": "chunk",
            "content": delta,
            "role": "assistant",
            "session_id": spec.session_id,
            "data": {
                "identity_name": commander.display_name,
                "tier": "large",
                "turn": 0,
                "run_id": spec.run_id,
                "risk_stream": True,
            },
        }
        try:
            res = emit_event(payload)
            if asyncio.iscoroutine(res):
                task = _stream_loop.create_task(res)
                _stream_tasks.append(task)
                if len(_stream_tasks) > 64:
                    _stream_tasks[:] = [t for t in _stream_tasks if not t.done()]
        except Exception as exc:
            logger.debug("[risk_engine] 流式块推送失败 (非致命): %s", exc)

    async def _flush_stream_tasks() -> None:
        if not _stream_tasks:
            return
        pending = [t for t in _stream_tasks if not t.done()]
        _stream_tasks.clear()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    attempted_rounds = 0
    completed_rounds = 0
    consecutive_stagnant = 0
    draft_final = ""
    terminal_state = RunState.COMPLETED
    stop_reason = StopReason.FIXED_COMPLETED
    final_text = ""
    direct_answer_done = False
    deadline = _utcnow() + timedelta(seconds=cfg.run_timeout_s)
    budget = RiskBudgetTracker(
        max_model_calls=cfg.max_model_calls,
        max_total_tokens=cfg.max_total_tokens,
        reserve_final_calls=1,
    )

    def _turn_options(reservation: str) -> dict:
        # 真实适配器在消息和工具装配后才标记派发。外部单次调用适配器仍由调度器计费。
        if getattr(caller, "metered_turns", False) is True:
            return {"meter": TurnBudget(budget, reservation, active.cancel_event)}
        budget.mark_dispatched(reservation)
        return {}

    try:
        # 2. 创建运行记录（幂等）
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
            registry.unregister(spec.session_id, spec.run_id)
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
        max_experts = max(0, int(cfg.max_experts))
        approved_experts = [m for m in spec.roster if m.tier == "expert"][:max_experts]
        for exp in approved_experts:
            db.register_member(
                run_id=spec.run_id,
                member_id=exp.member_id,
                instance_id=exp.instance_id,
                owner_id=exp.owner_id,
                tier="expert",
                display_name=exp.display_name,
                role=exp.role,
                can_delegate_experts=False,
                joined_seq=0,
            )

        if recall_stats is not None:
            db.update_run_state(spec.run_id, recall_stats=recall_stats, expected_generation=spec.generation)

        # 预检：未配置可用主管直接明确失败
        if not supervisors:
            detail = f"（未找到指定主管: {', '.join(missing_sup_ids)}）" if missing_sup_ids else ""
            terminal_state = RunState.FAILED
            stop_reason = StopReason.NO_SUPERVISORS
            final_text = f"未配置可用主管{detail}，无法启动 Risk 多轮讨论。请先在编排页启用至少 1 位主管。"
        else:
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
            _priv_ready_early = False
            if cfg.private_enabled:
                try:
                    from modules.thinking.risk.api import is_private_isolation_ready
                    _priv_ready_early = (private_repo is not None) or bool(is_private_isolation_ready())
                except (ImportError, RuntimeError, OSError):
                    _priv_ready_early = private_repo is not None
            await _emit("run.started", 0, {
                "target_rounds": cfg.rounds,
                "round_policy": cfg.round_policy,
                "supervisors": [s.display_name for s in supervisors],
                "private_isolation_ready": bool(cfg.private_enabled and _priv_ready_early),
            })

            # 默认记忆召回器：未显式传入时自动创建，确保真实聊天主路径具备按 owner 隔离的深度召回能力
            active_recaller = recaller
            if active_recaller is None:
                try:
                    from modules.thinking.risk.recall import RiskMemoryRecaller
                    active_recaller = RiskMemoryRecaller(cfg, deep_recall_ok=True)
                except (ImportError, RuntimeError, ValueError, TypeError) as _rc_init_err:
                    logger.debug("[risk_engine] 默认记忆召回器初始化跳过: %s", _rc_init_err)
                    active_recaller = None

            # 参与成员名册：严格限制为本次运行实际获准的成员（总指挥 + 入选主管 + 名册专家），避免未入选主管绕过筛选参与私聊
            all_members_by_id: Dict[str, MemberSpec] = {commander.member_id: commander}
            for _s in supervisors:
                all_members_by_id.setdefault(_s.member_id, _s)
            for _e in approved_experts:
                all_members_by_id.setdefault(_e.member_id, _e)

            # 区分讨论成员与正式指派负责人（开场后按总指挥指定更新，未指定时仅登记主负责人）
            assignments_by_supervisor: Dict[str, Dict[str, Any]] = {}
            def _assign_owners(owner_ids: List[str], objective_text: str) -> None:
                for oid in owner_ids:
                    if oid in assignments_by_supervisor:
                        continue
                    sup_obj = next((s for s in supervisors if s.member_id == oid), None)
                    if sup_obj is None:
                        continue
                    asg_rec = db.create_assignment(
                        run_id=spec.run_id,
                        supervisor_id=sup_obj.member_id,
                        issued_by=commander.member_id,
                        objective=objective_text,
                        allowed_actions=["analyze", "post_public", "report"],
                        criteria=[],
                        scope_version=1,
                    )
                    assignments_by_supervisor[sup_obj.member_id] = (
                        asg_rec if isinstance(asg_rec, dict) else {"assignment_id": f"asg_{sup_obj.member_id}", "scope_version": 1}
                    )

            # 构造不落库的多轮对话历史与良知内心独白视图（仅透传给模型，不污染公开黑板持久化表）
            _history_entries: List[Dict[str, Any]] = []
            if history:
                _hist_lines = []
                for _hm in history[-12:]:
                    if not isinstance(_hm, dict):
                        continue
                    _role = str(_hm.get("role") or "").strip().lower()
                    if _role not in ("user", "assistant"):
                        continue
                    _txt = str(_hm.get("content") or "").strip()
                    if _txt:
                        _hist_lines.append(f"[{_role}]: {_txt[:500]}")
                if _hist_lines:
                    _history_entries.append({
                        "kind": "history",
                        "public_seq": 0,
                        "round_no": 0,
                        "sender_name": "对话历史",
                        "body": "【对话历史】\n" + "\n".join(_hist_lines),
                    })
            _conscience_text = str(conscience_guidance or "").strip()

            async def _with_owner_memory(
                owner_id: str,
                query_text: str,
                rno: int,
                posts: List[Dict[str, Any]],
                owner_aliases: tuple = (),
                *,
                include_conscience: bool = False,
            ) -> List[Dict[str, Any]]:
                prefix: List[Dict[str, Any]] = []
                if include_conscience and _conscience_text:
                    prefix.append({
                        "kind": "conscience",
                        "sender_name": "内心独白",
                        "body": _conscience_text,
                        "owner_id": owner_id,
                    })
                if active_recaller is not None and owner_id:
                    try:
                        rec = await active_recaller.recall_for_owner(
                            owner_id=owner_id,
                            query=query_text,
                            round_no=rno,
                            owner_aliases=owner_aliases,
                        )
                        if rec.formatted_text:
                            prefix.append({"kind": "memory", "sender_name": "记忆召回", "body": rec.formatted_text, "owner_id": owner_id})
                    except Exception as _re:
                        logger.debug("[risk_engine] owner=%s 记忆召回失败 (非致命): %s", owner_id, _re)
                if _history_entries:
                    prefix.extend(_history_entries)
                return prefix + list(posts)

            round_no = 1
            current_question = user_input
            _approved_experts_by_id = {e.member_id: e for e in approved_experts}

            def _select_round_experts(raw_ids: Optional[List[str]]) -> List[MemberSpec]:
                if not raw_ids or not _approved_experts_by_id:
                    return []
                out: List[MemberSpec] = []
                seen_e: set[str] = set()
                for eid in raw_ids:
                    ek = str(eid or "").strip()
                    if not ek or ek in seen_e:
                        continue
                    exp = _approved_experts_by_id.get(ek)
                    if exp is not None:
                        seen_e.add(exp.member_id)
                        out.append(exp)
                return out

            def _resolve_dispatch_mode(requested: str = "") -> str:
                if int(cfg.max_parallel) <= 1:
                    return "sequential"
                req = str(requested or "").strip().lower()
                if req in ("parallel", "sequential"):
                    return req
                cfg_mode = str(getattr(cfg, "dispatch_mode", "parallel") or "parallel").strip().lower()
                return "sequential" if cfg_mode == "sequential" else "parallel"

            round_dispatch_mode = _resolve_dispatch_mode()
            round_experts: List[MemberSpec] = []
            db.update_run_state(
                spec.run_id,
                state=RunState.DISCUSSING.value,
                expected_generation=spec.generation,
            )

            # 首次总指挥发起（统一截止时间 + mark_dispatched）
            rem_open = _remaining_seconds(deadline, cfg.round_timeout_s)
            base_required_total = max(1, cfg.rounds if cfg.round_policy == "fixed" else max(1, cfg.min_rounds)) * (len(supervisors) + 1) + 1
            budget.set_remaining_required_calls(base_required_total)
            board_now = await _with_owner_memory(
                commander.owner_id,
                user_input,
                1,
                db.list_recent_public_posts(spec.run_id, limit=100),
                owner_aliases=(commander.display_name,) if commander.display_name else (),
                include_conscience=True,
            )
            ok, _, rsv_id = budget.reserve(
                category="required",
                estimated_tokens=_estimate_call_tokens(board_now, user_input),
            )
            if not ok:
                terminal_state = RunState.PARTIAL
                stop_reason = StopReason.BUDGET_EXHAUSTED
            elif rem_open <= 0:
                budget.refund(rsv_id)
                terminal_state = RunState.PARTIAL
                stop_reason = StopReason.TIMEOUT
            else:
                try:
                    try:
                        open_coro = caller.call_commander_open(
                            **_turn_options(rsv_id),
                            spec=spec,
                            round_no=1,
                            user_input=user_input,
                            board_posts=board_now,
                            interjections=[],
                            on_delta=_emit_chunk if emit_event is not None else None,
                        )
                    except TypeError:
                        # 兼容未接收 on_delta 的旧版测试桩
                        open_coro = caller.call_commander_open(
                            spec=spec,
                            round_no=1,
                            user_input=user_input,
                            board_posts=board_now,
                            interjections=[],
                        )
                    open_res = await asyncio.wait_for(open_coro, timeout=rem_open)
                    await _flush_stream_tasks()
                    budget.settle(rsv_id, actual_tokens=open_res.tokens_used)
                    if (
                        cfg.round_policy == "adaptive"
                        and cfg.min_rounds == 0
                        and not getattr(open_res, "need_supervisors", True)
                        and (open_res.draft_final or open_res.public_post)
                    ):
                        # 总指挥自行判定无需主管协作：一次调用直接答复，不开轮次、不再收尾
                        direct_answer_done = True
                        draft_final = open_res.draft_final or open_res.public_post
                        db.append_public_post(
                            run_id=spec.run_id,
                            round_no=0,
                            sender_id=commander.member_id,
                            sender_name=commander.display_name,
                            sender_tier="large",
                            kind="answer",
                            body=draft_final,
                            evidence_refs=open_res.evidence_refs,
                            request_id="direct_answer",
                        )
                        await _emit("budget.updated", 0, budget.snapshot())
                    else:
                        current_question = open_res.next_question or open_res.public_post or user_input
                        round_dispatch_mode = _resolve_dispatch_mode(getattr(open_res, "dispatch_mode", ""))
                        round_experts = _select_round_experts(getattr(open_res, "assigned_experts", None))
                        _explicit_owners = list(getattr(open_res, "assigned_supervisors", None) or [])
                        if _explicit_owners:
                            _assign_owners(_explicit_owners, current_question)
                        elif supervisors:
                            _assign_owners([supervisors[0].member_id], current_question)
                        db.append_public_post(
                            run_id=spec.run_id,
                            round_no=1,
                            sender_id=commander.member_id,
                            sender_name=commander.display_name,
                            sender_tier="large",
                            kind="question",
                            body=open_res.public_post or current_question,
                            evidence_refs=open_res.evidence_refs,
                            request_id="open_r1",
                        )
                except TurnBudgetExhausted:
                    terminal_state = RunState.PARTIAL
                    stop_reason = StopReason.BUDGET_EXHAUSTED
                except asyncio.TimeoutError:
                    budget.settle(rsv_id, actual_tokens=None)
                    terminal_state = RunState.FAILED
                    stop_reason = StopReason.TIMEOUT
                except Exception:
                    budget.settle(rsv_id, actual_tokens=None)
                    raise

            sem = asyncio.Semaphore(max(1, cfg.max_parallel))
            private_coord = None
            default_dec_fn = decision_fn
            default_run_fn = autonomous_runner_fn
            if cfg.private_enabled and len(all_members_by_id) >= 2:
                try:
                    from modules.thinking.risk.api import is_private_isolation_ready
                    _priv_ready = (private_repo is not None) or is_private_isolation_ready()
                except (ImportError, RuntimeError, OSError):
                    _priv_ready = private_repo is not None
                if _priv_ready:
                    from modules.database.risk_private_repo import get_risk_private_repo
                    from modules.thinking.risk.private_turn import PrivateTurnCoordinator
                    from modules.thinking.risk.model_caller import (
                        make_default_autonomous_runner_fn,
                        make_default_decision_fn,
                    )
                    _prepo = private_repo or get_risk_private_repo()
                    private_coord = PrivateTurnCoordinator(
                        session_id=spec.session_id,
                        run_id=spec.run_id,
                        user_goal=user_input,
                        settings=cfg,
                        public_repo=db,
                        private_repo=_prepo,
                        budget=budget,
                        assignments_by_supervisor=assignments_by_supervisor,
                        cancel_event=active.cancel_event,
                        deadline=deadline,
                    )
                    if default_dec_fn is None:
                        default_dec_fn = make_default_decision_fn(caller, spec, budget, deadline)
                    if default_run_fn is None:
                        try:
                            default_run_fn = make_default_autonomous_runner_fn(
                                caller,
                                session_id=spec.session_id,
                                public_repo=db,
                                private_repo=_prepo,
                                members_by_id=all_members_by_id,
                                private_enabled=cfg.private_enabled,
                                private_coord=private_coord,
                                run_id=spec.run_id,
                            )
                        except TypeError:
                            default_run_fn = make_default_autonomous_runner_fn(
                                caller,
                                session_id=spec.session_id,
                            )

            dm_receipts_by_member: Dict[str, List[Dict[str, Any]]] = {}

            while (
                not direct_answer_done
                and not active.cancel_event.is_set()
                and stop_reason not in (StopReason.BUDGET_EXHAUSTED, StopReason.TIMEOUT)
            ):
                rem_loop = _remaining_seconds(deadline)
                if rem_loop <= 0:
                    terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
                    stop_reason = StopReason.TIMEOUT
                    break

                attempted_rounds = round_no
                # 本轮可选/补充发帖计数（受 settings.max_posts_per_round 约束；必需主管报告与总指挥评审保留独立槽位）
                extra_posts_this_round = 0
                max_extra_posts = max(4, int(cfg.max_posts_per_round))
                # 拉取阶段边界上的用户补充
                while not active.interjections.empty():
                    item = active.interjections.get_nowait()
                    if extra_posts_this_round >= max_extra_posts:
                        continue
                    extra_posts_this_round += 1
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

                round_members: List[MemberSpec] = list(supervisors) + list(round_experts)
                round_deadline = min(deadline, _utcnow() + timedelta(seconds=cfg.round_timeout_s))
                db.upsert_round(
                    run_id=spec.run_id,
                    round_no=round_no,
                    question=current_question,
                    expected_members=[m.member_id for m in round_members],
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
                await _emit("round.opened", round_no, {
                    "question": current_question,
                    "dispatch_mode": round_dispatch_mode,
                    "members": [m.display_name for m in round_members],
                })

                rem_rounds_incl_cur = max(0, (cfg.rounds if cfg.round_policy == "fixed" else max(1, cfg.min_rounds)) - completed_rounds)
                future_required = max(0, rem_rounds_incl_cur - 1) * (len(supervisors) + 1) + 1
                pending_members = {m.member_id for m in round_members}
                budget.set_remaining_required_calls(len(pending_members) + 1 + future_required)
                member_budget_exhausted = False
                board_snapshot = db.list_recent_public_posts(spec.run_id, limit=100)

                async def _run_member(member: MemberSpec, *, live_board: bool = False) -> tuple[str, Optional[Dict[str, Any]]]:
                    nonlocal member_budget_exhausted
                    async with sem:
                        for attempt in range(cfg.retry_limit + 1):
                            if active.cancel_event.is_set():
                                return member.member_id, None
                            rem_s = _remaining_seconds(round_deadline)
                            if rem_s <= 0:
                                return member.member_id, None
                            cur_board = (
                                db.list_recent_public_posts(spec.run_id, limit=100)
                                if live_board else board_snapshot
                            )
                            ok_s, _, rsv_s = budget.reserve(
                                category="optional_extra" if attempt else "required",
                                estimated_tokens=_estimate_call_tokens(cur_board, current_question),
                            )
                            if not ok_s:
                                member_budget_exhausted = True
                                return member.member_id, None
                            pending_members.discard(member.member_id)
                            budget.set_remaining_required_calls(len(pending_members) + 1 + future_required)
                            try:
                                member_board = await _with_owner_memory(
                                    member.owner_id,
                                    current_question,
                                    round_no,
                                    cur_board,
                                    owner_aliases=(member.display_name,) if member.display_name else (),
                                )
                                own_receipts = dm_receipts_by_member.get(member.member_id)
                                try:
                                    sup_coro = caller.call_supervisor_report(
                                        **_turn_options(rsv_s),
                                        spec=spec,
                                        supervisor=member,
                                        round_no=round_no,
                                        question=current_question,
                                        board_posts=member_board,
                                        dm_receipts=own_receipts,
                                    )
                                except TypeError:
                                    sup_coro = caller.call_supervisor_report(
                                        spec=spec,
                                        supervisor=member,
                                        round_no=round_no,
                                        question=current_question,
                                        board_posts=member_board,
                                    )
                                res = await asyncio.wait_for(
                                    sup_coro,
                                    timeout=rem_s,
                                )
                                budget.settle(rsv_s, actual_tokens=res.tokens_used)
                                body = str(res.public_post or "").strip()
                                if not body:
                                    logger.warning(
                                        "[risk_engine] 成员返回空白报告 round=%s member=%s attempt=%s",
                                        round_no, member.member_id, attempt,
                                    )
                                    continue
                                post, _ = db.append_public_post(
                                    run_id=spec.run_id,
                                    round_no=round_no,
                                    sender_id=member.member_id,
                                    sender_name=member.display_name,
                                    sender_tier=member.tier,
                                    kind="report",
                                    body=body,
                                    evidence_refs=res.evidence_refs,
                                    request_id=f"rep_r{round_no}_{member.member_id}",
                                )
                                await _emit("board.posted", round_no, {
                                    "post_id": post["post_id"],
                                    "public_seq": post["public_seq"],
                                    "sender_id": member.member_id,
                                    "sender_name": member.display_name,
                                    "kind": "report",
                                })
                                return member.member_id, {
                                    "member_id": member.member_id,
                                    "post_id": post["post_id"],
                                    "public_post": body,
                                    "evidence_refs": res.evidence_refs,
                                    "open_items": res.open_items,
                                    "has_new_evidence": res.has_new_evidence,
                                    "private_requests": list(getattr(res, "private_requests", None) or []),
                                }
                            except asyncio.CancelledError:
                                if not budget.refund(rsv_s):
                                    budget.settle(rsv_s, actual_tokens=None)
                                raise
                            except TurnBudgetExhausted:
                                member_budget_exhausted = True
                                return member.member_id, None
                            except Exception as exc:
                                # 已发起调用异常：保守结算而非退款
                                budget.settle(rsv_s, actual_tokens=None)
                                logger.warning(
                                    "[risk_engine] 成员回报失败 round=%s member=%s attempt=%s: %s",
                                    round_no, member.member_id, attempt, exc,
                                )
                        return member.member_id, None

                sup_results: List[Tuple[str, Optional[Dict[str, Any]]]] = []
                if round_dispatch_mode == "sequential":
                    for _m in round_members:
                        if active.cancel_event.is_set():
                            sup_results.append((_m.member_id, None))
                            continue
                        sup_results.append(await _run_member(_m, live_board=True))
                else:
                    sup_results.extend(await asyncio.gather(*[_run_member(_m, live_board=False) for _m in round_members]))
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
                    stop_reason = StopReason.BUDGET_EXHAUSTED if member_budget_exhausted else StopReason.ALL_SUPERVISORS_FAILED
                    break

                # 任意两名参与 Agent 双人私聊与自主工作（单 run 共享计数器与预算，严格受必需调用数保护）
                round_dm_receipts: List[Dict[str, Any]] = []
                if not active.cancel_event.is_set():
                    pending_dms: List[tuple[MemberSpec, MemberSpec, str]] = []
                    for _r in reports:
                        _init = all_members_by_id.get(str(_r.get("member_id") or ""))
                        if _init is None:
                            continue
                        for _pr in (_r.get("private_requests") or []):
                            if not isinstance(_pr, dict):
                                continue
                            _raw_to = str(_pr.get("to") or "").strip()
                            _peer = all_members_by_id.get(_raw_to)
                            _body = str(_pr.get("body") or "").strip()
                            if not _body:
                                continue
                            if _peer is None or _peer.member_id == _init.member_id:
                                _fail_rc = {
                                    "round_no": round_no,
                                    "from_id": _init.member_id,
                                    "from_name": _init.display_name,
                                    "to": _raw_to,
                                    "delivered": False,
                                    "exchanges_completed": 0,
                                    "messages_posted": 0,
                                    "stop_reason": "invalid_or_unapproved_recipient",
                                }
                                round_dm_receipts.append(_fail_rc)
                                dm_receipts_by_member.setdefault(_init.member_id, []).append(_fail_rc)
                                continue
                            if private_coord is None:
                                _dis_rc = {
                                    "round_no": round_no,
                                    "from_id": _init.member_id,
                                    "from_name": _init.display_name,
                                    "to_id": _peer.member_id,
                                    "to_name": _peer.display_name,
                                    "delivered": False,
                                    "exchanges_completed": 0,
                                    "messages_posted": 0,
                                    "stop_reason": "private_disabled_or_unavailable",
                                }
                                round_dm_receipts.append(_dis_rc)
                                dm_receipts_by_member.setdefault(_init.member_id, []).append(_dis_rc)
                                continue
                            pending_dms.append((_init, _peer, _body))
                    if private_coord is not None and pending_dms:
                        # 本轮主管报告已收齐，至少还需 1 次本轮评审 + 剩余轮次 + 1 次最终收尾
                        rem_after_cur = max(0, (cfg.rounds if cfg.round_policy == "fixed" else max(1, cfg.min_rounds)) - completed_rounds - 1)
                        budget.set_remaining_required_calls(1 + rem_after_cur * (len(supervisors) + 1) + 1)
                        default_target_expert = approved_experts[0] if approved_experts else None
                        for _init, _peer, _body in pending_dms:
                            if active.cancel_event.is_set():
                                break
                            target_expert_map: Dict[str, MemberSpec] = {}
                            if _peer.tier == "expert":
                                target_expert_map[_init.member_id] = _peer
                            elif default_target_expert is not None:
                                if _init.can_delegate_experts:
                                    target_expert_map[_init.member_id] = default_target_expert
                                if _peer.can_delegate_experts:
                                    target_expert_map[_peer.member_id] = default_target_expert
                            _pt_out = await private_coord.run_exchange(
                                round_no=round_no,
                                initiator=_init,
                                peer=_peer,
                                initial_body=_body,
                                decision_fn=default_dec_fn,
                                runner_fn=default_run_fn,
                                target_expert_for_member=target_expert_map or None,
                            )
                            _receipt = {
                                "round_no": round_no,
                                "from_id": _init.member_id,
                                "from_name": _init.display_name,
                                "to_id": _peer.member_id,
                                "to_name": _peer.display_name,
                                "delivered": _pt_out.messages_posted > 0,
                                "exchanges_completed": _pt_out.exchanges_completed,
                                "messages_posted": _pt_out.messages_posted,
                                "stop_reason": _pt_out.stop_reason,
                            }
                            round_dm_receipts.append(_receipt)
                            dm_receipts_by_member.setdefault(_init.member_id, []).append(_receipt)
                            dm_receipts_by_member.setdefault(_peer.member_id, []).append(_receipt)
                            for _crep in _pt_out.commander_reports:
                                if extra_posts_this_round >= max_extra_posts:
                                    break
                                _ckind = str(_crep.get("kind") or "")
                                if _ckind == "scope_request":
                                    _rcode = str(_crep.get("reason_code") or "model_requested_scope")
                                    extra_posts_this_round += 1
                                    db.append_public_post(
                                        run_id=spec.run_id,
                                        round_no=round_no,
                                        sender_id=str(_crep.get("supervisor_id") or _peer.member_id),
                                        sender_name=_peer.display_name,
                                        sender_tier=_peer.tier,
                                        kind="report",
                                        body=f"[{_peer.display_name}] 请求扩大任务授权范围（原因代码：{_rcode}）。",
                                        request_id=f"dm_scope_r{round_no}_{uuid.uuid4().hex[:8]}",
                                    )
                                elif _ckind == "autonomous_report" and str(_crep.get("body") or "").strip():
                                    extra_posts_this_round += 1
                                    _sup_id = str(_crep.get("supervisor_id") or _peer.member_id)
                                    _sup_obj = all_members_by_id.get(_sup_id) or _peer
                                    db.append_public_post(
                                        run_id=spec.run_id,
                                        round_no=round_no,
                                        sender_id=_sup_obj.member_id,
                                        sender_name=_sup_obj.display_name,
                                        sender_tier=_sup_obj.tier,
                                        kind="evidence",
                                        body=str(_crep.get("body") or "").strip(),
                                        request_id=f"dm_auto_r{round_no}_{uuid.uuid4().hex[:8]}",
                                    )
                            await _emit("private.exchanged", round_no, {
                                "thread_id": _pt_out.thread_id,
                                "exchanges_completed": _pt_out.exchanges_completed,
                                "stop_reason": _pt_out.stop_reason,
                                "messages_posted": _pt_out.messages_posted,
                            })

                # 固定本轮高水位，进入评审
                public_cutoff = db.latest_public_seq(spec.run_id)
                db.update_run_state(
                    spec.run_id,
                    state=RunState.REVIEWING.value,
                    usage=budget.snapshot(),
                    expected_generation=spec.generation,
                )

                rem_rev = _remaining_seconds(deadline, cfg.round_timeout_s)
                board_for_review = await _with_owner_memory(
                    commander.owner_id,
                    current_question,
                    round_no,
                    db.list_recent_public_posts(spec.run_id, limit=100),
                    owner_aliases=(commander.display_name,) if commander.display_name else (),
                    include_conscience=True,
                )
                budget.set_remaining_required_calls(future_required)
                ok_rev, _, rsv_rev = budget.reserve(
                    category="required",
                    estimated_tokens=_estimate_call_tokens(board_for_review, current_question),
                )
                if not ok_rev:
                    terminal_state = RunState.PARTIAL
                    stop_reason = StopReason.BUDGET_EXHAUSTED
                    break
                if rem_rev <= 0:
                    budget.refund(rsv_rev)
                    terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
                    stop_reason = StopReason.TIMEOUT
                    break

                try:
                    try:
                        rev_coro = caller.call_commander_review(
                            **_turn_options(rsv_rev),
                            spec=spec,
                            round_no=round_no,
                            question=current_question,
                            reports=reports,
                            missing_members=missing_members,
                            board_posts=board_for_review,
                            private_receipts=round_dm_receipts,
                        )
                    except TypeError:
                        rev_coro = caller.call_commander_review(
                            spec=spec,
                            round_no=round_no,
                            question=current_question,
                            reports=reports,
                            missing_members=missing_members,
                            board_posts=board_for_review,
                        )
                    rev_res = await asyncio.wait_for(
                        rev_coro,
                        timeout=rem_rev,
                    )
                    budget.settle(rsv_rev, actual_tokens=rev_res.tokens_used)
                except TurnBudgetExhausted:
                    terminal_state = RunState.PARTIAL
                    stop_reason = StopReason.BUDGET_EXHAUSTED
                    break
                except asyncio.TimeoutError:
                    budget.settle(rsv_rev, actual_tokens=None)
                    terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
                    stop_reason = StopReason.TIMEOUT
                    break
                except Exception:
                    budget.settle(rsv_rev, actual_tokens=None)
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
                    suggest_stop=bool(getattr(rev_res, "suggest_stop", False)),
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
                round_dispatch_mode = _resolve_dispatch_mode(getattr(rev_res, "dispatch_mode", ""))
                round_experts = _select_round_experts(getattr(rev_res, "assigned_experts", None))
                current_question = rev_res.next_question or f"第 {round_no} 轮：请继续核实反例、证据与约束。"

            # 取消优先：不再启动收尾模型
            if active.cancel_event.is_set():
                terminal_state = RunState.CANCELLED
                stop_reason = StopReason.USER_CANCELLED
                final_text = "[任务已停止] 已保留当前已完成的公开讨论记录。"
            elif direct_answer_done:
                terminal_state = RunState.COMPLETED
                stop_reason = StopReason.DIRECT_ANSWER
                final_text = draft_final
                if output_reviewer is not None:
                    final_text = await output_reviewer(final_text)
                _dk: Dict[str, Any] = {
                    "state": RunState.FINALIZING.value,
                    "usage": budget.snapshot(),
                    "expected_generation": spec.generation,
                }
                if active_recaller is not None:
                    try:
                        _dk["recall_stats"] = active_recaller.stats()
                    except (AttributeError, TypeError, ValueError, RuntimeError) as _st_err:
                        logger.debug("[risk_engine] 读取 recall_stats 失败 (非致命): %s", _st_err)
                db.update_run_state(spec.run_id, **_dk)
                await _emit("budget.updated", 0, budget.snapshot())
            else:
                budget.set_remaining_required_calls(1)
                _upd_kw: Dict[str, Any] = {
                    "state": RunState.FINALIZING.value,
                    "expected_generation": spec.generation,
                }
                if active_recaller is not None:
                    try:
                        _upd_kw["recall_stats"] = active_recaller.stats()
                    except (AttributeError, TypeError, ValueError, RuntimeError) as _st_err:
                        logger.debug("[risk_engine] 读取 recall_stats 失败 (非致命): %s", _st_err)
                db.update_run_state(spec.run_id, **_upd_kw)
                final_text = draft_final
                rem_fin = _remaining_seconds(deadline, cfg.round_timeout_s)
                board_all = await _with_owner_memory(
                    commander.owner_id,
                    user_input,
                    completed_rounds,
                    db.list_recent_public_posts(spec.run_id, limit=200),
                    owner_aliases=(commander.display_name,) if commander.display_name else (),
                    include_conscience=True,
                )
                ok_fin, _, rsv_fin = budget.reserve(
                    category="required",
                    estimated_tokens=_estimate_call_tokens(board_all, user_input),
                )
                if ok_fin and rem_fin > 0:
                    try:
                        try:
                            fin_coro = caller.call_commander_finalize(
                                **_turn_options(rsv_fin),
                                spec=spec,
                                user_input=user_input,
                                board_posts=board_all,
                                stop_reason=stop_reason.value,
                                on_delta=_emit_chunk if emit_event is not None else None,
                            )
                        except TypeError:
                            fin_coro = caller.call_commander_finalize(
                                spec=spec,
                                user_input=user_input,
                                board_posts=board_all,
                                stop_reason=stop_reason.value,
                            )
                        fin_res = await asyncio.wait_for(fin_coro, timeout=rem_fin)
                        await _flush_stream_tasks()
                        budget.settle(rsv_fin, actual_tokens=fin_res.tokens_used)
                        if fin_res.draft_final or fin_res.public_post:
                            final_text = fin_res.draft_final or fin_res.public_post
                    except TurnBudgetExhausted:
                        terminal_state = RunState.PARTIAL
                        stop_reason = StopReason.BUDGET_EXHAUSTED
                    except Exception:
                        budget.settle(rsv_fin, actual_tokens=None)
                        if not final_text:
                            final_text = f"已完成 {completed_rounds} 轮讨论（收尾生成失败，停止原因：{stop_reason.value}）。"
                elif ok_fin:
                    budget.refund(rsv_fin)
                elif terminal_state == RunState.COMPLETED:
                    terminal_state = RunState.PARTIAL
                    stop_reason = StopReason.BUDGET_EXHAUSTED
                if not final_text:
                    final_text = f"已完成 {completed_rounds} 轮讨论（停止原因：{stop_reason.value}）。"
                if output_reviewer is not None:
                    final_text = await output_reviewer(final_text)

    except asyncio.CancelledError:
        # 外部取消（SSE 断连等）也必须标记取消：否则 defer_finalize 提前返回跳过 unregister，
        # 活跃槽位卡死，后续该会话所有 Risk 请求都会 conflict（register 仅在 cancel_event 已置位时允许替换）。
        active.cancel_event.set()
        terminal_state = RunState.CANCELLED
        stop_reason = StopReason.USER_CANCELLED
        final_text = "[任务已停止] 已保留当前已完成的公开讨论记录。"
    except Exception as exc:
        logger.error("[risk_engine] 运行异常: %s", exc)
        terminal_state = RunState.PARTIAL if completed_rounds > 0 else RunState.FAILED
        stop_reason = StopReason.UNRECOVERABLE_ERROR
        final_text = f"Risk 运行异常中止（已完成 {completed_rounds} 轮）。"
    finally:
        # retention_days == 0：运行结束即清理本 run 私聊数据
        if int(cfg.private_retention_days) == 0:
            try:
                from modules.database.risk_private_repo import get_risk_private_repo
                get_risk_private_repo().purge_run(spec.session_id, spec.run_id)
            except Exception as _pe:
                logger.debug("[risk_engine] 0天私聊清理失败 (非致命): %s", _pe)

    if defer_finalize:
        if terminal_state == RunState.CANCELLED:
            # 外部取消场景下上层可能已处于 unwind 路径，无法继续收尾；
            # 此处幂等落终态并立即释放活跃槽位，杜绝会话永久 conflict 锁死。
            try:
                db.finalize_run_once(
                    spec.run_id,
                    terminal_state=terminal_state.value,
                    stop_reason=stop_reason.value,
                    final_response=final_text,
                    final_message_id="",
                    completed_rounds=completed_rounds,
                    attempted_rounds=attempted_rounds,
                    usage=budget.snapshot(),
                    expected_generation=spec.generation,
                )
            except Exception as _fin_err:
                logger.debug("[risk_engine] 取消路径幂等落终态失败 (非致命): %s", _fin_err)
            finally:
                registry.unregister(spec.session_id, spec.run_id)
        return {
            "run_id": spec.run_id,
            "session_id": spec.session_id,
            "state": terminal_state.value,
            "stop_reason": stop_reason.value,
            "completed_rounds": completed_rounds,
            "attempted_rounds": attempted_rounds,
            "final_response": final_text,
            "usage": budget.snapshot(),
            "pending_finalization": {
                "run_id": spec.run_id,
                "session_id": spec.session_id,
                "terminal_state": terminal_state.value,
                "stop_reason": stop_reason.value,
                "final_response": final_text,
                "completed_rounds": completed_rounds,
                "attempted_rounds": attempted_rounds,
                "usage": budget.snapshot(),
                "generation": spec.generation,
            },
        }

    final_msg_id = (
        final_message_id_factory(final_text) if final_message_id_factory else ""
    )
    committed = False
    try:
        committed = db.finalize_run_once(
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
    finally:
        # 提交终态后再释放会话活跃槽位
        registry.unregister(spec.session_id, spec.run_id)

    if committed:
        await _emit("run.finished", completed_rounds, {
            "state": terminal_state.value,
            "stop_reason": stop_reason.value,
            "completed_rounds": completed_rounds,
            "attempted_rounds": attempted_rounds,
            "final_message_id": final_msg_id,
            "usage": budget.snapshot(),
        })
    return db.get_run(spec.run_id) or {}
