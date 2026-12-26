"""
ContinuousThinker — simplified single-model thinking loop.

Flow per user message:
1. Retrieve relevant memories (shallow RAG or deep causal recall)
2. Build context (recent messages + memory context)
3. Compose system prompt + context
4. Run model (streaming to user via queue)
5. Memory extraction is threshold-triggered on message persist (see threshold_extract.py)
"""
from sqlalchemy.exc import SQLAlchemyError
import asyncio
import threading
from typing import Dict

from modules.thinking.chat_light.model_runner import ModelRunner
from modules.thinking.chat_light.context_slicer import ContextSlicer
from modules.thinking.chat_light.prompt_composer import PromptComposer
from config.settings import settings
from utils.logger import setup_logger

logger = setup_logger("continuous_thinker")


class ContinuousThinker:
    """Single-model thinking loop."""

# @link:block FnModulesThinkingChatLightContinuousThinkerInit_12bd97 = Structure
    def __init__(self):
        self._runner = ModelRunner()
        self._slicer = ContextSlicer()
        self._composer = PromptComposer()
        # 每会话串行锁：防止新消息打断时旧 think 异步收尾乱序写回会话
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._session_locks_guard = threading.Lock()

# @link:block FnModulesThinkingChatLightContinuousThinkerSessionLock_72be2e = Structure
    def _session_lock(self, session_id: str) -> asyncio.Lock:
        with self._session_locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            return lock

