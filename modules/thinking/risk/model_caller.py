"""Risk 模式真实模型适配器与名册/RunSpec 构造器。

复用既有 ModelInstanceFactory 与角色配置实现 RiskModelCaller 四种调用。
公开回合复用 Agent 原生工具子图，私聊决策仅使用隔离的文本请求。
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
from modules.thinking.risk.budget import TurnBudget
from modules.thinking.risk.member_turn import (
    MemberTools, extract_tokens as _extract_tokens, identity_fields, member_prompt, run_member_turn,
)
from utils.logger import setup_logger

logger = setup_logger("risk_model_caller")

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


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


def _extract_conscience_section(board_posts: List[Dict[str, Any]]) -> str:
    parts = [
        str(p.get("body", "")).strip()
        for p in (board_posts or [])
        if p.get("kind") == "conscience" and str(p.get("body", "")).strip()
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

    public_posts = [p for p in (board_posts or []) if p.get("kind") not in ("memory", "conscience")]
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
    raw_dispatch = str(parsed.get("dispatch_mode") or "").strip().lower()
    dispatch_mode = raw_dispatch if raw_dispatch in ("parallel", "sequential") else ""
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
        assigned_experts=[
            str(x).strip() for x in (parsed.get("assigned_experts") or []) if str(x).strip()
        ],
        dispatch_mode=dispatch_mode,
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
    """从角色定义或自定义 Agent 配置提取显式工具白名单（冻结元组）。

    空列表/空白字符串按 roles.yaml 与 identity.py 的约定视为“继承默认白名单”，返回 None；
    非空列表则返回去重后的收窄元组；畸形非列表/非字符串类型仍 fail-closed 返回 ()。
    """
    if "allowed_tools" not in raw_meta and "tool_whitelist" not in raw_meta:
        return None
    raw = raw_meta.get("allowed_tools", raw_meta.get("tool_whitelist"))
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
        return tuple(dict.fromkeys(items)) if items else None
    if isinstance(raw, (list, tuple, set)):
        items = [str(x).strip() for x in raw if str(x or "").strip()]
        return tuple(dict.fromkeys(items)) if items else None
    return ()


def _format_dm_receipts(receipts: Optional[List[Dict[str, Any]]], *, title: str) -> str:
    """格式化非正文私聊投递回执（严格不含正文与 thread_id，防止第三人越权查看私聊内容）。"""
    if not receipts:
        return ""
    lines: List[str] = []
    for r in receipts:
        if not isinstance(r, dict):
            continue
        frm = str(r.get("from_name") or r.get("from_id") or "未知")
        to = str(r.get("to_name") or r.get("to_id") or r.get("to") or "未知")
        delivered = bool(r.get("delivered", False))
        exchanges = int(r.get("exchanges_completed") or 0)
        posted = int(r.get("messages_posted") or 0)
        stop_reason = str(r.get("stop_reason") or "")
        rnd = r.get("round_no")
        rnd_prefix = f"[R{rnd}] " if rnd is not None else ""
        if delivered:
            lines.append(
                f"- {rnd_prefix}{frm} → {to}：已通过系统私聊通道投递成功"
                f"（共 {posted} 条消息，完成 {exchanges} 次响应判定，stop_reason={stop_reason}；"
                "正文已按隐私隔离规则隐藏，总指挥与其他非参与成员不可读取正文）"
            )
        else:
            lines.append(
                f"- {rnd_prefix}{frm} → {to}：未送达（stop_reason={stop_reason or 'not_delivered'}）"
            )
    if not lines:
        return ""
    return f"【{title}】\n" + "\n".join(lines)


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
    from modules.thinking.identity import get_identities
    identities = dict(get_identities() or {})
    # 编排页的自定义身份可能已经合并进模板表，按角色合并，避免重复登记。
    for ca in getattr(settings_obj, "get_custom_agents", lambda: [])() or []:
        if isinstance(ca, dict) and ca.get("role"):
            key = str(ca["role"]).strip()
            identities[key] = {**identities.get(key, {}), **ca}
    large = identities.get(large_role) or {}
    large_mid = str(large.get("model_id") or ("large_primary" if large_role == "orchestrator" else large_role))
    roster.append(
        MemberSpec(
            member_id=large_role,
            instance_id=large_role,
            owner_id=f"large::{large_mid}",
            tier="large",
            display_name=str(large.get("name") or "总指挥"),
            allowed_tools=_extract_member_allowed_tools(large),
            **identity_fields(large_role, large, "large"),
            role=large_role,
            can_delegate_experts=True,
        )
    )

    # 内置 + 自定义主管与专家（专家默认不可再向下委派）
    seen_ids = {large_role}
    for key, ident in identities.items():
        if not isinstance(ident, dict):
            continue
        tier = str(ident.get("tier") or "")
        if tier not in ("supervisor", "expert"):
            continue
        try:
            is_active = bool(settings_obj.get_agent_active(key)) if settings_obj is not None else True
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
                **identity_fields(key, ident, tier),
            )
        )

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


class _DraftFinalStreamExtractor:
    """增量提取 JSON 中 ``"draft_final"`` 字符串值（纯文本则直接透传），避免流式吐出 JSON 骨架或协作调度指令。"""

    def __init__(self, on_delta: Callable[[str], Any]) -> None:
        self._on_delta = on_delta
        self._mode = "init"  # init | plain | json_scan | json_str | done
        self._buf = ""
        self._esc = False
        self._unicode_buf = ""
        self._need_sup_seen_true = False

    def feed(self, chunk: str) -> None:
        if not chunk or self._mode == "done":
            return
        if self._mode == "plain":
            self._on_delta(chunk)
            return
        for i, ch in enumerate(chunk):
            if self._mode == "init":
                if ch.isspace():
                    continue
                if ch == "{":
                    self._mode = "json_scan"
                    self._buf = ch
                else:
                    self._mode = "plain"
                    self._on_delta(ch)
                continue
            if self._mode == "plain":
                self._on_delta(ch)
                continue
            if self._mode == "json_scan":
                self._buf += ch
                if '"need_supervisors"' in self._buf:
                    tail = self._buf.split('"need_supervisors"', 1)[1].lstrip(" \t\r\n:")
                    if tail.startswith("true"):
                        self._need_sup_seen_true = True
                        self._mode = "done"
                        return
                if not self._need_sup_seen_true:
                    idx = self._buf.find('"draft_final"')
                    if idx >= 0:
                        after = self._buf[idx + len('"draft_final"'):].lstrip(" \t\r\n")
                        if after.startswith(":"):
                            after2 = after[1:].lstrip(" \t\r\n")
                            if after2.startswith('"'):
                                self._mode = "json_str"
                                rest = chunk[i + 1:]
                                self._buf = ""
                                if rest:
                                    self._feed_str(rest)
                                return
                continue
            if self._mode == "json_str":
                self._feed_str(ch)
                if self._mode == "done":
                    return

    def _feed_str(self, text: str) -> None:
        out: List[str] = []
        for ch in text:
            if self._unicode_buf:
                self._unicode_buf += ch
                if len(self._unicode_buf) == 4:
                    try:
                        out.append(chr(int(self._unicode_buf, 16)))
                    except ValueError:
                        out.append("\\u" + self._unicode_buf)
                    self._unicode_buf = ""
                continue
            if self._esc:
                self._esc = False
                if ch == "n":
                    out.append("\n")
                elif ch == "r":
                    out.append("\r")
                elif ch == "t":
                    out.append("\t")
                elif ch == "b":
                    out.append("\b")
                elif ch == "f":
                    out.append("\f")
                elif ch == "u":
                    self._unicode_buf = ""
                else:
                    out.append(ch)
                continue
            if ch == "\\":
                self._esc = True
                continue
            if ch == '"':
                if out:
                    self._on_delta("".join(out))
                self._mode = "done"
                return
            out.append(ch)
        if out:
            self._on_delta("".join(out))


_FALLBACK_EVIDENCE_RULE_HINT = (
    "- 【事实边界】涉及桌面/文件/网页/系统状态等外部事实时，"
    "只能基于真实成功的工具/专家结果作答；未取得结果时明确说明尚未获取或调用失败，"
    "不得编造软件列表、文件列表、网页内容或观察结论。"
)


def _evidence_rule_hint() -> str:
    """复用主思考链路的 EVIDENCE_RULE_HINT（零额外 LLM 成本防编造约束）。"""
    try:
        from modules.thinking.core.workflow_thinker import EVIDENCE_RULE_HINT
        if EVIDENCE_RULE_HINT:
            return EVIDENCE_RULE_HINT
    except (ImportError, AttributeError):
        pass
    return _FALLBACK_EVIDENCE_RULE_HINT


def _prepare_turn_images_for_tier(tier: str, user_prompt: str, session_id: str) -> Tuple[str, Optional[List[str]]]:
    """按层级开关透传本回合图片（支持直连多模态则附带 dataURL，否则回退共享图片文字描述）。"""
    try:
        from infra.tool_manager.service_registry import get_capability
        from modules.thinking.turn_images import (
            get_session_turn_image_description,
            get_session_turn_images,
        )
        turn_imgs = None
        factory = get_capability("turn_images")
        if factory is not None:
            getter, _clearer = factory()
            turn_imgs = getter()
        imgs = turn_imgs or (get_session_turn_images(session_id) if session_id else [])
        desc = get_session_turn_image_description(session_id) if session_id else ""
    except (ImportError, RuntimeError, TypeError):
        return user_prompt, None
    if not imgs and not desc:
        return user_prompt, None
    enabled = False
    try:
        from modules.thinking.attachment_handler import is_image_enabled_for_tier
        enabled = bool(is_image_enabled_for_tier(tier))
    except (ImportError, RuntimeError, TypeError):
        enabled = False
    if enabled and imgs:
        return user_prompt, list(imgs)
    if desc:
        return f"【本回合图片附件描述】\n{desc}\n\n{user_prompt}", None
    return user_prompt, None


class RealRiskModelCaller:
    """RiskModelCaller 真实适配器（基于 ModelInstanceFactory）。"""

    metered_turns = True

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
        if tier == "expert":
            return factory.create_expert().client
        return factory.create_supervisor().client

    async def _invoke(
        self, tier: str, system_prompt: str, user_prompt: str, *, session_id: str = "",
    ) -> Tuple[str, Any]:
        """私聊专用。没有工具、快照、通用事件或流式输出。"""
        client = self._get_client(tier)
        prompt, images = _prepare_turn_images_for_tier(tier, user_prompt, session_id)
        if hasattr(client, "chat"):
            response = await client.chat([
                ChatMessage(role="system", content=system_prompt),
                ChatMessage(role="user", content=prompt, images=images),
            ], max_retries=1)
            return str(response.message.content or ""), getattr(response, "usage", None)
        return await client.generate(prompt, system_prompt=system_prompt), None

    async def _public_turn(
        self, spec: RunSpec, protocol: str, prompt: str, *, meter: Optional[TurnBudget],
        actor: Optional[MemberSpec] = None, on_delta: Optional[Callable] = None, final: bool = False,
    ) -> ModelTurnResult:
        from modules.thinking.risk.autonomous_executor import resolve_role_tool_allowlist

        if actor is None:
            actor = next((m for m in spec.roster if m.tier == "large"), None) or MemberSpec(
                "orchestrator", "orchestrator", "large::large_primary", "large", "总指挥", "orchestrator",
            )
        client = self._get_client(actor.tier)
        system = member_prompt(actor, protocol)
        prompt, images = _prepare_turn_images_for_tier(actor.tier, prompt, spec.session_id)
        tools, handler = [], None
        if not final and (hasattr(client, "chat") or (on_delta and hasattr(client, "chat_stream"))):
            runner = MemberTools(actor, spec.session_id, spec.run_id, prompt)
            # 黑板由 engine 按本轮高水位注入，不可通过 Agent 历史工具绕过。
            allowed = resolve_role_tool_allowlist(actor).difference({"blackboard_history"})
            # 仅总指挥点名参加公开回报的测试专家可使用角色授权的测试工具。
            # 私聊、自查和普通讨论不继承执行权限。
            if actor.tier == "expert" and actor.role in ("tester", "test_writer"):
                from config.settings import settings
                if (settings.effective_execution_mode != "plan"
                        and (actor.allowed_tools is None or "*" in actor.allowed_tools or "run_pytest" in actor.allowed_tools)):
                    allowed = allowed.union({"run_pytest"})
            tools = runner.schemas(allowed)
            handler = runner.execute
        raw, tokens = await run_member_turn(
            client=client, actor=actor, messages=[
                ChatMessage(role="system", content=system),
                ChatMessage(role="user", content=prompt, images=images),
            ],
            tools=tools, handler=handler, meter=meter, public_session=spec.session_id,
            max_tools=0 if final else spec.settings.max_model_calls - 1,
            on_token=_DraftFinalStreamExtractor(on_delta).feed if on_delta else None,
        )
        return _to_turn_result(raw, {"total_tokens": tokens}, default_field="draft_final" if final else "public_post")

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
    ) -> ModelTurnResult:
        sup_list = [
            f"{m.member_id}（{m.display_name}）"
            for m in (spec.roster or ())
            if m.tier == "supervisor"
        ]
        exp_list = [
            f"{m.member_id}（{m.display_name}）"
            for m in (spec.roster or ())
            if m.tier == "expert"
        ][: max(0, int(spec.settings.max_experts))]
        sup_hint = "、".join(sup_list) if sup_list else "无"
        exp_hint = "、".join(exp_list) if exp_list else "无"
        sys_prompt = (
            "你是 Risk 多轮协作模式的总指挥。请先自行判断用户目标是否需要主管协作核查。\n"
            "【Risk 协作机制说明（重要）】\n"
            "- 公共黑板内容已由系统自动注入在下方，所有参与成员都能看到，无需调用黑板读取或发帖工具；\n"
            "- 你输出的 public_post 字段会被系统直接写入公共黑板，主管与专家的 public_post 同样如此；\n"
            "- 主管与专家之间的双人私聊通过 JSON 的 private_requests 字段由系统原生投递与唤醒，不存在 send_message / chat 工具，请不要要求主管去调用不存在的消息工具；\n"
            "- dispatch_mode 支持 \"parallel\"（同轮并发，节省耗时）或 \"sequential\"（同轮按顺序调用，后一位成员立刻看到前一位刚发的黑板帖，适合互相接力或验证黑板可见性）；\n"
            "- 只能指派下方“可选主管/可选专家”列表中真实在线的 member_id，不要指派未在列表中的角色。\n"
            "如果问题简单、可以直接回答，只输出 JSON："
            '{"need_supervisors":false,"draft_final":"直接给用户的完整答复"}。'
            "如果需要多位主管/专家协作、核实证据或交叉验证，则开启第 "
            f"{round_no} 轮讨论，输出 JSON："
            '{"need_supervisors":true,"public_post":"本轮讨论 framing","next_question":"给主管/专家的具体核查问题",'
            '"dispatch_mode":"parallel","assigned_supervisors":["正式负责的主管 member_id"],'
            '"assigned_experts":["可选，本轮需要参与的专家 member_id"],"evidence_refs":[]}。\n'
            f"{_evidence_rule_hint()}"
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        ij_text = "\n".join(str(x.get("content", "")) for x in interjections if x.get("content"))
        mem_text = _extract_memory_section(board_posts)
        cons_text = _extract_conscience_section(board_posts)
        user_prompt = (
            f"用户目标：\n{user_input}\n\n"
            f"可选主管（assigned_supervisors 请填写 member_id）：{sup_hint}\n"
            f"可选专家（assigned_experts 请填写 member_id）：{exp_hint}\n"
            f"默认调度模式：{spec.settings.dispatch_mode}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        if cons_text:
            user_prompt = f"【内心独白参考（仅总指挥可见）】\n{cons_text}\n\n{user_prompt}"
        if ij_text:
            user_prompt += f"\n\n用户补充：\n{ij_text}"
        return await self._public_turn(spec, sys_prompt, user_prompt, meter=meter, on_delta=on_delta)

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
    ) -> ModelTurnResult:
        peers = [
            f"{m.member_id}（{m.display_name}，{m.tier}）"
            for m in (spec.roster or ())
            if m.member_id != supervisor.member_id and m.tier in ("large", "supervisor", "expert")
        ]
        peer_hint = "、".join(peers) if peers else "无"
        role_tier_label = "专家" if supervisor.tier == "expert" else "主管"
        sys_prompt = (
            f"你是{role_tier_label}「{supervisor.display_name}」（层级：{supervisor.tier}，角色：{supervisor.role}）。\n"
            "【Risk 协作机制说明（重要）】\n"
            "- 公共黑板内容已由系统直接注入在下方，无需调用查看或发帖工具；\n"
            "- 你输出的 public_post 会由系统直接真实发布到公共黑板（无需工具）；\n"
            "- 并发（parallel）模式下，同轮成员拿到的是本轮开始前的快照，刚发的帖下一轮/评审可见；"
            "顺序（sequential）模式下，后一位成员会立刻看到前一位本轮刚发的黑板帖；\n"
            "- private_requests 就是系统原生的真实双人私聊通道：只要填写 to 与 body，本轮报告提交后系统会立即落库隔离私聊并唤醒对方（不需要调用 send_message / chat 工具，切勿声称“没有私聊工具”）；"
            "若无需发起私聊，private_requests 留空数组 []。\n"
            "- 不要把私聊原文复制到 public_post 中。\n"
            f"请针对第 {round_no} 轮问题提交结构化报告，输出 JSON："
            '{"public_post":"分析与结论（必填）","evidence_refs":[],"open_items":[],'
            '"has_new_evidence":true,"private_requests":[{"to":"目标 member_id","body":"私聊协作内容"}]}。\n'
            f"{_evidence_rule_hint()}"
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        mem_text = _extract_memory_section(board_posts)
        receipt_text = _format_dm_receipts(dm_receipts, title="你参与的私聊投递回执（仅状态元数据，不含正文）")
        user_prompt = (
            f"第 {round_no} 轮核查问题：\n{question}\n\n"
            f"本次可私聊成员（private_requests.to 必须填写以下 member_id）：{peer_hint}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if receipt_text:
            user_prompt = f"{user_prompt}\n\n{receipt_text}"
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        return await self._public_turn(spec, sys_prompt, user_prompt, meter=meter, actor=supervisor)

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
    ) -> ModelTurnResult:
        exp_list = [
            f"{m.member_id}（{m.display_name}）"
            for m in (spec.roster or ())
            if m.tier == "expert"
        ][: max(0, int(spec.settings.max_experts))]
        exp_hint = "、".join(exp_list) if exp_list else "无"
        sys_prompt = (
            f"你是 Risk 模式总指挥，正在评审第 {round_no} 轮成员报告。\n"
            "【Risk 协作机制说明（重要）】\n"
            "- 主管与专家的 public_post 已由系统真实写入公共黑板；parallel 模式下同轮成员读的是本轮前快照，sequential 模式下后位成员可立即看到前位刚发的帖；\n"
            "- 主管/专家在 private_requests 中提交的私聊由系统原生通道直接投递（无需 send_message 工具），实际送达情况请以下方“私聊投递回执”为准，严禁在回执显示已送达时声称“未调用私聊工具/只是声明”；\n"
            "- 下一轮可用 dispatch_mode 切换 \"parallel\"（并发）或 \"sequential\"（顺序），也可用 assigned_experts 指定本轮需要直接参与黑板讨论的专家 member_id；\n"
            "- 请保持 JSON 字段与评审文字严格一致：若结论是“尚未验证/无法确认/仍需下一轮核查”，必须设 checks.goal_covered=false 且 has_blocking_issues=true（或 has_feasible_checks=true）；仅当目标确实达成时才设 checks.goal_covered=true 且 has_blocking_issues=false。\n"
            "请输出 JSON："
            '{"public_post":"评审意见","next_question":"下一轮聚焦问题","dispatch_mode":"parallel",'
            '"assigned_experts":[],"checks":{"goal_covered":true},'
            '"has_blocking_issues":false,"has_new_evidence":true,"has_feasible_checks":false,'
            '"draft_final":"当前阶段综合草稿"}。\n'
            f"{_evidence_rule_hint()}"
        )
        rep_text = "\n\n".join(
            f"- {r.get('member_id')}: {r.get('public_post')}" for r in reports
        ) or "（无有效报告）"
        miss_text = ", ".join(missing_members) if missing_members else "无"
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        receipt_text = _format_dm_receipts(
            private_receipts,
            title="本轮私聊通道投递回执（仅元数据，正文已按隐私隔离规则隐藏）",
        )
        mem_text = _extract_memory_section(board_posts)
        cons_text = _extract_conscience_section(board_posts)
        user_prompt = (
            f"本轮问题：\n{question}\n\n可选专家（assigned_experts 请填写 member_id）：{exp_hint}\n\n"
            f"成员报告：\n{rep_text}\n\n未回报成员：{miss_text}\n\n"
            f"公共黑板：\n{board_text}"
        )
        if receipt_text:
            user_prompt = f"{user_prompt}\n\n{receipt_text}"
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        if cons_text:
            user_prompt = f"【内心独白参考（仅总指挥可见）】\n{cons_text}\n\n{user_prompt}"
        return await self._public_turn(spec, sys_prompt, user_prompt, meter=meter)

    async def call_commander_finalize(
        self,
        *,
        spec: RunSpec,
        user_input: str,
        board_posts: List[Dict[str, Any]],
        stop_reason: str,
        meter: Optional[TurnBudget] = None,
        on_delta: Optional[Callable[[str], Any]] = None,
    ) -> ModelTurnResult:
        sys_prompt = (
            "你是 Risk 模式总指挥。请基于公共黑板上的多轮讨论与评审结果，"
            "向用户输出最终、完整、条理清晰的正式答复。\n"
            "注意：公共黑板发言与系统私聊投递均为真实协作记录；你无法读取私聊正文，不得编造私聊内容，"
            "外部事实仍须仅基于真实工具/证据作答。\n"
            "可直接返回 JSON {\"draft_final\":\"最终答复\"} 或直接返回正文。\n"
            f"{_evidence_rule_hint()}"
        )
        board_text = _format_board(board_posts, max_tokens=spec.settings.board_tokens)
        mem_text = _extract_memory_section(board_posts)
        cons_text = _extract_conscience_section(board_posts)
        user_prompt = (
            f"用户原始目标：\n{user_input}\n\n结束原因：{stop_reason}\n\n"
            f"公共黑板记录：\n{board_text}"
        )
        if mem_text:
            user_prompt = f"【相关记忆（仅当前角色可见）】\n{mem_text}\n\n{user_prompt}"
        if cons_text:
            user_prompt = f"【内心独白参考（仅总指挥可见）】\n{cons_text}\n\n{user_prompt}"
        return await self._public_turn(spec, sys_prompt, user_prompt, meter=meter, on_delta=on_delta, final=True)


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

        tier = str(getattr(ctx.recipient, "tier", "supervisor") or "supervisor")
        if tier not in ("large", "supervisor", "expert"):
            tier = "supervisor"
        sys_prompt = (
            f"你是参与 Risk 协作的「{ctx.recipient.display_name}」（层级：{tier}，角色：{ctx.recipient.role}）。"
            "你收到一条来自队友的私信。\n"
            "【私聊机制说明】该私信通过系统原生双人隔离私聊通道投递（无需调用 send_message 工具）。"
            "只有你与发信人两人可见此线程；填写 reply_body 会由系统直接回发至该双人线程；"
            "选择 investigate 会触发一次受限只读工具核查（如核实外部事实或当前 run 公共黑板）。严禁将私聊原文复述到公共证据中。\n"
            "请自主决定下一步动作，仅输出 JSON："
            '{"decision":"decline|reply_only|investigate|consult_expert|request_scope",'
            '"reason":"简短原因","check_kind":"readonly_check",'
            '"structured_objective":"若需调查，填写脱敏后的客观目标",'
            '"reply_body":"若需回复私信，填写回复正文","has_new_clue":false}。\n'
            f"{_evidence_rule_hint()}"
        )
        sys_prompt = member_prompt(ctx.recipient, sys_prompt)
        hist_lines: List[str] = []
        for hm in (getattr(ctx, "thread_history", None) or ())[-10:]:
            if not isinstance(hm, dict):
                continue
            hs = str(hm.get("sender_name") or hm.get("sender_id") or "未知")
            hb = str(hm.get("body") or "").strip()
            if hb:
                hist_lines.append(f"- [#{hm.get('seq', '?')} R{hm.get('round_no', 0)}] {hs}: {hb[:400]}")
        hist_block = ""
        if hist_lines:
            hist_block = "【本双人私聊前文（仅你与对方两人可见，禁止在公共黑板复述）】\n" + "\n".join(hist_lines) + "\n\n"
        user_prompt = (
            f"用户总目标：{ctx.user_goal}\n"
            f"是否已有正式指派：{ctx.has_assignment}\n"
            f"{hist_block}"
            f"发信人：{ctx.sender.display_name}（{ctx.sender.member_id}）\n"
            f"最新私信内容：{ctx.message_body}"
        )
        est_tokens = (len(sys_prompt) + len(user_prompt)) // 2 + 512
        ok, b_reason, rsv_id = budget.reserve(category="private", estimated_tokens=est_tokens)
        if not ok:
            return {"decision": "decline", "reason": b_reason or "budget_exhausted"}
        tokens = None
        budget.mark_dispatched(rsv_id)
        try:
            invoke_fn = getattr(caller, "_invoke", None)
            if invoke_fn is None:
                tokens = 0
                return {"decision": "decline", "reason": "caller_no_invoke"}
            try:
                inv_coro = invoke_fn(tier, sys_prompt, user_prompt, session_id=spec.session_id)
            except TypeError:
                inv_coro = invoke_fn(tier, sys_prompt, user_prompt)
            raw, usage = await asyncio.wait_for(
                inv_coro,
                timeout=max(0.1, rem),
            )
            tokens = _extract_tokens(usage)
            parsed = _parse_json_dict(raw)
            if isinstance(parsed, dict):
                return parsed
            return {"decision": "decline", "reason": "invalid_decision_json"}
        except asyncio.TimeoutError:
            return {"decision": "decline", "reason": "timeout"}
        except Exception as exc:
            logger.debug("[risk_model_caller] 默认自主决策调用失败: %s", type(exc).__name__)
            return {"decision": "decline", "reason": "decision_error"}
        finally:
            budget.settle(rsv_id, actual_tokens=tokens)

    return _decide


def make_default_autonomous_runner_fn(
    caller: Any,
    *,
    enable_tools: bool = True,
    tool_executor: Optional[Any] = None,
    security_check: Optional[Any] = None,
    use_security_gate: bool = True,
    session_id: str = "",
    public_repo: Optional[Any] = None,
    private_repo: Optional[Any] = None,
    members_by_id: Optional[Dict[str, MemberSpec]] = None,
    private_enabled: bool = True,
    private_coord: Optional[Any] = None,
    run_id: str = "",
    role_allowlists: Optional[Dict[str, Any]] = None,
    max_tool_steps: Optional[int] = None,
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
            public_repo=public_repo,
            private_repo=private_repo,
            members_by_id=members_by_id,
            private_enabled=private_enabled,
            private_coord=private_coord,
            run_id=run_id,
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
        sys_prompt = member_prompt(actor, sys_prompt)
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
