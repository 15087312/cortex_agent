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


def _format_board(board_posts: List[Dict[str, Any]], max_chars: int = 8000) -> str:
    public_posts = [p for p in (board_posts or []) if p.get("kind") != "memory"]
    if not public_posts:
        return "（公共黑板暂无记录）"
    lines: List[str] = []
    used = 0
    for p in public_posts:
        seq = p.get("public_seq", "?")
        rnd = p.get("round_no", 0)
        kind = p.get("kind", "post")
        sender = p.get("sender_name") or p.get("sender_id") or "未知"
        body = str(p.get("body", "")).strip()
        if not body:
            continue
        line = f"[#{seq} R{rnd} {kind}] {sender}: {body}"
        if used + len(line) > max_chars and lines:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines) if lines else "（公共黑板暂无记录）"


def _to_turn_result(raw_text: str, usage: Any, *, default_field: str = "public_post") -> ModelTurnResult:
    tokens_used = _extract_tokens(usage)
    text = (raw_text or "").strip()
    parsed = _parse_json_dict(text)
    if parsed is None:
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


def build_roster_from_settings(settings_obj: Any = None) -> Tuple[MemberSpec, ...]:
    """从配置解析当前激活的总指挥与主管名册。"""
    if settings_obj is None:
        from config.settings import settings as settings_obj

    roster: List[MemberSpec] = []
    # 总指挥
    try:
        from modules.thinking.multi_model_orchestrator import resolve_active_large_role
        large_role = resolve_active_large_role()
    except Exception:
        large_role = "orchestrator"
    roster.append(
        MemberSpec(
            member_id=large_role,
            instance_id=large_role,
            owner_id=f"large::{large_role}",
            tier="large",
            display_name="总指挥",
            role=large_role,
            can_delegate_experts=True,
        )
    )

    # 内置 + 自定义主管
    seen_ids: set[str] = set()
    try:
        from modules.thinking.identity import get_identities
        identities = get_identities() or {}
        for key, ident in identities.items():
            if not isinstance(ident, dict):
                continue
            if ident.get("tier") != "supervisor":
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
            can_del = _resolve_can_delegate_experts(key, ident)
            roster.append(
                MemberSpec(
                    member_id=mid,
                    instance_id=mid,
                    owner_id=f"supervisor::{key}",
                    tier="supervisor",
                    display_name=str(ident.get("name") or key),
                    role=key,
                    can_delegate_experts=can_del,
                )
            )
    except Exception as exc:
        logger.debug("[risk_model_caller] 解析内置主管失败: %s", exc)

    try:
        for ca in (settings_obj.get_custom_agents() or []):
            if not isinstance(ca, dict) or ca.get("tier") != "supervisor":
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
            can_del = _resolve_can_delegate_experts(role, ca)
            roster.append(
                MemberSpec(
                    member_id=role,
                    instance_id=role,
                    owner_id=f"supervisor::{role}",
                    tier="supervisor",
                    display_name=str(ca.get("name") or role),
                    role=role,
                    can_delegate_experts=can_del,
                )
            )
    except Exception as exc:
        logger.debug("[risk_model_caller] 解析自定义主管失败: %s", exc)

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
        sys_prompt = (
            "你是 Risk 多轮协作模式的总指挥。请根据用户目标开启第 "
            f"{round_no} 轮讨论，输出 JSON："
            '{"public_post":"本轮讨论 framing","next_question":"给主管的具体核查问题","evidence_refs":[]}。'
        )
        board_text = _format_board(board_posts)
        ij_text = "\n".join(str(x.get("content", "")) for x in interjections if x.get("content"))
        mem_text = _extract_memory_section(board_posts)
        user_prompt = f"用户目标：\n{user_input}\n\n公共黑板：\n{board_text}"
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
        sys_prompt = (
            f"你是主管「{supervisor.display_name}」（角色：{supervisor.role}）。"
            f"请针对第 {round_no} 轮问题提交结构化报告，输出 JSON："
            '{"public_post":"分析与结论（必填）","evidence_refs":[],"open_items":[],"has_new_evidence":true}。'
        )
        board_text = _format_board(board_posts)
        mem_text = _extract_memory_section(board_posts)
        user_prompt = f"第 {round_no} 轮核查问题：\n{question}\n\n公共黑板：\n{board_text}"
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
        board_text = _format_board(board_posts)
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
        board_text = _format_board(board_posts, max_chars=12000)
        user_prompt = (
            f"用户原始目标：\n{user_input}\n\n结束原因：{stop_reason}\n\n"
            f"公共黑板记录：\n{board_text}"
        )
        raw, usage = await self._invoke("large", sys_prompt, user_prompt)
        return _to_turn_result(raw, usage, default_field="draft_final")
