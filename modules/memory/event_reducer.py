"""
EventReducer — 接收一段对话文本 → LLM 总结 → 生成 MemoryEvent（调用时机由上层决定：主对话按 owner 消息数阈值触发，桌宠按对话轮次阈值触发）

职责：
1. 接收完整对话文本
2. 调用 LLM 分析并生成 1~3 个 MemoryEvent（fact/thought/lesson/keywords/importance）
3. 自动向量化并存入 EventStore
"""
import json
import threading
from contextlib import suppress
from typing import Any, Dict, List, Optional

from modules.memory.event_store import EventStore, MemoryEvent
from modules.memory.event_validation import sanitize_batch
from modules.memory.embedding import EmbeddingEngine, get_embedding_engine
from utils.logger import setup_logger

logger = setup_logger("event_reducer")

# 记忆提取专用模型客户端（默认 OpenRouter 免费模型）。
# 与主聊天模型解耦：主模型换供应商/额度耗尽时，记忆写入仍走独立通道。
_memory_client = None
_memory_client_key = None
_memory_client_lock = threading.Lock()
_closing_memory_tasks: set = set()


def _close_memory_client_safely(client) -> None:
    """尽力关闭旧记忆模型客户端（含 aiohttp 会话），防止缓存切换/重置泄漏连接。"""
    if client is None:
        return
    closer = getattr(client, "close", None)
    if not callable(closer):
        return
    try:
        result = closer()
    except Exception as e:
        logger.debug(f"[event_reducer] 关闭旧记忆模型客户端失败: {e}")
        return
    if not hasattr(result, "__await__"):
        return
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        with suppress(Exception):
            result.close()
        return
    task = loop.create_task(result)
    _closing_memory_tasks.add(task)
    task.add_done_callback(_closing_memory_tasks.discard)


# @link:block FnModulesMemoryEventReducerResetMemoryModelClient_1c8ff3 = Structure
def reset_memory_model_client() -> None:
    """清空记忆模型客户端缓存（配置变更/测试用）。"""
    global _memory_client, _memory_client_key
    with _memory_client_lock:
        old = _memory_client
        _memory_client = None
        _memory_client_key = None
    _close_memory_client_safely(old)


# @link:block FnModulesMemoryEventReducerGetMemoryModelClient_65a559 = Structure
def get_memory_model_client():
    """返回记忆提取专用客户端；未配置时返回 None，由调用方回退主模型。

    优先读取 MEMORY_MODEL_*；为空时兼容复用 VISION_API_*（OpenRouter）配置。
    """
    global _memory_client, _memory_client_key

    from config.settings import settings

    api_url = settings.MEMORY_MODEL_API_URL or settings.VISION_API_URL or ""
    model_name = settings.MEMORY_MODEL_NAME or ""
    api_key = settings.MEMORY_MODEL_API_KEY or settings.VISION_API_KEY or ""
    if not (api_url and model_name and api_key):
        return None

    provider = settings.MEMORY_MODEL_PROVIDER or (
        "openrouter" if "openrouter" in api_url.lower() else ""
    )
    cache_key = (
        api_url,
        model_name,
        api_key,
        settings.MEMORY_MODEL_API_FORMAT,
        provider,
        settings.MEMORY_MODEL_OPENROUTER_SUPPLIER,
        settings.MEMORY_MODEL_MAX_TOKENS,
        settings.MEMORY_MODEL_TIMEOUT,
    )
    old_client = None
    with _memory_client_lock:
        if _memory_client is not None and _memory_client_key == cache_key:
            return _memory_client
        old_client = _memory_client

        from infra.model.large_model_client import LargeModelClient

        client = LargeModelClient(
            api_key=api_key,
            api_url=api_url,
            model_name=model_name,
            api_format=settings.MEMORY_MODEL_API_FORMAT,
            api_provider=provider,
            enable_thinking=False,
            timeout=settings.MEMORY_MODEL_TIMEOUT,
        )
        client.max_tokens = settings.MEMORY_MODEL_MAX_TOKENS
        # 记忆模型不走主模型的 OpenRouter 上游偏好，避免把 DeepSeek 的供应商带过来。
        client._provider.openrouter_supplier = settings.MEMORY_MODEL_OPENROUTER_SUPPLIER
        _memory_client = client
        _memory_client_key = cache_key
    if old_client is not None and old_client is not client:
        _close_memory_client_safely(old_client)
    return client


# ── 离散重要性等级（LLM 分类比回归可靠）──
_IMPORTANCE_MAP = {
    "critical": 1.0,
    "high":    0.70,
    "medium":  0.40,
    "low":     0.15,
    "trivial": 0.03,
}

# ── 置信度每日上限常量 ──
# 防止置信度因频繁事件处理而无限膨胀
# 每日最多增强 0.2 个置信度单位，超限后不再增强（静默回退）
MAX_DAILY_BOOST: float = 0.2

# 经验反馈：确认/反驳对已有因果节点置信度的调整幅度（原良知反馈逻辑，现并入记忆总结）
FEEDBACK_CONFIRMED_BOOST: float = 0.05
FEEDBACK_NEIGHBOR_BOOST: float = 0.02
FEEDBACK_CONTRADICTED_DELTA: float = -0.1
MAX_EXISTING_NODES: int = 12  # 单次总结最多带上多少条已有经验供模型判断


