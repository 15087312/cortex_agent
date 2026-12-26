"""Risk 模式真实模型适配器与名册/RunSpec 构造器。

复用既有 ModelInstanceFactory 与角色配置实现 RiskModelCaller 四种调用。
通过 client.chat(...) 发起请求以获取真实 usage（支持测试仅替换底层模型客户端）。
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from infra.model.base_model import ChatMessage
from modules.thinking.risk.config_store import get_risk_config_store
from modules.thinking.risk.contracts import MemberSpec, RiskSettingsModel, RunSpec
from modules.thinking.risk.engine import ModelTurnResult
from utils.logger import setup_logger

logger = setup_logger("risk_model_caller")

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _extract_tokens(usage: Any) -> Optional[int]:
    if not isinstance(usage, dict):
        return None
    total = usage.get("total_tokens")
    if isinstance(total, (int, float)) and total > 0:
        return int(total)
    prompt = usage.get("prompt_tokens") or 0
    completion = usage.get("completion_tokens") or 0
    if isinstance(prompt, (int, float)) and isinstance(completion, (int, float)):
        s = int(prompt) + int(completion)
        return s if s > 0 else None
    return None


def _parse_json_dict(raw_text: str) -> Optional[Dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return None
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            pass
    return None


def _extract_memory_section(board_posts: List[Dict[str, Any]]) -> str:
    parts = [
        str(p.get("body", "")).strip()
        for p in (board_posts or [])
        if p.get("kind") == "memory" and str(p.get("body", "")).strip()
    ]
    return "\n".join(parts)


def _format_board(
    board_posts: List[Dict[str, Any]],
    *,
    max_tokens: Optional[int] = None,
    max_chars: int = 8000,
) -> str:
    """按 board_tokens 预算拼装公共黑板：置顶用户目标 + 优先保留最新公帖，避免长任务截断最新轮次。"""
    from modules.thinking.risk.recall import estimate_tokens

    public_posts = [p for p in (board_posts or []) if p.get("kind") != "memory"]
    if not public_posts:
        return "（公共黑板暂无记录）"

    token_budget = int(max_tokens) if max_tokens and int(max_tokens) > 0 else max(256, max_chars // 2)

    def _fmt(p: Dict[str, Any]) -> str:
        seq = p.get("public_seq", "?")
        rnd = p.get("round_no", 0)
        kind = p.get("kind", "post")
        sender = p.get("sender_name") or p.get("sender_id") or "未知"
        body = str(p.get("body", "")).strip()
        if not body:
            return ""
        return f"[#{seq} R{rnd} {kind}] {sender}: {body}"

    pinned: List[str] = []
    rest: List[str] = []
    for p in public_posts:
        line = _fmt(p)
        if not line:
            continue
        if p.get("kind") == "goal" and not pinned:
            pinned.append(line)
        else:
            rest.append(line)

    used = 0
    kept_pinned: List[str] = []
    for line in pinned:
        cost = estimate_tokens(line)
        if cost > token_budget:
            line = line[: max(80, token_budget * 2)]
            cost = estimate_tokens(line)
        kept_pinned.append(line)
        used += cost

    # 倒序优先保留最新公帖，确保最新轮次与异议不丢失
    kept_recent_rev: List[str] = []
    omitted = 0
    for line in reversed(rest):
        cost = estimate_tokens(line)
        if used + cost > token_budget:
            if not kept_recent_rev and not kept_pinned:
                trimmed = line[: max(80, token_budget * 2)]
                kept_recent_rev.append(trimmed)
                used += estimate_tokens(trimmed)
            else:
                omitted += 1
            continue
        kept_recent_rev.append(line)
        used += cost

    kept_recent = list(reversed(kept_recent_rev))
    out_lines = list(kept_pinned)
    if omitted > 0:
        out_lines.append(f"…（已按 board_tokens={token_budget} 省略更早 {omitted} 条公帖，保留置顶目标与最新讨论）")
    out_lines.extend(kept_recent)
    return "\n".join(out_lines) if out_lines else "（公共黑板暂无记录）"


def _looks_like_structured_or_private_payload(text: str) -> bool:
    s = (text or "").lstrip()
    if not s:
        return False
    low = s.lower()
    if "private_requests" in low or "private_reply" in low or "private_body" in low:
        return True
    if s.startswith("{") or s.startswith("```json") or (s.startswith("```") and "{" in s):
        return True
    return False


def _to_turn_result(raw_text: str, usage: Any, *, default_field: str = "public_post") -> ModelTurnResult:
    tokens_used = _extract_tokens(usage)
    text = (raw_text or "").strip()
    parsed = _parse_json_dict(text)
    if parsed is None:
        if _looks_like_structured_or_private_payload(text):
            logger.warning("[risk_model_caller] 结构化输出解析失败或疑似包含私聊字段，禁止写入公共黑板")
            return ModelTurnResult(
                public_post="",
                draft_final="",
                tokens_used=tokens_used,
            )
        return ModelTurnResult(
            public_post=text if default_field == "public_post" else text,
            draft_final=text if default_field == "draft_final" else "",
            tokens_used=tokens_used,
        )
    pub = str(parsed.get("public_post") or "").strip()
    draft = str(parsed.get("draft_final") or "").strip()
    if default_field == "draft_final" and not draft and pub:
        draft = pub
    if not pub and draft:
        pub = draft
    evidence = [str(x) for x in (parsed.get("evidence_refs") or []) if str(x).strip()]
    open_items = [str(x) for x in (parsed.get("open_items") or []) if str(x).strip()]
    raw_checks = parsed.get("checks") or {}
    checks = {str(k): bool(v) for k, v in raw_checks.items()} if isinstance(raw_checks, dict) else {}
    return ModelTurnResult(
        public_post=pub,
        evidence_refs=evidence,
        open_items=open_items,
        checks=checks,
        has_blocking_issues=bool(parsed.get("has_blocking_issues", False)),
        has_new_evidence=bool(parsed.get("has_new_evidence", True)),
        has_feasible_checks=bool(parsed.get("has_feasible_checks", False)),
        next_question=str(parsed.get("next_question") or "").strip(),
        draft_final=draft,
        suggest_stop=bool(parsed.get("suggest_stop", False)),
        tokens_used=tokens_used,
        private_requests=[
            x for x in (parsed.get("private_requests") or [])
            if isinstance(x, dict) and str(x.get("to") or "").strip() and str(x.get("body") or "").strip()
        ],
        assigned_supervisors=[
            str(x).strip() for x in (parsed.get("assigned_supervisors") or []) if str(x).strip()
        ],
        need_supervisors=bool(parsed.get("need_supervisors", True)),
    )


def _resolve_can_delegate_experts(role_key: str, raw_meta: Dict[str, Any]) -> bool:
    """从实际角色配置与 ModelPermissions 解析主管是否有权委派专家。"""
    perms = raw_meta.get("permissions")
    if isinstance(perms, dict):
        if "can_delegate" in perms:
            can_del = bool(perms.get("can_delegate"))
            tiers = perms.get("delegatable_tiers")
            if isinstance(tiers, (list, tuple, set)):
                return can_del and ("expert" in tiers)
            return can_del
    elif perms is not None and hasattr(perms, "can_delegate_to"):
        try:
            return bool(perms.can_delegate_to("expert"))
        except (AttributeError, TypeError, ValueError) as _exc:
            logger.debug("[risk.model_caller] 检查委托权限跳过: %s", _exc)
    if "can_delegate_experts" in raw_meta:
        return bool(raw_meta.get("can_delegate_experts"))
    if "can_delegate" in raw_meta:
        can_del = bool(raw_meta.get("can_delegate"))
        tiers = raw_meta.get("delegatable_tiers")
        if isinstance(tiers, (list, tuple, set)):
            return can_del and ("expert" in tiers)
        return can_del
    try:
        from modules.thinking.identity import ModelIdentity
        ident = ModelIdentity.from_template(role_key)
        if getattr(ident, "permissions", None) is not None:
            return bool(ident.permissions.can_delegate_to("expert"))
    except (ImportError, AttributeError, KeyError, TypeError, ValueError) as _exc:
        logger.debug("[risk.model_caller] 模板委托权限回退跳过: %s", _exc)
    return False


def _extract_member_allowed_tools(raw_meta: Dict[str, Any]) -> Optional[Tuple[str, ...]]:
    """从角色定义或自定义 Agent 配置提取显式工具白名单（冻结元组）。"""
    if "allowed_tools" not in raw_meta and "tool_whitelist" not in raw_meta:
        return None
    raw = raw_meta.get("allowed_tools", raw_meta.get("tool_whitelist"))
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
        return tuple(dict.fromkeys(items))
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw if str(x or "").strip()]
        return tuple(dict.fromkeys(items))
    return ()


def build_roster_from_settings(settings_obj: Any = None) -> Tuple[MemberSpec, ...]:
    """从配置解析当前激活的总指挥与主管名册。"""
    if settings_obj is None:
        from config.settings import settings as settings_obj

    roster: List[MemberSpec] = []
    # 总指挥：owner_id 必须与 EventStore 写入时的规范形式 `{tier}::{model_id}` 一致（如 large::large_primary），
    # 否则读取端按 owner 严格过滤永远 0 命中。
    try:
        from modules.thinking.multi_model_orchestrator import resolve_active_large_role
        large_role = resolve_active_large_role()
    except Exception:
        large_role = "orchestrator"
    large_mid = "large_primary"
    try:
        from modules.thinking.identity import get_identities as _gi_large
        for _k, _v in (_gi_large() or {}).items():
            if isinstance(_v, dict) and _v.get("tier") == "large":
                large_mid = str(_v.get("model_id") or _k) or large_mid
                break
    except Exception as _exc:
        logger.debug("[risk_model_caller] 解析总指挥 model_id 失败，回退 large_primary: %s", _exc)
    roster.append(
        MemberSpec(
            member_id=large_role,
            instance_id=large_role,
            owner_id=f"large::{large_mid}",
            tier="large",
            display_name="总指挥",
            role=large_role,
            can_delegate_experts=True,
        )
    )

    # 内置 + 自定义主管与专家（专家默认不可再向下委派）
    seen_ids: set[str] = set()
    try:
        from modules.thinking.identity import get_identities
        identities = get_identities() or {}
        for key, ident in identities.items():
            if not isinstance(ident, dict):
                continue
            tier = str(ident.get("tier") or "")
            if tier not in ("supervisor", "expert"):
                continue
            try:
                is_active = bool(settings_obj.get_agent_active(key))
            except Exception:
                is_active = True
            if not is_active:
                continue
            mid = str(ident.get("model_id") or key)
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            can_del = _resolve_can_delegate_experts(key, ident) if tier == "supervisor" else False
            roster.append(
                MemberSpec(
                    member_id=mid,
                    instance_id=mid,
                    owner_id=f"{tier}::{mid}",
                    tier=tier,
                    display_name=str(ident.get("name") or key),
                    role=key,
                    can_delegate_experts=can_del,
                    allowed_tools=_extract_member_allowed_tools(ident),
                )
            )
    except Exception as exc:
        logger.debug("[risk_model_caller] 解析内置主管/专家失败: %s", exc)

    try:
        for ca in (settings_obj.get_custom_agents() or []):
            if not isinstance(ca, dict):
                continue
            tier = str(ca.get("tier") or "")
            if tier not in ("supervisor", "expert"):
                continue
            role = str(ca.get("role") or "").strip()
            if not role:
                continue
            try:
                if not settings_obj.get_agent_active(role):
                    continue
            except (AttributeError, TypeError, KeyError, RuntimeError) as _exc:
                logger.debug("[risk.model_caller] 读取 agent 启用状态跳过: %s", _exc)
            if role in seen_ids:
                continue
            seen_ids.add(role)
            can_del = _resolve_can_delegate_experts(role, ca) if tier == "supervisor" else False
            roster.append(
                MemberSpec(
                    member_id=role,
                    instance_id=role,
                    owner_id=f"{tier}::{role}",
                    tier=tier,
                    display_name=str(ca.get("name") or role),
                    role=role,
                    can_delegate_experts=can_del,
                    allowed_tools=_extract_member_allowed_tools(ca),
                )
            )
    except Exception as exc:
        logger.debug("[risk_model_caller] 解析自定义主管/专家失败: %s", exc)

    return tuple(roster)


def build_risk_run_spec(
    *,
    session_id: str,
    user_message_id: str = "",
    client_request_id: str = "",
    generation: int = 1,
    memory_lib_id: str = "默认",
    config_store: Any = None,
    roster: Optional[Tuple[MemberSpec, ...]] = None,
) -> RunSpec:
    """在受理消息时冻结配置版本、设置快照与名册，生成不可变 RunSpec。"""
    store = config_store or get_risk_config_store()
    version, cfg = store.get()
    if not isinstance(cfg, RiskSettingsModel):
        cfg = RiskSettingsModel.model_validate(cfg)
    version = int(version or 0)
    effective_roster = roster if roster is not None else build_roster_from_settings()
    return RunSpec(
        session_id=session_id,
        run_id=f"rrun_{uuid.uuid4().hex[:12]}",
        user_message_id=user_message_id,
        mode="risk",
        config_version=version,
        settings=cfg,
        memory_lib_id=memory_lib_id,
        roster=effective_roster,
        generation=generation,
        client_request_id=client_request_id or f"creq_{uuid.uuid4().hex[:12]}",
    )


class RealRiskModelCaller:
    """RiskModelCaller 真实适配器（基于 ModelInstanceFactory）。"""

    def __init__(
        self,
        *,
        client_provider: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._client_provider = client_provider

    def _get_client(self, tier: str) -> Any:
        if self._client_provider is not None:
            return self._client_provider(tier)
        from modules.thinking.model_factory import get_model_factory
        factory = get_model_factory()
        client = factory.get_client(tier)
        if client is not None:
            return client
        if tier == "large":
            return factory.create_large().client
        return factory.create_supervisor().client

    async def _invoke(self, tier: str, system_prompt: str, user_prompt: str) -> Tuple[str, Any]:
        client = self._get_client(tier)
        if client is None:
            raise RuntimeError(f"无法获取 {tier} 模型客户端")
        messages = [
            ChatMessage(role="system", content=system_prompt),
            ChatMessage(role="user", content=user_prompt),
        ]
        if hasattr(client, "chat"):
            resp = await client.chat(messages)
            msg = getattr(resp, "message", None)
            content = getattr(msg, "content", "") if msg is not None else ""
            usage = getattr(resp, "usage", None)
            return str(content or ""), usage
        if hasattr(client, "generate"):
            content = await client.generate(user_prompt, system_prompt=system_prompt)
            return str(content or ""), None
        raise RuntimeError(f"{tier} 模型客户端既不支持 chat 也不支持 generate")

    async def call_commander_open(
        self,
        *,
        spec: RunSpec,
        round_no: int,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        interjections: List[Dict[str, Any]],
    ) -> ModelTurnResult:
        sup_list = [
            f"{m.member_id}（{m.display_name}）"
            for m in (spec.roster or ())
            if m.tier == "supervisor"
        ]
        sup_hint = "、".join(sup_list) if sup_list else "无"
        sys_prompt = (
            "你是 Risk 多轮协作模式的总指挥。请先自行判断用户目标是否需要主管协作核查。"
            "如果问题简单、可以直接回答，只输出 JSON："
            '{"need_supervisors":false,"draft_final":"直接给用户的完整答复"}。'
            "如果需要多位主管协作、核实证据或交叉验证，则开启第 "
            f"{round_no} 轮讨论，输出 JSON："
            '{"need_supervisors":true,"public_post":"本轮讨论 framing","next_question":"给主管的具体核查问题",'
            '"assigned_supervisors":["正式负责的主管 member_id"],"evidence_refs":[]}。'
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        ij_text = "\n".join(str(x.get("content", "")) for x in interjections if x.get("content"))
        mem_text = _extract_memory_section(board_posts)
        user_prompt = (
            f"用户目标：\n{user_input}\n\n"
            f"可选主管（assigned_supervisors 请填写 member_id）：{sup_hint}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        if ij_text:
            user_prompt += f"\n\n用户补充：\n{ij_text}"
        raw, usage = await self._invoke("large", sys_prompt, user_prompt)
        return _to_turn_result(raw, usage)

    async def call_supervisor_report(
        self,
        *,
        spec: RunSpec,
        supervisor: MemberSpec,
        round_no: int,
        question: str,
        board_posts: List[Dict[str, Any]],
    ) -> ModelTurnResult:
        peers = [
            f"{m.member_id}（{m.display_name}，{m.tier}）"
            for m in (spec.roster or ())
            if m.member_id != supervisor.member_id and m.tier in ("large", "supervisor", "expert")
        ]
        peer_hint = "、".join(peers) if peers else "无"
        sys_prompt = (
            f"你是主管「{supervisor.display_name}」（角色：{supervisor.role}）。"
            f"请针对第 {round_no} 轮问题提交结构化报告，输出 JSON："
            '{"public_post":"分析与结论（必填）","evidence_refs":[],"open_items":[],'
            '"has_new_evidence":true,"private_requests":[{"to":"目标 member_id","body":"私聊协作内容"}]}。'
            "（若无需发起私聊，private_requests 留空数组 []。）"
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        mem_text = _extract_memory_section(board_posts)
        user_prompt = (
            f"第 {round_no} 轮核查问题：\n{question}\n\n"
            f"本次可私聊成员（private_requests.to 必须填写以下 member_id）：{peer_hint}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        raw, usage = await self._invoke("supervisor", sys_prompt, user_prompt)
        return _to_turn_result(raw, usage)

    async def call_commander_review(
        self,
        *,
        spec: RunSpec,
        round_no: int,
        question: str,
        reports: List[Dict[str, Any]],
        missing_members: List[str],
        board_posts: List[Dict[str, Any]],
    ) -> ModelTurnResult:
        sys_prompt = (
            f"你是 Risk 模式总指挥，正在评审第 {round_no} 轮主管报告。请输出 JSON："
            '{"public_post":"评审意见","next_question":"下一轮聚焦问题","checks":{"goal_covered":true},'
            '"has_blocking_issues":false,"has_new_evidence":true,"has_feasible_checks":false,'
            '"draft_final":"当前阶段综合草稿"}。'
        )
        rep_text = "\n\n".join(
            f"- {r.get('member_id')}: {r.get('public_post')}" for r in reports
        ) or "（无有效报告）"
        miss_text = ", ".join(missing_members) if missing_members else "无"
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        mem_text = _extract_memory_section(board_posts)
        user_prompt = (
            f"本轮问题：\n{question}\n\n主管报告：\n{rep_text}\n\n未回报成员：{miss_text}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        raw, usage = await self._invoke("large", sys_prompt, user_prompt)
        return _to_turn_result(raw, usage)

    async def call_commander_finalize(
        self,
        *,
        spec: RunSpec,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        stop_reason: str,
    ) -> ModelTurnResult:
        sys_prompt = (
            "你是 Risk 模式总指挥。请基于公共黑板上的多轮讨论与评审结果，"
            "向用户输出最终、完整、条理清晰的正式答复。"
            "可直接返回 JSON {\"draft_final\":\"最终答复\"} 或直接返回正文。"
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        user_prompt = (
            f"用户原始目标：\n{user_input}\n\n结束原因：{stop_reason}\n\n"
            f"公共黑板记录：\n{board_text}"
        )
        raw, usage = await self._invoke("large", sys_prompt, user_prompt)
        return _to_turn_result(raw, usage, default_field="draft_final")


def make_default_decision_fn(
    caller: Any,
    spec: RunSpec,
    budget: Any,
    deadline: Any,
) -> Callable[[Any], Any]:
    """构建默认收信自主决策回调（复用 caller 客户端，纳入共享预算与截止时间）。"""
    import asyncio
    from datetime import datetime, timezone

    async def _decide(ctx: Any) -> Dict[str, Any]:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        rem = (deadline - now).total_seconds() if deadline is not None else float(spec.settings.round_timeout_s)
        rem = min(rem, float(spec.settings.round_timeout_s))
        if rem <= 0:
            return {"decision": "decline", "reason": "timeout"}

        est_tokens = max(512, (len(str(getattr(ctx, "message_body", ""))) + len(str(getattr(ctx, "user_goal", "")))) // 2 + 512)
        ok, b_reason, rsv_id = budget.reserve(category="private", estimated_tokens=est_tokens)
        if not ok:
            return {"decision": "decline", "reason": b_reason or "budget_exhausted"}

        tier = str(getattr(ctx.recipient, "tier", "supervisor") or "supervisor")
        if tier not in ("large", "supervisor", "expert"):
            tier = "supervisor"
        sys_prompt = (
            f"你是参与 Risk 协作的「{ctx.recipient.display_name}」（层级：{tier}，角色：{ctx.recipient.role}）。"
            "你收到一条来自队友的私信，请自主决定下一步动作，仅输出 JSON："
            '{"decision":"decline|reply_only|investigate|consult_expert|request_scope",'
            '"reason":"简短原因","check_kind":"readonly_check",'
            '"structured_objective":"若需调查，填写脱敏后的客观目标",'
            '"reply_body":"若需回复私信，填写回复正文","has_new_clue":false}。'
        )
        user_prompt = (
            f"用户总目标：{ctx.user_goal}\n"
            f"是否已有正式指派：{ctx.has_assignment}\n"
            f"发信人：{ctx.sender.display_name}（{ctx.sender.member_id}）\n"
            f"私信内容：{ctx.message_body}"
        )
        budget.mark_dispatched(rsv_id)
        try:
            invoke_fn = getattr(caller, "_invoke", None)
            if invoke_fn is None:
                budget.settle(rsv_id, actual_tokens=0)
                return {"decision": "decline", "reason": "caller_no_invoke"}
            raw, usage = await asyncio.wait_for(
                invoke_fn(tier, sys_prompt, user_prompt),
                timeout=max(0.1, rem),
            )
            tokens = _extract_tokens(usage)
            budget.settle(rsv_id, actual_tokens=tokens)
            parsed = _parse_json_dict(raw)
            if isinstance(parsed, dict):
                return parsed
            return {"decision": "decline", "reason": "invalid_decision_json"}
        except asyncio.TimeoutError:
            budget.settle(rsv_id, actual_tokens=None)
            return {"decision": "decline", "reason": "timeout"}
        except Exception as exc:
            budget.settle(rsv_id, actual_tokens=None)
            logger.debug("[risk_model_caller] 默认自主决策调用失败: %s", exc)
            return {"decision": "decline", "reason": "decision_error"}

    return _decide


def make_default_autonomous_runner_fn(
    caller: Any,
    *,
    enable_tools: bool = True,
    tool_executor: Optional[Any] = None,
    security_check: Optional[Any] = None,
    use_security_gate: bool = True,
    session_id: str = "",
    role_allowlists: Optional[Dict[str, Any]] = None,
    max_tool_steps: int = 3,
) -> Callable[[MemberSpec, str, Optional[MemberSpec], str], Any]:
    """构建默认自主任务执行回调（默认启用受权限约束的真实只读工具执行与 ToolSecurityGate 门控）。"""
    if enable_tools:
        from modules.thinking.risk.autonomous_executor import (
            make_tool_enabled_autonomous_runner_fn,
        )

        return make_tool_enabled_autonomous_runner_fn(
            caller,
            tool_executor=tool_executor,
            security_check=security_check,
            use_security_gate=use_security_gate,
            session_id=session_id,
            role_allowlists=role_allowlists,
            max_tool_steps=max_tool_steps,
        )

    async def _run(
        supervisor: MemberSpec,
        objective: str,
        target_expert: Optional[MemberSpec],
        check_kind: str,
    ) -> Dict[str, Any]:
        tier = "expert" if target_expert is not None else (supervisor.tier if supervisor.tier in ("large", "supervisor", "expert") else "supervisor")
        actor = target_expert if target_expert is not None else supervisor
        sys_prompt = (
            f"你是「{actor.display_name}」（层级：{tier}），正在执行一次受限自主核查（类型：{check_kind}）。"
            "请仅基于客观目标给出结论，禁止复述任何私聊原文。仅输出 JSON："
            '{"public_evidence":"可公开的脱敏证据（可选）",'
            '"commander_report":"向总指挥的简短汇报（可选）",'
            '"private_reply":"回复队友的私信摘要",'
            '"has_new_clue":false}。'
        )
        user_prompt = f"核查目标：{objective}"
        invoke_fn = getattr(caller, "_invoke", None)
        if invoke_fn is None:
            return {"public_evidence": "", "commander_report": "", "private_reply": "", "has_new_clue": False, "tokens_used": 0}
        raw, usage = await invoke_fn(tier, sys_prompt, user_prompt)
        parsed = _parse_json_dict(raw)
        tokens = _extract_tokens(usage)
        if not isinstance(parsed, dict):
            return {
                "public_evidence": "",
                "commander_report": "",
                "private_reply": "",
                "has_new_clue": False,
                "tokens_used": tokens,
            }
        return {
            "public_evidence": str(parsed.get("public_evidence") or "").strip(),
            "commander_report": str(parsed.get("commander_report") or "").strip(),
            "private_reply": str(parsed.get("private_reply") or "").strip(),
            "has_new_clue": bool(parsed.get("has_new_clue", False)),
            "tokens_used": tokens,
        }

    return _run