# @link:block FnModulesThinkingChatLightContinuousThinkerModelParams_147ac4 = Structure
    def _model_params(self) -> dict:
        """解析激活的编排大模型角色的 model_params，供请求覆盖全局默认温度/最大token。
        与 agent 模式一致（resolve_active_large_role）；纯对话此前忽略这些参数。"""
        try:
            from modules.thinking.multi_model_orchestrator import resolve_active_large_role
            from config.settings import settings as _cfg
            role = resolve_active_large_role()
            return _cfg.get_model_params(role) or {}
        except Exception as e:
            logger.warning(
                "[ChatLight] 解析激活角色 model_params 失败，回退默认参数: %s: %s",
                type(e).__name__,
                e,
            )
            return {}

    # @link:block LightThink_Think = Retrieve · Think · Emit
    async def think(
        self,
        session_id: str,
        user_message: str,
        message_queue: asyncio.Queue,
        enable_web_search: bool = False,
        skill_id: str = "",
    ) -> None:
        """Main thinking entry point.

        Args:
            session_id: Session ID
            user_message: User's message text
            message_queue: Async queue for streaming tokens to client
            enable_web_search: 本轮是否联网搜索
            skill_id: 用户在会话页显式选择的技能，注入其全文；为空则不注入（由模型自行 request_skill）
        """
        # 每会话串行：防止打断时旧 think 异步收尾与新一轮 think 并发写回会话导致乱序
        async with self._session_lock(session_id):
            try:
                # 1. Retrieve memories（事件记忆 + 知识库；知识库仅在知识型意图命中时注入）
                memory_context = await self._recall_memories(user_message, session_id)
                knowledge_context = await asyncio.to_thread(self._recall_knowledge, user_message)
                if knowledge_context:
                    memory_context = "\n\n".join(
                        p for p in (memory_context, knowledge_context) if p
                    )

                # 2. Build context — DB 为唯一真源直读（用户消息已由调用方入库）
                context_messages = await self._slicer.slice(
                    [], memory_context, session_id=session_id)

                # 3. Compose system prompt
                system_prompt = self._composer.build_system(memory_context)

                # 3.5 生成心理活动（conscience 内心独白）：注入 system prompt + 推送前端
                try:
                    from modules.thinking.conscience import (
                        get_conscience, get_mental_model_client,
                    )
                    _cons = get_conscience()
                    _cons._model_client = get_mental_model_client()
                    _cons.add_to_dialog("user", user_message, session_id=session_id or "large_primary")
                    _mental = await _cons.think(user_message, owner_id=session_id or "large_primary")
                    if _mental:
                        # 注入模型上下文（与 agent 模式同款：system prompt 追加过往经验段）
                        system_prompt += f"\n\n【你回忆起的过往经验】\n{_mental}"
                        try:
                            message_queue.put_nowait({
                                "type": "mental",
                                "content": _mental,
                                "identity_name": "总指挥",
                            })
                        except (asyncio.QueueFull, asyncio.QueueEmpty, RuntimeError) as e:
                            logger.warning(f"[think] 心理活动事件推送失败: {e}", exc_info=True)
                except Exception as e:
                    logger.warning(f"[think] 心理活动生成失败: {e}", exc_info=True)

                # 3.6 环境感知注入（纯对话：感知系统实时采集 → PerceptionPool → 注入模型上下文）
                try:
                    from modules.thinking.context.sources.perception_source import PerceptionSource
                    _frag = await PerceptionSource().collect()
                    if _frag and _frag.content:
                        system_prompt += f"\n\n【环境感知】\n{_frag.content}"
                except Exception as e:
                    logger.warning(
                        "[ChatLight] 感知上下文收集失败 (session=%s): %s: %s",
                        str(session_id or "")[:8],
                        type(e).__name__,
                        e,
                    )

                # 3.7 联网搜索（可选）：纯对话模式按需搜索互联网，将结果注入模型上下文。
                # 项目自带 web_search 工具（infra/tool_manager/tools/web_search.py），无需依赖模型 API 原生搜索。
                if enable_web_search:
                    try:
                        from infra.tool_manager.tools import web_search as _ws_tool
                        _res = await _ws_tool.web_search(user_message, limit=5, fetch_content=False)
                        _results = _res.get("results") or []
                        if _results:
                            _ctx = "\n\n".join(
                                f"- {r.get('title', '')}：{r.get('snippet', '')}\n  {r.get('url', '')}"
                                for r in _results[:5]
                            )
                            system_prompt += (
                                f"\n\n【联网搜索结果（来源 {_res.get('source', '')}，"
                                f"共 {len(_results)} 条，请据此回答并标注来源）】\n{_ctx}"
                            )
                            message_queue.put_nowait({
                                "type": "thinking",
                                "content": f"【联网搜索】{user_message} → 找到 {len(_results)} 条结果",
                                "identity_name": "总指挥",
                                "tier": "large",
                            })
                        else:
                            message_queue.put_nowait({
                                "type": "thinking",
                                "content": f"【联网搜索】{user_message} → 未找到结果",
                                "identity_name": "总指挥",
                                "tier": "large",
                            })
                    except Exception as e:
                        logger.warning(
                            "[ChatLight] 联网搜索失败，继续无搜索结果回答 (session=%s): %s: %s",
                            str(session_id or "")[:8],
                            type(e).__name__,
                            e,
                        )

                # 3.8 用户显式选择的技能（可选）：会话页下拉选择 → 全文注入 system prompt。
                # 这是唯一由用户手动触发的注入路径；自动关键词匹配已改为只发建议（见 multi_model_orchestrator）。
                if skill_id and getattr(settings, "SKILLS_ENABLED", True):
                    try:
                        # get_capability 返回的是工厂 callable，需调用后才拿到 SkillManager
                        from infra.tool_manager.service_registry import get_capability
                        _factory = get_capability("skill_manager")
                        _mgr = _factory() if _factory else None
                        if _mgr is not None and not _mgr._loaded:
                            _mgr.load_skills()
                        _skill = _mgr.get_skill(skill_id) if _mgr else None
                        if _skill and getattr(_skill, "enabled", True):
                            system_prompt += "\n\n" + _skill.to_prompt_block()
                            message_queue.put_nowait({
                                "type": "thinking",
                                "content": f"【技能注入】已激活技能「{_skill.name}」（用户选择）",
                                "identity_name": "总指挥",
                                "tier": "large",
                            })
                        else:
                            logger.warning(f"[ChatLight] 技能 {skill_id!r} 不存在或已禁用，跳过注入")
                    except Exception as e:
                        logger.warning(f"[ChatLight] 技能注入失败（不影响回答）: {e}")

                # 4. Stream response
                full_response = []
                _token_drop_warned = False