# @link:block FnModulesMemoryEventReducerParseImportance_e07df1 = Structure
def _parse_importance(value) -> float:
    """解析 importance 字段：兼容离散等级和旧浮点数"""
    if isinstance(value, str):
        return _IMPORTANCE_MAP.get(value.strip().lower(), 0.40)
    if isinstance(value, (int, float)):
        return max(0.0, min(1.0, float(value)))
    return 0.40


# @link:block FnModulesMemoryEventReducerEmptyFeedback_beab88 = Structure
def _empty_feedback() -> dict:
    return {"confirmed_nodes": [], "contradicted_nodes": []}


# @link:block FnModulesMemoryEventReducerFormatExistingNodes_b7a12a = Structure
def _format_existing_nodes(nodes: List[dict]) -> str:
    """把已有经验节点格式化进 prompt（只带 id/label，控制 token）。"""
    lines = []
    for n in nodes or []:
        if not isinstance(n, dict) or not n.get("id"):
            continue
        lines.append(f"- {n['id']}: {n.get('label', '')}")
    return "\n".join(lines) if lines else "（暂无已有经验）"


# 记忆收纳专用 system prompt：取代各模型客户端默认的 agent 人设（orchestrator / code_writer / code_supervisor）。
# 默认 system prompt 带完整人格/风格/工具表/安全规则/能力表/价值观，与"只做结构化提炼"的任务冲突且浪费 token。
MEMORY_REDUCE_SYSTEM_PROMPT = """你是记忆分析与收纳专家，负责把对话内容提炼为结构化记忆事件和因果关系。

工作规则：
1. 只做分析归纳，不执行任何工具，不回复用户、不发起对话。
2. 严格按用户消息中给出的 JSON 结构输出。
3. 只输出一个 JSON 对象，不要 markdown 代码块、不要解释、不要多余文字。
4. fact 用陈述句客观描述；thought 写你的分析判断；lesson 写可复用的经验教训。情绪识别：当对话中出现明确、持续的情绪表达（高兴、沮丧、愤怒、焦虑、感动等）时，额外产出一条 type=emotion 的事件——fact 写明情绪内容与对象，thought 写触发原因；不要把偶尔的礼貌用语当成情绪，没有明确情绪就不产出 emotion。
5. 对话中没有明确因果关系时，causal_nodes / causal_edges 返回空数组。
6. keywords 用简短关键词，便于后续检索匹配。"""


# LLM 提示词：将一段对话提炼为结构化记忆事件 + 因果关系
REDUCE_PROMPT_TEMPLATE = """你是一个记忆分析专家。请分析以下对话，提炼出记忆事件和因果关系。

请以 JSON 对象格式输出，包含以下字段：

1. events: 记忆事件数组（1-3 个），每个事件包含：
   - fact: 发生了什么（客观描述，20-80 字）
   - thought: 你的思考和分析（20-100 字）
   - lesson: 学到了什么，可复用的经验教训（10-60 字）
   - keywords: 关键词列表（2-6 个，用于检索匹配）
   - importance: 重要性（critical / high / medium / low / trivial）
   - type: 事件类型（emotion | thought | fact | strategy）
   - source_index: 直接支持该事件的 [消息 N] 序号 N（正整数）。无法唯一定位时用 null，禁止自行生成消息 ID、会话 ID 和时间。

2. causal_nodes: 因果节点数组（从对话中识别的概念/事件/原因/结果）
   - label: 节点名称（简短，2-10 字，如"性能问题""需求变更"）
   - node_type: 类型（root / cause / effect / condition）
   - keywords: 关键词（用于匹配）

3. causal_edges: 因果边数组（节点之间的因果关系）
   - from_label: 起始节点 label（原因方）
   - to_label: 目标节点 label（结果方）
   - relation: 关系类型（causes / prevents / requires）

4. feedback: 对【已有经验】的确认/反驳（合并在此次总结中判断，无需额外调用）
   - confirmed_nodes: 数组，填入对话中明确确认/支持/引用的已有节点 id
   - contradicted_nodes: 数组，填入对话中明确否定/反驳/质疑的已有节点 id

规则：
- 如果对话中没有明确的因果关系，causal_nodes 和 causal_edges 可以为空数组
- 节点 label 要简洁，边要体现"因为 A 所以 B"的关系
- confirmed_nodes / contradicted_nodes 只能使用下面【已有经验】中给出的 id，不要编造；没有则空数组
- 同一节点若既被确认又被反驳，只放入 contradicted_nodes
- 只返回 JSON 对象，不要多余文字

【已有经验】（id: 标签）
{existing_nodes_text}

对话：
{conversation_text}
"""


class EventReducer:
    """会话 → 事件提炼器"""

