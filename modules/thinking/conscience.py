"""
良知系统 — 基于因果知识的决策层

从因果图中提取经验知识，生成内心独白。
静态价值观（values.txt）作为底线，因果图提供动态经验指导。

工作流程：
  1. EventRetrieval 检索具体事件 → 通过 causal_node_ids 找到因果节点
  2. CausalTree 展开节点（原因链 + 后果链 + 证据）
  3. LLM 生成内心独白（因果 + 情绪 + 价值观 → 行动建议）
  4. 大模型开始正式工作
  5. 反馈闭环：大模型的回应 → 调整因果图置信度
"""
import re
import threading
from typing import Any, Optional, List, Set, Dict
from utils.logger import setup_logger

logger = setup_logger("conscience")

CONSCIENCE_PROMPT = """{role_intro}，正在{thought_activity}。

{persona}

【你过去的经验（因果知识）】
{causal_knowledge}

【你的核心价值观】
{values}

【最近对话】
{recent_dialog}
{spatial_enhancement}
【当前用户输入】
{user_input}

现在，请以第一人称写一段内心独白（3-5句话）：
{causal_instruction}

要求：
- 用括号包裹，第一人称，像在自言自语
- 身份就是你自己——{role_name}——不是别人
- 不要说"我是良知系统""根据分析"之类的话，这是你自己的思考
- 不要输出 JSON，不要用标签格式

直接输出内心独白，不要任何前缀或说明。"""

# 良知/反馈是独立单次调用，不能用模型客户端默认的 agent 人设（code_writer 等），
# 否则会诱导模型按无关身份作答；用专用精简 system prompt。
CONSCIENCE_SYSTEM_PROMPT = """你是系统核心角色的内部反思层（良知），负责分析过往经验并输出内心独白或因果判断。

规则：
1. 不执行任何工具，不回复用户，不发起对话。
2. 严格按用户消息中给出的格式输出（内心独白文本，或 JSON 判断）。
3. 只输出要求的内容，不要多余文字、不要标签。"""


class Conscience:
    """良知系统 — 基于因果图的经验决策"""

# @link:block FnModulesThinkingConscienceInit_e46b82 = Structure
    def __init__(self, model_client=None):
        self._model_client = model_client
        # 心理活动对话缓存按 session 隔离（owner_id/session_id → buffer），
        # 避免切换会话后心理活动仍引用其它会话的"最近对话"导致跨会话累计
        self._dialog_buffers: Dict[str, list] = {}

# @link:block FnModulesThinkingConscienceAddToDialog_4b37b8 = Structure
    def add_to_dialog(self, role: str, text: str, session_id: str = "large_primary"):
        if role in ("user", "assistant") and text:
            key = session_id or "large_primary"
            buf = self._dialog_buffers.setdefault(key, [])
            buf.append(f"{'用户' if role == 'user' else '助手'}: {text[:300]}")
            if len(buf) > 20:
                del buf[:len(buf) - 20]

# @link:block FnModulesThinkingConscienceClearSession_0b78b9 = Structure
    def clear_session(self, session_id: str) -> None:
        """清除指定会话的心理活动对话缓存（会话删除/切换时调用，防无界增长）"""
        key = session_id or "large_primary"
        self._dialog_buffers.pop(key, None)

# @link:block FnModulesThinkingConscienceClearAllDialogs_9ced73 = Structure
    def clear_all_dialogs(self) -> None:
        """清空所有会话的心理活动对话缓存"""
        self._dialog_buffers.clear()

# @link:block FnModulesThinkingConscienceResolveRole_187c1f = Structure
    def _resolve_role(self, owner_id: str) -> dict:
        """从 model_id 推断角色（orchestrator 总指挥 / supervisor 主管 / expert 专家）。

        优先精确匹配 roles.yaml 的 model_id；否则按前缀推断 tier 的默认角色。
        """
        try:
            import yaml
            from pathlib import Path
            roles_file = Path(__file__).resolve().parents[2] / "config" / "prompts" / "roles.yaml"
            roles = yaml.safe_load(roles_file.read_text(encoding="utf-8")).get("roles", {})
        except Exception as e:
            logger.warning(f"[Conscience] 角色配置读取失败，回退默认: {e}")
            roles = {}
        owner = owner_id or "large_primary"
        for r in roles.values():
            if r.get("model_id") == owner:
                return r
        if owner.startswith(("sup", "supervisor")):
            return roles.get("code_supervisor", {})
        if owner.startswith("expert"):
            return roles.get("code_writer", {})
        return roles.get("orchestrator", {})