# @link:block FnModulesThinkingChatLightContinuousThinkerOnToken_131108 = Structure
                def on_token(token: str):
                    nonlocal _token_drop_warned
                    full_response.append(token)
                    try:
                        message_queue.put_nowait({"type": "message", "content": token})
                    except asyncio.QueueFull:
                        if not _token_drop_warned:
                            _token_drop_warned = True
                            logger.warning(
                                "[ChatLight] 流式 token 推送队列已满，本轮后续丢弃不再重复告警 (session=%s)",
                                str(session_id or "")[:8],
                            )

                # 尊重激活的编排角色 model_params（temperature/max_tokens），与 agent 模式一致：
                # 纯对话此前硬编码用全局 MODEL_MAX_TOKENS，编排页改的每角色参数从不生效。
                _mp = self._model_params()
                response = await self._runner.run(
                    messages=context_messages,
                    system_prompt=system_prompt,
                    on_token=on_token,
                    max_tokens=_mp.get("max_tokens"),
                    temperature=_mp.get("temperature"),
                    session_id=session_id,
                )
                # 推送 deepseek 思考过程（reasoning_content）到前端思考区（走消息队列与回复同通道）
                try:
                    raw_reasoning = getattr(response.message, "reasoning_content", "")
                    reasoning = raw_reasoning.strip() if isinstance(raw_reasoning, str) else ""
                    if reasoning:
                        message_queue.put_nowait({
                            "type": "thinking",
                            "content": f"【思考】{reasoning}",
                            "identity_name": "总指挥",
                            "tier": "large",
                        })
                except (asyncio.QueueFull, RuntimeError) as _swallowed_err:
                    logger.warning(
                        "[ChatLight] 思考过程推送失败 (session=%s): %s: %s",
                        str(session_id or "")[:8],
                        type(_swallowed_err).__name__,
                        _swallowed_err,
                    )
                # 5. Assistant 响应由调用方（_consume_turn）保存到 DB
                #    此处不再写入，避免重复且无 id
                assistant_content = response.message.content or "".join(full_response)

                # 6. Signal completion
                await message_queue.put({"type": "done"})

                # 7. 记忆提取已改为按 owner 消息数阈值触发：
                #    消息落库时（_persist_message / chat_gateway）累加计数，达阈值才总结。

            except Exception as e:
                logger.error(f"Thinking failed: {e}")
                await message_queue.put({"type": "error", "content": str(e)})

# @link:block FnModulesThinkingChatLightContinuousThinkerRecallKnowledge_4ab59e = Structure
    def _recall_knowledge(self, query: str) -> str:
        """知识库自动召回（M6）— 仅知识型意图命中时返回【参考资料】块。

        与事件记忆互补：知识库查「文档里怎么写」，事件记忆查「经历过什么」。
        不依赖会话历史（新会话第一条消息也能用），也不与【曾经发生的事】混排，
        避免模型把文档当成自己的经历。
        """
        try:
            from modules.knowledge.retrieval import should_retrieve
            if not should_retrieve(query):
                return ""
            from modules.knowledge.service import get_knowledge_service
            return (get_knowledge_service().search_text(query) or "").strip()
        except Exception as e:
            logger.warning(
                "[ChatLight] 知识库召回失败（非致命）: %s: %s",
                type(e).__name__,
                e,
            )
            return ""

    # @link:block LightThink_Retrieve = Guard · Retrieve
    async def _recall_memories(self, query: str, session_id: str) -> str:
        """Retrieve global event memory.

        仅当本会话已有历史对话时才注入全局事件记忆，避免新会话被无关历史污染。
        从 DB 取历史判断是否有对话（DB 含全量消息）。
        """
        try:
            # 从 DB 取历史，判断是否有过对话
            prior_msgs = []
            try:
                from modules.database.session_repo import get_session_repo
                db_msgs = get_session_repo().get_recent_messages(session_id, limit=5)
                prior_msgs = [
                    m for m in db_msgs
                    if m.get("role") in ("user", "assistant") and m.get("content")
                ]
            except (SQLAlchemyError, ImportError, OSError) as e:
                logger.warning(
                    "[ChatLight] 历史对话检查失败，跳过事件记忆召回 (session=%s): %s: %s",
                    str(session_id or "")[:8],
                    type(e).__name__,
                    e,
                )
            if not prior_msgs:
                return ""

            from infra.memory_scope import MemoryAccessContext, resolve_memory_access
            from modules.memory.event_retrieval import get_event_retrieval
            from modules.memory.depth_recall import should_trigger_deep_recall
            from modules.memory.result_fusion import (
                format_deep_recall_result,
            )

            # 轻量单循环模式限定为当前主角色自身作用域（兼容历史别名）
            light_ctx = MemoryAccessContext(
                caller_tier="large",
                caller_model_id="large_primary",
                caller_role="orchestrator",
                caller_owner_id="large::large_primary",
                session_id=session_id,
                source="chat_light",
                scope="global",
            )
            decision = resolve_memory_access("read", requested_owner_id="", ctx=light_ctx)
            if not decision.allowed or not decision.allowed_owner_ids:
                return ""
            light_owners = decision.allowed_owner_ids

            parts = []

            # 深度回忆（有历史对话时，严格限定当前主角色范围）
            try:
                trigger_deep, _ = should_trigger_deep_recall(query)
                if trigger_deep:
                    from modules.memory.depth_recall import DepthRecallScheduler
                    scheduler = DepthRecallScheduler()
                    deep_result = await scheduler.deep_recall(
                        query, max_results=10, owner_ids=light_owners,
                    )
                    if deep_result.success and not deep_result.fallback:
                        parts.append(format_deep_recall_result(deep_result))
            except Exception as e:
                logger.warning(
                    "[ChatLight] 深度记忆召回失败 (session=%s): %s: %s",
                    str(session_id or "")[:8],
                    type(e).__name__,
                    e,
                )

            # 浅层事件记忆（标注"曾经发生的事"，提示优先当前会话）
            try:
                retrieval = get_event_retrieval()
                try:
                    global_events = await retrieval.retrieve(
                        query, max_results=10, owner_ids=light_owners, session_id=session_id,
                    )
                except TypeError:
                    global_events = await retrieval.retrieve(
                        query, max_results=10, owner_id="large::large_primary",
                    )
                if global_events:
                    lines = [
                        "【曾经发生的事】",
                        "（以下为曾经发生的事，是过去的历史事件记忆，仅供参考。"
                        "回答请优先基于当前会话的【对话历史】进行，不要把下列过去的任务当作当前任务执行）",
                    ]
                    for i, ev in enumerate(global_events, 1):
                        date = str(ev.time or "")[:10] or "未知日期"
                        lines.append(f"  [{i}] (日期={date}, 重要性={ev.importance:.0%}) {ev.fact}")
                        latest = getattr(ev, "latest_event", None)
                        if latest:
                            lines.append(f"     后续记录（{latest['status']}）{latest['fact']}")
                        if ev.lesson:
                            lines.append(f"     经验: {ev.lesson}")
                    parts.append("\n".join(lines))
            except Exception as e:
                logger.warning(
                    "[ChatLight] 浅层事件记忆召回失败 (session=%s): %s: %s",
                    str(session_id or "")[:8],
                    type(e).__name__,
                    e,
                )

            return "\n\n".join(p for p in parts if p and p.strip())

        except Exception as e:
            logger.warning(
                "[ChatLight] 事件记忆召回异常 (session=%s): %s: %s",
                str(session_id or "")[:8],
                type(e).__name__,
                e,
            )
            return ""