# @link:block FnModulesMemoryEventReducerInit_5f9c48 = Structure
    def __init__(self, model_client=None, store: EventStore = None,
                 embedder: EmbeddingEngine = None, graph=None,
                 max_tokens: int = 4096):
        """
        Args:
            model_client: LLM 客户端（依赖注入）
            store: EventStore 实例（依赖注入，测试/桌宠独立记忆库用）
            embedder: EmbeddingEngine 实例（依赖注入，测试用）
            graph: CausalGraph 实例（依赖注入，桌宠按人设隔离用）
            max_tokens: 单次记忆提炼的最大输出 token（推理型模型建议 8192）
        """
        self.last_llm_failed = False
        self.last_write_failed = False
        self._model_client = model_client
        self._store = store
        self._embedder = embedder
        self._graph = graph
        self._max_tokens = max(512, int(max_tokens or 4096))

    # ------------------------------------------------------------------
    # 核心方法
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventReducerReduce_2ccfd2 = Structure
    async def reduce(
        self,
        session_id: str,
        conversation_text: str,
        owner_id: str = None,
        existing_nodes: Optional[List[dict]] = None,
        *,
        role_id: str = "",
        instance_id: str = "",
        model_name: str = "",
        task_id: str = "",
        source_refs: Optional[List[Dict[str, str]]] = None,
    ) -> List[MemoryEvent]:
        """分析对话并生成记忆事件 + 因果图，同时判断已有经验是否被确认/反驳。

        Args:
            session_id: 会话 ID
            conversation_text: 对话文本
            owner_id: 记忆所属模型 ID（如 "large::large_primary"），默认 "large::large_primary"
            existing_nodes: 可选已有经验节点（id/label/keywords）；不传则自动从因果图筛选
            role_id: 稳定角色 ID（跨会话/换模型保持不变）
            instance_id: 持久化运行实例 ID
            model_name: 底层 LLM 模型名（便于跨模型追溯）
            task_id: 任务/委托归属 ID
        """
        self.last_llm_failed = self.last_write_failed = False
        owner_id = owner_id or "large::large_primary"
        logger.info(f"[EventReducer] 分析会话 {session_id} ({len(conversation_text)} 字)")

        # 已定位到消息的提炼页可能只有一句简短的撤销指令，不能按长度丢弃。
        if not conversation_text.strip() or (not source_refs and len(conversation_text.strip()) < 50):
            logger.debug("[EventReducer] 对话太短，跳过")
            return []

        # 已有经验随同一次 LLM 调用交给模型判断，不再单独调用反馈模型
        existing_nodes = existing_nodes if existing_nodes is not None else self._select_existing_nodes(conversation_text)
        allowed_ids = [
            str(n.get("id")) for n in existing_nodes
            if isinstance(n, dict) and n.get("id")
        ]

        if source_refs:
            result = await self._call_llm(conversation_text, existing_nodes, source_refs=source_refs)
        else:
            result = await self._call_llm(conversation_text, existing_nodes)
        from modules.memory.threshold_extract import turn_write_guard

        with turn_write_guard():
            return self._persist_reduction(
                result, session_id, owner_id, allowed_ids, role_id, instance_id, model_name, task_id, source_refs,
                conversation_text,
            )

    def _persist_reduction(
        self, result, session_id, owner_id, allowed_ids, role_id, instance_id, model_name, task_id,
        source_refs, conversation_text,
    ) -> List[MemoryEvent]:
        events = result.get("events", [])
        causal_nodes = result.get("causal_nodes", [])
        causal_edges = result.get("causal_edges", [])
        feedback = self._sanitize_feedback(result.get("feedback"), allowed_ids)
        has_feedback = bool(feedback["confirmed_nodes"] or feedback["contradicted_nodes"])

        if not events and not causal_nodes and not has_feedback:
            logger.debug("[EventReducer] LLM 未生成任何内容")
            return []

        # 保存因果图（返回 label → node_id，用于事件↔节点绑定）并应用经验反馈
        label_to_id: Dict[str, Any] = {}
        label_to_id = self._save_causal_graph(
            causal_nodes, causal_edges, feedback=feedback, allowed_ids=allowed_ids
        ) or {}

        # 经验反馈同步反哺给当前 owner 挂载在对应因果节点上的事件效用分（区分确认 vs 反驳）
        if has_feedback:
            self._propagate_event_outcome_feedback(
                feedback=feedback, owner_id=owner_id, session_id=session_id,
            )

        if not events:
            return []

        # 填充元数据 + 校验 + 去重 + 存储
        store = self._get_store()

        resolved_model_name = str(
            model_name or getattr(self._model_client, "model_name", "") or ""
        ).strip()
        resolved_instance_id = str(instance_id or "").strip()
        if not resolved_instance_id and "::" in owner_id:
            resolved_instance_id = owner_id.partition("::")[2].strip()
        resolved_role_id = str(role_id or "").strip()

        for ev in events:
            if source_refs and len(ev.source_refs) == 1:
                ref = ev.source_refs[0]
                ev.source_message_id = ref.get("message_id", "")
                ev.event_time = ref.get("time", "")
                ev.session_id = ref.get("session_id") or session_id
            elif source_refs:
                # 旧客户端或含糊的多消息证据只列出可能来源，不能伪造单一出处。
                ev.source_refs = list(source_refs)
                sessions = {ref.get("session_id") or session_id for ref in source_refs}
                ev.session_id = next(iter(sessions)) if len(sessions) == 1 else ""
            else:
                ev.session_id = session_id
            ev.owner_id = owner_id  # 标记所属规范标识
            ev.role_id = resolved_role_id or ev.role_id
            ev.instance_id = resolved_instance_id or ev.instance_id
            ev.model_name = resolved_model_name or ev.model_name
            ev.task_id = str(task_id or "").strip() or ev.task_id
            # 把事件挂到本轮提取出的因果节点：label/keywords 命中即绑定。
            # 没有这个绑定，CausalGraph 的共现/扩散检索拿不到事件（因果图与记忆库脱钩）。
            text_for_match = " ".join(
                [ev.fact or "", ev.thought or "", ev.lesson or "",
                 " ".join(ev.keywords or [])]
            ).lower()
            node_ids = []
            for nd in causal_nodes:
                label = (nd.get("label") or "").strip()
                if not label:
                    continue
                kws = nd.get("keywords") or []
                if isinstance(kws, str):
                    kws = [kws]
                hit = (label.lower() in text_for_match) or any(
                    len(str(k)) >= 2 and str(k).lower() in text_for_match for k in kws
                )
                nid = label_to_id.get(label)
                if hit and nid and nid not in node_ids:
                    node_ids.append(nid)
            ev.causal_node_ids = node_ids

        # 结构校验 + 批内去重：单条不合格只跳过该条，不影响同批其余事件。
        # 只做截断/丢弃/去重，不改写已有事件——事件仍是不可变的历史记录。
        candidates, rejected = sanitize_batch(events, conversation_text)
        for item in rejected:
            logger.warning(
                f"[EventReducer] 丢弃不合格事件：{item.fact}（{'; '.join(item.reasons)}）"
            )

        # 跨会话去重（P1-3）：全文归一化 SHA-256 哈希 + 同 owner 语义去重 + 冲突保留，
        # 彻底替代旧版 fact[:60] 前缀截断与最近 500 条扫描上限。
        from modules.memory.dedup import (
            build_source_ref,
            classify_dedup_action,
            compute_fact_hash,
        )

        # 兼容未实现 find_by_fact_hash 的测试 Mock store：回退一次扫描按全文哈希建表
        fallback_hash_map: Dict[str, MemoryEvent] = {}
        has_hash_index = hasattr(store, "find_by_fact_hash")
        if not has_hash_index:
            try:
                existing = store.list_events(limit=500)
                for e in existing:
                    if (getattr(e, "owner_id", "") == owner_id and getattr(e, "scope", "owner") == "owner"
                            and not getattr(e, "version", 0)):
                        fh = getattr(e, "fact_hash", "") or compute_fact_hash(getattr(e, "fact", ""))
                        if fh and fh not in fallback_hash_map:
                            fallback_hash_map[fh] = e
            except Exception as e:
                logger.warning(f"[EventReducer] 去重查询失败: {e}")

        embedder = self._get_embedder() if self._embedder is not None else None
        if embedder is None:
            try:
                cand_emb = self._get_embedder()
                if getattr(cand_emb, "_loaded", False):
                    embedder = cand_emb
            except (ImportError, RuntimeError, OSError):
                embedder = None

        def _lesson_sim(la: str, lb: str) -> Optional[float]:
            if embedder is None or not la or not lb:
                return None
            try:
                va = embedder.embed(la)
                vb = embedder.embed(lb)
                if va and vb and len(va) == len(vb):
                    return float(sum(x * y for x, y in zip(va, vb)))
            except (RuntimeError, ValueError, TypeError):
                return None
            return None

        batch_by_hash: Dict[str, MemoryEvent] = {}
        saved = []
        failed = 0
        for ev in candidates:
            ev.fact_hash = compute_fact_hash(ev.fact)
            src_ref = build_source_ref(ev)

            # L1: O(1) 全文哈希查询（含本批已落盘事件）
            exact_match: Optional[MemoryEvent] = batch_by_hash.get(ev.fact_hash)
            if exact_match is None and ev.fact_hash:
                if has_hash_index:
                    try:
                        exact_match = store.find_by_fact_hash(owner_id, ev.fact_hash)
                    except (OSError, RuntimeError, ValueError, TypeError) as exc:
                        logger.warning(f"[EventReducer] 哈希去重查询失败: {exc}")
                else:
                    exact_match = fallback_hash_map.get(ev.fact_hash)

            # L2: 仅在未精确命中时做同 owner 预过滤语义检索 Top-3（防同前缀异结论误合并）
            semantic_candidates: List[tuple] = []
            if (
                exact_match is None
                and embedder is not None
                and hasattr(store, "list_event_ids_filtered")
                and hasattr(store, "search_by_vector")
            ):
                try:
                    owner_ids_for_vec = store.list_event_ids_filtered(owner_ids=(owner_id,))
                    if owner_ids_for_vec:
                        q_vec = embedder.embed(ev.fact)
                        if q_vec:
                            hits = store.search_by_vector(
                                q_vec, top_k=3, allowed_event_ids=owner_ids_for_vec,
                            )
                            for hit_id, sim in hits:
                                old_ev = store.get_event(hit_id)
                                if (old_ev is not None and old_ev.owner_id == owner_id
                                        and not getattr(old_ev, "version", 0) and getattr(old_ev, "scope", "owner") == "owner"):
                                    semantic_candidates.append((old_ev, float(sim)))
                except (OSError, RuntimeError, ValueError, TypeError) as exc:
                    logger.debug("[EventReducer] 语义去重检索跳过: %s", exc)

            decision = classify_dedup_action(
                ev,
                semantic_candidates,
                exact_match=exact_match,
                lesson_sim_fn=_lesson_sim,
            )

            if decision.action == "merge" and decision.target_event_id:
                try:
                    if not ev.source_message_id and len(ev.source_refs) > 1:
                        merged = store.increment_mention(decision.target_event_id, source_refs=ev.source_refs)
                    else:
                        merged = store.increment_mention(decision.target_event_id, source_ref=src_ref)
                    if merged is False:
                        failed += 1
                    logger.debug(f"[EventReducer] 去重合并({decision.reason}): {decision.target_event_id}")
                except Exception as e:
                    failed += 1
                    logger.warning(f"[EventReducer] mention 累加失败: {e}")
                continue

            if decision.action == "conflict" and decision.conflict_ids:
                ev.conflict_with = list(decision.conflict_ids)
                logger.info(
                    f"[EventReducer] 保留冲突记忆({decision.reason}): new='{ev.fact[:40]}...' conflicts={ev.conflict_with}"
                )

            if src_ref and src_ref not in (ev.source_refs or []):
                ev.source_refs = list(ev.source_refs or []) + [src_ref]

            # save_event 内部会自动向量化 + 写 FAISS。
            # 单条落盘失败（DB 异常、FAISS 异常等）不得拖垮整批。
            try:
                ev_id = store.save_event(ev)
                if not ev.id:
                    ev.id = ev_id
            except Exception as e:
                failed += 1
                logger.error(
                    f"[EventReducer] 事件保存失败，已跳过：{ev.fact[:50]}...（{e}）",
                    exc_info=True,
                )
                continue

            if ev.fact_hash and ev.fact_hash not in batch_by_hash:
                batch_by_hash[ev.fact_hash] = ev
            saved.append(ev)
            logger.info(f"[EventReducer] 保存事件 {ev_id}: {ev.fact[:50]}... (重要性={ev.importance})")

        self.last_write_failed = failed > 0
        if rejected or failed:
            logger.info(
                f"[EventReducer] 本批 {len(events)} 条：落盘 {len(saved)}，"
                f"校验丢弃 {len(rejected)}，保存失败 {failed}"
            )

        # 共现统计：自动发现因果边
        if saved:
            try:
                from config.settings import settings
                graph = self._get_graph()
                saved_ids = [ev.id for ev in saved]
                min_cooccur = int(getattr(settings, "CAUSAL_MIN_COOCCUR", 2) or 2)
                graph.update_cooccurrence(
                    event_ids=saved_ids, min_cooccur=min_cooccur, store=self._get_store(),
                )
            except Exception as e:
                logger.debug(f"[EventReducer] 共现统计失败 (非致命): {e}")

        return saved

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventReducerEmptyResult_c0abdb = Structure
    @staticmethod
    def _empty_result() -> dict:
        return {
            "events": [], "causal_nodes": [], "causal_edges": [],
            "feedback": _empty_feedback(),
        }