# @link:block FnModulesThinkingConscienceBuildRoleContext_10acad = Structure
    def _build_role_context(self, owner_id: str) -> tuple:
        """构建角色人设上下文（intro + 人设 + 角色名）。

        人设走统一入口 get_role_persona（用户自定义优先，回退 roles.yaml 内置），
        与对话 system prompt 同源——改一套人设，对话与心理活动同时生效。
        只含人设文本，**不含工具定义/能力表**。
        """
        role = self._resolve_role(owner_id)
        name = role.get("name", "总指挥")
        persona = ""
        try:
            from config.settings import settings as _s
            persona = _s.get_role_persona(role.get("role") or "")
        except Exception as e:
            logger.warning(f"[Conscience] 人设读取失败，回退内置字段: {e}")
            persona = ""
        if not persona:
            # 回退：roles.yaml 内置字段（settings 异常时兜底）
            lines = []
            if role.get("personality"):
                lines.append(f"【人格】{role['personality']}")
            if role.get("speaking_style"):
                lines.append(f"【风格】{role['speaking_style']}")
            if role.get("expertise"):
                lines.append(f"【擅长】{'、'.join(role['expertise'])}")
            persona = "\n".join(lines)
        return f"你是{name}", persona, name

# @link:block FnModulesThinkingConscienceGetCausalKnowledge_b0b5ac = Structure
    def _get_causal_knowledge(self, user_input: str, owner_id: str = "large_primary") -> str:
        """同步版本：从因果图中提取与当前输入相关的经验知识（供同步调用与兼容旧单测）。"""
        try:
            if not str(owner_id or "").strip():
                return "（暂无相关因果经验）"
            node_ids = self._get_node_ids_from_events(user_input, owner_id=owner_id)
            return self._format_causal_knowledge(node_ids, user_input, owner_id)
        except Exception as e:
            logger.warning(f"[Conscience] 因果知识提取失败: {e}", exc_info=True)
            return "（暂无相关因果经验）"

    async def _get_causal_knowledge_async(self, user_input: str, owner_id: str = "large_primary") -> str:
        """纯异步版本：在主事件循环内安全提取因果经验，避免 10s 自死锁。"""
        try:
            if not str(owner_id or "").strip():
                return "（暂无相关因果经验）"
            node_ids = await self._get_node_ids_from_events_async(user_input, owner_id=owner_id)
            return self._format_causal_knowledge(node_ids, user_input, owner_id)
        except Exception as e:
            logger.warning(f"[Conscience] 因果知识提取失败: {e}", exc_info=True)
            return "（暂无相关因果经验）"

    def _format_causal_knowledge(self, node_ids: List[str], user_input: str, owner_id: str) -> str:
        from modules.memory.causal_graph import CausalGraph
        from modules.memory.causal_tree import CausalTree
        from modules.memory.event_store import EventStore

        # 共享概念可能同时关联不同主体的私有证据，展开和关键词回退均沿用事件召回的授权。
        resolved = self._resolve_conscience_owners(owner_id)
        owners = [resolved] if isinstance(resolved, str) else list(resolved)
        if "shared" not in owners:
            owners.append("shared")
        graph = CausalGraph.get_instance()
        store = EventStore.get_instance()
        excluded = store.excluded_causal_node_ids(owner_ids=owners)
        tree = CausalTree(graph, store=store, owner_ids=owners, excluded_node_ids=excluded)
        parts = []
        seen_labels = set()

        for nid in node_ids:
            try:
                et = tree.expand_node(nid)
            except ValueError:
                continue
            if et.node.label in seen_labels:
                continue
            seen_labels.add(et.node.label)

            parts.append(f"【{et.node.label}】(置信度 {et.confidence:.0%})")
            if et.parent_chain:
                chain = " ← ".join(n.label for n in et.parent_chain)
                parts.append(f"  原因: {chain}")
            if et.child_chains:
                for c in et.child_chains:
                    parts.append(f"  后果: {' → '.join(n.label for n in c)}")
            if et.evidence:
                for ev in et.evidence[:2]:
                    parts.append(f"  事实: {ev.fact[:60]}")

        # Step 3: 如果事件关联不到节点，回退到关键词锚点匹配
        if not parts:
            anchors = graph.find_anchor_nodes(user_input, top_k=3, excluded_node_ids=excluded)
            for node, score in anchors[:2]:
                et = tree.expand_node(node.id)
                parts.append(f"【{et.node.label}】(置信度 {et.confidence:.0%})")
                if et.parent_chain:
                    chain = " ← ".join(n.label for n in et.parent_chain)
                    parts.append(f"  原因: {chain}")
                if et.child_chains:
                    for c in et.child_chains:
                        parts.append(f"  后果: {' → '.join(n.label for n in c)}")
                if et.evidence:
                    for ev in et.evidence[:2]:
                        parts.append(f"  事实: {ev.fact[:60]}")

        return "\n".join(parts) if parts else "（暂无相关因果经验）"