# @link:block FnModulesThinkingChatLightContinuousThinkerExtractMemory_9f0acc = Structure
    async def _extract_memory(self, session_id: str) -> None:
        """兼容旧调用：显式对整段对话提炼一次（生产自动触发已改为阈值机制，见 threshold_extract）。"""
        # 门控与 agent 模式一致：UI「记忆提炼」开关（MEMORY_SUMMARY_ENABLED）同样生效；
        # 同时尊重此前的 MEMORY_REDUCE_ENABLED（隐藏配置，默认 True）。
        if not settings.MEMORY_REDUCE_ENABLED or not settings.MEMORY_SUMMARY_ENABLED:
            return

        try:
            from modules.database.session_repo import get_session_repo
            msgs = get_session_repo().get_messages(session_id, limit=200)
            conversation_parts = [
                f"{m.get('role', '')}: {m.get('content', '')}"
                for m in msgs
                if m.get("role") in ("user", "assistant") and m.get("content")
            ]

            conversation_text = "\n".join(conversation_parts)

            if len(conversation_text.strip()) < 50:
                return

            from modules.memory.event_reducer import EventReducer, get_memory_model_client
            # 记忆提取优先走独立模型（OpenRouter 免费模型）；未配置时复用主模型 client。
            model_client = get_memory_model_client() or self._runner.client
            reducer = EventReducer(
                model_client=model_client,
                max_tokens=settings.MEMORY_MODEL_MAX_TOKENS,
            )
            events = await reducer.reduce(session_id, conversation_text)

            if events:
                logger.info(f"Extracted {len(events)} memory events from session {session_id[:12]}...")

        except Exception as e:
            logger.warning(f"Memory extraction failed: {e}")

# @link:block FnModulesThinkingChatLightContinuousThinkerIsNewTopic_de255e = Structure
    @staticmethod
    def _is_new_topic(new_msg, history):
        """Compare keyword overlap with last user message. <30% = new topic."""
        import re
        last_user = ''
        for m in reversed(history):
            if m.get('role') == 'user':
                last_user = m.get('content', '')
                break
        if not last_user:
            return False
# @link:block FnModulesThinkingChatLightContinuousThinkerWords_bc7422 = Structure
        def words(text):
            return set(re.findall(r'[\u4e00-\u9fff]{2,}', text.lower()))
        a = words(new_msg)
        b = words(last_user)
        if not a or not b:
            return False
        return len(a & b) / max(len(a), 1) < 0.3