# @link:block FnModulesMemoryEventReducerSanitizeFeedback_01d43e = Structure
    @staticmethod
    def _sanitize_feedback(feedback, allowed_ids: List[str]) -> dict:
        """只保留本次提供给模型的节点 id，并去掉同时出现在两组的 id。"""
        result = _empty_feedback()
        if not isinstance(feedback, dict):
            return result
        allowed = set(allowed_ids)
        for key in ("confirmed_nodes", "contradicted_nodes"):
            value = feedback.get(key) or []
            if isinstance(value, str):
                value = [value]
            for item in value:
                nid = str(item)
                if nid in allowed and nid not in result[key]:
                    result[key].append(nid)
        contradicted = set(result["contradicted_nodes"])
        result["confirmed_nodes"] = [
            nid for nid in result["confirmed_nodes"] if nid not in contradicted
        ]
        return result

# @link:block FnModulesMemoryEventReducerSelectExistingNodes_9ade4c = Structure
    def _select_existing_nodes(self, conversation_text: str) -> List[dict]:
        """从因果图挑出与本次对话最相关的已有经验（原心理活动节点快照的替代）。"""
        try:
            nodes = self._get_graph().list_nodes(limit=200)
        except Exception as e:
            logger.warning(f"[EventReducer] 已有经验查询失败，跳过反馈: {e}")
            return []
        text = (conversation_text or "").lower()
        scored = []
        for node in nodes or []:
            nid = getattr(node, "id", None)
            if not nid:
                continue
            terms = [getattr(node, "label", "")] + list(getattr(node, "keywords", []) or [])
            overlap = sum(
                1 for term in terms if term and str(term).strip() and str(term).lower() in text
            )
            scored.append((overlap * 10 + float(getattr(node, "importance", 0) or 0), node))
        scored.sort(key=lambda item: -item[0])
        return [
            {"id": node.id, "label": node.label, "keywords": list(node.keywords or [])}
            for _, node in scored[:MAX_EXISTING_NODES]
        ]

