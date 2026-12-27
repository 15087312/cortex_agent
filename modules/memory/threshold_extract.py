"""按 owner_id 消息数阈值触发记忆总结（取代旧的"每轮两条链"）。

设计：
- 消息归属从 DB chat_messages.metadata.identity_name 读（落库时已写入）。
- 每个 owner 独立计数（memory_extract_state 表，全局累计、重启不丢）。
- 每条带身份的消息落库后调用 record_message() 累加；某 owner 达到阈值
  （MEMORY_EXTRACT_THRESHOLD，前端可配）时由调用方安排异步 check_and_extract()。
- check_and_extract() 只取该 owner 水位线之后的新增消息做一次总结，owner_id 固定为它，
  总结成功后仅扣除此页的计数，以原水位线为条件提交新水位线。
"""
import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

# 按 owner 维度防并发重入（同一 owner 正在总结时排入队列等待，避免双倍 LLM 账单与丢回合）
_in_flight_owners: set = set()
_pending_turn_queues: dict[str, list[dict[str, str]]] = {}
_extracted_turn_ids: set[tuple[str, str]] = set()
_background_extract_tasks: set[asyncio.Task] = set()
_MAX_EXTRACTED_TURN_IDS = 2048


async def extract_turn_memory(
    session_id: str,
    owner_id: str,
    *,
    user_text: str = "",
    assistant_text: str = "",
    user_msg_id: str = "",
    assistant_msg_id: str = "",
) -> bool:
    """在一轮对话完全结束（全部模型停止活动且总指挥给出最终答案）后提取该轮记忆。

    - 尊重 settings.MEMORY_SUMMARY_ENABLED 开关。
    - 同一 `(canonical_owner, assistant_msg_id)` 幂等去重。
    - 同 owner 并发到达时串行排队，避免重复 LLM 调用与丢回合。
    """
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return False
    except ImportError as _exc:
        logger.debug("[extract_turn_memory] 导入 settings 失败，按默认开启: %s", _exc)

    clean_assistant = str(assistant_text or "").strip()
    clean_user = str(user_text or "").strip()
    if not clean_assistant:
        return False

    canonical_owner = _normalize_extracted_owner(owner_id or "large::large_primary") or "large::large_primary"
    dedup_key = (canonical_owner, str(assistant_msg_id or ""))
    if assistant_msg_id and dedup_key in _extracted_turn_ids:
        return False
    if assistant_msg_id:
        if len(_extracted_turn_ids) >= _MAX_EXTRACTED_TURN_IDS:
            _extracted_turn_ids.clear()
        _extracted_turn_ids.add(dedup_key)

    item = {
        "session_id": str(session_id or ""),
        "user_text": clean_user,
        "assistant_text": clean_assistant,
        "user_msg_id": str(user_msg_id or ""),
        "assistant_msg_id": str(assistant_msg_id or ""),
    }
    if canonical_owner in _in_flight_owners:
        q = _pending_turn_queues.setdefault(canonical_owner, [])
        if len(q) < 64:
            q.append(item)
        return True

    _in_flight_owners.add(canonical_owner)
    any_ok = False
    try:
        current: dict[str, str] | None = item
        while current is not None:
            parts: list[str] = []
            refs: list[dict[str, str]] = []
            if current["user_text"]:
                refs.append({"message_id": current["user_msg_id"], "session_id": current["session_id"], "time": ""})
                parts.append(f"[消息 {len(refs)}] user: {current['user_text']}")
            refs.append({"message_id": current["assistant_msg_id"], "session_id": current["session_id"], "time": ""})
            parts.append(f"[消息 {len(refs)}] assistant: {current['assistant_text']}")
            text = "\n".join(parts)
            ok = await _summarize(current["session_id"], text, canonical_owner, source_refs=refs)
            if ok:
                any_ok = True
                logger.info(
                    f"[事件记忆] 回合结束总结完成 (owner={canonical_owner}, session={current['session_id'][:8]})"
                )
            elif current["assistant_msg_id"]:
                # 总结未完成时释放去重标记，允许后续重试
                _extracted_turn_ids.discard((canonical_owner, current["assistant_msg_id"]))
            q = _pending_turn_queues.get(canonical_owner)
            if q:
                current = q.pop(0)
                if not q:
                    _pending_turn_queues.pop(canonical_owner, None)
            else:
                current = None
    finally:
        _in_flight_owners.discard(canonical_owner)
    return any_ok


def schedule_turn_end_extraction(
    session_id: str,
    owner_id: str,
    *,
    user_text: str = "",
    assistant_text: str = "",
    user_msg_id: str = "",
    assistant_msg_id: str = "",
) -> None:
    """非阻塞调度回合结束记忆抽取，并保留强引用防止任务被 GC 回收。"""
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return
    except ImportError:
        pass
    if not str(assistant_text or "").strip():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        extract_turn_memory(
            session_id,
            owner_id,
            user_text=user_text,
            assistant_text=assistant_text,
            user_msg_id=user_msg_id,
            assistant_msg_id=assistant_msg_id,
        )
    )
    _background_extract_tasks.add(task)
    task.add_done_callback(_background_extract_tasks.discard)


