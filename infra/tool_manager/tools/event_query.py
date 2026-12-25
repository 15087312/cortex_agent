"""事件记忆查询工具 — 大模型主动检索历史事件（服务端强制权限隔离）"""
import json
from infra.memory_scope import resolve_memory_access
from infra.tool_manager.tool_registry import ToolRegistry
from infra.tool_manager.service_registry import get_capability
from utils.logger import setup_logger

logger = setup_logger("event_query")


def _retrieve_pet_events(
    query: str,
    *,
    k: int,
    imp: float,
    type_list,
    start_time: str,
    end_time: str,
    owner_id: str,
):
    """桌宠作用域专用检索：只访问当前活跃人设的独立记忆库，严禁触碰主对话记忆库。"""
    bank_factory = get_capability("pet_memory_bank")
    pet_factory = get_capability("pet_store")
    if bank_factory is None or pet_factory is None:
        return None, "桌宠记忆存储能力未注册"
    try:
        pid = int(pet_factory().get_active_persona_id())
    except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
        return None, f"无法读取桌宠当前人设: {exc}"
    bank = bank_factory()
    if hasattr(bank, "retrieval"):
        ret = bank.retrieval(pid)
        return ret.retrieve(
            query=query,
            max_results=k,
            min_importance=imp,
            types=type_list,
            start_time=start_time,
            end_time=end_time,
            owner_id=owner_id,
        ), ""
    store = bank.store(pid)
    events = store.list_events(limit=max(k * 3, 20))
    filtered = [
        ev for ev in events
        if (not owner_id or getattr(ev, "owner_id", "") == owner_id)
        and getattr(ev, "importance", 0.0) >= imp
        and (not type_list or getattr(ev, "type", "") in set(t.lower() for t in type_list))
    ]
    return filtered[:k], ""


# @link:block CovInfraToolManagerToolsEventQueryEventQuery = Guard · Retrieve
@ToolRegistry.register(
    name="event_query",
    description="查询历史记忆事件。根据问题检索相关的历史对话、经验教训、技术决策等（已按遗忘曲线+重要性自动排序；默认仅检索当前调用者自身记忆）",
    params={
        "query": "查询文本（你想找什么）",
        "top_k": "返回条数，默认10（最多20）",
        "min_importance": "最低重要性过滤 0.0~1.0，默认0.0（只返回重要事件时设为0.3）",
        "types": "可选，逗号分隔的类型过滤: fact,thought,strategy,emotion",
        "start_time": "可选，只返回该时间之后的事件，格式 YYYY-MM-DD 或完整 ISO（如 2026-07-01 或 2026-07-01T10:00:00）",
        "end_time": "可选，只返回该时间之前的事件，同上（纯日期含当天）",
        "owner_id": "可选，留空默认仅检索自身记忆；总指挥显式传 '*' 可全局检索或传指定目标 owner_id；主管可传名下创建的下级实例 ID/owner_id；专家仅限自身",
    },
    source="builtin",
    core=True,
)
async def event_query(query: str, top_k: str = "10", min_importance: str = "0.0", types: str = "",
                      start_time: str = "", end_time: str = "", owner_id: str = "") -> str:
    """主动查询事件记忆系统（强制校验服务端 MemoryAccessContext）

    Returns:
        JSON: {"events": [...], "count": N}
    """
    try:
        decision = resolve_memory_access("read", requested_owner_id=owner_id)
        if not decision.allowed:
            logger.warning(f"[event_query] 权限拒绝: requested_owner={owner_id!r}, reason={decision.reason}")
            return json.dumps(
                {"error": f"记忆访问被拒绝: {decision.reason}", "events": [], "count": 0, "denied": True},
                ensure_ascii=False,
            )

        k = max(1, min(20, int(top_k)))
        imp = max(0.0, min(1.0, float(min_importance)))
        type_list = [t.strip() for t in types.split(",") if t.strip()] if types else None
        s_time = start_time.strip()
        e_time = end_time.strip()

        if decision.scope == "pet":
            pet_res, pet_err = _retrieve_pet_events(
                query,
                k=k,
                imp=imp,
                type_list=type_list,
                start_time=s_time,
                end_time=e_time,
                owner_id=decision.target_owner_id,
            )
            if pet_err:
                return json.dumps({"error": pet_err, "events": [], "count": 0}, ensure_ascii=False)
            import inspect
            events = await pet_res if inspect.isawaitable(pet_res) else (pet_res or [])
        else:
            factory = get_capability("event_retrieval")
            if factory is None:
                return json.dumps({"error": "事件检索能力未注册", "events": [], "count": 0}, ensure_ascii=False)
            retrieval = factory()
            retrieve_kwargs = {
                "query": query,
                "max_results": k,
                "min_importance": imp,
                "types": type_list,
                "start_time": s_time,
                "end_time": e_time,
                "owner_id": None if decision.allow_global else decision.target_owner_id,
            }
            if not decision.allow_global and decision.allowed_owner_ids:
                retrieve_kwargs["owner_ids"] = decision.allowed_owner_ids
            try:
                events = await retrieval.retrieve(**retrieve_kwargs)
            except TypeError:
                # 兼容旧自定义/Mock 检索器尚未声明 owner_ids 参数
                retrieve_kwargs.pop("owner_ids", None)
                events = await retrieval.retrieve(**retrieve_kwargs)

        formatted = []
        for ev in events:
            entry = {
                "type": ev.type,
                "importance": ev.importance,
                "time": ev.time[:16] if ev.time else "",
                "fact": ev.fact,
                "lesson": ev.lesson or "",
                "keywords": ev.keywords,
            }
            conflict_with = getattr(ev, "conflict_with", None)
            if conflict_with:
                entry["conflict_with"] = list(conflict_with)
            role_id = getattr(ev, "role_id", "")
            if role_id:
                entry["role_id"] = role_id
            model_name = getattr(ev, "model_name", "")
            if model_name:
                entry["model_name"] = model_name
            formatted.append(entry)

        return json.dumps({
            "events": formatted,
            "count": len(formatted),
            "query": query,
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.warning(f"[event_query] 失败: {e}")
        return json.dumps({"error": str(e), "events": [], "count": 0}, ensure_ascii=False)