# @link:block FnModulesMemoryEventReducerCallLlm_f6bda1 = Structure
    async def _call_llm(self, conversation_text: str, existing_nodes: Optional[List[dict]] = None, *,
                        source_refs: Optional[List[Dict[str, str]]] = None) -> dict:
        """调用 LLM 生成事件、因果关系，以及对已有经验的确认/反驳。"""
        self.last_llm_failed = False
        if not self._model_client:
            logger.warning("[EventReducer] 无模型客户端，跳过记忆提取")
            self.last_llm_failed = True
            return self._empty_result()

        prompt = REDUCE_PROMPT_TEMPLATE.format(
            conversation_text=conversation_text,
            existing_nodes_text=_format_existing_nodes(existing_nodes or []),
        )

        has_thinking_attr = hasattr(self._model_client, "enable_thinking")
        orig_thinking = getattr(self._model_client, "enable_thinking", None) if has_thinking_attr else None
        try:
            # 结构化 JSON 提取禁用 thinking 模式，避免思维链耗尽 max_tokens 导致 JSON 半截截断
            if has_thinking_attr:
                self._model_client.enable_thinking = False
            response = await self._model_client.generate(
                prompt,
                max_tokens=self._max_tokens,
                temperature=0.3,
                system_prompt=MEMORY_REDUCE_SYSTEM_PROMPT,
            )
            return self._parse_response(response, source_refs=source_refs)
        except Exception as e:
            self.last_llm_failed = True
            logger.warning(f"[EventReducer] LLM 调用失败: {e}", exc_info=True)
            return self._empty_result()
        finally:
            if has_thinking_attr and orig_thinking is not None:
                self._model_client.enable_thinking = orig_thinking