# @link:block FnModulesThinkingConscienceGetNodeIdsFromEvents_a5f75d = Structure
    @staticmethod
    def _resolve_conscience_owners(owner_id: str) -> Any:
        oid = str(owner_id or "").strip()
        owners: List[str] = [oid] if oid else []
        if oid and "::" not in oid:
            # EventStore 存的是规范形式 `{tier}::{model_id}`（如 large::large_primary），必须纳入查询，否则永远 0 命中
            if oid.startswith("large"):
                owners.insert(0, f"large::{oid}")
            elif oid.startswith("supervisor"):
                owners.insert(0, f"supervisor::{oid}")
            elif oid.startswith("expert"):
                owners.insert(0, f"expert::{oid}")
        if oid == "large_primary":
            try:
                from modules.thinking.identity import get_identities
                for _v in (get_identities() or {}).values():
                    if isinstance(_v, dict) and _v.get("tier") == "large" and _v.get("name"):
                        name = str(_v["name"]).strip()
                        if name and name not in owners:
                            owners.append(name)
                        break
            except (ImportError, KeyError, AttributeError, RuntimeError):
                pass
        return owners if len(owners) > 1 else owner_id

    def _get_node_ids_from_events(self, user_input: str, owner_id: str = "large_primary") -> List[str]:
        """同步版：从 EventRetrieval 检索事件并提取 causal_node_ids（兼容旧同步调用）。"""
        try:
            import asyncio
            from modules.memory.event_retrieval import EventRetrieval

            retrieval = EventRetrieval.get_instance()
            resolved_owner = self._resolve_conscience_owners(owner_id)
            loop = asyncio.get_event_loop()
            if loop.is_running():
                events = asyncio.run_coroutine_threadsafe(
                    retrieval.retrieve(
                        user_input, max_results=10, threshold=0.0, owner_id=resolved_owner, include_shared=True
                    ),
                    loop,
                ).result(timeout=10)
            else:
                events = loop.run_until_complete(
                    retrieval.retrieve(
                        user_input, max_results=10, threshold=0.0, owner_id=resolved_owner, include_shared=True
                    )
                )
            return self._extract_top_node_ids(events)
        except Exception as e:
            logger.warning(f"[Conscience] 事件检索失败: {e}", exc_info=True)
            return []

    async def _get_node_ids_from_events_async(self, user_input: str, owner_id: str = "large_primary") -> List[str]:
        """纯异步版：在主事件循环内直接 await EventRetrieval.retrieve，避免自死锁。"""
        try:
            import asyncio
            from modules.memory.event_retrieval import EventRetrieval

            retrieval = EventRetrieval.get_instance()
            resolved_owner = self._resolve_conscience_owners(owner_id)
            events = await asyncio.wait_for(
                retrieval.retrieve(
                    user_input, max_results=10, threshold=0.0, owner_id=resolved_owner, include_shared=True
                ),
                timeout=10.0,
            )
            return self._extract_top_node_ids(events)
        except Exception as e:
            logger.warning(f"[Conscience] 事件检索失败: {e}", exc_info=True)
            return []

    @staticmethod
    def _extract_top_node_ids(events) -> List[str]:
        if not events:
            return []
        node_id_counts: Dict[str, int] = {}
        for ev in events:
            for nid in (ev.causal_node_ids or []):
                node_id_counts[nid] = node_id_counts.get(nid, 0) + 1
        sorted_ids = sorted(node_id_counts, key=lambda k: node_id_counts[k], reverse=True)
        return sorted_ids[:5]

