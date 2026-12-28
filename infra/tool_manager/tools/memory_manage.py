"""记忆 / 因果图自主管理工具 — 桌宠与正常对话共用。

两种作用域（scope）：
- "pet"（桌宠自动注入）：写入桌宠**当前人设**的独立记忆库，owner_id = pet:<人设id>，
  与主库完全隔离；模型无需（也不应）自己猜人设编号。
- "global"（默认，主对话）：写入全局事件库 / 因果图；owner_id 缺省时由调用方注入，
  最终回退 "shared"。

操作（action）：
- set_state / revoke_state : 更新或撤销当前身份的状态（主对话）
- update_collab : 维护工作区内的协作资料、目标、交付物与交接
- remember    : 新增一条记忆事件，可顺带创建/关联一个因果节点
- causal_node : 新增因果节点（已存在同名则复用）
- causal_edge : 新增因果边（按标签自动建节点；成环会被因果图拒绝）
- boost       : 校准因果节点置信度（正向增量受每日上限约束）

只依赖能力端口，
不在 infra 层直接 import modules.*。
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from infra.memory_lifecycle import effective_status
from infra.memory_scope import get_memory_access_context, resolve_memory_access
from infra.tool_manager.service_registry import get_capability
from infra.tool_manager.tool_registry import ToolRegistry
from utils.logger import setup_logger

logger = setup_logger("memory_manage")

_ACTIONS = ("remember", "causal_node", "causal_edge", "boost", "set_state", "revoke_state", "update_collab")
_VALID_EVENT_TYPES = ("emotion", "thought", "fact", "strategy")
_VALID_NODE_TYPES = ("root", "cause", "effect", "condition", "counterfactual")
_VALID_RELATIONS = ("causes", "prevents", "requires", "alternatives")


# @link:block FnInfraToolManagerToolsMemoryManageOut_d26319 = Structure
def _out(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


# @link:block FnInfraToolManagerToolsMemoryManageNum_ffa821 = Structure
def _num(value: Any, default: float = 0.5, lo: float = 0.0, hi: float = 1.0) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


# @link:block FnInfraToolManagerToolsMemoryManageWords_bbedcf = Structure
def _words(value: Any) -> List[str]:
    """关键词：接受逗号/分号/空白分隔字符串或 JSON 数组，最多 6 个。"""
    if isinstance(value, (list, tuple)):
        items = value
    else:
        text = str(value or "").strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                items = parsed if isinstance(parsed, list) else [text]
            except (json.JSONDecodeError, TypeError, ValueError):
                items = [text]
        else:
            items = re.split(r"[,，;；\s]+", text)
    return [str(x).strip() for x in items if str(x).strip()][:6]


# @link:block FnInfraToolManagerToolsMemoryManageBackends_5758ac = Structure
def _backends(scope: str, owner_id: str) -> Tuple[Any, Any, str]:
    """返回 (event_store, causal_graph, owner_id)；能力缺失返回 (None, None, "")。"""
    if scope == "pet":
        bank_factory = get_capability("pet_memory_bank")
        pet_factory = get_capability("pet_store")
        if bank_factory is None or pet_factory is None:
            return None, None, ""
        try:
            pid = int(pet_factory().get_active_persona_id())
        except Exception as exc:
            logger.debug(f"[memory_manage] 读取桌宠当前人设失败: {exc}")
            return None, None, ""
        bank = bank_factory()
        return bank.store(pid), bank.graph(pid), f"pet:{pid}"

    store_factory = get_capability("event_store")
    graph_factory = get_capability("causal_graph")
    if store_factory is None or graph_factory is None:
        return None, None, ""
    return store_factory(), graph_factory(), str(owner_id or "").strip() or "shared"


# @link:block FnInfraToolManagerToolsMemoryManageResolveNode_f6d1b2 = Structure
def _resolve_node(graph: Any, node_id: str, label: str) -> Optional[Any]:
    """按 id 或标签定位节点（精确匹配优先）。"""
    if node_id:
        return graph.get_node(str(node_id).strip())
    label = str(label or "").strip()
    if not label:
        return None
    matches = graph.find_nodes_by_label(label)
    for node in matches:
        if node.label.strip() == label:
            return node
    return matches[0] if matches else None


# @link:block FnInfraToolManagerToolsMemoryManageMemoryManage_53a862 = Structure
@ToolRegistry.register(
    name="memory_manage",
    description=(
        "主动管理自己的记忆与因果图（持久化，下一轮即可检索到）。"
        "主对话用 set_state 记录用户明确的偏好、权限意图、约束和任务，revoke_state 撤销同键状态，均不授予实际权限。"
        "主对话用 update_collab 记录协作资料和未完成交接，用 collab_query 按伙伴或任务查询，事项完成后按原 item_id 更新为 done。"
        "action=remember 记住一件事（fact 必填，可带 node_label 关联因果节点）；"
        "action=causal_node 新建/复用因果节点；action=causal_edge 按 from_label/to_label 建立因果边；"
        "action=boost 校准节点置信度（delta 可正可负，正向有每日上限）。"
        "桌面宠物调用时 scope 自动为 pet（写入当前人设的独立记忆库）；主对话默认 global。"
        "删除错误因果边/节点请用 causal_graph_edit。"
    ),
    params={
        "action": "必填：remember / causal_node / causal_edge / boost / set_state / revoke_state / update_collab",
        "data": (
            "状态含 namespace (preference/permission/constraint/task)、state_key、value（撤销时省略），"
            "可选 session_only 布尔值、valid_until/event_time ISO 时间、source_message_id 和 expected_version。记事实可用 data.scope 限定 owner/session/task。"
            "协作含 section (partner_profile/shared_goals/delivered_artifacts/pending_handoffs)、item_id、"
            "value 对象和 status (open/blocked/done/cancelled)，交接需 summary、next_action，阻塞时需 blocker。可传 expected_revision 防止并发覆盖，伙伴资料用 responsibility 记录职责。"
        ),
        "scope": "可选：global（主对话，默认）或 pet（桌宠，写入当前人设独立库）",
        "owner_id": "可选：global 作用域下的归属标识；不传则用调用方身份或 shared",
        "fact": "remember 必填：要记住的事实（≤200 字）",
        "thought": "remember 可选：思考 / 反思",
        "lesson": "remember 可选：可复用经验",
        "keywords": "可选：关键词，逗号分隔或 JSON 数组（最多 6 个）",
        "importance": "可选：重要性 0~1（默认 0.5）",
        "type": "可选：事件类型 fact/thought/strategy/emotion（默认 fact）",
        "node_label": "节点标签：remember 可选关联；causal_node 必填；boost 时可按标签定位",
        "node_type": "可选：root/cause/effect/condition/counterfactual（默认 cause）",
        "description": "可选：节点描述",
        "confidence": "可选：节点/边初始置信度 0~1（默认 0.5）",
        "from_label": "causal_edge 必填：因节点标签",
        "to_label": "causal_edge 必填：果节点标签",
        "relation": "可选：causes/prevents/requires/alternatives（默认 causes）",
        "node_id": "boost 可选：节点 ID（优先于 node_label）",
        "delta": "boost 必填：置信度增量，如 0.05 或 -0.1",
    },
    risk_level="LOW",
    category="mutation",
    core=True,
    tags=["memory", "causal", "pet"],
)
def memory_manage(action: str = "", scope: str = "", owner_id: str = "",
                  fact: str = "", thought: str = "", lesson: str = "",
                  keywords: Any = "", importance: Any = 0.5, type: str = "fact",
                  node_label: str = "", node_type: str = "cause", description: str = "",
                  confidence: Any = 0.5, from_label: str = "", to_label: str = "",
                  relation: str = "causes", node_id: str = "", delta: Any = 0,
                  daily_cap: Any = 0.2, data: Optional[dict] = None, **kwargs) -> str:
    """记忆/因果图管理 — 返回 JSON 字符串。"""
    action = str(action or "").strip()
    if action not in _ACTIONS:
        return _out({"error": f"未知 action: {action}", "supported": list(_ACTIONS)})

    # 服务端强制权限校验：绝不信任模型传入的 scope / owner_id，防跨身份投毒或跨界写入
    decision = resolve_memory_access(
        "write",
        requested_owner_id=str(owner_id or ""),
        requested_scope=str(scope or ""),
    )
    if not decision.allowed:
        logger.warning(
            f"[memory_manage] 权限拒绝: action={action} scope={scope!r} owner_id={owner_id!r} reason={decision.reason}"
        )
        return _out({"error": f"记忆写入被拒绝: {decision.reason}", "action": action, "denied": True})

    scope = decision.scope
    enforced_owner = decision.write_owner_id
    active_ctx = get_memory_access_context()

    try:
        if action in ("set_state", "revoke_state", "update_collab"):
            if scope != "global" or not active_ctx or not active_ctx.session_id:
                return _out({"error": "结构化记忆需要主对话会话身份", "denied": True})
            payload = json.loads(data) if isinstance(data, str) else data  # type: ignore[arg-type]
            if not isinstance(payload, dict):
                return _out({"error": "data 需要 JSON 对象"})
            if action == "update_collab":
                collab = get_capability("collab_store")
                if not collab or not active_ctx.workspace:
                    return _out({"error": "协作存储或当前工作区不可用"})
                section = str(payload.get("section") or "").strip()
                item_id = str(payload.get("item_id") or "").strip()
                status = str(payload.get("status") or "open").strip()
                revision = collab().upsert(
                    workspace=active_ctx.workspace, partner_id=enforced_owner, project_id=active_ctx.project_id,
                    section=section, item_id=item_id, value=payload.get("value"), status=status,
                    session_id=active_ctx.session_id, task_id=active_ctx.task_id, model_name=active_ctx.model_name,
                    source_message_id=active_ctx.source_message_id, expected_revision=payload.get("expected_revision"),
                )
                return _out({"success": True, "action": action, "section": section,
                             "item_id": item_id, "status": status, "revision": revision})
            factory = get_capability("state_store")
            if not factory:
                return _out({"error": "状态存储能力未注册"})
            session_only = payload.get("session_only", False)
            if not isinstance(session_only, bool):
                return _out({"error": "session_only 需要布尔值"})
            state = factory().set_state(
                owner_id=enforced_owner,
                session_id=active_ctx.session_id if session_only else "",
                source_session_id=active_ctx.session_id, task_id=active_ctx.task_id,
                role_id=active_ctx.caller_role, model_name=active_ctx.model_name,
                instance_id=active_ctx.caller_instance_id or active_ctx.caller_model_id,
                namespace=str(payload.get("namespace") or "").strip(),
                state_key=str(payload.get("state_key") or "").strip(),
                value=payload.get("value"), revoke=action == "revoke_state",
                pending=action == "set_state" and str(payload.get("namespace") or "").strip() == "permission",
                valid_until=str(payload.get("valid_until") or "").strip(),
                source_message_id=active_ctx.source_message_id or str(payload.get("source_message_id") or "").strip(),
                expected_version=payload.get("expected_version"),
                event_time=str(payload.get("event_time") or "").strip(),
            )
            return _out({"success": True, "action": action, "owner_id": enforced_owner,
                         "version": state.version, "event_id": state.source_event_id, "status": effective_status(state)})

        store, graph, resolved_owner = _backends(scope, enforced_owner)
        if store is None or graph is None:
            return _out({"error": "记忆存储能力不可用（请检查服务注册）", "scope": scope})

        if action == "remember":
            text = str(fact or "").strip()
            if len(text) < 2:
                return _out({"error": "remember 需要提供 fact（至少 2 个字）"})
            node_ids: List[str] = []
            label = str(node_label or "").strip()
            if label:
                node_ids.append(graph.ensure_node(
                    label=label,
                    node_type=node_type if node_type in _VALID_NODE_TYPES else "cause",
                    confidence=_num(confidence),
                ))
            event_type = str(type or "").strip()
            if event_type not in _VALID_EVENT_TYPES:
                event_type = "fact"
            add_kwargs: Dict[str, Any] = {
                "fact": text[:200],
                "thought": str(thought or "")[:300],
                "lesson": str(lesson or "")[:300],
                "keywords": _words(keywords),
                "importance": _num(importance),
                "type": event_type,
                "owner_id": resolved_owner,
                "session_id": (active_ctx.session_id if active_ctx and active_ctx.session_id else resolved_owner),
                "causal_node_ids": node_ids,
            }
            if scope == "global" and active_ctx:
                options = json.loads(data) if isinstance(data, str) else data or {}  # type: ignore[arg-type]
                if not isinstance(options, dict):
                    return _out({"error": "data 需要 JSON 对象"})
                visibility = options.get("scope", "owner")
                if (visibility not in ("owner", "session", "task")
                        or (visibility == "session" and not active_ctx.session_id)
                        or (visibility == "task" and not active_ctx.task_id)):
                    return _out({"error": "作用域缺少有效的服务端身份"})
                if visibility != "owner":
                    add_kwargs["scope"] = visibility
                if active_ctx.source_message_id or options.get("source_message_id"):
                    add_kwargs["source_message_id"] = active_ctx.source_message_id or str(options["source_message_id"])
                for key in ("valid_until", "event_time"):
                    if options.get(key):
                        add_kwargs[key] = str(options[key])
            if active_ctx is not None:
                if active_ctx.caller_role:
                    add_kwargs["role_id"] = active_ctx.caller_role
                if active_ctx.caller_instance_id or active_ctx.caller_model_id:
                    add_kwargs["instance_id"] = active_ctx.caller_instance_id or active_ctx.caller_model_id
                if active_ctx.model_name:
                    add_kwargs["model_name"] = active_ctx.model_name
                if active_ctx.task_id:
                    add_kwargs["task_id"] = active_ctx.task_id
            try:
                eid = store.add_event(**add_kwargs)
            except TypeError as exc:
                if "unexpected keyword argument" not in str(exc) or "scope" in add_kwargs:
                    raise
                for extra_key in ("role_id", "instance_id", "model_name", "task_id"):
                    add_kwargs.pop(extra_key, None)
                eid = store.add_event(**add_kwargs)
            return _out({
                "success": True, "action": action, "scope": scope,
                "owner_id": resolved_owner, "event_id": eid,
                "causal_node_ids": node_ids,
            })

        if action == "causal_node":
            label = str(node_label or "").strip()
            if not label:
                return _out({"error": "causal_node 需要提供 node_label"})
            nt = str(node_type or "").strip()
            if nt not in _VALID_NODE_TYPES:
                nt = "cause"
            nid = graph.ensure_node(label=label, node_type=nt, confidence=_num(confidence))
            return _out({
                "success": True, "action": action, "scope": scope,
                "owner_id": resolved_owner, "node_id": nid, "label": label,
            })

        if action == "causal_edge":
            from_label = str(from_label or "").strip()
            to_label = str(to_label or "").strip()
            if not from_label or not to_label:
                return _out({"error": "causal_edge 需要同时提供 from_label 和 to_label"})
            from_id = graph.ensure_node(label=from_label, node_type="cause", confidence=_num(confidence))
            to_id = graph.ensure_node(label=to_label, node_type="effect", confidence=_num(confidence))
            rel = str(relation or "").strip()
            if rel not in _VALID_RELATIONS:
                rel = "causes"
            edge_id = graph.add_edge(
                from_id=from_id, to_id=to_id, relation=rel,
                confidence=_num(confidence), label=f"{from_label}→{to_label}",
            )
            if not edge_id:
                return _out({
                    "error": "因果边未写入：会形成环路（因果图必须是 DAG）",
                    "from": from_label, "to": to_label,
                })
            return _out({
                "success": True, "action": action, "scope": scope,
                "owner_id": resolved_owner, "edge_id": edge_id,
                "from_node_id": from_id, "to_node_id": to_id,
                "from": from_label, "to": to_label, "relation": rel,
            })

        # boost
        node = _resolve_node(graph, node_id, node_label)
        if node is None:
            return _out({"error": "boost 未找到节点，请提供正确的 node_id 或 node_label"})
        try:
            change = float(delta)
        except (TypeError, ValueError):
            return _out({"error": "boost 需要数字型 delta（如 0.05 或 -0.1）"})
        new_conf = graph.boost_confidence(
            node.id, change, daily_cap=_num(daily_cap, 0.2, 0.01, 1.0)
        )
        return _out({
            "success": True, "action": action, "scope": scope,
            "owner_id": resolved_owner, "node_id": node.id,
            "label": node.label, "confidence": round(float(new_conf), 3),
        })
    except Exception as exc:
        logger.warning(f"[memory_manage] 失败: {exc}")
        return _out({"error": str(exc), "action": action, "scope": scope})