# @link:block FnModulesMemoryEventReducerParseResponse_b0b796 = Structure
    def _parse_response(self, text: str, *, source_refs: Optional[List[Dict[str, str]]] = None) -> dict:
        """解析 LLM 返回的 JSON（包含 events + causal_nodes + causal_edges）"""
        # 清理可能的 markdown 包裹
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
            if "```" in text:
                text = text.rsplit("```", 1)[0]
        text = text.strip()

        # 尝试解析 JSON 对象
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # 尝试提取 JSON 对象
            start = text.find("{")
            end = text.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(text[start:end+1])
                except json.JSONDecodeError:
                    logger.warning("[EventReducer] JSON 解析失败")
                    self.last_llm_failed = True
                    return self._empty_result()
            else:
                self.last_llm_failed = True
                return self._empty_result()

        # 兼容旧格式（纯数组）
        if isinstance(data, list):
            result = self._empty_result()
            result["events"] = self._parse_events_list(data, source_refs=source_refs)
            return result

        if not isinstance(data, dict) or not isinstance(data.get("events", []), list):
            self.last_llm_failed = True
            return self._empty_result()
        if source_refs and "events" not in data:
            self.last_llm_failed = True
        events = self._parse_events_list(data.get("events", []), source_refs=source_refs)
        causal_nodes = data.get("causal_nodes", [])
        causal_edges = data.get("causal_edges", [])

        # 新格式：feedback 对象；兼容旧反馈字段名直接放顶层
        feedback = data.get("feedback") if isinstance(data.get("feedback"), dict) else {}
        if not feedback:
            feedback = {
                "confirmed_nodes": data.get("confirmed", []),
                "contradicted_nodes": data.get("contradicted", []),
            }

        result = self._empty_result()
        result.update({
            "events": events,
            "causal_nodes": causal_nodes,
            "causal_edges": causal_edges,
            "feedback": feedback,
        })
        return result

# @link:block FnModulesMemoryEventReducerParseEventsList_1660d5 = Structure
    def _parse_events_list(self, items: list, *,
                           source_refs: Optional[List[Dict[str, str]]] = None) -> List[MemoryEvent]:
        """解析事件列表"""
        events = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("fact"), str) or not item["fact"].strip():
                if source_refs:
                    self.last_llm_failed = True
                continue
            t = str(item.get("type", "fact")).strip().lower()
            if t not in ("emotion", "thought", "fact", "strategy"):
                t = "fact"
            ev = MemoryEvent(
                fact=str(item["fact"])[:500],
                thought=str(item.get("thought", ""))[:500],
                lesson=str(item.get("lesson", ""))[:300],
                keywords=item.get("keywords", [])[:10],
                importance=_parse_importance(item.get("importance", "medium")),
                type=t,
            )
            index = item.get("source_index")
            if source_refs:
                if type(index) is int and 1 <= index <= len(source_refs):
                    ev.source_refs = [source_refs[index - 1]]
                else:
                    ev.source_refs = list(source_refs)
            events.append(ev)
        return events

    def _propagate_event_outcome_feedback(
        self,
        *,
        feedback: dict,
        owner_id: str,
        session_id: str,
    ) -> None:
        """将因果节点确认/反驳反馈同步记录到同 owner 关联事件的 helpful/unhelpful 计数。"""
        store = self._get_store()
        if not (
            hasattr(store, "list_events_by_causal_nodes")
            and hasattr(store, "record_outcome")
        ):
            return
        try:
            confirmed = feedback.get("confirmed_nodes") or []
            if confirmed:
                evs = store.list_events_by_causal_nodes(
                    confirmed, owner_ids=(owner_id,), limit=50,
                )
                if evs:
                    store.record_outcome(
                        [e.id for e in evs],
                        helpful=True,
                        task_id=f"reduce_confirm:{session_id}" if session_id else "",
                    )
            contradicted = feedback.get("contradicted_nodes") or []
            if contradicted:
                evs = store.list_events_by_causal_nodes(
                    contradicted, owner_ids=(owner_id,), limit=50,
                )
                if evs:
                    store.record_outcome(
                        [e.id for e in evs],
                        helpful=False,
                        task_id=f"reduce_contradict:{session_id}" if session_id else "",
                    )
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("[EventReducer] 事件效用反馈同步跳过: %s", exc)