# @link:block FnModulesThinkingConscienceExtractKeywords_783709 = Structure
    @staticmethod
    def _extract_keywords(text: str) -> List[str]:
        """提取中英文关键词"""
        if not text:
            return []
        keywords: Set[str] = set()
        eng = re.findall(r'[a-zA-Z_][a-zA-Z0-9_]{1,}', text)
        keywords.update(w.lower() for w in eng if len(w) >= 2)
        chn = re.findall(r'[\u4e00-\u9fff]{2,}', text)
        keywords.update(chn)
        # 对中文词取关键部分（4字及以上拆 bigram，让"财务问题"→"财务"）
        for kw in list(chn):
            if len(kw) >= 4:
                for i in range(len(kw) - 1):
                    bigram = kw[i:i+2]
                    if bigram not in keywords:
                        keywords.add(bigram)
        return list(keywords)[:10]

# @link:block FnModulesThinkingConscienceThink_07ed41 = Structure
    async def think(self, user_input: str, owner_id: str = "large_primary", session_id: str = "") -> str:
        """生成良知内心独白

        流程：
        1. 从因果图提取相关知识（按 owner_id 隔离）
        2. 读取静态价值观
        3. 调用 LLM 生成内心独白
        """
        try:

            # 0. 心理活动开关：关闭则不生成/不推送内心独白
            try:
                from config.settings import settings as _cfg
                if not getattr(_cfg, "MENTAL_ACTIVITY_ENABLED", True):
                    return ""
            except (ImportError, TypeError, ValueError, KeyError, AttributeError) as e:
                logger.warning(f"[Conscience] 心理活动开关读取失败，按默认处理: {e}")

            # 1. 从因果图提取相关知识（未覆写时走纯异步路径避免事件循环自死锁；兼容测试 monkeypatch）
            import inspect
            if "_get_causal_knowledge" in self.__dict__ or type(self)._get_causal_knowledge is not Conscience._get_causal_knowledge:
                maybe_ck = self._get_causal_knowledge(user_input, owner_id=owner_id)
                causal_knowledge = await maybe_ck if inspect.isawaitable(maybe_ck) else maybe_ck
            else:
                causal_knowledge = await self._get_causal_knowledge_async(user_input, owner_id=owner_id)
            # 2. 读取静态价值观
            values_text = ""
            try:
                import os
                values_path = os.path.join(os.path.dirname(__file__), "values.txt")
                if os.path.exists(values_path):
                    with open(values_path, "r", encoding="utf-8") as f:
                        values_text = f.read().strip()
                if not values_text:
                    values_text = "诚实、负责、安全、有益"
            except Exception as e:
                logger.warning(f"[Conscience] 价值观文件读取失败，回退内置: {e}")
                values_text = "诚实、负责、安全、有益"
            
            # 3. 获取最近对话（优先按 session_id 隔离，避免跨会话串入其他用户的内心独白）
            _buf_key = session_id or owner_id or "large_primary"
            buf = self._dialog_buffers.get(_buf_key, [])
            recent_dialog = "\n".join(buf[-6:]) if buf else "（无）"
            
            # 3.5 按 owner 角色构建人设（人设随模型角色变化；只含人设+记忆，不含工具）
            role_intro, persona, role_name = self._build_role_context(owner_id or "large_primary")

            # 4. 调用 LLM 生成内心独白
            if not self._model_client:
                logger.warning("[Conscience] 心理活动已启用但无模型客户端，跳过生成")
                return ""

            # 空间增强：心理活动额外输出当前空间位置/动作序列
            spatial_enhancement = ""
            try:
                from config.settings import settings
                if getattr(settings, "SPATIAL_ENHANCEMENT_ENABLED", False):
                    spatial_enhancement = (
                        "\n【空间增强】\n"
                        "先在脑中建立三维环境，规划完整动作序列，"
                        "每一步写明身体朝向、四肢姿势、移动距离、障碍物；\n"
                        "只输出文本，不需要图片，步骤清晰，遵守现实人体物理约束。\n"
                    )
            except (ImportError, TypeError, ValueError, KeyError, AttributeError) as e:
                logger.warning(f"[Conscience] 空间增强配置读取失败，跳过: {e}")

            # 有因果知识 → "回忆经验"；无历史经验（空或"暂无相关因果经验"占位）→ 明确"不编造，仅基于当前情境与价值观推测"
            _has_knowledge = bool(causal_knowledge) and causal_knowledge.strip() and "暂无相关因果经验" not in causal_knowledge
            if _has_knowledge:
                thought_activity = "回忆过去的经验"
                causal_instruction = (
                    "就像你突然想起了过去的一些经验：\n"
                    "1. 你以前经历过什么、观察到什么规律\n"
                    "2. 基于这些经验，你觉得现在应该怎么考虑\n"
                    "3. 你的直觉判断\n"
                    "优先引用因果知识（\"我记得X往往导致Y\"），其次引用价值观。"
                )
            else:
                thought_activity = "根据当前情境进行推测"
                causal_instruction = (
                    "你没有过去的经历可以回忆，不要编造任何虚构的往事、人物或经历。\n"
                    "只需基于【当前用户输入】、最近对话和你【核心价值观】做合理的推测与思考：\n"
                    "1. 你对当前情况的理解和直觉\n"
                    "2. 基于价值观，你觉得应该怎么考虑\n"
                    "不要说\"以前我...\"\"我记得...\"之类虚构过去的话，只谈当前与未来。"
                )

            prompt = CONSCIENCE_PROMPT.format(
                role_intro=role_intro,
                persona=persona,
                role_name=role_name,
                causal_knowledge=causal_knowledge,
                values=values_text,
                recent_dialog=recent_dialog,
                spatial_enhancement=spatial_enhancement,
                user_input=user_input,
                thought_activity=thought_activity,
                causal_instruction=causal_instruction,
            )
            
            try:
                # 心理活动专用模型的输出预算/温度也走设置页（MENTAL_MODEL_*）
                try:
                    from config.settings import settings as _cfg
                    _max_tokens = int(getattr(_cfg, "MENTAL_MODEL_MAX_TOKENS", 1500) or 1500)
                    _temperature = float(getattr(_cfg, "MENTAL_MODEL_TEMPERATURE", 0.7) or 0.7)
                except (ImportError, TypeError, ValueError, KeyError, AttributeError) as e:
                    logger.warning(f"[Conscience] 心理活动模型参数读取失败，回退默认: {e}")
                    _max_tokens, _temperature = 1500, 0.7
                inner_thoughts = await self._model_client.generate(
                    prompt,
                    # max_tokens 给足空间：思考型（Reasoner）模型会先输出长思维链再产出正式独白，
                    # 500 太小会在思考阶段被截断 → content 为空 → 默认不再用思维链兜底（§51）
                    max_tokens=_max_tokens,
                    temperature=_temperature,
                    system_prompt=CONSCIENCE_SYSTEM_PROMPT,
                )
                inner_thoughts = inner_thoughts.strip()
                if inner_thoughts:
                    logger.info(f"[Conscience] 生成内心独白：{inner_thoughts[:100]}...")
                    # 添加到对话历史（用于下一轮，按 session 隔离）
                    self.add_to_dialog("assistant", f"[良知]{inner_thoughts}", session_id=_buf_key)
                return inner_thoughts
            except Exception as e:
                logger.warning(f"[Conscience] 心理活动模型调用失败: {e}", exc_info=True)
                return ""

        except Exception as e:
            logger.warning(f"[Conscience] 心理活动生成失败: {e}", exc_info=True)
            return ""