# @link:block FnModulesMemoryThresholdExtractGetThreshold_9e2bcd = Structure
def get_threshold() -> int:
    try:
        from config.settings import settings as cfg
        return max(5, int(getattr(cfg, "MEMORY_EXTRACT_THRESHOLD", 30) or 30))
    except (ImportError, TypeError, ValueError, KeyError, AttributeError):
        return 30


# @link:block FnModulesMemoryThresholdExtractRecordMessage_231076 = Structure
def record_message(repo: Any, identity_name: str, msg_id: str) -> bool:
    """一条带身份的消息落库后累加计数；返回是否达到阈值（达到则调用方应触发总结）。

    仅当 msg_id 比水位线更新才计数（防重复）。返回 True 表示本次累加后已达阈值。
    """
    if not repo or not identity_name or not msg_id:
        return False
    try:
        state = repo.get_memory_extract_state(identity_name)
        # 同一消息 id 重复触发不重复计数（去重在计数前拦截）
        if msg_id == (state.get("last_counted_id") or ""):
            return False
        # 累加计数，但不推进 last_message_id 水位线——水位线是"已总结到哪条"，
        # 只在总结完成后由 reset_memory_extract_count 推进。
        count = repo.bump_memory_extract_count(identity_name, 1, counted_message_id=msg_id)
        return count >= get_threshold()
    except Exception as e:
        logger.debug(f"[threshold_extract] 计数失败 (非致命): {e}")
        return False


# @link:block FnModulesMemoryThresholdExtractCheckAndExtract_d589c2 = Structure
async def check_and_extract(session_id: str) -> int:
    """检查所有达阈值的 owner 并逐个总结，返回本次总结的 owner 数量。

    由调用方在阈值达到后以 asyncio.create_task 方式安排（不在消息落库路径同步等待 LLM）。
    """
    try:
        from config.settings import settings as cfg
        if not getattr(cfg, "MEMORY_SUMMARY_ENABLED", True):
            return 0
    except ImportError as _exc:
        logger.debug("[check_and_extract] 导入 settings 失败，按默认开启: %s", _exc)

    from modules.database.session_repo import get_session_repo
    repo = get_session_repo()
    if not repo:
        return 0

    threshold = get_threshold()
    done = 0
    try:
        for owner_id in repo.pending_memory_owners(threshold):
            if owner_id in _in_flight_owners:
                continue
            state = repo.get_memory_extract_state(owner_id)
            if state.get("pending_count", 0) < threshold:
                continue
            msgs = repo.get_mem_messages_for_owner(
                owner_id, after_message_id=state.get("last_message_id", ""), limit=threshold * 2
            )
            if not msgs:
                repo.reset_memory_extract_count(
                    owner_id,
                    processed=int(state.get("pending_count", 0)),
                    expected_anchor=state.get("last_message_id", ""),
                )
                continue
            parts = []
            refs = []
            for m in msgs:
                role = m.get("role", "")
                content = str(m.get("content", "") or "")
                if content.strip():
                    refs.append({"message_id": str(m.get("id") or ""),
                                 "session_id": str(m.get("session_id") or session_id),
                                 "time": str(m.get("created_at") or "")})
                    parts.append(f"[消息 {len(refs)}] {role}: {content}")
            text = "\n".join(parts)
            _in_flight_owners.add(owner_id)
            try:
                ok = not text or await _summarize(session_id, text, owner_id, source_refs=refs)
            finally:
                _in_flight_owners.discard(owner_id)
            if ok and repo.reset_memory_extract_count(
                owner_id, last_message_id=msgs[-1]["id"], processed=len(msgs),
                expected_anchor=state.get("last_message_id", ""),
            ):
                done += 1
                logger.info(
                    f"[事件记忆] owner={owner_id} 达阈值({threshold})，总结 {len(msgs)} 条消息完成"
                )
    except Exception as e:
        # fire-and-forget 任务：失败后既无记忆摘要，水位也不推进，且成功路径会打 info
        logger.warning(f"[事件记忆] check_and_extract 失败: {e}", exc_info=True)
    return done