# @link:block FnModulesMemoryEventReducerApplyExperienceFeedback_6f0ae4 = Structure
    def _apply_experience_feedback(self, graph, feedback: dict,
                                   allowed_ids: Optional[List[str]]) -> set:
        """对已有经验节点应用确认/反驳调整，返回已调整的节点 id 集合。

        确认 +0.05、邻居 +0.02（都走每日上限），反驳 -0.1（下限 0.1），
        与原来独立的良知反馈规则一致，只是改成在记忆总结的同一次调用里完成。
        """
        adjusted = set()
        allowed = set(allowed_ids or [])

# @link:block FnModulesMemoryEventReducerValid_624583 = Structure
        def _valid(ids):
            out = []
            for raw in ids or []:
                nid = str(raw)
                if allowed and nid not in allowed:
                    continue
                if not graph.get_node(nid):
                    continue
                if nid not in out:
                    out.append(nid)
            return out

        confirmed = _valid(feedback.get("confirmed_nodes"))
        contradicted = _valid(feedback.get("contradicted_nodes"))

        for nid in confirmed:
            graph.boost_confidence(nid, FEEDBACK_CONFIRMED_BOOST)
            adjusted.add(nid)

        for nid in confirmed:
            try:
                neighbors = list(graph.get_predecessors(nid)) + list(graph.get_successors(nid))
            except Exception as e:
                logger.warning(f"[EventReducer] 邻居置信度调整失败: {e}")
                continue
            for neighbor in neighbors:
                if neighbor.id and neighbor.id not in adjusted:
                    graph.boost_confidence(neighbor.id, FEEDBACK_NEIGHBOR_BOOST)
                    adjusted.add(neighbor.id)

        for nid in contradicted:
            node = graph.get_node(nid)
            node.confidence = max(0.1, node.confidence + FEEDBACK_CONTRADICTED_DELTA)
            graph.save_node(node)
            adjusted.add(nid)

        if adjusted:
            logger.info(
                f"[EventReducer] 经验反馈: {len(adjusted)} 个节点置信度已调整 "
                f"(+{len(confirmed)}, -{len(contradicted)})"
            )
        return adjusted

# @link:block FnModulesMemoryEventReducerSaveCausalGraph_ed19bc = Structure
    def _save_causal_graph(self, nodes_data: list, edges_data: list,
                           feedback: Optional[dict] = None,
                           allowed_ids: Optional[List[str]] = None):
        """保存因果节点/边，并应用对已有经验的确认/反驳。"""
        feedback = feedback or _empty_feedback()
        has_feedback = bool(feedback.get("confirmed_nodes") or feedback.get("contradicted_nodes"))
        if not nodes_data and not edges_data and not has_feedback:
            return None

        try:
            from modules.memory.causal_graph import CausalNode, CausalEdge
            graph = self._get_graph()

            # 应用经验反馈（原良知反馈逻辑，现与总结共用一次 LLM 调用）
            adjusted_ids = self._apply_experience_feedback(graph, feedback, allowed_ids)

            # 保存节点（按 label 去重，已存在的更新 confidence）
            label_to_id = {}
            for nd in nodes_data:
                label = nd.get("label", "").strip()
                if not label or len(label) < 2:
                    continue
                node_type = nd.get("node_type", "cause")
                if node_type not in ("root", "cause", "effect", "condition"):
                    node_type = "cause"
                keywords = nd.get("keywords", [])
                if isinstance(keywords, str):
                    keywords = [keywords]

                # 查找已有节点（精确 label 匹配，避免 LIKE 模糊查询把短词串到无关长节点上）
                existing = [
                    n for n in graph.find_nodes_by_label(label)
                    if (n.label or "").strip() == label
                ]
                if existing:
                    node = existing[0]
                    # --- 置信度每日上限检查开始（单位：置信度增量，与 boost_confidence 一致）---
                    from datetime import datetime
                    today = datetime.now().date().isoformat()
                    if node.confidence_last_reset != today:
                        node.confidence_daily_count = 0.0
                        node.confidence_last_reset = today
                    if node.confidence_daily_count < MAX_DAILY_BOOST - 1e-9 and node.id not in adjusted_ids:
                        delta = min(0.02, max(0.0, MAX_DAILY_BOOST - node.confidence_daily_count))
                        node.confidence = min(0.99, node.confidence + delta)
                        node.confidence_daily_count = round(node.confidence_daily_count + delta, 6)
                    # --- 置信度每日上限检查结束 ---
                    node.event_count += 1
                    graph.save_node(node)
                else:
                    node = CausalNode(
                        label=label,
                        node_type=node_type,
                        keywords=keywords,
                        importance=0.5,
                        confidence=0.5,
                        event_count=1,
                    )
                    graph.save_node(node)

                label_to_id[label] = node.id

            # 保存边
            for ed in edges_data:
                from_label = ed.get("from_label", "").strip()
                to_label = ed.get("to_label", "").strip()
                relation = ed.get("relation", "causes")
                if relation not in ("causes", "prevents", "requires", "alternatives"):
                    relation = "causes"

                from_id = label_to_id.get(from_label)
                to_id = label_to_id.get(to_label)
                if not from_id or not to_id or from_id == to_id:
                    continue

                # 检查边是否已存在
                existing_edges = graph._get_conn().execute(
                    "SELECT * FROM edges WHERE from_id=? AND to_id=? AND relation=?",
                    (from_id, to_id, relation),
                ).fetchall()
                if existing_edges:
                    # 已存在，提升置信度
                    edge = CausalEdge.from_dict(dict(existing_edges[0]))
                    # --- 置信度每日上限检查开始（单位：置信度增量，而非次数）---
                    from datetime import datetime
                    today = datetime.now().date().isoformat()
                    if edge.confidence_last_reset != today:
                        edge.confidence_daily_count = 0.0
                        edge.confidence_last_reset = today
                    if edge.confidence_daily_count < MAX_DAILY_BOOST - 1e-9:
                        delta = min(0.03, max(0.0, MAX_DAILY_BOOST - edge.confidence_daily_count))
                        edge.confidence = min(0.99, edge.confidence + delta)
                        edge.confidence_daily_count = round(edge.confidence_daily_count + delta, 6)
                    # --- 置信度每日上限检查结束 ---
                    graph.save_edge(edge)
                else:
                    edge = CausalEdge(
                        from_id=from_id,
                        to_id=to_id,
                        relation=relation,
                        edge_type="causal",
                        confidence=0.5,
                    )
                    graph.save_edge(edge)

            logger.info(f"[EventReducer] 因果图更新: {len(nodes_data)} 节点, {len(edges_data)} 边")
            return label_to_id

        except Exception as e:
            logger.warning(f"[EventReducer] 因果图保存失败 (非致命): {e}")
            return {}

