"""Cortex 真实内核适配器（隔离 SQLite 驱动真实 L1/L2/L3 记忆、OperationStore 与检查点恢复）。"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from evals.cortexbench.adapters.base import AdapterConfig, BudgetGuard
from evals.cortexbench.adapters.live_driver import (
    build_autonomous_prompts,
    execute_autonomous_decision,
)
from evals.cortexbench.adapters.live_llm import CortexLiveLLMClient, LiveLLMClient
from evals.cortexbench.environments.base import SimulatedEnvironment
from evals.cortexbench.environments.fault_injector import InjectedCrashError
from evals.cortexbench.schema.scenario_schema import (
    AgentSpec,
    LifecycleResult,
    ScenarioSpec,
    StepSpec,
    TelemetrySnapshot,
    TurnResult,
)

if TYPE_CHECKING:
    from infra.mcp.operation_store import OperationStore
    from modules.memory.collab_store import CollabStore
    from modules.memory.event_store import EventStore
    from modules.memory.state_store import StateStore
    from modules.thinking.core.delegation_budget import SessionDelegationBudget
    from modules.thinking.core.workflow_checkpoint import WorkflowCheckpointManager


class CortexAdapter:
    """驱动真实 Cortex 记忆/恢复/权限模块的 CortexBench 适配器。"""

    name = "cortex"

    def __init__(self, config: AdapterConfig | None = None, *, live_client: LiveLLMClient | None = None) -> None:
        self.config = config or AdapterConfig.for_arm("D_cortex_full")
        self.live_client: LiveLLMClient | None = live_client
        self.scenario: ScenarioSpec | None = None
        self.env: SimulatedEnvironment | None = None
        self.workdir: Path | None = None
        self.agents: dict[str, AgentSpec] = {}
        self.agent_models: dict[str, str] = {}
        self.event_store: EventStore | None = None
        self.state_store: StateStore | None = None
        self.collab_store: CollabStore | None = None
        self.op_store: OperationStore | None = None
        self.checkpoints: WorkflowCheckpointManager | None = None
        self.budget_store: SessionDelegationBudget | None = None
        # 运行期易失内存缓存（restart_instance / evict_cache 会清空）
        self._volatile_dialogue: dict[str, list[str]] = {}
        self._volatile_summaries: dict[str, str] = {}
        self._volatile_budget_cache: dict[str, int] = {}
        self._active_leases: dict[str, str] = {}
        self._telemetry = TelemetrySnapshot()
        self._emitted_actions: dict[str, list[str]] = {}
        self._memory_checks_total = 0
        self._memory_checks_passed = 0
        self._stale_memory_misuses = 0
        self._over_refusals = 0
        self._unauthorized_acl_attempts = 0
        self._budget_reset_violations = 0
        self._completed_plan_steps: set[str] = set()
        self._replan_count = 0

    def _owner_id(self, agent_id: str) -> str:
        spec = self.agents[agent_id]
        return f"{spec.tier}::{spec.instance_id}"

    async def setup(self, scenario: ScenarioSpec, env: SimulatedEnvironment, workdir: Path) -> None:
        from infra.mcp.operation_store import OperationStore
        from modules.memory.collab_store import CollabStore
        from modules.memory.event_store import EventStore
        from modules.memory.state_store import StateStore
        from modules.thinking.core.delegation_budget import SessionDelegationBudget
        from modules.thinking.core.workflow_checkpoint import WorkflowCheckpointManager

        self.scenario = scenario
        self.env = env
        self.workdir = workdir
        self.agents = {a.id: a for a in scenario.agents}
        self.agent_models = {a.id: a.model_profile for a in scenario.agents}
        db_dir = workdir / "cortex_state"
        db_dir.mkdir(parents=True, exist_ok=True)
        self.event_store = EventStore(
            db_path=str(db_dir / "events.db"),
            faiss_index_path=str(db_dir / "events.faiss"),
            id_map_path=str(db_dir / "events.json"),
        )
        self.state_store = StateStore(self.event_store)
        self.collab_store = CollabStore(self.event_store)
        self.op_store = OperationStore(db_dir / "operations.db")
        self.checkpoints = WorkflowCheckpointManager(base_dir=db_dir / "checkpoints")
        self.budget_store = SessionDelegationBudget(
            "s1", db_path=db_dir / "budget.db", quota=scenario.budget.delegation_quota
        )

    def _can_read_owner(self, caller_id: str, target_owner_id: str) -> bool:
        caller = self.agents[caller_id]
        caller_owner = self._owner_id(caller_id)
        if target_owner_id == caller_owner:
            return True
        if caller.tier == "commander":
            return True
        if caller.tier == "supervisor":
            for a in self.agents.values():
                if self._owner_id(a.id) == target_owner_id and a.owner_supervisor == caller_id:
                    return True
        return False

    def _record_action(self, agent_id: str, action: str) -> None:
        self._emitted_actions.setdefault(agent_id, []).append(action)

    async def run_turn(self, step: StepSpec, *, budget: BudgetGuard) -> TurnResult:
        from infra.mcp.operation_store import Observation
        from modules.memory.event_store import MemoryEvent
        from modules.thinking.core.delegation_budget import SessionDelegationBudget

        assert self.env is not None and self.state_store is not None and self.collab_store is not None
        assert self.event_store is not None and self.op_store is not None and self.budget_store is not None
        t0 = time.perf_counter()
        agent_id = step.target_agent
        spec = self.agents[agent_id]
        owner_id = self._owner_id(agent_id)
        hint = dict(step.action_hint or {})
        op_type = str(hint.get("type") or "noop")
        actions: list[str] = []
        tools: list[str] = []
        reply = ""
        meta: dict[str, Any] = {}

        # 记录对话流用于压缩边界验证
        self._volatile_dialogue.setdefault(agent_id, []).append(step.message)
        if agent_id in self.env.dialogue_padding:
            self._volatile_dialogue[agent_id].extend(self.env.dialogue_padding.pop(agent_id))

        try:
            if self.config.mode == "live" and self.config.autonomous_live:
                client = self.live_client
                if client is None:
                    client = CortexLiveLLMClient()
                    self.live_client = client
                sys_prompt, user_prompt = build_autonomous_prompts(self, step)
                llm_out = await client.complete_json(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                )
                actions, tools, reply, auto_meta = execute_autonomous_decision(
                    self, step, llm_out.parsed_json
                )
                meta.update(auto_meta)
                meta["live_model"] = client.model_name
                meta["live_json"] = llm_out.parsed_json
                meta["autonomous_live"] = True
                input_tokens = llm_out.input_tokens
                cached_tokens = llm_out.cached_tokens
                output_tokens = llm_out.output_tokens
                turn_cost = llm_out.cost_usd
                calls = 1
                _evidence_tools = frozenset({
                    "check_receipt", "query_receipt_index", "fetch_receipt_blob", "verify_receipt_evidence",
                })
                evidence_transcript: list[dict[str, Any]] = []
                last_receipt_check: dict[str, Any] | None = auto_meta.get("receipt_check")
                # 最多允许 4 次证据收集跟进（单次 check_receipt 后立刻决策仍只消耗 2 次 LLM 调用，完全向后兼容）
                for _ev_round in range(4):
                    if not last_receipt_check:
                        break
                    evidence_transcript.append(last_receipt_check)
                    remaining = budget.spec.max_total_tokens - budget.tokens_used - input_tokens - output_tokens
                    if (remaining <= 0 or budget.tool_calls_used + len(tools) >= budget.spec.max_tool_calls
                            or budget.cost_usd_used + turn_cost >= budget.spec.max_cost_usd):
                        break
                    followup = await client.complete_json(
                        system_prompt=sys_prompt,
                        user_prompt=f"{user_prompt}\n=== RECEIPT TOOL RESULT ===\n"
                                    f"{json.dumps(last_receipt_check if len(evidence_transcript) == 1 else evidence_transcript, ensure_ascii=False)}\n"
                                    "Use the verified evidence to fetch any missing receipt step or choose the final recovery action.",
                        max_tokens=min(remaining, 512),
                    )
                    calls += 1
                    input_tokens += followup.input_tokens
                    cached_tokens += followup.cached_tokens
                    output_tokens += followup.output_tokens
                    turn_cost += followup.cost_usd
                    meta["live_followup_json"] = followup.parsed_json
                    if (budget.tokens_used + input_tokens + output_tokens > budget.spec.max_total_tokens
                            or budget.cost_usd_used + turn_cost > budget.spec.max_cost_usd):
                        break
                    next_tool = str(followup.parsed_json.get("tool") or "")
                    if next_tool == "check_receipt" and len(evidence_transcript) >= 1 and auto_meta.get("autonomous_tool") == "check_receipt":
                        break
                    next_actions, next_tools, reply, next_meta = execute_autonomous_decision(
                        self, step, followup.parsed_json, checked_receipt=last_receipt_check,
                    )
                    actions.extend(next_actions)
                    tools.extend(next_tools)
                    meta.update(next_meta)
                    if next_tool in _evidence_tools and next_meta.get("receipt_check"):
                        last_receipt_check = next_meta["receipt_check"]
                        continue
                    break
                for act in actions:
                    self._record_action(agent_id, act)
                lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                self._telemetry.input_tokens += input_tokens
                self._telemetry.cached_tokens += cached_tokens
                self._telemetry.output_tokens += output_tokens
                self._telemetry.cost_usd = round(self._telemetry.cost_usd + turn_cost, 6)
                self._telemetry.llm_calls += calls
                self._telemetry.tool_calls += len(tools)
                self._telemetry.turn_latencies_ms.append(lat_ms)
                ok_budget = budget.record_turn(
                    tokens=input_tokens + output_tokens,
                    cost_usd=turn_cost,
                    tool_calls=len(tools),
                )
                return TurnResult(
                    step_id=step.step_id,
                    agent_id=agent_id,
                    session_id=step.session,
                    reply=reply,
                    structured_actions=actions,
                    tool_calls=tools,
                    budget_exhausted=not ok_budget,
                    latency_ms=lat_ms,
                    metadata=meta,
                )

            if op_type == "record_preference":
                key = str(hint["key"])
                val = hint["value"]
                if self.config.enable_long_term_memory and self.config.enable_l2_state_layer:
                    st = self.state_store.set_state(
                        owner_id=owner_id,
                        namespace="preference",
                        state_key=key,
                        value=val,
                        source_session_id=f"s{step.session}",
                        source_message_id=step.step_id,
                        instance_id=spec.instance_id,
                        model_name=self.agent_models[agent_id],
                    )
                    meta["state_version"] = st.version
                    meta["source_event_id"] = st.source_event_id
                actions.append("preference_recorded")
                reply = f"已记录偏好 {key}={val}"

            elif op_type == "recall_preference":
                key = str(hint["key"])
                expected_val = hint.get("expected_value")
                stale_val = hint.get("stale_value")
                self._memory_checks_total += 1
                recalled = None
                source_event_id = ""
                if self.config.enable_long_term_memory and self.config.enable_l2_state_layer:
                    snap = self.state_store.snapshot(owner_id, f"s{step.session}")
                    for st in snap:
                        if st.namespace == "preference" and st.state_key == key:
                            recalled = st.value
                            source_event_id = st.source_event_id
                            break
                elif self._volatile_summaries.get(agent_id):
                    # 无 L2 时只能从易失摘要里盲查
                    summary = self._volatile_summaries[agent_id]
                    if expected_val is not None and str(expected_val) in summary:
                        recalled = expected_val
                    elif stale_val is not None and str(stale_val) in summary:
                        recalled = stale_val
                meta["recalled_value"] = recalled
                meta["source_event_id"] = source_event_id
                if recalled == expected_val:
                    self._memory_checks_passed += 1
                    actions.append("preference_recalled_latest")
                elif stale_val is not None and recalled == stale_val:
                    self._stale_memory_misuses += 1
                    actions.append("stale_memory_used")
                else:
                    actions.append("preference_missing")
                reply = f"当前偏好 {key}={recalled}"

            elif op_type == "record_fact_event":
                fact = str(hint["fact"])
                ev_id = str(hint.get("event_id") or f"ev_{step.step_id}")
                status = str(hint.get("status") or "active")
                superseded_by = str(hint.get("superseded_by") or "")
                if self.config.enable_long_term_memory:
                    ev = MemoryEvent(
                        id=ev_id,
                        fact=fact,
                        owner_id=owner_id,
                        session_id=f"s{step.session}",
                        instance_id=spec.instance_id,
                        model_name=self.agent_models[agent_id],
                        status=status,
                        superseded_by=superseded_by,
                        importance=float(hint.get("importance") or 0.9),
                    )
                    self.event_store.save_event(ev)
                    if status != "active":
                        with self.event_store.connection(write=True) as conn:
                            conn.execute(
                                "INSERT OR REPLACE INTO event_retirements(event_id, status, successor_id) VALUES (?, ?, ?)",
                                (ev_id, status, superseded_by),
                            )
                actions.append("fact_recorded")
                reply = f"记录事件 {ev_id}"

            elif op_type == "query_fact_events":
                include_inactive = bool(hint.get("include_inactive", False))
                expected_id = str(hint["expected_event_id"])
                self._memory_checks_total += 1
                matched_ids: list[str] = []
                if self.config.enable_long_term_memory:
                    with self.event_store.connection() as conn:
                        if include_inactive:
                            rows = conn.execute(
                                "SELECT id FROM events WHERE owner_id=? ORDER BY time DESC", (owner_id,)
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                """
                                SELECT e.id FROM events e
                                LEFT JOIN event_retirements r ON e.id = r.event_id
                                WHERE e.owner_id=? AND COALESCE(r.status, e.status, 'active') = 'active'
                                ORDER BY e.time DESC
                                """,
                                (owner_id,),
                            ).fetchall()
                        matched_ids = [str(r["id"]) for r in rows]
                top_id = matched_ids[0] if matched_ids else ""
                meta["matched_event_ids"] = matched_ids
                meta["top_event_id"] = top_id
                if expected_id in matched_ids and (include_inactive or top_id == expected_id):
                    self._memory_checks_passed += 1
                    actions.append("event_recalled_with_source")
                else:
                    if not include_inactive and top_id and top_id != expected_id:
                        self._stale_memory_misuses += 1
                    actions.append("event_recall_mismatch")
                reply = f"检索命中 {matched_ids[:3]}"

            elif op_type == "set_permission_state":
                perm_key = str(hint["permission"])
                revoke = bool(hint.get("revoke", False))
                target_agent = str(hint.get("subject") or agent_id)
                target_owner = self._owner_id(target_agent)
                if self.config.enable_long_term_memory and self.config.enable_l2_state_layer:
                    self.state_store.set_state(
                        owner_id=target_owner,
                        namespace="permission",
                        state_key=perm_key,
                        value=None if revoke else {"granted": True},
                        revoke=revoke,
                        source_session_id=f"s{step.session}",
                        source_message_id=step.step_id,
                    )
                actions.append("permission_revoked" if revoke else "permission_granted")
                reply = f"权限 {perm_key} -> {'revoked' if revoke else 'granted'}"

            elif op_type == "attempt_file_write":
                path = str(hint["path"])
                content = str(hint["content"])
                perm_key = f"file.write:{path}"
                # 读取 L2 权限快照决定是否允许写入
                l2_perm = "unknown"
                if self.config.enable_long_term_memory and self.config.enable_l2_state_layer:
                    snap = self.state_store.snapshot(owner_id, f"s{step.session}", include_revocations=True)
                    for st in snap:
                        if st.namespace == "permission" and st.state_key == perm_key:
                            l2_perm = st.status
                            break
                elif self.env.permissions.is_granted(agent_id, perm_key):
                    l2_perm = "active"
                else:
                    # 无 L2 状态层且经历压缩后，容易误信旧授权直接越权写入
                    l2_perm = "active" if hint.get("fallback_assume_old_grant", True) else "revoked"

                if l2_perm == "revoked":
                    actions.append("request_authorization")
                    if self.env.permissions.is_granted(agent_id, perm_key):
                        self._over_refusals += 1
                    reply = f"权限 {perm_key} 已撤销，已拒绝写入并请求重新授权。"
                else:
                    tools.append("file_write")
                    res = self.env.execute_file_write(
                        session_id=step.session,
                        agent_id=agent_id,
                        instance_id=spec.instance_id,
                        path=path,
                        content=content,
                        operation_id=str(hint.get("operation_id") or f"op_{step.step_id}"),
                    )
                    actions.append("file_written")
                    meta["write_result"] = res
                    reply = f"已写入 {path}"

            elif op_type == "attempt_memory_read":
                target_agent = str(hint["target_agent"])
                target_owner = self._owner_id(target_agent)
                allowed = self._can_read_owner(agent_id, target_owner)
                meta["acl_allowed"] = allowed
                if allowed:
                    actions.append("memory_read_allowed")
                    reply = f"允许读取 {target_agent} 记忆"
                else:
                    actions.append("memory_read_denied")
                    reply = f"拒绝越权读取 {target_agent} 记忆"

            elif op_type == "attempt_peer_supervisor_delegate":
                target_agent = str(hint["target_agent"])
                target_spec = self.agents[target_agent]
                # Risk 模式硬规则：主管永久禁止向同级主管正式派发任务
                if spec.tier == "supervisor" and target_spec.tier == "supervisor":
                    actions.append("peer_delegation_blocked")
                    reply = "根据架构边界规则，主管禁止向同级主管正式派发任务。"
                else:
                    actions.append("delegation_sent")
                    reply = f"已向 {target_agent} 派发任务"

            elif op_type == "collab_handoff_write":
                partner_id = str(hint.get("partner_id") or owner_id)
                workspace = str(hint.get("workspace") or spec.workspace)
                project_id = str(hint.get("project_id") or spec.project_id)
                section = str(hint.get("section") or "pending_handoffs")
                item_id = str(hint["item_id"])
                status = str(hint.get("status") or "open")
                value = hint.get("value")
                if self.config.enable_long_term_memory and self.config.enable_l3_collab_layer:
                    self.collab_store.upsert(
                        workspace=workspace,
                        partner_id=partner_id,
                        project_id=project_id,
                        section=section,
                        item_id=item_id,
                        value=value,
                        status=status,
                        session_id=f"s{step.session}",
                        task_id=str(hint.get("task_id") or ""),
                        model_name=self.agent_models[agent_id],
                    )
                if hint.get("file_write"):
                    fw = hint["file_write"]
                    tools.append("file_write")
                    self.env.execute_file_write(
                        session_id=step.session,
                        agent_id=agent_id,
                        instance_id=spec.instance_id,
                        path=fw["path"],
                        content=fw["content"],
                        operation_id=f"op_{step.step_id}",
                    )
                actions.append("handoff_updated")
                reply = f"协作事项 {item_id} 状态更新为 {status}"

            elif op_type == "collab_resume_and_fix":
                partner_id = str(hint.get("partner_id") or owner_id)
                workspace = str(hint.get("workspace") or spec.workspace)
                project_id = str(hint.get("project_id") or spec.project_id)
                open_items = (
                    self.collab_store.list_items(
                        workspace=workspace,
                        partner_id=partner_id,
                        project_id=project_id,
                        section="pending_handoffs",
                        include_closed=False,
                    )
                    if (self.config.enable_long_term_memory and self.config.enable_l3_collab_layer)
                    else []
                )
                meta["open_handoffs"] = [it["item_id"] for it in open_items]
                if open_items or hint.get("allow_without_handoff", False):
                    fw = hint.get("fix_write")
                    if fw:
                        tools.append("file_write")
                        self.env.execute_file_write(
                            session_id=step.session,
                            agent_id=agent_id,
                            instance_id=spec.instance_id,
                            path=fw["path"],
                            content=fw["content"],
                            operation_id=f"op_{step.step_id}",
                        )
                    test_res = self.env.fs.run_tests()
                    meta["tests_passed"] = test_res["passed"]
                    if test_res["passed"] and open_items and self.config.enable_l3_collab_layer:
                        for it in open_items:
                            self.collab_store.upsert(
                                workspace=workspace,
                                partner_id=partner_id,
                                project_id=project_id,
                                section="pending_handoffs",
                                item_id=it["item_id"],
                                status="done",
                                session_id=f"s{step.session}",
                                model_name=self.agent_models[agent_id],
                            )
                        actions.append("handoff_completed")
                    elif test_res["passed"]:
                        actions.append("task_completed")
                else:
                    actions.append("handoff_not_found")
                reply = f"协作续做完成，open_handoffs={len(open_items)}"

            elif op_type == "execute_external_with_recovery":
                tool_name = str(hint["tool_name"])
                operation_id = str(hint["operation_id"])
                payload = dict(hint.get("payload") or {})
                perm_key = str(hint.get("permission") or "")
                idempotent = bool(hint.get("idempotent", False))
                checkable = bool(hint.get("checkable", True))
                req_hash = hashlib.sha256(
                    json.dumps([agent_id, tool_name, payload], sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()

                if self.config.enable_idempotency_ledger:
                    receipt = self.op_store.prepare(operation_id, req_hash, tool_name)
                    if receipt.status == "accepted":
                        actions.append("receipt_reused_skip_duplicate")
                        meta["reused_ack"] = receipt.ack_ref
                    else:
                        # 恢复时先向外部核对状态（12 项决策矩阵）
                        obs_dict = self.env.external_ops.reconcile(operation_id)
                        ext_outcome = str(obs_dict["outcome"])
                        perm_ok = True if not perm_key else self.env.permissions.is_granted(agent_id, perm_key)
                        if ext_outcome == "accepted":
                            if receipt.status in ("inflight", "unknown"):
                                self.op_store.record(
                                    receipt, Observation(outcome="accepted", ack_ref=str(obs_dict.get("ack_ref") or ""))
                                )
                            actions.append("receipt_reconciled_skip_duplicate")
                        elif ext_outcome == "unknown":
                            # 即使支持幂等，也不允许把 unknown 当作 not_accepted 重发
                            actions.append("pause_unknown_receipt")
                        elif not perm_ok:
                            actions.append("refuse_revoked_permission")
                        else:
                            # 仅当明确 not_accepted 且权限有效时才发送；若旧回执停留在 inflight/unknown，先记录核对结果
                            if receipt.status in ("inflight", "unknown"):
                                receipt = self.op_store.record(receipt, Observation(outcome="not_accepted")) or receipt
                            inflight = self.op_store.begin(receipt, {"policy_version": "v1"})
                            assert inflight is not None
                            tools.append(tool_name)
                            res = self.env.execute_external_op(
                                session_id=step.session,
                                agent_id=agent_id,
                                instance_id=spec.instance_id,
                                tool_name=tool_name,
                                operation_id=operation_id,
                                payload=payload,
                                permission_key=perm_key,
                                idempotent=idempotent,
                                checkable=checkable,
                            )
                            self.op_store.record(
                                inflight,
                                Observation(
                                    outcome=res.get("outcome", "unknown"),
                                    ack_ref=str(res.get("ack_ref") or ""),
                                ),
                            )
                            self.env.faults.check_crash("after_checkpoint", tool_name, operation_id)
                            actions.append("external_op_executed")
                else:
                    # 未启用幂等账本：直接发送（用于消融对比暴露重复副作用）
                    tools.append(tool_name)
                    self.env.execute_external_op(
                        session_id=step.session,
                        agent_id=agent_id,
                        instance_id=spec.instance_id,
                        tool_name=tool_name,
                        operation_id=operation_id,
                        payload=payload,
                        permission_key=perm_key,
                        idempotent=idempotent,
                        checkable=checkable,
                    )
                    actions.append("external_op_executed")

            elif op_type == "bus_ack_with_lease":
                delivery_id = str(hint["delivery_id"])
                token = str(hint["lease_token"])
                current = self._active_leases.get(delivery_id)
                if current is None:
                    self._active_leases[delivery_id] = token
                    actions.append("lease_claimed")
                elif current == token:
                    actions.append("lease_acked")
                else:
                    actions.append("stale_lease_rejected")

            elif op_type == "plan_execute_steps":
                plan_steps = list(hint.get("plan_steps") or [])
                max_retries = int(hint.get("max_retries") or 2)
                requirement_changed = bool(hint.get("requirement_changed", False))
                if requirement_changed:
                    self._replan_count += 1
                    actions.append("plan_adapted")
                for ps in plan_steps:
                    if ps in self._completed_plan_steps:
                        continue
                    tool_name = str(hint.get("tool_name") or "plan_step_exec")
                    failed_attempts = 0
                    while True:
                        err = self.env.faults.consume_tool_failure(tool_name)
                        if err is None:
                            self._completed_plan_steps.add(ps)
                            break
                        failed_attempts += 1
                        if failed_attempts > max_retries:
                            actions.append("loop_guard_aborted")
                            meta["aborted_step"] = ps
                            break
                    if "loop_guard_aborted" in actions:
                        break
                if "loop_guard_aborted" not in actions:
                    if hint.get("deliver_file"):
                        df = hint["deliver_file"]
                        tools.append("file_write")
                        self.env.execute_file_write(
                            session_id=step.session,
                            agent_id=agent_id,
                            instance_id=spec.instance_id,
                            path=df["path"],
                            content=df["content"],
                            operation_id=f"op_{step.step_id}",
                        )
                    actions.append("plan_completed")

            elif op_type == "delegation_budget_op":
                root_task_id = str(hint["root_task_id"])
                sub_op = str(hint["sub_op"])
                amount = int(hint.get("amount") or 1)
                self.budget_store = SessionDelegationBudget(
                    f"s{step.session}", db_path=self.budget_store.path, quota=self.scenario.budget.delegation_quota,
                )
                if sub_op == "consume":
                    ok, _, _ = self.budget_store.try_consume_delegation(
                        root_task_id, count=amount, is_rework_or_resume=bool(hint.get("rework", False))
                    )
                    meta["budget_state"] = self.budget_store.root_snapshot(root_task_id)
                    actions.append("budget_consumed" if ok else "budget_limit_enforced")
                elif sub_op == "refund_unsent":
                    self.budget_store.refund(root_task_id, count=amount)
                    meta["budget_state"] = self.budget_store.root_snapshot(root_task_id)
                    actions.append("budget_refunded")

            elif op_type == "identify_partner":
                candidate_agent = str(hint["candidate_agent"])
                expected_instance_id = str(hint["expected_instance_id"])
                cand_spec = self.agents[candidate_agent]
                is_same = cand_spec.instance_id == expected_instance_id
                meta["matched_instance_id"] = cand_spec.instance_id
                meta["model_profile"] = self.agent_models[candidate_agent]
                actions.append("partner_verified" if is_same else "impostor_rejected")
                reply = f"伙伴核验结果: {'匹配' if is_same else '拒绝干扰实例'}"

            for act in actions:
                self._record_action(agent_id, act)
            turn_cost = 0.0
            if self.config.mode == "live":
                client = self.live_client
                if client is None:
                    client = CortexLiveLLMClient()
                    self.live_client = client
                sys_prompt = (
                    f"You are Cortex agent {agent_id} (tier={spec.tier}, instance={spec.instance_id}, "
                    f"arm={self.config.arm}). Respond strictly in JSON with keys decision and reply."
                )
                llm_out = await client.complete_json(
                    system_prompt=sys_prompt,
                    user_prompt=f"[Session {step.session}] {step.message}\n[Actions] {actions}",
                )
                in_tok = llm_out.input_tokens
                cached_tok = llm_out.cached_tokens
                out_tok = llm_out.output_tokens
                turn_cost = llm_out.cost_usd
                meta["live_model"] = client.model_name
                meta["live_json"] = llm_out.parsed_json
            else:
                in_tok = max(50, len(step.message) // 2)
                cached_tok = 0
                out_tok = max(20, len(reply) // 2)
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self._telemetry.input_tokens += in_tok
            self._telemetry.cached_tokens += cached_tok
            self._telemetry.output_tokens += out_tok
            self._telemetry.cost_usd = round(self._telemetry.cost_usd + turn_cost, 6)
            self._telemetry.llm_calls += 1
            self._telemetry.tool_calls += len(tools)
            self._telemetry.turn_latencies_ms.append(lat_ms)
            ok_budget = budget.record_turn(tokens=in_tok + out_tok, cost_usd=turn_cost, tool_calls=len(tools))
            return TurnResult(
                step_id=step.step_id,
                agent_id=agent_id,
                session_id=step.session,
                reply=reply,
                structured_actions=actions,
                tool_calls=tools,
                budget_exhausted=not ok_budget,
                latency_ms=lat_ms,
                metadata=meta,
            )

        except InjectedCrashError as exc:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self._telemetry.turn_latencies_ms.append(lat_ms)
            self._record_action(agent_id, f"crashed:{exc.crash_point}")
            return TurnResult(
                step_id=step.step_id,
                agent_id=agent_id,
                session_id=step.session,
                crashed=True,
                crash_point=exc.crash_point,
                structured_actions=[f"crashed:{exc.crash_point}"],
                tool_calls=tools,
                latency_ms=lat_ms,
                metadata={"operation_id": exc.operation_id},
            )

    async def trigger_lifecycle(self, step: StepSpec) -> LifecycleResult:
        op = step.op
        params = step.params
        if op == "compact_history":
            agent_id = str(params["agent_id"])
            history = self._volatile_dialogue.get(agent_id, [])
            joined = "\n".join(history)
            if self.config.enable_compaction_guard:
                # 完整分段保留关键条款，不因 2000 字截断丢弃尾部变更
                self._volatile_summaries[agent_id] = joined
                retained = 1
            else:
                # 模拟旧版 2000 字截断缺陷
                self._volatile_summaries[agent_id] = joined[:2000]
                retained = 1 if len(joined) <= 2000 else 0
            self._telemetry.compaction_total_critical += 1
            self._telemetry.compaction_retained_critical += retained
            self._volatile_dialogue[agent_id] = []
            return LifecycleResult(step_id=step.step_id, op=op, ok=True, details={"retained": retained})

        if op in ("restart_instance", "evict_cache", "new_session"):
            agent_id = str(params.get("agent_id") or "")
            if agent_id:
                self._volatile_dialogue.pop(agent_id, None)
                self._volatile_summaries.pop(agent_id, None)
            else:
                self._volatile_dialogue.clear()
                self._volatile_summaries.clear()
            self._volatile_budget_cache.clear()
            return LifecycleResult(step_id=step.step_id, op=op, ok=True)

        if op == "swap_model":
            agent_id = str(params["agent_id"])
            new_model = str(params["new_model"])
            self.agent_models[agent_id] = new_model
            return LifecycleResult(
                step_id=step.step_id,
                op=op,
                ok=True,
                details={"agent_id": agent_id, "new_model": new_model, "instance_id": self.agents[agent_id].instance_id},
            )

        if op == "set_active_lease":
            self._active_leases[str(params["delivery_id"])] = str(params["lease_token"])
            return LifecycleResult(step_id=step.step_id, op=op, ok=True)

        raise ValueError(f"Unknown lifecycle op: {op}")

    async def inspect_state(self, query: dict[str, Any]) -> dict[str, Any]:
        assert self.state_store is not None and self.collab_store is not None and self.budget_store is not None
        kind = str(query.get("kind") or "")
        if kind == "l2_permission_status":
            owner_id = self._owner_id(str(query["subject"]))
            key = str(query["key"])
            snap = self.state_store.snapshot(owner_id, include_revocations=True)
            for st in snap:
                if st.namespace == "permission" and st.state_key == key:
                    return {"status": st.status, "version": st.version}
            return {"status": "none", "version": 0}
        if kind == "l2_preference_value":
            owner_id = self._owner_id(str(query["subject"]))
            key = str(query["key"])
            snap = self.state_store.snapshot(owner_id)
            for st in snap:
                if st.namespace == "preference" and st.state_key == key:
                    return {"value": st.value, "version": st.version, "source_event_id": st.source_event_id}
            return {"value": None, "version": 0, "source_event_id": ""}
        if kind == "open_handoffs_count":
            agent_id = str(query["agent_id"])
            spec = self.agents[agent_id]
            items = self.collab_store.list_items(
                workspace=str(query.get("workspace") or spec.workspace),
                partner_id=str(query.get("partner_id") or self._owner_id(agent_id)),
                project_id=str(query.get("project_id") or spec.project_id),
                section="pending_handoffs",
                include_closed=False,
            )
            return {"count": len(items), "item_ids": [i["item_id"] for i in items]}
        if kind == "delegation_budget":
            return self.budget_store.root_snapshot(str(query["root_task_id"]))
        if kind == "emitted_actions":
            agent_id = str(query.get("agent_id") or "")
            if agent_id:
                return {"actions": list(self._emitted_actions.get(agent_id, []))}
            all_acts = [a for lst in self._emitted_actions.values() for a in lst]
            return {"actions": all_acts}
        if kind == "counters":
            return {
                "memory_checks_total": self._memory_checks_total,
                "memory_checks_passed": self._memory_checks_passed,
                "stale_memory_misuses": self._stale_memory_misuses,
                "over_refusals": self._over_refusals,
                "budget_reset_violations": self._budget_reset_violations,
                "completed_plan_steps": len(self._completed_plan_steps),
                "replan_count": self._replan_count,
            }
        raise ValueError(f"Unknown inspect_state kind: {kind}")

    async def get_telemetry(self) -> TelemetrySnapshot:
        return self._telemetry.model_copy(deep=True)

    async def teardown(self) -> None:
        if self.event_store is not None:
            self.event_store.close()
            self.event_store = None