def _normalize_extracted_owner(raw_owner: str) -> str:
    """将消息 metadata.identity_name 规范化为 `{tier}::{model_id}`（未知或有歧义的自定义名保留原值）。"""
    cleaned = str(raw_owner or "").strip()
    if not cleaned or "::" in cleaned or cleaned.startswith("pet:"):
        return cleaned
    from infra import ports
    from infra.memory_scope import build_canonical_owner_id, normalize_caller_tier

    identities: dict = {}
    provider = ports.resolve("security.identities")
    if provider is not None and hasattr(provider, "get_identities"):
        try:
            identities = provider.get_identities() or {}
        except (AttributeError, TypeError, ValueError, RuntimeError):
            identities = {}
    else:
        try:
            from infra.security_gate import _identity_provider
            booted = _identity_provider()
            if booted is not None and hasattr(booted, "get_identities"):
                identities = booted.get_identities() or {}
        except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
            identities = {}

    for tpl_key, tpl in identities.items():
        if not isinstance(tpl, dict):
            continue
        tier = normalize_caller_tier(str(tpl.get("tier") or ""))
        mid = str(tpl.get("model_id") or "").strip()
        name = str(tpl.get("name") or "").strip()
        role = str(tpl.get("role") or tpl_key).strip()
        if tier and mid and cleaned in (name, mid, role, tpl_key):
            canon = build_canonical_owner_id(tier, mid)
            if canon:
                return canon

    # 回退查询持久化 AgentInstanceRecord（仅在 display_name 唯一对应单个 owner_id 时归一化，避免重名串台）
    try:
        from modules.database.chat_models import AgentInstanceRecord
        from modules.database.session_repo import get_session_repo

        repo = get_session_repo()
        if repo is not None and hasattr(repo, "_session"):
            with repo._session() as s:
                rows = (
                    s.query(AgentInstanceRecord.owner_id)
                    .filter(AgentInstanceRecord.display_name == cleaned)
                    .all()
                )
                distinct_owners = {str(r[0] or "").strip() for r in rows if str(r[0] or "").strip()}
                if len(distinct_owners) == 1:
                    return next(iter(distinct_owners))
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        pass
    return cleaned


# @link:block FnModulesMemoryThresholdExtractSummarize_766ac2 = Structure
async def _summarize(session_id: str, conversation_text: str, owner_id: str, *,
                     source_refs: list[dict[str, str]] | None = None) -> bool:
    """调用 EventReducer 总结并落库（只总结传入文本，owner_id 统一规范化）。"""
    try:
        from modules.memory.event_reducer import EventReducer, get_memory_model_client
        from modules.memory.event_store import EventStore
        from modules.memory.embedding import get_embedding_engine
        from config.settings import settings

        canonical_owner = _normalize_extracted_owner(owner_id)
        model_client = get_memory_model_client()
        _owned_temp_client = None
        if model_client is None:
            try:
                from infra.model.small_model_client import SmallModelClient
                model_client = SmallModelClient(
                    api_key=settings.SMALL_MODEL_API_KEY or settings.LARGE_MODEL_API_KEY,
                    api_url=settings.SMALL_MODEL_API_URL or settings.LARGE_MODEL_API_URL,
                    enable_thinking=False,
                )
                _owned_temp_client = model_client  # 本函数独占：用完必须关闭，否则每次抽取泄漏一个 aiohttp 会话
            except Exception as e:
                logger.debug(f"[threshold_extract] 模型客户端创建失败: {e}")

        reducer = EventReducer(
            model_client=model_client,
            store=EventStore.get_instance(),
            embedder=get_embedding_engine(),
            max_tokens=settings.MEMORY_MODEL_MAX_TOKENS,
        )
        _prev_reducer_client = None
        _synced_reducer = False
        _reducer_obj = None
        if model_client:
            try:
                from modules.memory.event_reducer import get_reducer
                _reducer_obj = get_reducer()
                _prev_reducer_client = getattr(_reducer_obj, "_model_client", None)
                _reducer_obj._model_client = model_client
                _synced_reducer = True
            except (ImportError, AttributeError) as _exc:
                logger.debug("[_summarize] 同步 reducer model_client 跳过: %s", _exc)

        if model_client is None:
            return False
        try:
            await reducer.reduce(session_id, conversation_text, owner_id=canonical_owner, source_refs=source_refs)
        finally:
            if _owned_temp_client is not None:
                if _synced_reducer and _reducer_obj is not None and getattr(_reducer_obj, "_model_client", None) is _owned_temp_client:
                    _reducer_obj._model_client = _prev_reducer_client
                try:
                    await _owned_temp_client.close()
                except Exception as _close_err:
                    logger.debug(f"[threshold_extract] 关闭临时模型客户端失败: {_close_err}")
        if getattr(reducer, "last_llm_failed", False) or getattr(reducer, "last_write_failed", False):
            logger.warning(
                f"[threshold_extract] owner={owner_id} 提取或持久化未完成，保留 pending_count 与水位线等待重试"
            )
            return False
        # 仅当 reduce 真正完成 LLM 调用且无异常时（即使本批对话无值得记忆的新事件），才推进水位。
        return True
    except Exception as e:
        logger.warning(f"[threshold_extract] 总结失败: {e}", exc_info=True)
        return False