# @link:block FnModulesMemoryEventReducerFallbackSummary_69dcdb = Structure
    def _fallback_summary(self, conversation_text: str) -> List[MemoryEvent]:
        """无 LLM 时的降级策略：规则引擎提取结构化事件"""
        events = []

        # 提取含因果/动作关键词的句子
        causal_patterns = [
            r"(.{5,60}(?:导致|造成|引起|引发).{5,60})",
            r"(.{5,60}(?:解决|修复|优化|改进|提升).{5,60})",
            r"(.{5,60}(?:问题|故障|错误|bug|崩溃).{5,60})",
        ]
        import re
        sentences = re.split(r'[。！？\n]', conversation_text)
        for sent in sentences:
            sent = sent.strip()
            if len(sent) < 5:
                continue
            for pattern in causal_patterns:
                m = re.search(pattern, sent)
                if m:
                    fact = m.group(1)[:200]
                    # 判断类型
                    if any(w in fact for w in ["修复", "优化", "改进", "提升", "解决"]):
                        etype = "strategy"
                        imp = 0.7
                    elif any(w in fact for w in ["问题", "故障", "错误", "崩溃"]):
                        etype = "fact"
                        imp = 0.6
                    else:
                        etype = "fact"
                        imp = 0.5
                    # 提取关键词
                    kws = re.findall(r'[\u4e00-\u9fff]{2,}', fact)[:5]
                    kws += re.findall(r'[a-zA-Z_]{3,}', fact.lower())[:3]
                    events.append(MemoryEvent(
                        fact=fact, type=etype, importance=imp,
                        keywords=kws[:6],
                    ))
                    break

        if not events:
            # 没有找到结构化句子，用截断摘要
            truncated = conversation_text[:200]
            events.append(MemoryEvent(
                fact=f"对话摘要: {truncated}",
                keywords=["对话"], importance=0.3,
            ))

        return events

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

# @link:block FnModulesMemoryEventReducerGetStore_4b2368 = Structure
    def _get_store(self) -> EventStore:
        if self._store is None:
            self._store = EventStore.get_instance()
        return self._store

# @link:block FnModulesMemoryEventReducerGetEmbedder_a173e0 = Structure
    def _get_embedder(self) -> EmbeddingEngine:
        if self._embedder is None:
            self._embedder = get_embedding_engine()
        return self._embedder

# @link:block FnModulesMemoryEventReducerGetGraph_ad8912 = Structure
    def _get_graph(self):
        if getattr(self, "_graph", None) is None:
            from modules.memory.causal_graph import CausalGraph
            self._graph = CausalGraph.get_instance()
        return self._graph


# 模块级快捷函数
_reducer_instance: Optional[EventReducer] = None
_reducer_lock = threading.Lock()


# @link:block FnModulesMemoryEventReducerGetReducer_f0de85 = Structure
def get_reducer() -> EventReducer:
    """端口优先取事件归并器：接管 ``event_reducer`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_reducer`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("event_reducer")
    if factory is None:
        return _default_reducer()
    return factory()


# @link:block FnModulesMemoryEventReducerDefaultReducer_ae7129 = Structure
def _default_reducer() -> EventReducer:
    global _reducer_instance
    if _reducer_instance is None:
        with _reducer_lock:
            if _reducer_instance is None:
                from config.settings import settings
                _reducer_instance = EventReducer(
                    model_client=get_memory_model_client(),
                    max_tokens=settings.MEMORY_MODEL_MAX_TOKENS,
                )
    return _reducer_instance