# 心理活动专用模型客户端缓存（按配置指纹重建）
_mental_client_lock = threading.Lock()
_mental_client = None
_mental_client_key = None


# @link:block FnModulesThinkingConscienceGetMentalModelClient_4cad76 = Structure
def get_mental_model_client():
    """心理活动专用模型客户端。

    - 配置了任意 ``MENTAL_MODEL_*`` 接入字段 → 用独立模型（OpenAI 兼容客户端）；
    - 否则回退到小模型（expert 档），保持旧行为。
    """
    global _mental_client, _mental_client_key
    try:
        from config.settings import settings
        configured = bool(
            settings.MENTAL_MODEL_API_URL
            or settings.MENTAL_MODEL_NAME
            or settings.MENTAL_MODEL_API_KEY
        )
        cache_key = (
            "mental" if configured else "fallback",
            settings.MENTAL_MODEL_API_KEY,
            settings.MENTAL_MODEL_API_URL,
            settings.MENTAL_MODEL_NAME,
            settings.MENTAL_MODEL_API_FORMAT,
            settings.MENTAL_MODEL_PROVIDER,
            settings.MENTAL_MODEL_OPENROUTER_SUPPLIER,
            settings.MENTAL_MODEL_MAX_TOKENS,
            settings.MENTAL_MODEL_TEMPERATURE,
            settings.MENTAL_MODEL_TIMEOUT,
            settings.SMALL_MODEL_API_KEY,
            settings.SMALL_MODEL_API_URL,
            settings.SMALL_MODEL_NAME,
            settings.SMALL_MODEL_PROVIDER,
            settings.LARGE_MODEL_API_KEY,
            settings.LARGE_MODEL_API_URL,
            settings.LARGE_MODEL_NAME,
        )
        with _mental_client_lock:
            if _mental_client is not None and _mental_client_key == cache_key:
                return _mental_client
            old = _mental_client
            client = None
            if configured:
                from infra.model.large_model_client import LargeModelClient
                # api_provider 显式给 "openai" 兜底，避免未填时误用 LARGE_MODEL_PROVIDER
                _mental_url = (
                    settings.MENTAL_MODEL_API_URL
                    or settings.SMALL_MODEL_API_URL
                    or settings.LARGE_MODEL_API_URL
                )
                _provider = settings.MENTAL_MODEL_PROVIDER or (
                    "openai" if settings.MENTAL_MODEL_API_URL
                    else (settings.SMALL_MODEL_PROVIDER or "openai")
                )
                client = LargeModelClient(
                    api_key=(
                        settings.MENTAL_MODEL_API_KEY
                        or settings.SMALL_MODEL_API_KEY
                        or settings.LARGE_MODEL_API_KEY
                    ),
                    api_url=_mental_url,
                    model_name=settings.MENTAL_MODEL_NAME or settings.SMALL_MODEL_NAME,
                    api_format=settings.MENTAL_MODEL_API_FORMAT or "",
                    api_provider=_provider,
                    timeout=settings.MENTAL_MODEL_TIMEOUT or 60,
                    enable_thinking=True,
                )
                client.max_tokens = int(settings.MENTAL_MODEL_MAX_TOKENS or 1500)
                client.temperature = float(settings.MENTAL_MODEL_TEMPERATURE or 0.7)
                client._provider.openrouter_supplier = (
                    settings.MENTAL_MODEL_OPENROUTER_SUPPLIER or ""
                )
            else:
                from infra.model.small_model_client import SmallModelClient
                client = SmallModelClient(
                    api_key=settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
                    api_url=settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
                )
            _mental_client = client
            _mental_client_key = cache_key
            if old is not None and old is not client:
                try:
                    from infra.model.config_fingerprint import close_client_session
                    close_client_session(old)
                except (ImportError, OSError, RuntimeError) as _exc:
                    logger.warning("[get_mental_model_client] 关闭旧模型客户端会话失败: %s", _exc)
            return client
    except Exception as e:
        logger.warning(f"[Conscience] 创建心理活动模型客户端失败，回退小模型: {e}")
        try:
            from config.settings import settings as _s
            from infra.model.small_model_client import SmallModelClient
            return SmallModelClient(
                api_key=_s.SMALL_MODEL_API_KEY or _s.LARGE_MODEL_API_KEY,
                api_url=_s.SMALL_MODEL_API_URL or _s.LARGE_MODEL_API_URL,
            )
        except Exception as e:
            logger.warning(f"[Conscience] 心理活动模型客户端回退失败: {e}", exc_info=True)
            return None


_conscience_instance: Optional[Conscience] = None


# @link:block FnModulesThinkingConscienceGetConscience_9100b6 = Structure
def get_conscience() -> Conscience:
    """端口优先取良知：接管 ``conscience`` 端口 = 换掉全部调用点。

    取不到端口才回退内置单例（脚本、没跑过 bootstrap 的入口）。bootstrap 注册
    的 provider 必须是 ``_default_conscience`` 而不是本函数，否则端口→本函数→端口
    一调用就递归。
    """
    from infra.tool_manager.service_registry import get_capability

    factory = get_capability("conscience")
    if factory is None:
        return _default_conscience()
    return factory()


# @link:block FnModulesThinkingConscienceDefaultConscience_07d992 = Structure
def _default_conscience() -> Conscience:
    global _conscience_instance
    if _conscience_instance is None:
        _conscience_instance = Conscience()
    return _conscience_instance
